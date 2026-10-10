"""验证 OCR 主流程组装最终文字与证据图片。"""

import asyncio
import time
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock

import pytest

from ocr_workers import create_test_recognizer

import src.text_recognizer as text_recognizer
from src.camera.hikrobot_sdk import PIXEL_TYPE_MONO8, CameraFrame
from src.models import OCRResult
from src.ocr.config import ROIConfig
from src.text_recognizer import OCRProcessingError, PreparedFrameSelection


RELIABLE_MODEL_LINES = (
    {"text": "12345678901234567890", "confidence": 0.95},
    {"text": "1234567A", "confidence": 0.95},
    {"text": "123", "confidence": 0.95},
    {"text": "12", "confidence": 0.95},
)


@pytest.fixture(autouse=True)
def allow_result_tests_to_reach_ocr(monkeypatch: pytest.MonkeyPatch) -> None:
    """让 OCR 结果测试直接覆盖识别和终选逻辑。

    Args:
        monkeypatch: pytest 提供的函数替换工具。

    Returns:
        None  # 测试中的构造帧统一进入边缘过滤和 OCR 结果流程
    """
    monkeypatch.setattr(text_recognizer, "is_no_text_frame", lambda image: False)


@pytest.mark.asyncio
async def test_cancelled_resource_wait_preserves_current_owner() -> None:
    """确认外部取消等待后，共享资源仍由当前占用者持有。

    Args:
        无外部参数。

    Returns:
        返回示例：
            None  # 原占用者退出前其他请求持续无法进入
    """
    # 启动一个持续占用共享 OCR 资源的任务。
    recognizer = create_test_recognizer()
    owner_acquired = asyncio.Event()
    owner_release = asyncio.Event()

    async def hold_resource() -> None:
        """占用共享 OCR 资源直到测试放行。

        Args:
            无外部参数。

        Returns:
            返回示例：
                None  # 已退出共享资源上下文
        """
        async with recognizer.acquire_ocr_access():
            owner_acquired.set()
            await owner_release.wait()

    owner_task = asyncio.create_task(hold_resource())
    await owner_acquired.wait()
    try:
        # 用测试期限取消两个等待者，核对原占用者仍持有资源。
        for wait_attempt in range(2):
            with pytest.raises(asyncio.TimeoutError):
                async with asyncio.timeout(0.01), recognizer.acquire_ocr_access():
                    pytest.fail("资源仍被占用时不应进入")
            assert not owner_task.done()
    finally:
        # 放行原占用者并等待资源释放。
        owner_release.set()
        await owner_task

    # 原占用者退出后下一请求可以进入。
    async with recognizer.acquire_ocr_access():
        pass


def recognize_model_lines(model_lines: list[dict]) -> OCRResult:
    """将给定模型文字送入整轮 OCR 主流程。

    Args:
        model_lines: 一张图片中模型返回的文字及置信度。

    Returns:
        返回示例：
            OCRResult(
                recognized_lines=("123",),  # 正式识别文字
                selected_frames=(),  # 选中的证据图片
                line_frame_ids=(),  # 文字对应的图片编号
                review_frames=(),  # 待复核的原始图片
                review_reason=None,  # 待复核原因
            )
    """
    # 将单图文字放入模型结果。
    model_results = [{"blocks": [{"lines": model_lines}]}]
    return recognize_model_results(model_results)


def recognize_model_results(model_results: object) -> OCRResult:
    """将给定模型返回值送入整轮 OCR 主流程。

    Args:
        model_results: 整轮模型返回值。

    Returns:
        返回示例：
            OCRResult(
                recognized_lines=("123",),  # 正式识别文字
                selected_frames=(),  # 选中的证据图片
                line_frame_ids=(),  # 文字对应的图片编号
                review_frames=(),  # 待复核的原始图片
                review_reason=None,  # 待复核原因
            )
    """
    # 创建一张带完整元数据的原始帧。
    camera_frame = CameraFrame(
        camera_serial="camera-1",
        frame_number=1,
        device_timestamp=1,
        host_timestamp=1,
        received_monotonic=time.monotonic(),
        width=2,
        height=1,
        pixel_type=17301505,
        lost_packet_count=0,
        image_bytes=b"\x50\x50",
    )

    # 先整理原始帧，再用指定模型结果运行 OCR。
    recognizer = create_test_recognizer()
    recognizer.roi_config = ROIConfig(enabled=False)
    recognizer.ocr_pool.workers[0].recognize_prepared_images = Mock(
        return_value=model_results
    )
    cycle_frames, qualified_frames = recognizer.prepare_frames_for_ocr(
        "session-1", "capture-1", "camera-1", (camera_frame,)
    )
    return recognizer.recognize_qualified_frames(
        recognizer.ocr_pool.workers[0],
        "session-1",
        cycle_frames,
        qualified_frames,
    )


def test_prepare_frames_for_ocr_preserves_frame_identity_and_filter_order() -> None:
    """确认预处理保留原始帧身份，并按初筛结果顺序返回合格帧。

    Args:
        无外部参数。

    Returns:
        返回示例：
            None  # 全部帧身份及合格帧顺序已核对
    """
    # 建立带不同编号的三张相机帧。
    first_frame = CameraFrame(
        camera_serial="camera-1",
        frame_number=1,
        device_timestamp=1,
        host_timestamp=1,
        received_monotonic=time.monotonic(),
        width=2,
        height=1,
        pixel_type=PIXEL_TYPE_MONO8,
        lost_packet_count=0,
        image_bytes=b"\x50\x50",
    )
    second_frame = replace(first_frame, frame_number=2)
    third_frame = replace(first_frame, frame_number=3)

    # 调用初筛并保留其返回顺序。
    recognizer = create_test_recognizer()
    recognizer.roi_config = ROIConfig(enabled=False)

    def select_frames(cycle_frames):
        """返回按指定顺序排列且带 ROI 数据的合格帧。"""
        selected_frames = (cycle_frames[2], cycle_frames[0])
        prepared_frames = tuple(
            recognizer._prepare_frame_for_ocr(frame)
            for frame in selected_frames
        )
        return PreparedFrameSelection(selected_frames, prepared_frames)

    recognizer.select_qualified_frames = Mock(side_effect=select_frames)
    cycle_frames, qualified_frames = recognizer.prepare_frames_for_ocr(
        "session-1", "capture-1", "camera-1",
        (first_frame, second_frame, third_frame),
    )

    # 核对每张原始帧的身份与完整顺序。
    assert [frame.camera_frame for frame in cycle_frames] == [
        first_frame, second_frame, third_frame
    ]
    assert [frame.frame_id for frame in cycle_frames] == [
        "capture-1-1", "capture-1-2", "capture-1-3"
    ]
    assert all(frame.cycle_id == "session-1" for frame in cycle_frames)
    assert all(frame.capture_id == "capture-1" for frame in cycle_frames)
    assert all(frame.camera_serial == "camera-1" for frame in cycle_frames)

    # 核对合格帧与原始帧共用对象并保留初筛顺序。
    recognizer.select_qualified_frames.assert_called_once_with(cycle_frames)
    assert qualified_frames == (cycle_frames[2], cycle_frames[0])
    assert qualified_frames[0] is cycle_frames[2]


def test_recognize_images_reuses_process_and_preserves_order(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """确认配置路径独立于工作目录且所有帧复用同一个进程管理器。

    Args:
        monkeypatch: pytest 提供的替换与工作目录工具。
        tmp_path: pytest 提供的临时工作目录。

    Returns:
        返回示例：
            None  # 模型只创建一次且图片与结果顺序已核对
    """
    # 准备三个独立结果和模拟 OCR 进程管理器。
    expected_results = [
        {"image_path": None, "blocks": []},
        {"image_path": None, "blocks": []},
        {"image_path": None, "blocks": []},
    ]
    process = Mock()
    process.recognize_images.side_effect = [expected_results[:2], expected_results[2:]]
    process_factory = Mock(return_value=process)
    monkeypatch.setattr("src.ocr.worker_pool.OcrProcess", process_factory)
    monkeypatch.chdir(tmp_path)

    # 建立按像素值区分的三张 Mono8 原始帧。
    first_frame = CameraFrame(
        camera_serial="camera-1",
        frame_number=1,
        device_timestamp=1,
        host_timestamp=1,
        received_monotonic=time.monotonic(),
        width=2,
        height=2,
        pixel_type=PIXEL_TYPE_MONO8,
        lost_packet_count=0,
        image_bytes=bytes([1, 2, 3, 4]),
    )
    second_frame = replace(first_frame, frame_number=2, image_bytes=bytes([5, 6, 7, 8]))
    third_frame = replace(
        first_frame, frame_number=3, image_bytes=bytes([9, 10, 11, 12])
    )

    # 分两次识别并核对每张图片的结果顺序。
    recognizer = create_test_recognizer()
    first_results = recognizer.recognize_images(process, [first_frame, second_frame])
    later_results = recognizer.recognize_images(process, [third_frame])
    assert first_results[0] is expected_results[0]
    assert first_results[1] is expected_results[1]
    assert later_results[0] is expected_results[2]

    # 核对进程配置路径与帧字节顺序。
    module_directory = Path(text_recognizer.__file__).resolve().parent
    config_path = module_directory / "ocr" / "config.yaml"
    process_factory.assert_called_once_with(config_path)
    assert recognizer.ocr_pool.workers[0] is process
    sent_images = [image for call in process.recognize_images.call_args_list for image in call.args[0]]
    assert [image[0] for image in sent_images] == ["1", "2", "3"]
    for image, frame in zip(sent_images, (first_frame, second_frame, third_frame)):
        assert image[1:3] == (2, 2)
        assert image[3] is frame.image_bytes
    recognizer.close()
    process.close.assert_called_once_with()


def test_initialize_delegates_to_shared_process_without_inference(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """确认重复初始化委托同一个进程管理器且不执行推理。

    Args:
        monkeypatch: pytest 提供的属性替换工具。

    Returns:
        返回示例：
            None  # 两次初始化共用一个进程管理器 且没有图片推理
    """
    # 初始化和关闭均委托同一个管理器，真实进程复用另用 spawn 测试。
    process = Mock()
    process_factory = Mock(return_value=process)
    monkeypatch.setattr("src.ocr.worker_pool.OcrProcess", process_factory)
    recognizer = create_test_recognizer()
    recognizer.initialize()
    recognizer.initialize()
    process_factory.assert_called_once()
    assert process.initialize.call_count == 2
    process.recognize_images.assert_not_called()
    recognizer.close()
    process.close.assert_called_once()


def test_recognize_qualified_frames_consumes_engine_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """确认真实识别入口的 blocks 可直接进入现有文字终选。

    Args:
        无外部参数。

    Returns:
        返回示例：
            None  # 最终文字和证据帧已核对
    """
    # 准备一张有效 Mono8 帧和包含四类文字的模型结果。
    frame = CameraFrame(
        camera_serial="camera-1",
        frame_number=1,
        device_timestamp=1,
        host_timestamp=1,
        received_monotonic=time.monotonic(),
        width=2,
        height=1,
        pixel_type=PIXEL_TYPE_MONO8,
        lost_packet_count=0,
        image_bytes=b"\x50\x50",
    )
    process = Mock()
    process.recognize_prepared_images.return_value = [{
        "image_path": None,
        "blocks": [{"bbox": [0, 0, 2, 1], "lines": list(RELIABLE_MODEL_LINES)}],
    }]
    recognizer = create_test_recognizer(process)
    recognizer.roi_config = ROIConfig(enabled=False)
    original_prepare_roi = text_recognizer.prepare_roi
    prepare_roi_mock = Mock(wraps=original_prepare_roi)
    monkeypatch.setattr(text_recognizer, "prepare_roi", prepare_roi_mock)

    # 整理原始帧后执行识别并核对原有终选结果。
    cycle_frames, qualified_frames = recognizer.prepare_frames_for_ocr(
        "session-1", "capture-1", "camera-1", (frame,)
    )
    result = recognizer.recognize_qualified_frames(
        recognizer.ocr_pool.workers[0],
        "session-1",
        cycle_frames,
        qualified_frames,
    )
    assert result.recognized_lines == tuple(
        line["text"] for line in RELIABLE_MODEL_LINES
    )
    assert result.review_reason is None
    assert result.line_frame_ids == (("capture-1-1",),) * 4
    assert len(result.selected_frames) == 1
    process.recognize_images.assert_not_called()
    process.recognize_prepared_images.assert_called_once()
    assert prepare_roi_mock.call_count == 1
    prepared_image = process.recognize_prepared_images.call_args.args[0][0]
    frame_id, width, height, channel_count, pixels, metadata = prepared_image
    prepared_frame = qualified_frames.prepared_frames[0]
    assert (frame_id, width, height, channel_count) == ("capture-1-1", 2, 1, 3)
    assert pixels == prepared_frame.enhanced_image.tobytes()
    assert metadata == {
        "roi_width": 2,
        "roi_height": 1,
        "off_x": 0,
        "off_y": 0,
        "scale_x": 1.0,
        "scale_y": 1.0,
        "output_scale_x": 1.0,
        "output_scale_y": 1.0,
    }


def test_recognize_images_keeps_known_and_unknown_error_boundaries() -> None:
    """确认相机帧错误按 OCR 失败处理，模型程序异常原样上抛。

    Args:
        无外部参数。

    Returns:
        返回示例：
            None  # 已知与未知异常的传播方式已核对
    """
    # 准备一张有效帧和模拟 OCR 进程管理器。
    frame = CameraFrame(
        camera_serial="camera-1",
        frame_number=1,
        device_timestamp=1,
        host_timestamp=1,
        received_monotonic=time.monotonic(),
        width=2,
        height=1,
        pixel_type=PIXEL_TYPE_MONO8,
        lost_packet_count=0,
        image_bytes=b"\x01\x02",
    )
    process = Mock()
    recognizer = create_test_recognizer(process)

    # 非 Mono8 和错误字节长度转为 OCRProcessingError。
    invalid_frames = (replace(frame, pixel_type=0), replace(frame, image_bytes=b"\x01"))
    for invalid_frame in invalid_frames:
        with pytest.raises(OCRProcessingError):
            recognizer.recognize_images(process, [invalid_frame])
    process.recognize_images.assert_not_called()

    # 模型中的未知程序异常保持原始异常对象。
    error = RuntimeError("未知模型错误")
    process.recognize_images.side_effect = error
    with pytest.raises(RuntimeError) as captured_error:
        recognizer.recognize_images(process, [frame])
    assert captured_error.value is error


def test_roi_prepare_failure_aborts_mixed_batch_without_ocr_entry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """确认混合帧出现 ROI 异常时整轮失败且不进入任一 OCR 入口。

    Args:
        monkeypatch: pytest 提供的函数替换工具。

    Returns:
        None  # 异常帧被明确报告，原图识别入口未被调用
    """
    first_frame = CameraFrame(
        camera_serial="camera-1",
        frame_number=1,
        device_timestamp=1,
        host_timestamp=1,
        received_monotonic=time.monotonic(),
        width=2,
        height=1,
        pixel_type=PIXEL_TYPE_MONO8,
        lost_packet_count=0,
        image_bytes=b"\x50\x50",
    )
    second_frame = replace(first_frame, frame_number=2)
    process = Mock()
    recognizer = create_test_recognizer(process)
    recognizer.roi_config = ROIConfig(enabled=False)
    original_prepare_frame = recognizer._prepare_frame_for_ocr

    def prepare_frame(frame):
        """让第二张图片模拟 ROI 配置异常。"""
        if frame.frame_id.endswith("-2"):
            raise ValueError("ROI 配置错误")
        return original_prepare_frame(frame)

    monkeypatch.setattr(recognizer, "_prepare_frame_for_ocr", prepare_frame)

    with pytest.raises(
        OCRProcessingError,
        match="图片准备失败 frame_id=capture-1-2：ROI 配置错误",
    ):
        recognizer.prepare_frames_for_ocr(
            "session-1",
            "capture-1",
            "camera-1",
            (first_frame, second_frame),
        )

    process.recognize_images.assert_not_called()
    process.recognize_prepared_images.assert_not_called()


def test_recognize_qualified_frames_rejects_unprepared_or_mismatched_input() -> None:
    """确认正式识别入口拒绝普通帧和 ROI 数量不一致的输入。

    Args:
        无外部参数。

    Returns:
        None  # 两种输入契约错误均明确转换为 OCRProcessingError
    """
    frame = CameraFrame(
        camera_serial="camera-1",
        frame_number=1,
        device_timestamp=1,
        host_timestamp=1,
        received_monotonic=time.monotonic(),
        width=2,
        height=1,
        pixel_type=PIXEL_TYPE_MONO8,
        lost_packet_count=0,
        image_bytes=b"\x50\x50",
    )
    process = Mock()
    recognizer = create_test_recognizer(process)
    recognizer.roi_config = ROIConfig(enabled=False)
    cycle_frames, qualified_frames = recognizer.prepare_frames_for_ocr(
        "session-1", "capture-1", "camera-1", (frame,)
    )

    with pytest.raises(OCRProcessingError, match="缺少已准备的增强数据"):
        recognizer.recognize_qualified_frames(
            process,
            "session-1",
            cycle_frames,
            tuple(qualified_frames),
        )
    with pytest.raises(OCRProcessingError, match="合格帧与增强图片数量不一致"):
        recognizer.recognize_qualified_frames(
            process,
            "session-1",
            cycle_frames,
            PreparedFrameSelection(tuple(qualified_frames), ()),
        )
    process.recognize_images.assert_not_called()
    process.recognize_prepared_images.assert_not_called()


def test_all_reliable_categories_need_no_review() -> None:
    """确认四类可靠文字都进入最终结果且无需复核。

    Args:
        无外部参数。

    Returns:
        返回示例：
            None  # 四类文字与正常状态已核对
    """
    result = recognize_model_lines(list(RELIABLE_MODEL_LINES))

    # 核对最终文字和证据图片。
    assert result.recognized_lines == tuple(
        line["text"] for line in RELIABLE_MODEL_LINES
    )
    assert result.line_frame_ids == (("capture-1-1",),) * 4
    assert len(result.selected_frames) == 1

    # 核对无需复核的结果。
    assert result.review_frames == ()
    assert result.review_reason is None


@pytest.mark.parametrize("model_text,recognized_text", [
    (" 123 ", "123"),
    ("2926 215c", "2926215C"),
    ("29\t26\u3000215c\n", "2926215C"),
])
def test_reliable_text_removes_whitespace_and_uppercases(
    model_text: str, recognized_text: str
) -> None:
    """确认正式识别文字删除所有空白并转为大写。

    Args:
        model_text: OCR 引擎返回的原始文字。
        recognized_text: 标准化后预期的正式识别文字。

    Returns:
        返回示例：
            None  # 正式识别文字、证据和复核原因已核对
    """
    # 将含有空白和小写字母的原始文字送入候选入口。
    model_line = {
        "text": model_text,
        "confidence": 0.95,
    }
    result = recognize_model_lines([model_line])

    # 核对文字和对应证据图片。
    assert result.recognized_lines == (recognized_text,)
    assert result.line_frame_ids == (("capture-1-1",),)
    selected_frame = result.selected_frames[0]
    review_frame = result.review_frames[0]
    assert selected_frame.camera_frame is review_frame.camera_frame

    # 核对引擎返回的原始文字未被修改。
    assert model_line["text"] == model_text

    # 核对缺失类别的复核原因。
    assert "没有可靠的 20 位文字" in result.review_reason


def test_final_text_keeps_category_order_after_normalization() -> None:
    """确认乱序输入标准化后仍按 20、8、3、2 位顺序输出。

    Args:
        无外部参数。

    Returns:
        返回示例：
            None  # 正式识别文字的类别顺序及证据顺序已核对
    """
    # 按不同于最终顺序的顺序提供四类原始文字。
    model_texts = ("1\u30002", "2\t15", "2926 215c", "abcd 1234567890123456")
    model_confidences = (0.91234, 0.93456, 0.95678, 0.97891)
    model_lines = [
        {
            "text": model_text,
            "confidence": confidence,
        }
        for model_text, confidence in zip(model_texts, model_confidences)
    ]
    result = recognize_model_lines(model_lines)

    # 核对标准化文字按现有类别顺序排列。
    assert result.recognized_lines == (
        "ABCD1234567890123456",
        "2926215C",
        "215",
        "12",
    )
    assert tuple(map(len, result.recognized_lines)) == (20, 8, 3, 2)
    assert result.recognized_confidences == (0.97891, 0.95678, 0.93456, 0.91234)

    # 核对每条文字的证据和正常复核状态。
    assert result.line_frame_ids == (("capture-1-1",),) * 4
    assert result.review_frames == ()
    assert result.review_reason is None


@pytest.mark.parametrize("include_two_character_text", [True, False])
def test_consecutive_candidates_keep_text_evidence_and_review_order(
    include_two_character_text: bool,
) -> None:
    """确认标准化重复候选按连续编号终选并保留文字证据对应关系。

    Args:
        include_two_character_text: 是否提供可靠的 2 位文字。

    Returns:
        返回示例：
            None  # 连续编号、共同证据和复核原因已核对
    """
    # 准备三张带不同编号的原始帧。
    first_frame = CameraFrame(
        camera_serial="camera-1",
        frame_number=1,
        device_timestamp=1,
        host_timestamp=1,
        received_monotonic=time.monotonic(),
        width=2,
        height=1,
        pixel_type=PIXEL_TYPE_MONO8,
        lost_packet_count=0,
        image_bytes=b"\x50\x50",
    )
    camera_frames = tuple(
        replace(first_frame, frame_number=frame_number)
        for frame_number in (1, 2, 3)
    )

    # 提供大小写和空白不同的重复编号以及更高置信度的非连续编号。
    candidate_values_by_frame = [
        [
            ("1234 5678901234567890", 0.95),
            ("2\t15", 0.95),
            ("2926 215c", 0.88),
            ("2926217c", 0.89),
            ("7777777d", 0.99),
        ],
        [("2926\t215C", 0.96), ("2926216c", 0.92)],
        [("2926218d", 0.95), ("2926\u3000217C", 0.90)],
    ]
    if include_two_character_text:
        candidate_values_by_frame[2].append(("1 2", 0.95))

    # 按帧顺序生成引擎原始返回结构。
    model_results = [
        {
            "blocks": [
                {
                    "lines": [
                        {
                            "text": model_text,
                            "confidence": confidence,
                        }
                        for model_text, confidence in candidate_values
                    ],
                },
            ],
        }
        for candidate_values in candidate_values_by_frame
    ]
    recognizer = create_test_recognizer()
    recognizer.roi_config = ROIConfig(enabled=False)
    recognizer.recognize_prepared_images = Mock(return_value=model_results)

    # 将三帧送入完整识别流程。
    cycle_frames, qualified_frames = recognizer.prepare_frames_for_ocr(
        "session-1", "capture-1", "camera-1", camera_frames
    )
    result = recognizer.recognize_qualified_frames(
        recognizer.ocr_pool.workers[0],
        "session-1",
        cycle_frames,
        qualified_frames,
    )

    # 核对引擎原始文字保留大小写和空白。
    assert tuple(
        line["text"]
        for model_result in model_results
        for line in model_result["blocks"][0]["lines"]
    ) == tuple(
        model_text
        for candidate_values in candidate_values_by_frame
        for model_text, confidence in candidate_values
    )

    # 核对连续编号组替代更高置信度的非连续编号并按数字顺序输出。
    expected_lines = (
        "12345678901234567890",
        "2926215C",
        "2926216C",
        "2926217C",
        "215",
    )
    if include_two_character_text:
        expected_lines += ("12",)
    assert result.recognized_lines == expected_lines

    # 核对各编号保留自身终选分数，不使用共同证据帧的分数。
    expected_confidences = (0.95, 0.96, 0.92, 0.90, 0.95)
    if include_two_character_text:
        expected_confidences += (0.95,)
    assert result.recognized_confidences == expected_confidences

    # 核对连续编号共用去重后最高置信度候选所在的证据帧。
    expected_frame_ids = (
        ("capture-1-1",),
        ("capture-1-2",),
        ("capture-1-2",),
        ("capture-1-2",),
        ("capture-1-1",),
    )
    if include_two_character_text:
        expected_frame_ids += (("capture-1-3",),)
    assert result.line_frame_ids == expected_frame_ids
    expected_frames = cycle_frames if include_two_character_text else (
        cycle_frames[:2]
    )
    assert result.selected_frames == expected_frames

    # 核对缺失类别只影响原有复核原因和待复核帧。
    if include_two_character_text:
        assert result.review_reason is None
        assert result.review_frames == ()
    else:
        assert result.review_reason == "没有可靠的 2 位文字"
        assert result.review_frames == cycle_frames


@pytest.mark.parametrize("missing_text,character_length", [
    ("12345678901234567890", 20),
    ("1234567A", 8),
    ("123", 3),
    ("12", 2),
])
def test_missing_category_preserves_reliable_text(
    missing_text: str, character_length: int
) -> None:
    """确认缺少任一类别时保留其他文字并登记复核原因。

    Args:
        missing_text: 从模型结果中移除的文字。
        character_length: 被移除文字所属的类别长度。

    Returns:
        返回示例：
            None  # 其余文字和对应复核原因已核对
    """
    model_lines = [
        line for line in RELIABLE_MODEL_LINES if line["text"] != missing_text
    ]
    result = recognize_model_lines(model_lines)

    # 核对其余可靠文字仍进入最终结果。
    assert result.recognized_lines == tuple(line["text"] for line in model_lines)
    assert result.selected_frames

    # 核对缺少类别的原因和待复核图片。
    assert f"没有可靠的 {character_length} 位文字" in result.review_reason
    assert len(result.review_frames) == 1


@pytest.mark.parametrize("valid_text,invalid_text,character_length", [
    ("123", "ABC", 3),
    ("12", "AB", 2),
])
def test_invalid_numeric_format_requires_review(
    valid_text: str, invalid_text: str, character_length: int
) -> None:
    """确认数字类别格式过滤后为空时登记复核原因。

    Args:
        valid_text: 被替换的可靠数字文字。
        invalid_text: 相同长度但格式不符的文字。
        character_length: 当前数字类别长度。

    Returns:
        返回示例：
            None  # 格式复核原因及其余文字已核对
    """
    model_lines = [
        {"text": invalid_text, "confidence": line["confidence"]}
        if line["text"] == valid_text else line
        for line in RELIABLE_MODEL_LINES
    ]
    result = recognize_model_lines(model_lines)

    # 核对格式不符的文字没有进入最终结果。
    assert invalid_text not in result.recognized_lines
    assert len(result.recognized_lines) == 3

    # 核对该类别的格式复核原因。
    assert f"没有格式正确的 {character_length} 位文字" in result.review_reason


def test_low_confidence_requires_review() -> None:
    """确认最高置信度不足时登记原因并保留其他文字。

    Args:
        无外部参数。

    Returns:
        返回示例：
            None  # 低置信度原因及其余文字已核对
    """
    model_lines = [
        {"text": line["text"], "confidence": 0.79}
        if line["text"] == "12345678901234567890" else line
        for line in RELIABLE_MODEL_LINES
    ]
    result = recognize_model_lines(model_lines)

    # 核对不可靠文字被排除，其余文字保留。
    assert result.recognized_lines == ("1234567A", "123", "12")

    # 核对最高置信度不足的原因。
    assert "20 位文字最高置信度不足" in result.review_reason


def test_multiple_missing_categories_keep_all_review_reasons() -> None:
    """确认多个类别同时缺失时保留全部复核原因。

    Args:
        无外部参数。

    Returns:
        返回示例：
            None  # 两个复核原因和其余文字已核对
    """
    result = recognize_model_lines(list(RELIABLE_MODEL_LINES[2:]))

    # 核对剩余可靠文字。
    assert result.recognized_lines == ("123", "12")

    # 核对两个类别的复核原因。
    assert "没有可靠的 20 位文字" in result.review_reason
    assert "没有可靠的 8 位文字" in result.review_reason


def test_no_final_text_combines_review_reasons() -> None:
    """确认完全没有文字时保留类别原因及整轮原因。

    Args:
        无外部参数。

    Returns:
        返回示例：
            None  # 类别原因和没有最终文字的原因已核对
    """
    result = recognize_model_lines([])

    # 核对无文字时的证据图片和复核原因。
    assert result.recognized_lines == ()
    assert result.recognized_confidences == ()
    assert len(result.review_frames) == 1
    assert "没有可靠的 20 位文字" in result.review_reason
    assert "没有可靠的 8 位文字" in result.review_reason
    assert "没有最终文字" in result.review_reason


@pytest.mark.parametrize("recognized_text", ["12345678901234567890", "2926215C", "003", "12"])
def test_duplicate_text_preserves_winning_confidence(recognized_text: str) -> None:
    """确认同一文字的多个候选只保留最终入选候选的原始分数。

    Args:
        recognized_text: 当前测试类别的有效文字。

    Returns:
        返回示例：
            None  # 最终文字及其未舍入的置信度已核对
    """
    # 为同一文字提供不同置信度的候选。
    model_lines = [
        {
            "text": recognized_text,
            "confidence": confidence,
        }
        for confidence in (0.81, 0.96789, 0.92)
    ]
    result = recognize_model_lines(model_lines)

    # 核对最高分候选的原始置信度与最终文字对应。
    assert result.recognized_lines == (recognized_text,)
    assert result.recognized_confidences == (0.96789,)


def test_no_qualified_frames_preserves_empty_confidences() -> None:
    """确认没有合格图片时置信度为空且继续人工复核。

    Args:
        无外部参数。

    Returns:
        返回示例：
            None  # 空文字、空置信度和复核原因已核对
    """
    # 使用识别流程生成的原始帧构造无合格图片结果。
    cycle_frames = recognize_model_lines([]).review_frames
    result = create_test_recognizer().create_no_qualified_frames_result(cycle_frames)

    # 核对空结果保留原有人工复核行为。
    assert result.recognized_lines == ()
    assert result.recognized_confidences == ()
    assert result.review_frames == cycle_frames
    assert result.review_reason == "初筛后没有合格图片"


def test_model_result_count_mismatch_raises_processing_error() -> None:
    """确认模型结果数量不一致时报告 OCR 处理失败。

    Args:
        无外部参数。

    Returns:
        返回示例：
            None  # 模型结果数量异常已核对
    """
    with pytest.raises(OCRProcessingError, match="数量与图片数量不一致"):
        recognize_model_results([])


@pytest.mark.parametrize("model_results", [
    None,
    {"blocks": []},
    [None],
    [{}],
    [{"blocks": None}],
    [{"blocks": [None]}],
    [{"blocks": [{}]}],
    [{"blocks": [{"lines": None}]}],
    [{"blocks": [{"lines": [None]}]}],
    [{"blocks": [{"lines": [{}]}]}],
    [{"blocks": [{"lines": [{"text": None}]}]}],
])
def test_malformed_model_result_raises_processing_error(model_results: object) -> None:
    """确认业务筛选必需的模型返回结构缺失时报告 OCR 处理失败。

    Args:
        model_results: 缺少必需结构的模型返回值。

    Returns:
        返回示例：
            None  # 模型返回结构异常已核对
    """
    with pytest.raises(OCRProcessingError):
        recognize_model_results(model_results)


@pytest.mark.parametrize("model_line", [
    {"text": "12345678901234567890"},
    {"text": "123", "confidence": "0.95"},
    {"text": "12", "confidence": float("nan")},
    {"text": "1234567A", "confidence": float("inf")},
    {"text": "1234567A", "confidence": True},
])
def test_compared_candidate_requires_usable_confidence(model_line: dict) -> None:
    """确认参与置信度比较的候选必须提供有限数值。

    Args:
        model_line: 格式有效但置信度无效的文字行。

    Returns:
        返回示例：
            None  # 置信度异常已核对
    """
    with pytest.raises(OCRProcessingError, match="置信度不是有限数值"):
        recognize_model_lines([model_line])


@pytest.mark.parametrize("model_line,review_reason", [
    ({"text": "ABC"}, "没有格式正确的 3 位文字"),
    ({"text": "AB", "confidence": "bad"}, "没有格式正确的 2 位文字"),
    ({"text": "ABCDEFGH", "confidence": float("nan")}, "没有可靠的 8 位文字"),
])
def test_filtered_candidate_ignores_unusable_confidence(
    model_line: dict, review_reason: str
) -> None:
    """确认格式过滤掉的候选不会触发置信度异常。

    Args:
        model_line: 格式不符且置信度异常的文字行。
        review_reason: 对应类别的人工复核原因。

    Returns:
        返回示例：
            None  # 格式复核原因已核对
    """
    result = recognize_model_lines([model_line])

    # 核对模型结构有效但业务格式不符时继续人工复核。
    assert isinstance(result, OCRResult)
    assert review_reason in result.review_reason


def test_empty_blocks_require_review() -> None:
    """确认没有文字块的模型结果仍进入人工复核。

    Args:
        无外部参数。

    Returns:
        返回示例：
            None  # 空文字块的复核结果已核对
    """
    result = recognize_model_results([{"blocks": []}])

    # 核对空文字块保留原始图片并标记复核。
    assert isinstance(result, OCRResult)
    assert len(result.review_frames) == 1
    assert "没有最终文字" in result.review_reason
