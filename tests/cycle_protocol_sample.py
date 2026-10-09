"""生成由真实回调、HTTP 和 SSE 编码的非空周期协议样本。"""

import asyncio
from collections import OrderedDict
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from fastapi.testclient import TestClient

# 独立命令入口与 pytest 使用同一份 src 模块。
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from src.api.app import create_app
from src.enums import ProgressStage, ProgressStatus
from src.models import Cycle, FrequencyMeasurement
from src.runtime.machine_runtime import CycleContext
from src.runtime.runtime_host import RuntimeHost


def produce_cycle_protocol() -> dict:
    """通过真实回调和接口生成前端消费的周期数据。

    Args:
        无外部参数。

    Returns:
        {
            "http": {  # 真实 HTTP 响应
                "success": True,  # 请求成功
                "data": {  # 运行快照
                    "status": "running",  # 运行状态
                    "running": True,  # 正在监测
                    "failure": "",  # 故障信息
                    "failure_summary": "",  # 故障摘要
                    "cleanup_failed": False,  # 清理失败标记
                    "started_at": None,  # 启动时间
                    "io_status": None,  # IO 通信状态，未监测时为空
                    "sequence": 4,  # 快照序号
                    "machines": [  # 机器状态
                        {
                            "id": "1",  # 机器编号
                            "machine_name": "协议测试机器",  # 机器名称
                            "camera_serial": "CAM",  # 相机编号
                            "frequency_meter_serial": "FREQ",  # 频率仪编号
                            "enabled": True,  # 已启用
                            "remark": "",  # 备注
                            "created_at": None,  # 创建时间
                            "updated_at": None,  # 修改时间
                            "camera_state": "未检测",  # 相机状态
                            "camera_error": "",  # 相机错误
                            "failure_reason": "",  # 机器故障
                            "status": "offline",  # 机器状态
                            "warning": "",  # 积压提示
                            "warning_version": 0,  # 提示版本
                            "active_cycle_id": "session-retained-value",  # 现场周期编号
                            "waiting_cycle_reset": False,  # 等待复位标记
                            "inflight_count": 1,  # 未回收周期数
                        },
                    ],
                    "cycles": [  # 周期快照
                        {
                            "machine_id": "1",  # 机器编号
                            "cycle_id": "session-retained-value",  # 保留的周期编号值
                            "state": "RUNNING",  # 周期业务状态
                            "onsite_phase_closed": False,  # 现场关闭通知标记
                            "stages": {  # 已发布阶段
                                "cycle_start": "success",  # 周期已受理
                                "image_capture": "running",  # 采集进行中
                            },
                            "recognized_lines": ["ABC123"],  # 识别文字
                            "final_frequency_hz": 50.0,  # 最终频率
                            "start_time": "2026-10-01T00:00:00Z",  # 开始时间
                            "finish_time": None,  # 结果保存或失败处理时间
                            "errors": [],  # 周期错误
                        },
                    ],
                },
                "message": "",  # 响应提示
            },
            "sse": "id: 5\\nevent: snapshot\\ndata: {...}\\n\\n",  # 带现场关闭通知标记的 SSE 帧原文
        }
    """
    with TemporaryDirectory(prefix="belt-cycle-protocol-") as temporary_directory:
        # 注入无设备服务，保留真实宿主、路由和序列化。
        row = {
            "id": "1",
            "machine_name": "协议测试机器",
            "camera_serial": "CAM",
            "frequency_meter_serial": "FREQ",
            "enabled": True,
        }
        host = RuntimeHost(Path(temporary_directory), lambda: {"machines": [row]})
        token = "cycle-protocol-test-token-0000000000000000"
        application = create_app(
            Path(temporary_directory),
            token=token,
            runtime_host=host,
            machine_service=Mock(),
            cycle_record_service=Mock(),
            abnormal_event_service=Mock(),
            configuration_service=Mock(),
        )

        async def publish_cycle():
            """使用正式进度和结果回调建立非空周期快照。

            Args:
                无外部参数。

            Returns:
                {  # 与 SystemRuntime.start 一致的回调字典
                    "notify_io_status": ...,  # 更新 IO 通信状态
                    "notify_camera_state": update_camera_state,  # 更新相机状态
                    "notify_cycle_progress": update_cycle_progress,  # 更新周期进度
                    "notify_ocr_result": update_ocr_result,  # 更新识别文字
                    "notify_onsite_phase_closed": mark_onsite_phase_closed,  # 标记现场关闭通知
                    "notify_machine_status": update_machine_status,  # 更新机器状态
                    "notify_machine_warning": update_machine_warning,  # 更新机器积压提示
                    "notify_cycle_finished": update_finished_cycle,  # 保存回收后的最终状态
                }
            """
            cycle = Cycle("session-retained-value", "1", "CAM", "FREQ", "capture-1", "2026-10-01T00:00:00Z", 1.0)
            cycle.final_frequency = FrequencyMeasurement(cycle.cycle_id, "FREQ", 50.0)
            machine = SimpleNamespace(
                machine_failure_reason=None,
                active_cycle_id=cycle.cycle_id,
                waiting_cycle_reset=False,
                cycle_contexts={cycle.cycle_id: CycleContext(cycle)},
            )

            # 正式回调通过事件循环复制并发布快照。
            host.loop = asyncio.get_running_loop()
            host.status = "running"
            machines = {"1": host.machine_states[0].copy()}
            callbacks = host.create_runtime_callbacks(machines, OrderedDict(), SimpleNamespace(machines={"1": machine}))
            callbacks["notify_cycle_progress"]("1", cycle.cycle_id, ProgressStage.CYCLE_START, ProgressStatus.SUCCESS)
            callbacks["notify_cycle_progress"]("1", cycle.cycle_id, ProgressStage.IMAGE_CAPTURE, ProgressStatus.RUNNING)
            callbacks["notify_ocr_result"]("1", cycle.cycle_id, ("ABC123",))
            await asyncio.sleep(0)
            return callbacks

        async def read_closed_sse(callbacks):
            """调用实际 SSE 路由并消费其完整快照帧。

            Args:
                callbacks: 正式运行时回调。

            Returns:
                str(...)  # 含现场关闭标记的 SSE 帧
            """
            callbacks["notify_onsite_phase_closed"]("1", "session-retained-value")
            await asyncio.sleep(0)
            endpoint = next(route.endpoint for route in application.routes if getattr(route, "name", None) == "events")
            request = SimpleNamespace(app=application, is_disconnected=AsyncMock(return_value=False))
            response = await endpoint(request)
            try:
                return (await anext(response.body_iterator)).decode("utf-8")
            finally:
                await response.body_iterator.aclose()

        # HTTP 请求读取活动快照，随后读取现场关闭后的 SSE 快照。
        with TestClient(application, base_url="http://127.0.0.1", client=("127.0.0.1", 51000)) as client:
            try:
                callbacks = client.portal.call(publish_cycle)
                response = client.get("/api/v1/state", headers={"Authorization": f"Bearer {token}"})
                assert response.status_code == 200
                stream = client.portal.call(read_closed_sse, callbacks)
                return {
                    "http": response.json(),
                    "sse": stream,
                }
            finally:
                host.status = "stopped"


if __name__ == "__main__":
    print(json.dumps(produce_cycle_protocol(), ensure_ascii=False))
