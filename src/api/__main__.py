"""以单进程 Uvicorn 启动本机后端并完成桌面安全握手。"""

import multiprocessing
import os
import sys

# 无控制台时为第三方库提供错误流，原始 stdout 留给桌面握手。
if sys.stderr is None:
    sys.stderr = open(os.devnull, "w", encoding="utf-8")

# 在解析桌面参数和导入 API 前分流冻结子进程。
if __name__ == "__main__":
    multiprocessing.freeze_support()

import argparse
import asyncio
import json
import logging
from pathlib import Path
import secrets
import socket
import threading
import time

# 将项目根目录加入模块搜索路径。
SOURCE_DIRECTORY = Path(__file__).resolve().parents[1]
PROJECT_DIRECTORY = SOURCE_DIRECTORY.parent
if str(PROJECT_DIRECTORY) not in sys.path:
    sys.path.insert(0, str(PROJECT_DIRECTORY))

import uvicorn

from src.api.app import create_app, request_runtime_shutdown, shutdown_runtime
from src.config_util import read_log_level
from src.logging_config import configure_runtime_logging, get_runtime_log_directory, report_log_io_error


class DesktopServer(uvicorn.Server):
    """在关闭 HTTP 长连接前等待现场资源清理。"""

    async def shutdown(self, sockets=None) -> None:
        """先结束监测和 SSE，再执行 Uvicorn 的正常退出流程。

        Args:
            sockets: Uvicorn 使用的监听套接字列表。

        Returns:
            None  # 监测和 HTTP 服务均已停止
        """
        application = self.config.app
        if hasattr(application.state, "runtime_host"):
            await shutdown_runtime(application)
        await super().shutdown(sockets)


async def serve_backend(options: dict, desktop: bool, output) -> int:
    """绑定随机回环端口，发布握手并持续运行直到有序退出。

    Args:
        options: 已解析的临时启动参数。
        desktop: 是否启用桌面 stdin 生命周期监督。
        output: 仅用于握手的标准输出流。

    Returns:
        0  # 正常退出
        2  # 启动或设备清理失败
    """
    # 校验配置文件路径。
    try:
        configuration_directory = Path(options["config_dir"]).expanduser().resolve()
        if not (configuration_directory / "config.yaml").is_file():
            raise ValueError("配置目录必须包含 config.yaml。")

        # 校验回环监听地址和端口范围。
        if options.get("host", "127.0.0.1") != "127.0.0.1":
            raise ValueError("后端只允许绑定 127.0.0.1。")
        port = options.get("port", 0)
        if type(port) is not int or not 0 <= port <= 65535:
            raise ValueError("端口必须是 0 到 65535 的整数。")

        # 读取或生成桌面会话令牌。
        token = options.get("token") or secrets.token_urlsafe(32)
        if not isinstance(token, str) or len(token) < 32:
            raise ValueError("桌面会话令牌至少需要 32 个字符。")
    except (OSError, ValueError, TypeError) as error:
        logging.getLogger(__name__).error("后端启动失败：%s", error)
        return 2

    # 先绑定端口，避免探测空闲端口和启动之间的抢占窗口。
    listener = None
    try:
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.bind(("127.0.0.1", port))
        listener.listen(128)
        listener.setblocking(False)
    except OSError as error:
        if listener is not None:
            listener.close()
        logging.getLogger(__name__).error("后端启动失败：%s", error)
        return 2

    # 创建应用并启动 HTTP 服务。
    try:
        application = create_app(configuration_directory, token)
        server = DesktopServer(uvicorn.Config(
            application, access_log=False, log_config=None, workers=1, timeout_graceful_shutdown=10,
        ))
        server_task = asyncio.create_task(server.serve(sockets=[listener]))

        # 正式监听并完成 lifespan 初始化后才发送握手。
        while not server.started and not server_task.done():
            await asyncio.sleep(0.02)
        if not server.started:
            await server_task
            return 2
        handshake = {
            "protocol": 2,
            "host": "127.0.0.1",
            "port": listener.getsockname()[1],
            "pid": os.getpid(),
        }
        if not desktop:
            handshake["token"] = token
        try:
            output.write(json.dumps(handshake) + "\n")
            output.flush()
        except (OSError, ValueError):
            # 握手输出失败时请求 HTTP 服务退出。
            server.should_exit = True
            cleanup_wait_cancelled = False
            while not server_task.done():
                try:
                    await asyncio.shield(server_task)
                except asyncio.CancelledError:
                    cleanup_wait_cancelled = True
                except Exception:
                    break

            # 保留输出首因，并记录退出等待和清理的附加故障。
            if cleanup_wait_cancelled:
                logging.getLogger(__name__).warning("握手失败后的退出等待收到取消，已等待 HTTP 服务结束")
            try:
                server_task.result()
            except asyncio.CancelledError:
                logging.getLogger(__name__).error("握手输出失败后的 HTTP 服务任务被取消")
            except Exception:
                logging.getLogger(__name__).exception("握手输出失败后的 HTTP 服务清理异常")
            raise
        shutdown_event = application.state.shutdown_requested
        loop = asyncio.get_running_loop()

        if desktop:
            def watch_parent_input():
                """在桌面父进程关闭管道时触发同一有序退出流程。

                Args:
                    无外部参数。

                Returns:
                    None  # stdin 关闭后已经向主事件循环提交退出通知
                """
                input_descriptor = sys.stdin.fileno()
                if os.name == "nt":
                    import ctypes
                    from ctypes import wintypes
                    import msvcrt

                    # 配置桌面 stdin 管道的 Windows 查询接口。
                    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
                    kernel.PeekNamedPipe.argtypes = [
                        wintypes.HANDLE,
                        ctypes.c_void_p,
                        wintypes.DWORD,
                        ctypes.c_void_p,
                        ctypes.POINTER(wintypes.DWORD),
                        ctypes.c_void_p,
                    ]
                    kernel.PeekNamedPipe.restype = wintypes.BOOL
                    input_handle = msvcrt.get_osfhandle(input_descriptor)
                    available_bytes = wintypes.DWORD()

                    # 查询管道数据与 EOF，空管道不发起阻塞读取。
                    while True:
                        if not kernel.PeekNamedPipe(
                            input_handle, None, 0, None, ctypes.byref(available_bytes), None
                        ):
                            error_code = ctypes.get_last_error()
                            if error_code != 109:
                                logging.getLogger(__name__).warning(
                                    "桌面 stdin 管道查询失败：%s", ctypes.WinError(error_code)
                                )
                            break

                        # 仅消费已经到达的字节，继续检测桌面父进程退出。
                        if available_bytes.value:
                            if not os.read(input_descriptor, min(4096, available_bytes.value)):
                                break
                        else:
                            time.sleep(0.05)
                else:
                    # 其他平台沿用 stdin EOF 监督。
                    while os.read(input_descriptor, 4096):
                        pass

                # 将桌面退出通知投递到后端所属事件循环。
                if not loop.is_closed():
                    loop.call_soon_threadsafe(request_runtime_shutdown, application)
            threading.Thread(target=watch_parent_input, name="desktop-parent-watch", daemon=True).start()

        # 退出命令与操作系统信号共用先清理、后关闭服务的顺序。
        shutdown_waiter = asyncio.create_task(shutdown_event.wait())
        try:
            completed, _ = await asyncio.wait({server_task, shutdown_waiter}, return_when=asyncio.FIRST_COMPLETED)
            if shutdown_waiter in completed:
                await shutdown_runtime(application)
                server.should_exit = True
            await server_task
        finally:
            shutdown_waiter.cancel()
            await asyncio.gather(shutdown_waiter, return_exceptions=True)
        return 2 if application.state.runtime_host.has_cleanup_failed else 0
    finally:
        # 关闭本次启动时创建的监听套接字。
        listener.close()


def main() -> int:
    """读取桌面管道或开发参数，并运行唯一后端进程。

    Args:
        无外部参数，命令行参数由 argparse 读取。

    Returns:
        0  # 后端正常退出
        2  # 启动参数或资源释放失败
    """
    # 读取桌面模式、配置路径和开发监听端口。
    parser = argparse.ArgumentParser(description="BeltVision 本机 FastAPI 后端")
    parser.add_argument("--desktop", action="store_true", help="从 stdin 读取桌面临时启动参数")
    parser.add_argument("--config-dir", type=Path, default=SOURCE_DIRECTORY.parent / "config")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--log-level", type=str.upper, choices=("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"))
    arguments = parser.parse_args()
    # 将 stdout 留给握手消息，普通输出和日志转到 stderr。
    output = sys.stdout
    sys.stdout = sys.stderr
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")

    # 记录日志处理器与周期时序日志器的初始状态，供退出时恢复。
    runtime_handler = None
    diagnostic_handler = None
    diagnostic_queue_handler = None
    timing_logger = logging.getLogger("cycle.timing")
    previous_timing_level = timing_logger.level
    previous_timing_propagation = timing_logger.propagate
    # 接入桌面指定目录或源码项目默认目录的正式运行日志。
    log_directory = get_runtime_log_directory()
    try:
        # 读取桌面启动消息或开发启动参数，确定配置目录。
        if arguments.desktop:
            # 读取并校验桌面启动消息，桌面模式以消息中的配置目录为准。
            line = sys.stdin.buffer.readline(65537)
            if len(line) > 65536:
                raise ValueError("桌面启动消息过长。")
            options = json.loads(line)
            if not isinstance(options, dict) or "config_dir" not in options or "token" not in options:
                raise ValueError("桌面启动消息缺少 config_dir 或 token。")
        else:
            # 将开发启动参数转换为后端选项。
            options = {
                "config_dir": str(arguments.config_dir),
                "port": arguments.port,
            }

        # 读取配置文件中 logging.log_level 声明的日志级别。
        configuration_log_level = read_log_level(Path(options["config_dir"]).expanduser())

        # 将桌面指定的运行诊断日志追加到 UTF-8 文件。
        diagnostic_log_path = os.environ.get("BELTVISION_DIAGNOSTIC_LOG")
        if diagnostic_log_path:
            diagnostic_log_file = Path(diagnostic_log_path)
            try:
                # 创建日志目录并打开 UTF-8 追加文件。
                diagnostic_log_file.parent.mkdir(parents=True, exist_ok=True)
                diagnostic_handler = logging.FileHandler(
                    diagnostic_log_file, encoding="utf-8"
                )

                # 设置诊断文件的日志格式。
                diagnostic_handler.setFormatter(
                    logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s")
                )
                # 将普通日志和周期时序 DEBUG 写入诊断文件。
                diagnostic_handler.addFilter(
                    lambda record: record.levelno >= logging.INFO or record.name == "cycle.timing"
                )
                diagnostic_handler._runtime_accept_timing = True
            except OSError as error:
                logging.getLogger(__name__).warning("运行诊断日志不可写：%s", error)

        # 接入正式运行日志。
        if diagnostic_handler is not None:
            runtime_handler = configure_runtime_logging(
                log_directory,
                [diagnostic_handler],
                log_level=arguments.log_level,
                configuration_log_level=configuration_log_level,
            )
            diagnostic_queue_handler = runtime_handler.create_queue_handler(diagnostic_only=True)

            # 时序日志只进入专项文件，不传播到控制台和正式文件。
            timing_logger.setLevel(logging.DEBUG)
            timing_logger.propagate = False
            timing_logger.addHandler(diagnostic_queue_handler)

            # 记录本次后端开始写入诊断日志的时间和进程编号。
            timing_logger.debug(
                "已启用运行诊断日志 trace=DIAGNOSTIC_LOG_READY "
                "process_id=%s path=%s",
                os.getpid(),
                diagnostic_log_file,
            )
        else:
            runtime_handler = configure_runtime_logging(
                log_directory,
                log_level=arguments.log_level,
                configuration_log_level=configuration_log_level,
            )

        # 运行后端并等待正常关闭或启动失败。
        return asyncio.run(serve_backend(options, arguments.desktop, output))
    except (OSError, ValueError, TypeError) as error:
        # 正式日志尚未建立时按默认级别补建，确保失败原因写入正式日志文件。
        if runtime_handler is None:
            try:
                runtime_handler = configure_runtime_logging(log_directory)
            except ValueError:
                runtime_handler = None
        logging.getLogger(__name__).error("后端启动失败：%s", error)
        return 2
    except Exception:
        logging.getLogger(__name__).exception("后端运行发生未预期异常")
        return 2
    finally:
        # 移除诊断日志队列处理器，避免停止后继续提交记录。
        if diagnostic_queue_handler is not None:
            timing_logger.removeHandler(diagnostic_queue_handler)

        # 先排空正式日志队列，再关闭诊断文件处理器。
        if runtime_handler is not None:
            runtime_handler.close()

        # 关闭本次启动时创建的诊断日志处理器。
        if diagnostic_handler is not None:
            try:
                diagnostic_handler.close()
            except OSError as error:
                report_log_io_error(f"运行诊断日志关闭失败，原因：{error}")
        # 恢复周期时序日志器的原有设置。
        timing_logger.setLevel(previous_timing_level)
        timing_logger.propagate = previous_timing_propagation

        sys.stdout = output


if __name__ == "__main__":
    raise SystemExit(main())
