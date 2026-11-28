use rand::RngCore;
use reqwest::blocking::Client;
use serde::{Deserialize, Serialize};
use std::io::{BufRead, BufReader, Write};
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};
use std::sync::{mpsc, Arc, Mutex};
use std::thread;
use std::time::{Duration, Instant};

// 保存开发版前后端共用的诊断日志相对路径。
pub const DIAGNOSTIC_LOG_RELATIVE_PATH: &str = "runtime/cycle-timing.log";

#[derive(Clone, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct Connection {
    pub base_url: String,
    pub token: String,
}

#[derive(Clone, Serialize, Debug, PartialEq)]
#[serde(rename_all = "camelCase")]
pub struct Status {
    pub phase: String,
    pub message: String,
    pub process_running: bool,
    pub retry_allowed: bool,
}

impl Status {
    fn create(phase: &str, message: impl Into<String>, running: bool) -> Self {
        Self {
            phase: phase.into(),
            message: message.into(),
            process_running: running,
            retry_allowed: !running && phase == "failed",
        }
    }
}

#[derive(Clone)]
pub struct LaunchConfig {
    pub executable: PathBuf,
    pub virtual_environment_executable: Option<PathBuf>,
    pub arguments: Vec<String>,
    pub working_directory: PathBuf,
    pub config_directory: PathBuf,
    pub log_directory: PathBuf,
}

/// 解析项目虚拟环境使用的解释器及其启动路径。
///
/// Args:
///     project_directory: 项目根目录的绝对路径。
///
/// Returns:
///     Ok((
///         PathBuf::from("C:/Python312/python.exe"),  // 实际解释器路径
///         Some(PathBuf::from("D:/project/.venv/Scripts/python.exe")),  // 虚拟环境入口
///     ))
///     Err("无法读取 Python 虚拟环境配置：...")  // 配置读取或解析失败
pub fn resolve_development_python(
    project_directory: &Path,
) -> Result<(PathBuf, Option<PathBuf>), String> {
    // 非 Windows 平台直接使用虚拟环境的解释器。
    if !cfg!(target_os = "windows") {
        return Ok((project_directory.join(".venv/bin/python"), None));
    }

    // 从虚拟环境配置中读取实际 Python 安装目录。
    let virtual_environment_directory = project_directory.join(".venv");
    let configuration_path = virtual_environment_directory.join("pyvenv.cfg");
    let configuration = std::fs::read_to_string(&configuration_path).map_err(|error| {
        format!(
            "无法读取 Python 虚拟环境配置 {}：{error}",
            configuration_path.display()
        )
    })?;
    let python_home = configuration
        .lines()
        .filter_map(|line| line.split_once('='))
        .find(|(name, _value)| name.trim() == "home")
        .map(|(_name, value)| PathBuf::from(value.trim()))
        .ok_or("Python 虚拟环境配置缺少 home。")?;

    // 返回实际解释器和虚拟环境入口。
    Ok((
        python_home.join("python.exe"),
        Some(virtual_environment_directory.join("Scripts/python.exe")),
    ))
}

#[derive(Serialize)]
struct Bootstrap<'a> {
    token: &'a str,
    host: &'static str,
    port: u16,
    config_dir: &'a std::path::Path,
    parent_pid: u32,
}

#[derive(Deserialize, Debug)]
struct Handshake {
    protocol: u32,
    host: String,
    port: u16,
    pid: u32,
}

struct Inner {
    status: Status,
    connection: Option<Connection>,
    stop_sender: Option<mpsc::Sender<()>>,
    exit_after_stop: bool,
}

type StatusCallback = Arc<dyn Fn(Status) + Send + Sync>;
type ExitCallback = Arc<dyn Fn() + Send + Sync>;

pub struct Supervisor {
    inner: Mutex<Inner>,
    launch: Result<LaunchConfig, String>,
    on_status: StatusCallback,
    on_exit: ExitCallback,
}

impl Supervisor {
    pub fn create(
        launch: Result<LaunchConfig, String>,
        on_status: StatusCallback,
        on_exit: ExitCallback,
    ) -> Arc<Self> {
        Arc::new(Self {
            inner: Mutex::new(Inner {
                status: Status::create("starting", "正在启动本机后端…", false),
                connection: None,
                stop_sender: None,
                exit_after_stop: false,
            }),
            launch,
            on_status,
            on_exit,
        })
    }

    pub fn status(&self) -> Status {
        self.inner.lock().unwrap().status.clone()
    }

    pub fn connection(&self) -> Result<Connection, String> {
        self.inner
            .lock()
            .unwrap()
            .connection
            .clone()
            .ok_or_else(|| "后端尚未就绪，请查看连接状态。".into())
    }

    pub fn start(self: &Arc<Self>) -> Result<(), String> {
        // 在锁内登记停止通道，防止重复点击同时启动两个后端。
        let (sender, receiver) = mpsc::channel();
        {
            let mut inner = self.inner.lock().unwrap();
            if inner.stop_sender.is_some() || inner.exit_after_stop {
                return Err("现有后端尚未退出，不能启动第二个后端。".into());
            }
            inner.stop_sender = Some(sender);
            inner.connection = None;
            inner.status = Status::create("starting", "正在启动本机后端…", true);
        }
        // 通知界面启动状态，再在线程中启动和监控后端。
        (self.on_status)(self.status());
        let supervisor = self.clone();
        thread::spawn(move || supervisor.run_backend(receiver));
        Ok(())
    }

    pub fn request_exit(&self) {
        // 窗口关闭只发起清理；实际进程退出后才关闭桌面。
        let mut inner = self.inner.lock().unwrap();
        inner.exit_after_stop = true;
        if let Some(sender) = &inner.stop_sender {
            let _ = sender.send(());
        } else {
            drop(inner);
            (self.on_exit)();
        }
    }

    fn publish(&self, status: Status) {
        self.inner.lock().unwrap().status = status.clone();
        (self.on_status)(status);
    }

    fn finish(&self, expected: bool, detail: String) {
        // 清除连接令牌和停止通道，并记录进程退出结果。
        let (status, should_exit) = {
            let mut inner = self.inner.lock().unwrap();
            inner.connection = None;
            inner.stop_sender = None;
            if !expected {
                inner.exit_after_stop = false;
            }
            inner.status = if expected {
                Status::create("stopped", "后端已完成清理并退出。", false)
            } else {
                Status::create("failed", detail, false)
            };
            (inner.status.clone(), inner.exit_after_stop && expected)
        };
        // 通知界面；用户请求退出且后端正常结束时才关闭桌面。
        (self.on_status)(status);
        if should_exit {
            (self.on_exit)();
        }
    }

    fn run_backend(&self, stop_receiver: mpsc::Receiver<()>) {
        // 读取桌面确定的启动配置，检查程序和配置文件是否存在。
        let launch = match self.launch.clone() {
            Ok(value) => value,
            Err(message) => {
                self.finish(false, message);
                return;
            }
        };
        if !launch.executable.is_file() || !launch.config_directory.join("config.yaml").is_file() {
            self.finish(
                false,
                format!(
                    "缺少 Python/sidecar 或配置。请核对程序 {}、配置目录 {} 后重新启动应用。",
                    launch.executable.display(),
                    launch.config_directory.display()
                ),
            );
            return;
        }

        // 为本次启动生成新的随机会话令牌。
        let mut secret = [0_u8; 32];
        rand::rngs::OsRng.fill_bytes(&mut secret);
        let token = secret
            .iter()
            .map(|byte| format!("{byte:02x}"))
            .collect::<String>();
        // 设置后端启动参数、工作目录和标准输入输出管道。
        let mut command = Command::new(&launch.executable);
        command
            .args(&launch.arguments)
            .current_dir(&launch.working_directory);
        command
            .stdin(Stdio::piped())
            .stdout(Stdio::piped());
        // Windows 安装版没有控制台，仍为子进程提供可写的错误输出句柄。
        if cfg!(all(windows, not(debug_assertions))) {
            command.stderr(Stdio::null());
        } else {
            command.stderr(Stdio::inherit());
        }
        // 立即输出 Python 日志，并统一使用 UTF-8 编码。
        command
            .env("PYTHONUNBUFFERED", "1")
            .env("PYTHONIOENCODING", "utf-8")
            .env("BELTVISION_LOG_DIRECTORY", &launch.log_directory);

        // 将开发版后端日志写入项目运行目录。
        #[cfg(debug_assertions)]
        command.env(
            "BELTVISION_DIAGNOSTIC_LOG",
            launch.working_directory.join(DIAGNOSTIC_LOG_RELATIVE_PATH),
        );

        // 为实际解释器指定项目虚拟环境入口。
        if let Some(executable) = &launch.virtual_environment_executable {
            command.env("__PYVENV_LAUNCHER__", executable);
        }

        // Windows 后端进程不显示控制台窗口。
        #[cfg(target_os = "windows")]
        {
            use std::os::windows::process::CommandExt;
            command.creation_flags(0x08000000);
        }
        // 启动子进程，失败时恢复可重试状态。
        let mut child = match command.spawn() {
            Ok(value) => value,
            Err(error) => {
                self.finish(
                    false,
                    format!("无法启动后端：{error}。请检查已安装的运行环境。"),
                );
                return;
            }
        };

        // 通过 stdin 发送配置和令牌，并保持管道打开；桌面退出后的 EOF 会触发后端清理。
        let mut input = child.stdin.take();
        let bootstrap = Bootstrap {
            token: &token,
            host: "127.0.0.1",
            port: 0,
            config_dir: &launch.config_directory,
            parent_pid: std::process::id(),
        };
        let wrote_bootstrap = input.as_mut().is_some_and(|stdin| {
            serde_json::to_writer(&mut *stdin, &bootstrap).is_ok()
                && stdin.write_all(b"\n").is_ok()
                && stdin.flush().is_ok()
        });
        if !wrote_bootstrap {
            input.take();
            self.publish(Status::create(
                "failed",
                "后端启动通道中断，正在等待进程退出。",
                true,
            ));
        }

        // 只解析启动握手，不把子进程标准输出或令牌转发到网页或日志。
        let output = child.stdout.take().unwrap();
        let (handshake_sender, handshake_receiver) = mpsc::channel();
        thread::spawn(move || {
            for bytes in BufReader::new(output).split(b'\n').map_while(Result::ok) {
                let Ok(line) = std::str::from_utf8(&bytes) else {
                    continue;
                };
                if let Ok(handshake) = serde_json::from_str::<Handshake>(line) {
                    let _ = handshake_sender.send(handshake);
                }
            }
        });
        // 持续检查握手、退出请求和子进程状态。
        self.monitor_child(
            &mut child,
            &mut input,
            token,
            handshake_receiver,
            stop_receiver,
            wrote_bootstrap,
        );
    }

    fn monitor_child(
        &self,
        child: &mut Child,
        input: &mut Option<std::process::ChildStdin>,
        token: String,
        handshake_receiver: mpsc::Receiver<Handshake>,
        stop_receiver: mpsc::Receiver<()>,
        wrote_bootstrap: bool,
    ) {
        // HTTP 请求禁止代理，且只连接经过握手校验的 IPv4 回环地址。
        let client = Client::builder()
            .no_proxy()
            .timeout(Duration::from_secs(3))
            .build()
            .unwrap();
        // 记录启动时间和关闭进度。
        let started = Instant::now();
        let mut connection: Option<Connection> = None;
        let mut stopping = !wrote_bootstrap;
        let mut shutdown_sent = false;
        let mut startup_failed = !wrote_bootstrap;
        loop {
            // 先接收退出请求，再按子进程的实际退出码判定结果。
            if !stopping && stop_receiver.try_recv().is_ok() {
                stopping = true;
                self.publish(Status::create(
                    "stopping",
                    "正在等待采集、OCR、保存与审计完成；完成前窗口不会退出。",
                    true,
                ));
            }
            // 确认子进程实际退出后才清除连接并允许重试。
            match child.try_wait() {
                Ok(Some(status)) => {
                    let detail = if startup_failed {
                        format!(
                            "{} 后端现已退出（{status}），处理启动问题后可重试。",
                            self.status().message
                        )
                    } else {
                        format!("后端已退出（{status}）。请核对配置、Paddle/MVS 环境或日志后重试；异常终止不能保证未完成数据已保存。")
                    };
                    self.finish(stopping && status.success() && !startup_failed, detail);
                    return;
                }
                Err(error) => {
                    self.publish(Status::create(
                        "failed",
                        format!("无法确认后端退出：{error}。禁止启动第二个实例。"),
                        true,
                    ));
                    thread::sleep(Duration::from_secs(1));
                    continue;
                }
                Ok(None) => {}
            }
            // 检查握手地址和 PID，再调用鉴权健康接口确认服务就绪。
            if !stopping && connection.is_none() {
                if let Ok(handshake) = handshake_receiver.try_recv() {
                    match validate_handshake(&handshake, child.id()) {
                        Ok(base_url) => {
                            let candidate = Connection {
                                base_url,
                                token: token.clone(),
                            };
                            let ready = client
                                .get(format!("{}/health", candidate.base_url))
                                .bearer_auth(&candidate.token)
                                .send()
                                .is_ok_and(|response| response.status().is_success());
                            // 健康请求阻塞期间也可能关窗，交给下一轮处理退出。
                            if self.inner.lock().unwrap().exit_after_stop {
                                continue;
                            }
                            if ready {
                                self.inner.lock().unwrap().connection = Some(candidate.clone());
                                connection = Some(candidate);
                                self.publish(Status::create("ready", "本机后端已连接。", true));
                            } else {
                                startup_failed = true;
                                stopping = true;
                                input.take();
                                self.publish(Status::create(
                                    "failed",
                                    "后端健康检查失败，已请求清理，等待进程退出后才能重试。",
                                    true,
                                ));
                            }
                        }
                        Err(message) => {
                            startup_failed = true;
                            stopping = true;
                            input.take();
                            self.publish(Status::create("failed", message, true));
                        }
                    }
                } else if started.elapsed() > Duration::from_secs(90) {
                    // 握手超时后关闭输入管道，请求清理并继续等待进程退出。
                    startup_failed = true;
                    stopping = true;
                    input.take();
                    self.publish(Status::create(
                        "failed",
                        "后端 90 秒内未就绪，已请求清理；仍等待实际退出，不会强杀或重复启动。",
                        true,
                    ));
                }
            }

            // 已连接时先调用关闭接口，再关闭 stdin；EOF 同样触发清理，始终等待实际退出。
            if stopping && !shutdown_sent {
                if let Some(connection) = &connection {
                    let response = client
                        .post(format!("{}/shutdown", connection.base_url))
                        .bearer_auth(&connection.token)
                        .send();
                    if !response.is_ok_and(|value| value.status().is_success()) {
                        self.publish(Status::create(
                            "stopping",
                            "关闭接口未响应，已通过父进程通道请求清理；仍等待后端实际退出。",
                            true,
                        ));
                    }
                    input.take();
                    shutdown_sent = true;
                } else {
                    input.take();
                    shutdown_sent = true;
                }
            }
            thread::sleep(Duration::from_millis(150));
        }
    }
}

fn validate_handshake(handshake: &Handshake, child_pid: u32) -> Result<String, String> {
    if handshake.protocol != 2
        || handshake.host != "127.0.0.1"
        || handshake.port == 0
        || handshake.pid != child_pid
    {
        return Err("后端启动握手无效，已请求清理；不能连接未知进程。".into());
    }
    Ok(format!("http://127.0.0.1:{}/api/v1", handshake.port))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn accepts_only_bound_loopback_child() {
        let handshake = Handshake {
            protocol: 2,
            host: "127.0.0.1".into(),
            port: 43123,
            pid: 42,
        };
        assert_eq!(
            validate_handshake(&handshake, 42).unwrap(),
            "http://127.0.0.1:43123/api/v1"
        );
        assert!(validate_handshake(&handshake, 43).is_err());
    }

    #[test]
    fn rejects_external_host_and_unbound_port() {
        for (host, port, protocol) in [
            ("0.0.0.0", 43123, 2),
            ("127.0.0.1", 0, 2),
            ("127.0.0.1", 43123, 1),
        ] {
            assert!(validate_handshake(
                &Handshake {
                    host: host.into(),
                    port,
                    protocol,
                    pid: 42
                },
                42
            )
            .is_err());
        }
    }

    #[test]
    fn retry_requires_observed_exit() {
        assert!(!Status::create("failed", "still cleaning", true).retry_allowed);
        assert!(Status::create("failed", "exited", false).retry_allowed);
    }

    /// 验证 Windows 项目后端的握手及有序退出。
    ///
    /// Args:
    ///     无外部参数。
    ///
    /// Returns:
    ///     ()  // 后端完成 PID 校验、健康检查和退出
    #[cfg(target_os = "windows")]
    #[test]
    fn starts_project_python_and_waits_for_exit() {
        // 读取当前项目的根目录。
        let project_directory = PathBuf::from(env!("CARGO_MANIFEST_DIR"))
            .parent()
            .unwrap()
            .parent()
            .unwrap()
            .to_path_buf();

        // 创建独立的后端测试目录。
        let directory =
            std::env::temp_dir().join(format!("belt-windows-supervisor-{}", rand::random::<u64>()));
        std::fs::create_dir_all(&directory).unwrap();

        // 写入使用临时数据库的后端配置。
        std::fs::write(
            directory.join("config.yaml"),
            "application:\n  database_path: data.sqlite3\n  evidence_directory: evidence\n\
             camera:\n  mvs_development_directory: sdk\nocr: {}\nfrequency: {}\nmachine: {}\n\
             io:\n  modbus_serial_port: COM8\n  io_machine_channels: {}\n",
        )
        .unwrap();

        // 使用桌面的同一解释器配置启动真实后端。
        let (executable, virtual_environment_executable) =
            resolve_development_python(&project_directory).unwrap();
        let (exit_sender, exit_receiver) = mpsc::channel();
        let supervisor = Supervisor::create(
            Ok(LaunchConfig {
                executable,
                virtual_environment_executable,
                arguments: vec!["-m".into(), "src.api".into(), "--desktop".into()],
                working_directory: project_directory,
                config_directory: directory.clone(),
                log_directory: directory.join("log"),
            }),
            Arc::new(|_| {}),
            Arc::new(move || {
                let _ = exit_sender.send(());
            }),
        );
        supervisor.start().unwrap();

        // 等待后端完成启动。
        let deadline = Instant::now() + Duration::from_secs(15);
        while supervisor.status().phase == "starting" && Instant::now() < deadline {
            thread::sleep(Duration::from_millis(20));
        }
        let status = supervisor.status();

        // 请求后端退出并等待进程结束。
        supervisor.request_exit();
        exit_receiver.recv_timeout(Duration::from_secs(15)).unwrap();

        // 检查握手和退出结果。
        assert_eq!(status.phase, "ready", "{}", status.message);
        assert_eq!(supervisor.status().phase, "stopped");
        assert!(!supervisor.status().process_running);
        assert!(supervisor.connection().is_err());

        // 核对桌面传递的日志目录已产生正式启动日志。
        let log_path = std::fs::read_dir(directory.join("log"))
            .unwrap()
            .next()
            .unwrap()
            .unwrap()
            .path();
        assert!(log_path.is_file());
        assert_eq!(log_path.extension().unwrap(), "log");
        let log_text = std::fs::read_to_string(log_path).unwrap();
        assert!(log_text.contains("已启用正式运行日志"));
        assert!(log_text.contains("Application startup complete."));

        // 清理独立测试目录。
        std::fs::remove_dir_all(directory).unwrap();
    }

    fn resolve_test_python() -> (PathBuf, Option<PathBuf>) {
        if cfg!(windows) {
            let project = Path::new(env!("CARGO_MANIFEST_DIR"))
                .parent()
                .unwrap()
                .parent()
                .unwrap();
            resolve_development_python(project).unwrap()
        } else {
            (PathBuf::from("/usr/bin/python3"), None)
        }
    }

    #[test]
    fn drains_binary_logs_and_waits_for_clean_exit() {
        // 测试子进程只访问临时目录，不加载真实配置或硬件。
        let directory =
            std::env::temp_dir().join(format!("belt-supervisor-{}", rand::random::<u64>()));
        std::fs::create_dir_all(&directory).unwrap();
        std::fs::write(directory.join("config.yaml"), "{}").unwrap();
        std::fs::write(directory.join("child.py"), r#"
import json, os, sys, threading, time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
bootstrap = json.loads(sys.stdin.readline())
stop = threading.Event()
class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args): pass
    def do_GET(self):
        self.send_response(200 if self.headers.get('Authorization') == 'Bearer ' + bootstrap['token'] else 401)
        self.end_headers()
    def do_POST(self):
        if self.headers.get('Authorization') != 'Bearer ' + bootstrap['token']:
            self.send_response(401)
            self.end_headers()
            return
        self.send_response(202)
        self.end_headers()
        stop.set()
server = HTTPServer(('127.0.0.1', 0), Handler)
threading.Thread(target=server.serve_forever, daemon=True).start()
# 模拟原生库在握手前后直接向管道写入 GBK 日志。
os.write(1, b'\xd6\xd0\xce\xc4\n')
print(json.dumps(dict(protocol=2, host='127.0.0.1', port=server.server_port, pid=os.getpid())), flush=True)
sys.stdout.buffer.write((b'\xff' * 255 + b'\n') * 4096)
sys.stdout.buffer.flush()
stop.wait()
time.sleep(0.8)
Path('cleanup-completed').write_text('saved and audited')
server.shutdown()
"#).unwrap();
        let (python, launcher) = resolve_test_python();
        let (exit_sender, exit_receiver) = mpsc::channel();
        let supervisor = Supervisor::create(
            Ok(LaunchConfig {
                executable: python,
                virtual_environment_executable: launcher,
                arguments: vec![directory.join("child.py").to_string_lossy().into_owned()],
                working_directory: directory.clone(),
                config_directory: directory.clone(),
                log_directory: directory.join("log"),
            }),
            Arc::new(|_| {}),
            Arc::new(move || {
                let _ = exit_sender.send(());
            }),
        );
        supervisor.start().unwrap();
        let deadline = Instant::now() + Duration::from_secs(8);
        while supervisor.status().phase != "ready" && Instant::now() < deadline {
            thread::sleep(Duration::from_millis(20));
        }
        assert_eq!(supervisor.status().phase, "ready");
        assert!(supervisor.start().is_err());
        supervisor.request_exit();
        assert!(exit_receiver
            .recv_timeout(Duration::from_millis(250))
            .is_err());
        assert!(supervisor.status().process_running);
        exit_receiver.recv_timeout(Duration::from_secs(8)).unwrap();
        assert!(!supervisor.status().process_running);
        assert_eq!(supervisor.status().phase, "stopped");
        assert_eq!(
            std::fs::read_to_string(directory.join("cleanup-completed")).unwrap(),
            "saved and audited"
        );
        assert!(supervisor.connection().is_err());
        std::fs::remove_dir_all(directory).unwrap();
    }

    #[test]
    fn close_during_startup_waits_for_child_exit_code() {
        let (python, launcher) = resolve_test_python();
        for (phase, exit_code) in [
            ("before_handshake", 0),
            ("during_health", 0),
            ("before_handshake", 2),
        ] {
            let directory =
                std::env::temp_dir().join(format!("belt-early-exit-{}", rand::random::<u64>()));
            std::fs::create_dir_all(&directory).unwrap();
            std::fs::write(directory.join("config.yaml"), "{}").unwrap();
            let script = r#"
import json, os, socket, sys, time
from pathlib import Path
sys.stdin.buffer.readline()
early = sys.argv[1] == 'before_handshake'
if early:
    sys.stdin.buffer.read()
with socket.socket() as server:
    server.bind(('127.0.0.1', 0))
    server.listen()
    server.settimeout(0.8 if early else 5)
    print(json.dumps(dict(protocol=2, host='127.0.0.1', port=server.getsockname()[1], pid=os.getpid())), flush=True)
    try:
        conn, _ = server.accept()
    except socket.timeout:
        assert early
    else:
        with conn:
            conn.recv(4096)
            Path('health').touch()
            deadline = time.monotonic() + 5
            while not Path('release').exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            conn.sendall(b'HTTP/1.1 503 Stopping\r\nContent-Length: 0\r\n\r\n')
sys.stdin.buffer.read()
sys.exit(int(sys.argv[2]))
"#;
            let (exit_sender, exit_receiver) = mpsc::channel();
            let supervisor = Supervisor::create(
                Ok(LaunchConfig {
                    executable: python.clone(),
                    virtual_environment_executable: launcher.clone(),
                    arguments: vec![
                        "-c".into(), script.into(), phase.into(), exit_code.to_string(),
                    ],
                    working_directory: directory.clone(),
                    config_directory: directory.clone(),
                    log_directory: directory.clone(),
                }),
                Arc::new(|_| {}),
                Arc::new(move || exit_sender.send(()).unwrap()),
            );
            supervisor.start().unwrap();
            if phase == "during_health" {
                let deadline = Instant::now() + Duration::from_secs(5);
                while !directory.join("health").exists() && Instant::now() < deadline {
                    thread::sleep(Duration::from_millis(10));
                }
                assert!(directory.join("health").exists());
            }
            supervisor.request_exit();
            assert!(supervisor.start().is_err());
            std::fs::write(directory.join("release"), "").unwrap();
            let deadline = Instant::now() + Duration::from_secs(8);
            while supervisor.status().process_running && Instant::now() < deadline {
                thread::sleep(Duration::from_millis(20));
            }
            if exit_code == 0 {
                assert_eq!(supervisor.status().phase, "stopped");
                exit_receiver.recv_timeout(Duration::from_secs(1)).unwrap();
            } else {
                assert!(supervisor.status().retry_allowed);
                assert!(exit_receiver.try_recv().is_err());
            }
            assert_eq!(directory.join("health").exists(), phase == "during_health");
            std::fs::remove_dir_all(directory).unwrap();
        }
    }

    #[cfg(unix)]
    #[test]
    fn crash_does_not_claim_clean_exit_and_allows_retry() {
        // 非零退出只能报告故障，不发出完成清理的桌面退出通知。
        let directory = std::env::temp_dir().join(format!("belt-crash-{}", rand::random::<u64>()));
        std::fs::create_dir_all(&directory).unwrap();
        std::fs::write(directory.join("config.yaml"), "{}").unwrap();
        let (exit_sender, exit_receiver) = mpsc::channel();
        let supervisor = Supervisor::create(
            Ok(LaunchConfig {
                executable: PathBuf::from("/usr/bin/python3"),
                virtual_environment_executable: None,
                arguments: vec![
                    "-c".into(),
                    "import sys; sys.stdin.readline(); sys.exit(2)".into(),
                ],
                working_directory: directory.clone(),
                config_directory: directory.clone(),
                log_directory: directory.join("log"),
            }),
            Arc::new(|_| {}),
            Arc::new(move || {
                let _ = exit_sender.send(());
            }),
        );
        for _ in 0..2 {
            supervisor.start().unwrap();
            let deadline = Instant::now() + Duration::from_secs(5);
            while supervisor.status().process_running && Instant::now() < deadline {
                thread::sleep(Duration::from_millis(20));
            }
            let status = supervisor.status();
            assert_eq!(status.phase, "failed");
            assert!(status.retry_allowed);
            assert!(!status.process_running);
            assert!(exit_receiver.try_recv().is_err());
        }
        std::fs::remove_dir_all(directory).unwrap();
    }

    #[test]
    fn status_never_serializes_connection_secret() {
        let status = Status::create("ready", "connected", true);
        assert!(!serde_json::to_string(&status).unwrap().contains("token"));
    }
}
