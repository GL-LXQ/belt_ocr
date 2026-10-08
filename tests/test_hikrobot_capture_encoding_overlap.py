"""用同一模拟 SDK 句柄验证上一轮编码与下一轮采集的实际重叠。"""

import asyncio
import ctypes
import io
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from PIL import Image
import pytest

from src.camera.camera import Camera
from src.camera.hikrobot_sdk import MvsCamera, PIXEL_TYPE_MONO8
from src.config_util import AppConfig, MachineConfig
from src.enums import CycleState, EventType, OCRState
from src.models import CycleFrame, FrequencyMeasurement, OCRResult, RuntimeEvent
from src.runtime.machine_runtime import MachineRuntime
from src.runtime.system_runtime import SystemRuntime


WAIT_TIMEOUT_SECONDS = 5


class SimulatedCameraHandle:
    """记录同一 SDK 接收对象的调用，并在第一轮编码内部等待放行。"""

    def __init__(self, camera: Camera) -> None:
        """初始化模拟帧缓存、同步事件和 SDK 调用记录。

        Args:
            camera: 两轮共用的真实相机适配器。

        Returns:
            返回示例：
                None  # 模拟句柄已准备完成
        """
        # 保存相机适配器和事件循环。
        self.camera = camera
        self.event_loop = asyncio.get_running_loop()

        # 准备两轮共用的 SDK 帧缓存和计数。
        self.pixel_buffer = (ctypes.c_ubyte * 4)()
        self.cycle_number = 0
        self.frame_delivered = False

        # 准备采集和编码的进入通知。
        self.frame_returned = (asyncio.Event(), asyncio.Event())
        self.encoding_entered = asyncio.Event()
        self.second_stream_entered = asyncio.Event()

        # 准备编码放行信号和执行状态。
        self.encoding_release = threading.Event()
        self.encoding_active = threading.Event()
        self.sdk_calls = []
        self.encoded_images = {}

        # 提供不访问硬件的缓存清理和句柄释放接口。
        self.MV_CC_ClearImageBuffer = Mock(return_value=0)
        self.MV_CC_CloseDevice = Mock(return_value=0)
        self.MV_CC_DestroyHandle = Mock(return_value=0)

    def record_sdk_call(self, operation: str, cycle_number: int) -> None:
        """记录 SDK 方法内部的时间、接收对象、线程和锁状态。

        Args:
            operation: SDK 操作和进入或结束标记。
            cycle_number: 本次调用所属的模拟周期序号。

        Returns:
            返回示例：
                None  # 调用现场已加入 sdk_calls
        """
        # 读取两轮共用的 SDK 相机对象。
        sdk_camera = self.camera.sdk_camera

        # 记录当前 SDK 方法内部的执行现场。
        self.sdk_calls.append({
            "operation": operation,
            "cycle_number": cycle_number,
            "handle": self,
            "sdk_camera": sdk_camera,
            "thread_identifier": threading.get_ident(),
            "timestamp_ns": time.perf_counter_ns(),
            "capture_locked": sdk_camera.capture_lock.locked(),
            "encoding_locked": sdk_camera.encoding_lock.locked(),
            "encoding_active": self.encoding_active.is_set(),
        })

    def MV_CC_StartGrabbing(self) -> int:
        """记录启动取流，并准备本轮的一帧模拟图像。

        Args:
            无外部参数。

        Returns:
            返回示例：
                0  # 模拟 SDK 启动成功
        """
        # 记录本轮启动接口进入时的现场。
        self.cycle_number += 1
        self.record_sdk_call("MV_CC_StartGrabbing.enter", self.cycle_number)

        # 复用 SDK 缓存并写入可区分两轮的像素。
        self.frame_delivered = False
        self.pixel_buffer[:] = [self.cycle_number, 2, 3, 4]

        # 通知测试第二轮已进入同一句柄的启动接口。
        if self.cycle_number == 2:
            self.event_loop.call_soon_threadsafe(self.second_stream_entered.set)

        # 记录启动接口结束并返回成功。
        self.record_sdk_call("MV_CC_StartGrabbing.exit", self.cycle_number)
        return 0

    def MV_CC_GetImageBuffer(self, frame_buffer: object, timeout_ms: int) -> int:
        """每轮返回一帧，其余读取等待停止通知或 SDK 取帧期限。

        Args:
            frame_buffer: 真实 MvsCamera.read_frame 创建的模拟输出结构。
            timeout_ms: 本次无数据等待的毫秒上限。

        Returns:
            返回示例：
                0  # 已填入有效 SDK 帧缓存
                1  # 本次没有新图像
        """
        # 本轮已有帧时等待真实 CLOSE 的停止信号或取帧期限。
        if self.frame_delivered:
            stop_requested = self.camera.current_capture.stop_requested
            stop_requested.wait(timeout_ms / 1000)
            return 1

        # 记录本轮首帧进入取帧接口的现场。
        self.record_sdk_call("MV_CC_GetImageBuffer.enter", self.cycle_number)
        self.frame_delivered = True

        # 将模拟 SDK 缓存地址交给真实读取和复制逻辑。
        frame_buffer.pBufAddr = ctypes.cast(
            self.pixel_buffer, ctypes.POINTER(ctypes.c_ubyte)
        )
        frame_buffer.stFrameInfo = SimpleNamespace(
            nFrameLenEx=4,
            nFrameLen=4,
            nFrameNum=self.cycle_number,
            nDevTimeStampHigh=0,
            nDevTimeStampLow=self.cycle_number,
            nHostTimeStamp=self.cycle_number,
            nExtendWidth=2,
            nWidth=2,
            nExtendHeight=2,
            nHeight=2,
            enPixelType=PIXEL_TYPE_MONO8,
            nLostPacket=0,
        )

        # 记录取帧接口结束并返回成功。
        self.record_sdk_call("MV_CC_GetImageBuffer.exit", self.cycle_number)
        return 0

    def MV_CC_FreeImageBuffer(self, frame_buffer: object) -> int:
        """通知本轮帧已经经过真实内存复制并归还 SDK 缓存。

        Args:
            frame_buffer: 真实读取逻辑归还的 SDK 帧输出结构。

        Returns:
            返回示例：
                0  # 模拟 SDK 缓存归还成功
        """
        # 记录缓存归还并通知测试本轮已采到一帧。
        self.record_sdk_call("MV_CC_FreeImageBuffer", self.cycle_number)
        notification = self.frame_returned[self.cycle_number - 1]
        self.event_loop.call_soon_threadsafe(notification.set)
        return 0

    def MV_CC_StopGrabbing(self) -> int:
        """记录真实采集流程调用的本轮停流接口。

        Args:
            无外部参数。

        Returns:
            返回示例：
                0  # 模拟 SDK 停流成功
        """
        self.record_sdk_call("MV_CC_StopGrabbing", self.cycle_number)
        return 0

    def MV_CC_SaveImageEx3(self, parameters: object) -> int:
        """在第一轮编码接口内部等待，再写入有效 JPG 输出字节。

        Args:
            parameters: 真实 encode_image 填入的输入输出缓存和图片参数。

        Returns:
            返回示例：
                0  # 模拟 SDK 编码成功，nImageLen 已填入
        """
        # 从真实编码输入识别所属周期。
        pixels = ctypes.string_at(parameters.pData, parameters.nDataLen)
        cycle_number = pixels[0]

        # 记录编码接口进入并标记正在执行。
        self.encoding_active.set()
        self.record_sdk_call("MV_CC_SaveImageEx3.enter", cycle_number)
        try:
            # 第一轮留在 SDK 方法内部，等待测试显式放行。
            if cycle_number == 1:
                self.event_loop.call_soon_threadsafe(self.encoding_entered.set)
                assert self.encoding_release.wait(WAIT_TIMEOUT_SECONDS * 2), (
                    "模拟 SDK 第一轮编码等待放行超时"
                )

            # 将所属周期像素转换成测试用 JPG。
            image_buffer = io.BytesIO()
            Image.frombytes("L", (2, 2), pixels).save(image_buffer, "JPEG")
            image_bytes = image_buffer.getvalue()
            self.encoded_images[cycle_number] = image_bytes

            # 填入真实编码函数提供的输出缓存和图片长度。
            ctypes.memmove(parameters.pImageBuffer, image_bytes, len(image_bytes))
            parameters.nImageLen = len(image_bytes)
            return 0
        finally:
            # 记录编码接口结束并清除执行标记。
            self.record_sdk_call("MV_CC_SaveImageEx3.exit", cycle_number)
            self.encoding_active.clear()


@pytest.mark.asyncio
@pytest.mark.parametrize("simulation_number", range(1, 6))
async def test_next_cycle_capture_overlaps_previous_jpg_encoding(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capture_executor: ThreadPoolExecutor,
    simulation_number: int,
) -> None:
    """重复运行两轮真实周期流程，验证同一句柄编码与启动及取帧重叠。

    Args:
        tmp_path: 本次模拟的数据库和证据临时目录。
        monkeypatch: 仅替换帧筛选和 OCR 识别结果的 pytest 工具。
        capture_executor: 运行真实采集任务的专用线程池。
        simulation_number: 当前独立模拟的重复序号。

    Returns:
        返回示例：
            None  # 同句柄重叠已验证，两轮结果已保存，资源已释放
    """
    # 创建真实系统运行时和临时结果数据库。
    config = AppConfig(
        database_path=tmp_path / "measurements.sqlite3",
        evidence_directory=tmp_path / "evidence",
        mvs_development_directory=tmp_path,
        capture_window_ms=30000,
    )
    runtime = SystemRuntime(config)
    runtime.database.initialize_result_database()

    # 创建临时异常事件表。
    with sqlite3.connect(config.recovery_path) as connection:
        runtime.database.abnormal_event_repo.initialize_schema(connection)

    # 将真实相机适配器接入系统事件入口。
    camera = Camera(
        machine_id="1",
        machine_name="测试皮带机",
        capture_window_ms=config.capture_window_ms,
        camera_timeout_ms=config.camera_timeout_ms,
        publish_event=runtime.publish_event,
        on_system_failure=runtime.handle_system_failure,
        capture_executor=capture_executor,
    )

    # 两轮共用一个 MvsCamera 和一个模拟 SDK 句柄。
    handle = SimulatedCameraHandle(camera)
    binding = SimpleNamespace(
        parameters=SimpleNamespace(
            MV_FRAME_OUT=SimpleNamespace,
            MV_SAVE_IMAGE_PARAM_EX3=SimpleNamespace,
            MV_Image_Jpeg=2,
        ),
        errors=SimpleNamespace(MV_OK=0, MV_E_NODATA=1),
    )
    sdk_camera = MvsCamera(binding, handle, "camera-1")
    camera.sdk_camera = sdk_camera
    runtime.camera_sdk = SimpleNamespace(close=sdk_camera.close)

    # 两轮 OCR 结果分别等待对应的真实 CLOSE 完成。
    allow_ocr_result = (asyncio.Event(), asyncio.Event())

    async def recognize_frames(
        ocr_process,
        cycle_id: str,
        cycle_frames: tuple[CycleFrame, ...],
        qualified_frames: tuple[CycleFrame, ...],
    ) -> OCRResult:
        """在关闭后返回所属周期的模拟 OCR 文字和真实采集证据。

        Args:
            ocr_process: 当前周期独占的 Worker。
            cycle_id: 当前识别周期编号。
            cycle_frames: 真实帧准备逻辑生成的全部周期帧。
            qualified_frames: 当前周期进入识别的证据帧。

        Returns:
            返回示例：
                OCRResult(
                    recognized_lines=("2926211C",),  # 模拟识别文字
                    selected_frames=(  # 真实采集证据帧
                        CycleFrame(
                            cycle_id="cycle-1",  # 所属周期编号
                            capture_id="capture",  # 所属采集编号
                            camera_serial="camera-1",  # 相机序列号
                            frame_id="capture-1",  # 帧编号
                            captured_at="2026-10-08T00:00:00+00:00",  # 接收时间
                            captured_monotonic=1.0,  # 单调接收时间
                            camera_frame=CameraFrame(  # 独立原始帧
                                camera_serial="camera-1",  # 相机序列号
                                frame_number=1,  # SDK 帧编号
                                device_timestamp=1,  # 设备时间戳
                                host_timestamp=1,  # SDK 主机时间戳
                                received_monotonic=1.0,  # 单调接收时间
                                width=2,  # 图像宽度
                                height=2,  # 图像高度
                                pixel_type=17301505,  # Mono8 像素格式
                                lost_packet_count=0,  # 丢包数量
                                image_bytes=b"\x01\x02\x03\x04",  # 像素副本
                            ),
                        ),
                    ),
                    line_frame_ids=(("capture-1",),),  # 文字对应的帧编号
                    review_frames=(),  # 无待复核帧
                    review_reason=None,  # 无复核原因
                )
        """
        # 等待所属周期关闭后放行 OCR 结果。
        cycle_number = qualified_frames[0].camera_frame.frame_number
        await asyncio.wait_for(
            allow_ocr_result[cycle_number - 1].wait(), WAIT_TIMEOUT_SECONDS
        )

        # 返回当前周期的文字和证据对应关系。
        return OCRResult(
            recognized_lines=(f"292621{cycle_number}C",),
            selected_frames=qualified_frames,
            line_frame_ids=((qualified_frames[0].frame_id,),),
        )

    # 保留 OCR 主流程和帧准备，仅模拟筛选结果及模型识别。
    recognizer = runtime.text_recognizer
    monkeypatch.setattr(recognizer, "select_qualified_frames", Mock(side_effect=tuple))
    monkeypatch.setattr(
        recognizer,
        "recognize_qualified_frames_async",
        AsyncMock(side_effect=recognize_frames),
    )

    # 创建真实机器周期运行时。
    machine = MachineRuntime(
        machine_config=MachineConfig("1", "测试皮带机", "camera-1", "meter-1"),
        config=config,
        camera=camera,
        frequency_adapter=SimpleNamespace(active_cycle_id=None),
        text_recognizer=recognizer,
        database=runtime.database,
        publish_event=runtime.publish_event,
        notify_cycle_progress=None,
        on_system_failure=runtime.handle_system_failure,
        state_changed=runtime.state_changed,
    )

    # 启动现有机器事件监听和 START/CLOSE 入口。
    machine.initialized = True
    runtime.machines = {"1": machine}
    runtime.accepting_signals = True
    runtime.worker_tasks.append(asyncio.create_task(
        runtime.run_worker("测试皮带机", machine.listen_events)
    ))

    try:
        # 第一轮 START 后等待真实读取、复制和归还一帧。
        await asyncio.wait_for(runtime.handle_start("1"), WAIT_TIMEOUT_SECONDS)
        first_cycle = machine.active_cycle
        first_context = machine.cycle_contexts[first_cycle.cycle_id]
        await asyncio.wait_for(handle.frame_returned[0].wait(), WAIT_TIMEOUT_SECONDS)

        # 第一轮通过真实事件入口接收一条有效频率。
        await runtime.publish_event(RuntimeEvent(
            EventType.FREQUENCY_MEASURED,
            "1",
            first_cycle.cycle_id,
            FrequencyMeasurement(first_cycle.cycle_id, "meter-1", 41.0),
        ))

        # 第一轮 CLOSE 等待实际停流并释放现场采集锁。
        await asyncio.wait_for(runtime.handle_close("1"), WAIT_TIMEOUT_SECONDS)
        assert not sdk_camera.grabbing
        assert not sdk_camera.capture_lock.locked()
        assert machine.active_cycle is None

        # 放行第一轮 OCR，等待后台保存进入 SDK 编码方法内部。
        allow_ocr_result[0].set()
        await asyncio.wait_for(handle.encoding_entered.wait(), WAIT_TIMEOUT_SECONDS)
        first_storage_task = first_context.result_storage_task
        assert first_cycle.ocr_state == OCRState.COMPLETED
        assert first_cycle.state == CycleState.SAVING_RESULT
        assert not first_storage_task.done()

        # 确认此时仅编码锁占用，第二轮仍使用原 SDK 对象和句柄。
        assert sdk_camera.encoding_lock.locked()
        assert not sdk_camera.capture_lock.locked()
        assert camera.sdk_camera is sdk_camera
        assert sdk_camera.handle is handle

        # 编码未放行时，从真实 START 入口启动第二轮。
        await asyncio.wait_for(runtime.handle_start("1"), WAIT_TIMEOUT_SECONDS)
        second_cycle = machine.active_cycle
        second_context = machine.cycle_contexts[second_cycle.cycle_id]
        assert second_cycle.cycle_id != first_cycle.cycle_id
        assert first_context.capture_task.sdk_camera is sdk_camera
        assert second_context.capture_task.sdk_camera is sdk_camera

        # 等待第二轮真正进入 SDK 启动和取帧并复制出图像。
        await asyncio.wait_for(
            handle.second_stream_entered.wait(), WAIT_TIMEOUT_SECONDS
        )
        await asyncio.wait_for(handle.frame_returned[1].wait(), WAIT_TIMEOUT_SECONDS)
        assert handle.encoding_active.is_set()
        assert not handle.encoding_release.is_set()
        assert not first_storage_task.done()

        # 从 SDK 方法内部的记录提取第一轮编码与第二轮采集现场。
        first_encoding = next(
            call for call in handle.sdk_calls
            if call["operation"] == "MV_CC_SaveImageEx3.enter"
        )
        second_capture_calls = [
            call for call in handle.sdk_calls
            if call["cycle_number"] == 2
            and call["operation"] in {
                "MV_CC_StartGrabbing.enter",
                "MV_CC_StartGrabbing.exit",
                "MV_CC_GetImageBuffer.enter",
                "MV_CC_GetImageBuffer.exit",
            }
        ]

        # 核对两个锁同时占用时，同一句柄仍执行第二轮 SDK 调用。
        assert len(second_capture_calls) == 4
        for sdk_call in second_capture_calls:
            assert sdk_call["handle"] is first_encoding["handle"] is handle
            assert sdk_call["sdk_camera"] is sdk_camera
            assert sdk_call["thread_identifier"] != first_encoding["thread_identifier"]
            assert sdk_call["capture_locked"]
            assert sdk_call["encoding_locked"]
            assert sdk_call["encoding_active"]

        # 放行第一轮编码并等待原后台保存任务完成。
        handle.encoding_release.set()
        await asyncio.wait_for(first_storage_task, WAIT_TIMEOUT_SECONDS)
        assert first_cycle.state == CycleState.COMMITTED

        # 第二轮接收频率后通过真实 CLOSE 正常停流。
        await runtime.publish_event(RuntimeEvent(
            EventType.FREQUENCY_MEASURED,
            "1",
            second_cycle.cycle_id,
            FrequencyMeasurement(second_cycle.cycle_id, "meter-1", 42.0),
        ))
        await asyncio.wait_for(runtime.handle_close("1"), WAIT_TIMEOUT_SECONDS)

        # 放行第二轮 OCR，等待全部证据和记录保存结束。
        allow_ocr_result[1].set()
        await runtime.wait_until_idle(WAIT_TIMEOUT_SECONDS)
        assert second_cycle.state == CycleState.COMMITTED
        assert runtime.failure is None
        assert first_cycle.errors == second_cycle.errors == []
        assert not machine.cycle_contexts

        # 验证两个 SDK 调用的完整进入和返回都在第一轮编码区间内。
        encoding_end = next(
            call for call in handle.sdk_calls
            if call["cycle_number"] == 1
            and call["operation"] == "MV_CC_SaveImageEx3.exit"
        )
        for sdk_call in second_capture_calls:
            assert (
                first_encoding["timestamp_ns"]
                < sdk_call["timestamp_ns"]
                < encoding_end["timestamp_ns"]
            )

        # 检查第一轮停流确实发生在第一轮编码之前。
        first_stop = next(
            call for call in handle.sdk_calls
            if call["cycle_number"] == 1
            and call["operation"] == "MV_CC_StopGrabbing"
        )
        assert first_stop["timestamp_ns"] < first_encoding["timestamp_ns"]

        # 检查两轮真实证据文件和数据库记录均已写入。
        with sqlite3.connect(config.database_path) as connection:
            records = connection.execute(
                "SELECT cycle_id, evidence_directory FROM cycle_records"
            ).fetchall()
        assert {record[0] for record in records} == {
            first_cycle.cycle_id, second_cycle.cycle_id
        }
        for cycle_number, cycle in enumerate((first_cycle, second_cycle), start=1):
            evidence_directory = next(
                Path(record[1]) for record in records if record[0] == cycle.cycle_id
            )
            image_path = evidence_directory / (
                f"{cycle.capture_id}-{cycle_number}.jpg"
            )
            assert image_path.read_bytes() == handle.encoded_images[cycle_number]
            with Image.open(image_path) as saved_image:
                assert saved_image.format == "JPEG"
                saved_image.verify()

        # 检查两轮取流均已停止，两个锁均已释放。
        assert handle.cycle_number == 2
        assert first_context.capture_task.capture_finished.is_set()
        assert second_context.capture_task.capture_finished.is_set()
        assert not sdk_camera.grabbing
        assert not sdk_camera.faulted
        assert not sdk_camera.capture_lock.locked()
        assert not sdk_camera.encoding_lock.locked()

        # 输出每次重复模拟的同句柄、异线程和时间区间证据。
        print(
            f"simulation={simulation_number} handle_id={id(handle)} "
            f"sdk_camera_id={id(sdk_camera)} "
            f"encoding_thread={first_encoding['thread_identifier']} "
            f"capture_thread={second_capture_calls[0]['thread_identifier']}"
        )
        print(f"encoding_enter_ns={first_encoding['timestamp_ns']}")
        for sdk_call in second_capture_calls:
            print(f"{sdk_call['operation']}_ns={sdk_call['timestamp_ns']}")
        print(f"encoding_end_ns={encoding_end['timestamp_ns']}")
        print("overlap=True same_handle=True both_locks_held=True errors=[]")
    finally:
        # 任何断言失败时都放行编码和 OCR。
        handle.encoding_release.set()
        for notification in allow_ocr_result:
            notification.set()

        # 等待真实系统退出流程回收所有资源。
        await asyncio.wait_for(runtime.stop(), WAIT_TIMEOUT_SECONDS * 2)

        # 核对模拟设备已关闭并销毁同一个句柄。
        assert sdk_camera.closed
        handle.MV_CC_CloseDevice.assert_called_once_with()
        handle.MV_CC_DestroyHandle.assert_called_once_with()
