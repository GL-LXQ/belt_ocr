"""使用真实固定线程验证图片交接、周期隔离和资源回收。"""

import asyncio
from dataclasses import replace
import gc
import threading
import time
import weakref
from types import SimpleNamespace

import cv2
import numpy as np
import pytest

from src.camera.hikrobot_sdk import CameraFrame, PIXEL_TYPE_MONO8, convert_mono8_frame_to_array
from src.exceptions import OCRProcessingError, OcrAbortedError
from src.frame_screening import FrameMemoryBudget, FrameScreeningWorker
from src.ocr_pipeline.types import PreparedROIFrame
from src.text_recognizer import TextRecognizer


def create_cycle(cycle_number=1):
    """构造具有独立周期和采集编号的本轮身份。"""
    return SimpleNamespace(
        cycle_id=f"cycle-{cycle_number}",
        capture_id=f"capture-{cycle_number}",
        camera_serial="camera-1",
    )


def create_frame(frame_number=1):
    """构造已复制到独立字节中的 Mono8 图片。"""
    return CameraFrame(
        camera_serial="camera-1",
        frame_number=frame_number,
        device_timestamp=frame_number,
        host_timestamp=frame_number,
        received_monotonic=time.monotonic(),
        width=2,
        height=2,
        pixel_type=PIXEL_TYPE_MONO8,
        lost_packet_count=0,
        image_bytes=b"\x01\x02\x03\x04",
    )


def prepare_roi_frame(frame, stats, *, is_primary=True):
    """记录通过初筛的图片，ROI 直接引用相机像素。"""
    # 更新三个初筛阶段的完成数量和耗时。
    stats.roi_frame_count += 1
    stats.no_text_remaining_count += 1
    stats.edge_remaining_count += 1
    stats.displacement_remaining_count += 1
    stats.primary_frame_count += int(is_primary)
    stats.roi_elapsed_ms += 1.0
    stats.no_text_elapsed_ms += 2.0
    stats.edge_elapsed_ms += 3.0

    # 保留原始周期帧和共享像素的 ROI。
    return PreparedROIFrame(
        original_frame=frame,
        is_primary=is_primary,
        roi_image=convert_mono8_frame_to_array(frame.camera_frame),
        roi_width=2,
        roi_height=2,
        off_x=0,
        off_y=0,
        output_scale_x=1.0,
        output_scale_y=1.0,
    )


def create_worker(filter_frame, *, workers=1, capacity=16, budget=None):
    """保留真实周期帧整理方法，只替换可控的逐帧初筛。"""
    recognizer = TextRecognizer.__new__(TextRecognizer)
    recognizer._filter_frame_for_ocr = filter_frame
    budget = budget or FrameMemoryBudget(1024)
    return FrameScreeningWorker(recognizer, "machine-1", workers, capacity, budget)


@pytest.mark.asyncio
@pytest.mark.parametrize("worker_count", [1, 4])
@pytest.mark.parametrize("qualified_frame_count", [1, 7, 24, 32])
async def test_qualified_limit_counts_only_passed_frames_and_notifies_once(worker_count, qualified_frame_count):
    """过滤帧不占名额，多个线程和满额后的尾帧只触发一次停止通知。"""
    notifications = []
    failures = []

    def filter_frame(frame, frame_index, stats):
        if frame_index % 2:
            return None
        return prepare_roi_frame(frame, stats)

    worker = create_worker(filter_frame, workers=worker_count, capacity=96)
    context = worker.begin_cycle(
        create_cycle(),
        failures.append,
        lambda: notifications.append(context.cycle_id),
        qualified_frame_count,
    )
    try:
        # 交接八十张原图，其中四十张通过初筛。
        for frame_index in range(1, 81):
            worker.submit_frame(context, create_frame(frame_index), frame_index)
        context.finish_capture()
        frames, qualified, stats = await asyncio.wait_for(context.wait_finished(), 2)

        # 收尾保留全部原图，满额只通知一次所属周期。
        assert len(frames) == stats.raw_frame_count == 80
        assert [frame_index for frame_index, _ in qualified] == list(range(2, 81, 2))
        assert notifications == [context.cycle_id]
        assert failures == []
    finally:
        await asyncio.to_thread(worker.close)
    assert worker.memory_budget.used_bytes == 0


@pytest.mark.asyncio
async def test_out_of_order_qualified_limit_keeps_earliest_capture_frames():
    """后续主力图先满额时，等待早期在途图，准确截断备用图和超额主力图。"""
    first_started = threading.Event()
    allow_first = threading.Event()
    limit_reached = threading.Event()

    def filter_frame(frame, frame_index, stats, *, debug_record):
        if frame_index == 1:
            first_started.set()
            assert allow_first.wait(2)
        debug_record["stage_outcome"] = "passed_screening"
        return prepare_roi_frame(frame, stats, is_primary=frame_index not in (2, 7))

    worker = create_worker(filter_frame, workers=2, capacity=32)
    context = worker.begin_cycle(create_cycle(), lambda error: None, limit_reached.set, collect_debug=True)
    try:
        # 挂起首张，允许另一线程完成二十四张主力图与两张备用图。
        worker.submit_frame(context, create_frame(1), 1)
        assert await asyncio.to_thread(first_started.wait, 1)
        for frame_index in range(2, 28):
            worker.submit_frame(context, create_frame(frame_index), frame_index)
        context.finish_capture()
        assert await asyncio.to_thread(limit_reached.wait, 1)
        assert not context.completion.done()

        # 首张收尾后使用真实增强入口，核对输入包含最早采集的图片。
        allow_first.set()
        _, qualified, stats = await asyncio.wait_for(context.wait_finished(), 1)
        worker.recognizer.preprocessor = SimpleNamespace(
            process=lambda image: SimpleNamespace(image=image, scale_x=1.0, scale_y=1.0),
        )
        records = context.get_debug_records()
        selection = worker.recognizer.select_and_enhance_frames(qualified, stats, frame_debug_records=records)
        assert [frame.camera_frame.frame_number for frame in selection] == [i for i in range(1, 27) if i not in (2, 7)]
        assert {i for i, row in records.items() if row["stage_outcome"] == "truncated"} == {2, 7, 27}
        assert len(qualified) == stats.displacement_remaining_count == 27
        assert stats.primary_frame_count == 25
    finally:
        allow_first.set()
        await asyncio.to_thread(worker.close)


@pytest.mark.asyncio
async def test_cancelled_cycle_does_not_notify_late_qualified_limit():
    """第 24 张处理期间取消周期，完成后的图片不再触发满额通知。"""
    last_started = threading.Event()
    allow_last = threading.Event()
    notifications = []

    def filter_frame(frame, frame_index, stats):
        if frame_index == 24:
            last_started.set()
            assert allow_last.wait(2)
        return prepare_roi_frame(frame, stats)

    worker = create_worker(filter_frame, capacity=32)
    context = worker.begin_cycle(create_cycle(), lambda error: None, lambda: notifications.append(True))
    try:
        # 前二十三张通过后，阻塞最后一张的初筛。
        for frame_index in range(1, 25):
            worker.submit_frame(context, create_frame(frame_index), frame_index)
        assert await asyncio.to_thread(last_started.wait, 1)
        context.cancel()

        # 放行在途图片后完成回收，不再执行停止回调。
        allow_last.set()
        with pytest.raises(OcrAbortedError):
            await asyncio.wait_for(context.wait_finished(), 1)
        assert notifications == []
    finally:
        allow_last.set()
        await asyncio.to_thread(worker.close)
    assert worker.memory_budget.used_bytes == 0


@pytest.mark.asyncio
async def test_slow_screening_does_not_block_frame_submission():
    """初筛被阻塞时，采集线程仍能立即交接本轮后续图片。"""
    screening_started = threading.Event()
    allow_screening = threading.Event()
    failures = []

    def filter_frame(frame, frame_index, stats):
        screening_started.set()
        assert allow_screening.wait(2)
        return prepare_roi_frame(frame, stats)

    worker = create_worker(filter_frame)
    assert worker._threads == []
    context = worker.begin_cycle(create_cycle(), failures.append)
    initial_threads = tuple(worker._threads)
    try:
        # 第一张图片进入真实线程后，阻塞其筛选处理。
        worker.submit_frame(context, create_frame(1), 1)
        assert await asyncio.to_thread(screening_started.wait, 1)
        assert len(worker._threads) == 1

        # 后续图片立即入队，不等待首张初筛完成。
        submitted_at = time.monotonic()
        for frame_index in range(2, 7):
            worker.submit_frame(context, create_frame(frame_index), frame_index)
        context.finish_capture()
        assert time.monotonic() - submitted_at < 0.1
        assert context.pending_at_capture_end == 6
        assert not context.completion.done()
        with pytest.raises(RuntimeError, match="尚未完成"):
            worker.release_context(context)

        # 放行后等待全部图片，数量和原始顺序保持完整。
        allow_screening.set()
        frames, qualified, stats = await asyncio.wait_for(context.wait_finished(), 1)
        assert [frame.camera_frame.frame_number for frame in frames] == list(
            range(1, 7)
        )
        assert [frame_index for frame_index, _ in qualified] == list(range(1, 7))
        assert stats.raw_frame_count == stats.edge_remaining_count == 6
        assert context.screening_elapsed_ms > 0
        assert context.screening_finished_at >= context.capture_finished_at
        assert context.completion.result() is None
        assert worker.memory_budget.used_bytes == 24
        assert failures == []
        assert tuple(worker._threads) == initial_threads
    finally:
        allow_screening.set()
        await asyncio.to_thread(worker.close)
    assert worker.memory_budget.used_bytes == 0
    assert all(not thread.is_alive() for thread in worker._threads)


@pytest.mark.asyncio
async def test_multiple_threads_keep_cycle_results_in_capture_order():
    """旧轮首帧未完成时，新轮可独立初筛，结果按提交序号汇总。"""
    first_frame_started = threading.Event()
    allow_first_frame = threading.Event()
    new_cycle_finished = threading.Event()
    completed_frames = []
    failures = []

    def filter_frame(frame, frame_index, stats):
        if frame.cycle_id == "cycle-1" and frame_index == 1:
            first_frame_started.set()
            assert allow_first_frame.wait(2)
        completed_frames.append((frame.cycle_id, frame_index))
        if frame.cycle_id == "cycle-2":
            new_cycle_finished.set()
        return prepare_roi_frame(frame, stats)

    worker = create_worker(filter_frame, workers=2)
    old_context = worker.begin_cycle(create_cycle(1), failures.append)
    new_context = worker.begin_cycle(create_cycle(2), failures.append)
    try:
        # 挂起旧轮首帧，另一线程继续处理旧轮剩余帧。
        worker.submit_frame(old_context, create_frame(90), 1)
        assert await asyncio.to_thread(first_frame_started.wait, 1)
        for frame_index, frame_number in ((2, 7), (3, 4)):
            worker.submit_frame(old_context, create_frame(frame_number), frame_index)
        old_context.finish_capture()

        # 新轮使用独立身份，先于旧轮完成整轮初筛。
        worker.submit_frame(new_context, create_frame(90), 1)
        new_context.finish_capture()
        assert await asyncio.to_thread(new_cycle_finished.wait, 1)
        new_frames, new_qualified, _ = await new_context.wait_finished()
        assert new_frames[0].cycle_id == "cycle-2"
        assert new_qualified[0][1].frame_id == "capture-2-90"
        assert not old_context.completion.done()

        # 旧轮最终顺序按提交序号，保持非递增 SDK 帧号的采集顺序。
        allow_first_frame.set()
        old_frames, old_qualified, stats = await old_context.wait_finished()
        assert [frame.camera_frame.frame_number for frame in old_frames] == [90, 7, 4]
        assert [frame_index for frame_index, _ in old_qualified] == [1, 2, 3]
        assert completed_frames.index(("cycle-1", 2)) < completed_frames.index(
            ("cycle-1", 1)
        )
        assert stats.roi_elapsed_ms == 3.0
        assert stats.no_text_elapsed_ms == 6.0
        assert stats.edge_elapsed_ms == 9.0
        assert failures == []
    finally:
        allow_first_frame.set()
        await asyncio.to_thread(worker.close)


@pytest.mark.asyncio
async def test_full_queue_stops_source_cycle_without_waiting_or_losing_work():
    """交接队列满时立即报告源周期失败，并回收已接收的全部任务。"""
    screening_started = threading.Event()
    allow_screening = threading.Event()
    processed_frames = []
    failures = []

    def filter_frame(frame, frame_index, stats):
        processed_frames.append(frame_index)
        screening_started.set()
        assert allow_screening.wait(2)
        return prepare_roi_frame(frame, stats)

    worker = create_worker(filter_frame, capacity=1)
    context = worker.begin_cycle(create_cycle(), failures.append)
    try:
        # 一张图片在途，一张图片排队，第三张无法交接。
        worker.submit_frame(context, create_frame(1), 1)
        assert await asyncio.to_thread(screening_started.wait, 1)
        worker.submit_frame(context, create_frame(2), 2)
        failed_at = time.monotonic()
        with pytest.raises(OCRProcessingError, match="队列已满") as failure:
            worker.submit_frame(context, create_frame(3), 3)
        assert time.monotonic() - failed_at < 0.1
        assert failures == [failure.value]
        assert context.error is failure.value
        assert context.stats.raw_frame_count == 2
        assert worker.memory_budget.used_bytes == 8

        # 失败后跳过排队图片，等待首张在途初筛归还任务计数。
        context.finish_capture()
        allow_screening.set()
        with pytest.raises(OCRProcessingError, match="队列已满"):
            await asyncio.wait_for(context.wait_finished(), 1)
        assert processed_frames == [1]
        assert worker.queue.unfinished_tasks == 0
        assert context.completion.result() is None
        worker.release_context(context)
        assert worker.memory_budget.used_bytes == 0
    finally:
        allow_screening.set()
        await asyncio.to_thread(worker.close)


@pytest.mark.asyncio
@pytest.mark.parametrize("limit_bytes", [3, 7])
async def test_raw_memory_limit_still_fails_source_cycle(limit_bytes):
    """新增相机图片超过预算时仍结束所属周期，并归还已登记内存。"""
    failures = []
    worker = create_worker(
        lambda frame, frame_index, stats: prepare_roi_frame(frame, stats),
        budget=FrameMemoryBudget(limit_bytes),
    )
    context = worker.begin_cycle(create_cycle(), failures.append)
    try:
        # 七字节预算可保留首张四字节图片，但放不下第二张。
        if limit_bytes >= 4:
            worker.submit_frame(context, create_frame(), 1)
        with pytest.raises(OCRProcessingError, match="内存预算不足"):
            worker.submit_frame(context, create_frame(2), 2)
        context.finish_capture()

        # 预算不足只通知源周期，已登记的图片仍在回收前保留计数。
        with pytest.raises(OCRProcessingError, match="内存预算不足"):
            await asyncio.wait_for(context.wait_finished(), 1)
        assert failures == [context.error]
        assert worker.memory_budget.used_bytes == (0 if limit_bytes < 4 else 4)
    finally:
        await asyncio.to_thread(worker.close)
    assert worker.memory_budget.used_bytes == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("budget_multiplier", [1, 1.5, 3])
async def test_camera_roi_counts_shared_pixels_once_and_reuses_budget(budget_multiplier):
    """真实初筛共享像素，预算恰好容纳一张图时也能连续完成周期。"""
    # 构造能通过真实无字和边缘筛选的相机区域图片。
    image = np.full((228, 1280), 230, np.uint8)
    for baseline in (48, 98, 148, 198):
        cv2.putText(image, "BELT12345  1234567A  001  14", (80, baseline), cv2.FONT_HERSHEY_SIMPLEX, 1.3, 20, 2)
    frame = replace(create_frame(), width=1280, height=228, image_bytes=image.tobytes())
    pixel_bytes = len(frame.image_bytes)

    # 使用正式识别器的初筛方法，不启动 OCR 模型。
    recognizer = TextRecognizer.__new__(TextRecognizer)
    budget = FrameMemoryBudget(int(pixel_bytes * budget_multiplier))
    worker = FrameScreeningWorker(recognizer, "machine-1", 1, 16, budget)
    failures = []
    try:
        for cycle_number in (1, 2):
            # 首轮完成并回收后，下一轮复用同一份预算。
            context = worker.begin_cycle(create_cycle(cycle_number), failures.append)
            worker.submit_frame(context, frame, 1)
            context.finish_capture()
            frames, qualified, stats = await asyncio.wait_for(context.wait_finished(), 2)

            # 合格图片与原始帧共享像素，只登记一次字节数。
            assert len(frames) == len(qualified) == stats.edge_remaining_count == 1
            prepared = qualified[0][1]
            assert np.shares_memory(prepared.roi_image, np.frombuffer(frame.image_bytes, dtype=np.uint8))
            assert prepared.roi_image.flags.owndata is False
            assert budget.used_bytes == pixel_bytes
            assert failures == []

            # 周期回收后预算清零。
            worker.release_context(context)
            assert budget.used_bytes == 0
    finally:
        await asyncio.to_thread(worker.close)
    assert budget.used_bytes == 0


@pytest.mark.asyncio
async def test_evidence_budget_is_reusable_by_another_machine_before_close():
    """不同大小的原图按实际字节计费，两台机先后回收时各自只归还自己的余额。"""
    budget = FrameMemoryBudget(14)
    first_worker = create_worker(lambda frame, index, stats: prepare_roi_frame(frame, stats), budget=budget)
    second_worker = FrameScreeningWorker(first_worker.recognizer, "machine-2", 1, 16, budget)
    try:
        first_context = first_worker.begin_cycle(create_cycle(), None)
        first_worker.submit_frame(first_context, create_frame(1), 1)
        first_worker.submit_frame(first_context, replace(create_frame(2), width=3, image_bytes=bytes(6)), 2)
        first_worker.submit_frame(first_context, create_frame(3), 3)
        first_context.finish_capture()
        first_frames, qualified, _ = await first_context.wait_finished()
        evidence = first_frames[1]
        del first_frames, qualified
        assert budget.used_bytes == 14

        first_worker.retain_evidence_frames(first_context, (evidence, evidence))
        assert budget.used_bytes == 6
        second_context = second_worker.begin_cycle(create_cycle(2), None)
        second_worker.submit_frame(second_context, create_frame(1), 1)
        second_worker.submit_frame(second_context, create_frame(2), 2)
        second_context.finish_capture()
        await second_context.wait_finished()
        assert budget.used_bytes == 14

        first_worker.release_context(first_context)
        assert budget.used_bytes == 8
        second_worker.release_context(second_context)
        assert budget.used_bytes == 0
    finally:
        first_worker.close()
        second_worker.close()


@pytest.mark.asyncio
async def test_filter_failure_is_wrapped_and_notifies_only_source_context():
    """初筛异常保留原始异常链，后续周期仍能正常完成。"""
    failures = []

    def filter_frame(frame, frame_index, stats):
        if frame.cycle_id == "cycle-1":
            raise ValueError("模拟裁剪失败")
        return prepare_roi_frame(frame, stats)

    worker = create_worker(filter_frame)
    old_context = worker.begin_cycle(create_cycle(1), failures.append)
    new_context = worker.begin_cycle(create_cycle(2), failures.append)
    try:
        # 分别提交异常旧轮和正常新轮，身份和失败回调相互隔离。
        worker.submit_frame(old_context, create_frame(), 1)
        old_context.finish_capture()
        worker.submit_frame(new_context, create_frame(), 1)
        new_context.finish_capture()

        # 旧轮失败不改变新轮初筛结果或统计。
        with pytest.raises(OCRProcessingError, match="模拟裁剪失败"):
            await asyncio.wait_for(old_context.wait_finished(), 1)
        new_frames, _, new_stats = await new_context.wait_finished()
        assert isinstance(old_context.error.__cause__, ValueError)
        assert failures == [old_context.error]
        assert new_context.error is None
        assert new_frames[0].cycle_id == "cycle-2"
        assert new_stats.raw_frame_count == 1
    finally:
        await asyncio.to_thread(worker.close)
    assert worker.memory_budget.used_bytes == 0


@pytest.mark.asyncio
async def test_cancellation_skips_queued_frames_and_waiter_cancellation_is_shielded():
    """取消本轮只等待在途图片，取消等待方不会取消完成通知。"""
    screening_started = threading.Event()
    allow_screening = threading.Event()
    processed_frames = []
    failures = []

    def filter_frame(frame, frame_index, stats):
        processed_frames.append(frame_index)
        screening_started.set()
        assert allow_screening.wait(2)
        return prepare_roi_frame(frame, stats)

    worker = create_worker(filter_frame)
    context = worker.begin_cycle(create_cycle(), failures.append)
    try:
        # 首帧在途时放入其余图片，并启动可取消的等待方。
        worker.submit_frame(context, create_frame(1), 1)
        assert await asyncio.to_thread(screening_started.wait, 1)
        worker.submit_frame(context, create_frame(2), 2)
        waiter = asyncio.create_task(context.wait_finished())
        await asyncio.sleep(0)
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        assert not context.completion.cancelled()

        # 取消本轮后首帧正常退出，排队图片不再执行筛选。
        context.cancel()
        allow_screening.set()
        with pytest.raises(OcrAbortedError):
            await asyncio.wait_for(context.wait_finished(), 1)
        assert processed_frames == [1]
        assert failures == []
        assert context.error is None
        worker.release_context(context)
        assert worker.memory_budget.used_bytes == 0
    finally:
        allow_screening.set()
        await asyncio.to_thread(worker.close)


@pytest.mark.asyncio
async def test_close_cancels_all_contexts_and_releases_threads_and_budget():
    """服务关闭等待在途线程后清空所有上下文、排队图片和预算。"""
    screening_started = threading.Event()
    allow_screening = threading.Event()
    failures = []

    def filter_frame(frame, frame_index, stats):
        screening_started.set()
        assert allow_screening.wait(2)
        return prepare_roi_frame(frame, stats)

    worker = create_worker(filter_frame)
    contexts = [
        worker.begin_cycle(create_cycle(index), failures.append)
        for index in range(1, 4)
    ]
    try:
        # 一轮图片正在初筛，另一轮图片排队，第三轮没有图片。
        worker.submit_frame(contexts[0], create_frame(), 1)
        assert await asyncio.to_thread(screening_started.wait, 1)
        worker.submit_frame(contexts[1], create_frame(), 1)
        close_task = asyncio.create_task(asyncio.to_thread(worker.close))
        await asyncio.sleep(0.02)
        assert not close_task.done()

        # 放行在途任务后，关闭流程回收三轮上下文及固定线程。
        allow_screening.set()
        await asyncio.wait_for(close_task, 1)
        for context in contexts:
            with pytest.raises(OcrAbortedError):
                await context.wait_finished()
        assert worker.memory_budget.used_bytes == 0
        assert worker.queue.empty()
        assert worker.queue.unfinished_tasks == 0
        assert worker._contexts == {}
        assert all(not thread.is_alive() for thread in worker._threads)
        assert failures == []
    finally:
        allow_screening.set()
        await asyncio.to_thread(worker.close)


@pytest.mark.asyncio
async def test_empty_cycle_finishes_and_reuses_fixed_threads():
    """零帧输入完成本轮通知，后续周期复用相同初筛线程。"""
    worker = create_worker(lambda frame, frame_index, stats: None)
    assert worker._threads == []
    context = worker.begin_cycle(create_cycle(), lambda error: None)
    threads = tuple(worker._threads)
    context.finish_capture()
    frames, qualified, stats = await context.wait_finished()

    assert frames == ()
    assert qualified == []
    assert stats.raw_frame_count == 0
    assert context.pending_at_capture_end == 0
    worker.release_context(context)
    second_context = worker.begin_cycle(create_cycle(2), lambda error: None)
    second_context.finish_capture()
    await second_context.wait_finished()
    assert tuple(worker._threads) == threads
    worker.close()


@pytest.mark.asyncio
async def test_releasing_failed_context_drops_images_from_saved_error_tracebacks():
    """外部保留失败异常时，回收后的异常链不再持有原始图片和 ROI。"""
    roi_references = []
    failures = []

    def filter_frame(frame, frame_index, stats):
        roi_image = np.ones((2, 2), dtype=np.uint8)
        roi_references.append(weakref.ref(roi_image))
        raise ValueError("模拟携带图片引用的筛选失败")

    worker = create_worker(filter_frame)
    context = worker.begin_cycle(create_cycle(), failures.append)
    try:
        # 仅通过工作队列和异常栈帧保留测试图片。
        frame = create_frame()
        frame_reference = weakref.ref(frame)
        worker.submit_frame(context, frame, 1)
        del frame
        context.finish_capture()
        with pytest.raises(OCRProcessingError, match="携带图片引用"):
            await asyncio.wait_for(context.wait_finished(), 1)
        saved_error = failures[0]
        assert roi_references[0]() is not None

        # 回收上下文后，外部保存的异常对象也不再通过栈帧持有图片。
        worker.release_context(context)
        gc.collect()
        assert context.error is None
        assert saved_error.__traceback__ is None
        assert saved_error.__cause__.__traceback__ is None
        assert frame_reference() is None
        assert roi_references[0]() is None
        assert worker.memory_budget.used_bytes == 0
    finally:
        await asyncio.to_thread(worker.close)


@pytest.mark.asyncio
async def test_cancelled_cycle_skips_late_frame_without_failure_or_memory_growth():
    """取消后到达的 SDK 尾帧不再入队，也不新增错误或图片预算。"""
    failures = []
    worker = create_worker(lambda frame, frame_index, stats: None)
    context = worker.begin_cycle(create_cycle(), failures.append)
    try:
        # 先取消本轮，再交接仍在 SDK 中等待返回的尾帧。
        context.cancel()
        worker.submit_frame(context, create_frame(), 1)
        context.finish_capture()
        with pytest.raises(OcrAbortedError):
            await context.wait_finished()

        # 取消尾帧没有进入初筛队列，也没有触发失败停止回调。
        assert worker.queue.empty()
        assert worker.memory_budget.used_bytes == 0
        assert context.stats.raw_frame_count == 0
        assert context.error is None
        assert failures == []
    finally:
        await asyncio.to_thread(worker.close)


@pytest.mark.asyncio
async def test_releasing_context_handles_cycles_in_exception_chains():
    """异常 cause 和 context 存在引用环时，资源回收仍能正常结束。"""
    failures = []
    filter_error = ValueError("模拟筛选错误")
    linked_error = RuntimeError("模拟异常链引用环")
    filter_error.__cause__ = linked_error
    linked_error.__context__ = filter_error

    def filter_frame(frame, frame_index, stats):
        raise filter_error

    worker = create_worker(filter_frame)
    context = worker.begin_cycle(create_cycle(), failures.append)
    try:
        # 触发带有引用环的真实线程筛选异常。
        worker.submit_frame(context, create_frame(), 1)
        context.finish_capture()
        with pytest.raises(OCRProcessingError, match="模拟筛选错误"):
            await asyncio.wait_for(context.wait_finished(), 1)

        # 回收遍历每个异常一次，不在引用环中重复等待。
        await asyncio.wait_for(asyncio.to_thread(worker.release_context, context), 1)
        assert context.error is None
        assert filter_error.__traceback__ is None
        assert linked_error.__traceback__ is None
        assert worker.memory_budget.used_bytes == 0
    finally:
        await asyncio.to_thread(worker.close)
