"""检查完成的 OCR 异常是否继续持有原图。"""

import asyncio
import gc
import logging
from threading import Event
import traceback
import weakref

import pytest

from ocr_workers import create_test_recognizer

from src.camera.hikrobot_sdk import CameraFrame, PIXEL_TYPE_MONO8
from src.ocr.config import ROIConfig
from src.ocr.process import OcrProcessError
from src.text_recognizer import OCRProcessingError
from test_ocr_process import create_manager, recognize, wait_for_file


async def run_rejected_cycle(recognizer, *, malformed_pixels):
    """执行含真实原图的失败周期，只返回弱引用和诊断文字。

    Args:
        recognizer: 已初始化的真实进程识别器。
        malformed_pixels: 是否模拟相机像素格式不符。

    Returns:
        (
            frame_reference,  # 原始相机帧弱引用
            cycle_reference,  # 周期帧弱引用
            diagnostic,  # 已格式化的异常堆栈
        )
    """
    frame = CameraFrame(
        camera_serial="camera-test",
        frame_number=1,
        device_timestamp=1,
        host_timestamp=1,
        received_monotonic=0,
        width=4 * 1024 * 1024,
        height=1,
        pixel_type=0 if malformed_pixels else PIXEL_TYPE_MONO8,
        lost_packet_count=0,
        image_bytes=b"x" * (4 * 1024 * 1024),
    )
    frame_reference = weakref.ref(frame)

    # 图片准备阶段异常时，不申请 OCR Worker，直接记录失败诊断。
    if malformed_pixels:
        try:
            recognizer.prepare_frames_for_ocr("cycle", "capture", "camera-test", (frame,))
        except OCRProcessingError as error:
            diagnostic = "".join(traceback.format_exception(error))
        else:
            raise AssertionError("异常图片应在准备阶段被拒绝")
        return frame_reference, None, diagnostic

    recognizer.roi_config = ROIConfig(enabled=False)
    cycle_frames, qualified_frames = recognizer.prepare_frames_for_ocr(
        "cycle", "capture", "camera-test", (frame,)
    )
    cycle_reference = weakref.ref(cycle_frames[0])

    # 保留诊断文字，但不让业务调用方保留异常或原图。
    with recognizer.request_ocr(recognizer.ocr_pool.workers[0], "machine", "cycle", 5):
        try:
            await recognizer.recognize_qualified_frames_async(
                recognizer.ocr_pool.workers[0],
                "cycle",
                cycle_frames,
                qualified_frames,
            )
        except OCRProcessingError as error:
            diagnostic = "".join(traceback.format_exception(error))
        else:
            raise AssertionError("应由生产校验路径拒绝本轮数据")
    return frame_reference, cycle_reference, diagnostic


@pytest.mark.asyncio
@pytest.mark.parametrize("malformed_pixels", [True, False])
async def test_completed_nonfatal_error_releases_source_frames(tmp_path, monkeypatch, malformed_pixels):
    """校验失败结束后释放原图，保持进程可复用。

    Args:
        tmp_path: 假 worker 配置所在目录。
        monkeypatch: 返回无效 blocks 的外部结果模拟工具。
        malformed_pixels: 相机像素格式或模型结果结构错误。

    Returns:
        None  # 原图已释放，原始诊断保留，后续请求复用同一进程
    """
    manager = create_manager(tmp_path)
    recognizer = create_test_recognizer(manager)
    try:
        # 初始化并完成一次真实 IPC，确认没有触碰模型或硬件。
        await recognizer.initialize_async()
        original_pid = manager.process_id
        with manager.request("machine", "warmup", 5):
            results = await manager.run_operation(manager.recognize_images, [("warmup", 1, 1, b"x")])
            assert results[0]["pid"] == original_pid

        if not malformed_pixels:
            original_recognize = manager.recognize_prepared_images

            def return_invalid_blocks(images):
                """在真实通信完成后模拟外部模型结果字段缺失。

                Args:
                    images: 已准备 ROI 的图像通信参数。

                Returns:
                    [{"blocks": None}]  # 由生产结果校验拒绝的结构
                """
                results = original_recognize(images)
                results[0]["blocks"] = None
                return results

            monkeypatch.setattr(manager, "recognize_prepared_images", return_invalid_blocks)

        # 删除业务侧强引用后检查实际帧对象是否可回收。
        frame_reference, cycle_reference, diagnostic = await run_rejected_cycle(
            recognizer, malformed_pixels=malformed_pixels,
        )
        gc.collect()
        assert not manager.has_pending_operation("machine", "cycle")
        assert manager.failure is None
        assert "OCRProcessingError" in diagnostic
        assert frame_reference() is None, "已完成操作的异常仍持有原始帧和 4 MiB 图片"
        if cycle_reference is not None:
            assert cycle_reference() is None

        # 失败属于本轮数据，进程仍应接受下一轮请求。
        monkeypatch.undo()
        assert recognize(manager)[0]["pid"] == original_pid
    finally:
        await manager.close_async()
        assert manager.cleanup_error is None


async def fail_and_settle_machine_cycle(recognizer, tmp_path):
    """通过真实机器失败审计和现场关闭完成一轮校验失败。

    Args:
        recognizer: 使用假 worker 的真实识别器。
        tmp_path: 临时数据库目录。

    Returns:
        (
            machine,  # 已移除本轮上下文的机器
            database,  # 用于核对失败审计的临时数据库
            frame_reference,  # 原始相机帧弱引用
        )
    """
    from src.enums import CycleState, OCRState
    from test_machine_direct_storage import create_machine, wait_for_failure_audit

    frame = CameraFrame(
        camera_serial="camera-1",
        frame_number=1,
        device_timestamp=1,
        host_timestamp=1,
        received_monotonic=0,
        width=4 * 1024 * 1024,
        height=1,
        pixel_type=0,
        lost_packet_count=0,
        image_bytes=b"x" * (4 * 1024 * 1024),
    )
    machine, database, cycle, _, _ = create_machine(
        tmp_path,
        (),
        review_reason="图片准备失败",
    )
    machine.text_recognizer = recognizer
    machine.publish_event = machine.handle_event
    machine.active_cycle_id = cycle.cycle_id
    cycle.capture_stop_time = None
    cycle.ocr_state = OCRState.RUNNING
    cycle.ocr_result = None

    # 使用生产 OCR 校验、失败审计和现场关闭路径回收本轮上下文。
    await machine.run_ocr_pipeline(cycle, (frame,))
    await wait_for_failure_audit(machine)
    await machine.end_onsite_phase()
    assert cycle.state == CycleState.FAILED
    assert not machine.cycle_contexts
    assert machine.active_cycle is None
    machine.on_system_failure.assert_not_called()
    return machine, database, weakref.ref(frame)


@pytest.mark.asyncio
async def test_fully_settled_cycle_does_not_remain_in_ocr_exception(tmp_path, caplog):
    """周期审计并完全回收后不让管理器异常继续持有原图。

    Args:
        tmp_path: 假 worker 和临时数据库目录。
        caplog: 临时停用测试日志捕获，避免额外持有异常。

    Returns:
        None  # 周期已回收，审计已保存，原图可释放
    """
    manager = create_manager(tmp_path)
    recognizer = create_test_recognizer(manager)
    database = None
    try:
        await recognizer.initialize_async()
        assert recognize(manager)[0]["pid"] == manager.process_id
        # 禁用本测试的异常日志捕获，避免 pytest 另行持有 traceback。
        with caplog.at_level(logging.CRITICAL, logger="src.runtime.machine_runtime"):
            machine, database, frame_reference = await fail_and_settle_machine_cycle(recognizer, tmp_path)

        # 核对数据库保存的完整诊断文字。
        saved_event = database.abnormal_event_repo.get_event(1)
        assert "OCRProcessingError" in saved_event["traceback_text"]
        assert "run_ocr_pipeline" in saved_event["traceback_text"]
        gc.collect()
        assert manager.failure is None
        assert not manager.has_pending_operation("1", "session-1")
        assert not machine.cycle_contexts
        assert frame_reference() is None, "已审计并移除的周期仍由 OCR 管理器持有原图"
    finally:
        await manager.close_async()
        if database is not None:
            database.close()


@pytest.mark.asyncio
async def test_cancelled_waiter_preserves_actual_thread_and_original_error(tmp_path):
    """重复取消后仍等待真实通信，返回原始异常并重新登记取消。

    Args:
        tmp_path: 假 worker 同步文件目录。

    Returns:
        None  # 实际线程已结束，异常身份和取消请求保留
    """
    manager = create_manager(tmp_path, "gate")
    expected_error = OCRProcessingError("结果字段不符")
    observations = {}
    recognition_finished = Event()

    def recognize_then_reject(images):
        """完成真实图像通信后拒绝本轮结果。

        Args:
            images: 传给假 worker 的图像。

        Returns:
            None  # 抛出固定异常对象
        """
        try:
            manager.recognize_images(images)
            raise expected_error
        finally:
            recognition_finished.set()

    async def run_cycle():
        """保存原始异常身份并接收此前的取消请求。

        Args:
            无外部参数。

        Returns:
            None  # 测试观察已登记
        """
        with manager.request("machine", "cycle", 5):
            try:
                await manager.run_operation(recognize_then_reject, [("frame", 1, 1, b"a")])
            except OCRProcessingError as error:
                observations["same_error"] = error is expected_error
                observations["traceback"] = "".join(traceback.format_exception(error))
                try:
                    await asyncio.sleep(0)
                except asyncio.CancelledError:
                    observations["cancelled_again"] = True

    await manager.run_operation(manager.initialize)
    task = asyncio.create_task(run_cycle())
    try:
        await asyncio.to_thread(wait_for_file, tmp_path / "entered")
        task.cancel()
        await asyncio.sleep(0.02)
        task.cancel()
        await asyncio.sleep(0.02)
        assert not task.done()
        assert manager.has_pending_operation("machine", "cycle")
        assert not recognition_finished.is_set()

        # 放行后同一线程抛出原始异常，业务继续接收到取消。
        (tmp_path / "release").touch()
        await asyncio.wait_for(task, 2)
        assert observations["same_error"]
        assert observations["cancelled_again"]
        assert "recognize_then_reject" in observations["traceback"]
        assert recognition_finished.is_set()
        assert not manager.has_pending_operation("machine", "cycle")
        assert manager.failure is None
    finally:
        (tmp_path / "release").touch()
        await asyncio.gather(task, return_exceptions=True)
        await manager.close_async()


@pytest.mark.asyncio
async def test_fatal_worker_error_remains_shared_first_cause(tmp_path):
    """异常转交不改变真实 worker 故障的共享首因。

    Args:
        tmp_path: 假 worker 配置所在目录。

    Returns:
        None  # 清理成功，原始故障身份和远端堆栈保留
    """
    manager = create_manager(tmp_path, "engine_error")
    failures = []
    manager.on_failure = failures.append
    try:
        await manager.run_operation(manager.initialize)
        with manager.request("machine", "cycle", 5):
            with pytest.raises(OcrProcessError) as caught:
                await manager.run_operation(manager.recognize_images, [("frame", 1, 1, b"a")])
        assert caught.value is manager.failure
        assert failures == [manager.failure]
        assert "fake_ocr_worker" in manager.failure.traceback_text
        assert manager.failure.machine_id == "machine"
        assert manager.failure.cycle_id == "cycle"
        with pytest.raises(OcrProcessError) as repeated:
            await manager.run_operation(manager.initialize)
        assert repeated.value is manager.failure
    finally:
        await manager.close_async()
        assert manager.cleanup_error is None
