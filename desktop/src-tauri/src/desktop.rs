use crate::backend::{resolve_development_python, Connection, LaunchConfig, Status, Supervisor};
use serde::Deserialize;
use std::path::PathBuf;
#[cfg(not(target_os = "windows"))]
use std::process::Command;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Arc;
use tauri::{Emitter, Manager, State};

struct DesktopState {
    supervisor: Arc<Supervisor>,
    allow_exit: Arc<AtomicBool>,
    log_directory: Result<PathBuf, String>,
}

#[tauri::command]
fn get_backend_connection(state: State<'_, DesktopState>) -> Result<Connection, String> {
    state.supervisor.connection()
}

#[tauri::command]
fn get_backend_status(state: State<'_, DesktopState>) -> Status {
    state.supervisor.status()
}

#[tauri::command]
fn retry_backend(state: State<'_, DesktopState>) -> Result<(), String> {
    state.supervisor.start()
}

#[tauri::command]
fn request_shutdown(state: State<'_, DesktopState>) {
    state.supervisor.request_exit();
}

#[derive(Deserialize)]
struct EvidenceDirectory {
    directory: PathBuf,
}

#[derive(Deserialize)]
struct EvidenceResponse {
    success: bool,
    data: Option<EvidenceDirectory>,
}

#[derive(Deserialize)]
struct DebugReportLocation {
    report_path: PathBuf,
}

#[derive(Deserialize)]
struct DebugReportResponse {
    success: bool,
    data: Option<DebugReportLocation>,
    message: Option<String>,
}

#[derive(Deserialize)]
struct ArchiveDirectoryLocation {
    directory: PathBuf,
}

#[derive(Deserialize)]
struct ArchiveDirectoryResponse {
    success: bool,
    data: Option<ArchiveDirectoryLocation>,
    message: Option<String>,
}

/// 通过 Windows Shell 打开已核验的文件或目录。
///
/// Args:
///     path: 已核验且已规范化的绝对文件或目录路径。
///
/// Returns:
///     Ok(())  // Windows Shell 已接收打开请求
///     Err("无法打开文件或目录：...")  // Windows 返回的具体失败信息
#[cfg(target_os = "windows")]
fn open_windows_path(path: &std::path::Path) -> Result<(), String> {
    use std::os::windows::ffi::OsStrExt;
    use windows_sys::Win32::System::Com::{
        CoInitializeEx, CoUninitialize, COINIT_APARTMENTTHREADED, COINIT_DISABLE_OLE1DDE,
    };
    use windows_sys::Win32::UI::Shell::{
        ShellExecuteExW, SEE_MASK_FLAG_NO_UI, SEE_MASK_NOASYNC, SHELLEXECUTEINFOW,
    };
    use windows_sys::Win32::UI::WindowsAndMessaging::SW_SHOWNORMAL;

    // 将目标路径转换为 Windows 使用的宽字符串。
    let target_path: Vec<u16> = path.as_os_str().encode_wide().chain(Some(0)).collect();
    let mut request = SHELLEXECUTEINFOW {
        cbSize: std::mem::size_of::<SHELLEXECUTEINFOW>() as u32,
        fMask: SEE_MASK_NOASYNC | SEE_MASK_FLAG_NO_UI,
        lpVerb: windows_sys::core::w!("open"),
        lpFile: target_path.as_ptr(),
        nShow: SW_SHOWNORMAL,
        ..Default::default()
    };

    // 初始化当前工作线程的 COM 环境。
    let initialization = unsafe {
        CoInitializeEx(
            std::ptr::null(),
            (COINIT_APARTMENTTHREADED | COINIT_DISABLE_OLE1DDE) as u32,
        )
    };
    if initialization < 0 {
        return Err(format!(
            "无法初始化文件打开服务（HRESULT 0x{initialization:08X}）。"
        ));
    }

    // 等待 Shell 接收打开请求，并保存系统错误。
    let opened = unsafe { ShellExecuteExW(&mut request) };
    let result = if opened == 0 {
        Err(format!(
            "无法打开文件或目录：{}",
            std::io::Error::last_os_error()
        ))
    } else {
        Ok(())
    };

    // 释放当前工作线程的 COM 环境。
    unsafe { CoUninitialize() };
    result
}

#[cfg(all(test, target_os = "windows"))]
mod evidence_directory_tests {
    /// 验证系统无法打开目录时保留明确的失败结果。
    ///
    /// Args:
    ///     无外部参数。
    ///
    /// Returns:
    ///     ()  // 不存在的中文目录返回系统错误
    #[test]
    fn reports_shell_failure_for_missing_directory() {
        // 创建尚不存在的中文目录路径。
        let directory = std::env::temp_dir().join(format!(
            "belt-evidence-不存在的目录-{}",
            rand::random::<u64>()
        ));

        // 调用系统接口并核对错误信息。
        let result = super::open_windows_path(&directory);
        let message = result.expect_err("不存在的证据目录不能报告打开成功");
        assert!(message.starts_with("无法打开文件或目录："), "{message}");
    }
}

/// 查询当前周期的证据目录并交给系统文件管理器打开。
///
/// Args:
///     cycle_id: 请求查看的周期编号。
///     state: 保存鉴权后端连接的桌面状态。
///
/// Returns:
///     Ok(())  // 目录打开请求已提交
///     Err("证据目录不可用。")  // 目录查询或系统打开失败的具体提示
#[tauri::command]
async fn open_evidence_folder(
    cycle_id: String,
    state: State<'_, DesktopState>,
) -> Result<(), String> {
    // 读取当前后端连接并检查周期编号。
    let connection = state.supervisor.connection()?;
    if cycle_id.is_empty() || cycle_id.len() > 200 || cycle_id.contains(['/', '\\', '\0']) {
        return Err("周期编号无效。".into());
    }
    tauri::async_runtime::spawn_blocking(move || {
        // 目录由鉴权后端按数据库记录解析，网页只能提交周期编号。
        let mut endpoint = reqwest::Url::parse(&format!("{}/records/", connection.base_url))
            .map_err(|_| "本机接口地址无效。")?;
        endpoint
            .path_segments_mut()
            .map_err(|_| "本机接口地址无效。")?
            .pop_if_empty()
            .push(&cycle_id)
            .push("evidence-directory");
        // 通过无代理的鉴权请求读取证据目录。
        let client = reqwest::blocking::Client::builder()
            .no_proxy()
            .timeout(std::time::Duration::from_secs(10))
            .build()
            .map_err(|error| error.to_string())?;
        let response = client
            .get(endpoint)
            .bearer_auth(&connection.token)
            .send()
            .map_err(|_| "无法读取证据目录，请确认后端仍在运行。")?;
        if !response.status().is_success() {
            return Err(format!(
                "证据目录不可用（HTTP {}）。请刷新记录并检查证据是否存在。",
                response.status()
            ));
        }
        // 检查返回的绝对目录存在，并解析为系统路径。
        let response: EvidenceResponse = response.json().map_err(|_| "证据目录响应无效。")?;
        let directory = response
            .data
            .filter(|_| response.success)
            .ok_or("证据目录不可用。")?
            .directory;
        if !directory.is_absolute() || !directory.is_dir() {
            return Err("后端返回的证据目录不存在或不是绝对路径。".into());
        }
        let directory = dunce::canonicalize(directory).map_err(|_| "无法访问证据目录。")?;

        // 通过 Windows Shell 打开核验后的目录。
        #[cfg(target_os = "windows")]
        return open_windows_path(&directory);

        // 其他平台使用固定系统文件管理器。
        #[cfg(not(target_os = "windows"))]
        {
            #[cfg(target_os = "macos")]
            let mut opener = Command::new("/usr/bin/open");
            #[cfg(target_os = "linux")]
            let mut opener = Command::new("xdg-open");
            let mut child = opener
                .arg(directory)
                .spawn()
                .map_err(|error| format!("无法打开系统文件管理器：{error}"))?;
            std::thread::spawn(move || {
                let _ = child.wait();
            });
            Ok(())
        }
    })
    .await
    .map_err(|error| error.to_string())?
}

/// 校验日期并定位已存在的当天正式日志。
///
/// Args:
///     log_directory: 桌面与后端共用的日志根目录。
///     log_date: 前端提交的本地日期，格式为 YYYY-MM-DD。
///
/// Returns:
///     Ok(PathBuf::from("D:/project/log/2026-10-05.log"))  // 已存在的日志文件
///     Err("日志日期无效。")  // 日期格式或年月日无效
///     Err("该异常事件对应的日志文件不存在。")  // 对应文件不存在
fn resolve_abnormal_event_log(
    log_directory: &std::path::Path,
    log_date: &str,
) -> Result<PathBuf, String> {
    // 只接收固定长度的 ASCII 日期。
    let date_bytes = log_date.as_bytes();
    if date_bytes.len() != 10
        || date_bytes[4] != b'-'
        || date_bytes[7] != b'-'
        || !date_bytes.iter().enumerate().all(|(position, character)| {
            position == 4 || position == 7 || character.is_ascii_digit()
        })
    {
        return Err("日志日期无效。".into());
    }

    // 校验年份、月份及对应月份的有效天数。
    let year: u32 = log_date[0..4].parse().unwrap();
    let month: u32 = log_date[5..7].parse().unwrap();
    let day: u32 = log_date[8..10].parse().unwrap();
    let maximum_day = match month {
        1 | 3 | 5 | 7 | 8 | 10 | 12 => 31,
        4 | 6 | 9 | 11 => 30,
        2 if year % 400 == 0 || (year % 4 == 0 && year % 100 != 0) => 29,
        2 => 28,
        _ => 0,
    };
    if year == 0 || day == 0 || day > maximum_day {
        return Err("日志日期无效。".into());
    }

    // 优先打开当日详细日志，缺失时打开摘要。
    let log_filename = format!("{log_date}.log");
    let debug_log_path = log_directory.join("debug").join(&log_filename);
    if debug_log_path.is_file() {
        return Ok(debug_log_path);
    }
    let summary_log_path = log_directory.join(log_filename);
    if !summary_log_path.is_file() {
        return Err("该异常事件对应的日志文件不存在。".into());
    }
    Ok(summary_log_path)
}

/// 根据异常记录日期打开正式日志文件。
///
/// Args:
///     log_date: 异常记录时间对应的本地日期。
///     state: 保存正式日志根目录的桌面状态。
///
/// Returns:
///     Ok(())  // 系统已接收日志打开请求
///     Err("无法打开日志：...")  // 文件不可用或系统打开失败
#[tauri::command]
async fn open_abnormal_event_log(
    log_date: String,
    state: State<'_, DesktopState>,
) -> Result<(), String> {
    // 从桌面状态读取与后端一致的日志目录。
    let log_directory = state.log_directory.clone()?;
    tauri::async_runtime::spawn_blocking(move || {
        let log_path = resolve_abnormal_event_log(&log_directory, &log_date)?;
        let log_path =
            dunce::canonicalize(log_path).map_err(|error| format!("无法访问日志：{error}"))?;

        // 将日志文件交给 Windows 默认程序。
        #[cfg(target_os = "windows")]
        return open_windows_path(&log_path);

        // 其他平台等待系统打开命令返回结果。
        #[cfg(not(target_os = "windows"))]
        {
            #[cfg(target_os = "macos")]
            let mut opener = Command::new("/usr/bin/open");
            #[cfg(target_os = "linux")]
            let mut opener = Command::new("xdg-open");
            let status = opener
                .arg(log_path)
                .status()
                .map_err(|error| format!("无法打开日志：{error}"))?;
            if !status.success() {
                return Err("无法打开日志，请检查系统默认打开程序。".into());
            }
            Ok(())
        }
    })
    .await
    .map_err(|error| error.to_string())?
}

/// 查询周期调试报告总入口并交给系统默认浏览器打开。
///
/// Args:
///     state: 保存鉴权后端连接的桌面状态。
///
/// Returns:
///     Ok(())  // 已提交系统默认浏览器打开请求
///     Err("...")  // 查询路径或系统打开失败的具体提示
#[tauri::command]
async fn open_cycle_debug_report(state: State<'_, DesktopState>) -> Result<(), String> {
    // 读取当前后端连接。
    let connection = state.supervisor.connection()?;
    tauri::async_runtime::spawn_blocking(move || {
        // 路径由鉴权后端按配置文件解析并确保总入口存在。
        let endpoint = reqwest::Url::parse(&format!(
            "{}/configuration/debug-report-path",
            connection.base_url
        ))
        .map_err(|_| "本机接口地址无效。")?;
        let client = reqwest::blocking::Client::builder()
            .no_proxy()
            .timeout(std::time::Duration::from_secs(10))
            .build()
            .map_err(|error| error.to_string())?;
        let response = client
            .get(endpoint)
            .bearer_auth(&connection.token)
            .send()
            .map_err(|_| "无法读取调试报告路径，请确认后端仍在运行。")?;
        if !response.status().is_success() {
            return Err(format!(
                "周期调试报告不可用（HTTP {}）。",
                response.status()
            ));
        }

        // 检查返回的绝对 HTML 文件路径有效并规范化。
        let payload: DebugReportResponse = response.json().map_err(|_| "调试报告响应无效。")?;
        if !payload.success {
            return Err(
                payload
                    .message
                    .filter(|text| !text.is_empty())
                    .unwrap_or_else(|| "周期调试报告不可用。".into()),
            );
        }
        let report_path = payload.data.ok_or("周期调试报告不可用。")?.report_path;
        let is_html = report_path
            .extension()
            .and_then(|extension| extension.to_str())
            .map(|extension| extension.eq_ignore_ascii_case("html"))
            .unwrap_or(false);
        if !report_path.is_absolute() || !report_path.is_file() || !is_html {
            return Err("后端返回的周期调试报告文件不存在或格式无效。".into());
        }
        let report_path =
            dunce::canonicalize(report_path).map_err(|_| "无法访问周期调试报告文件。")?;

        // 通过系统默认程序打开 HTML 报告。
        #[cfg(target_os = "windows")]
        return open_windows_path(&report_path);

        #[cfg(not(target_os = "windows"))]
        {
            #[cfg(target_os = "macos")]
            let mut opener = Command::new("/usr/bin/open");
            #[cfg(target_os = "linux")]
            let mut opener = Command::new("xdg-open");
            let mut child = opener
                .arg(report_path)
                .spawn()
                .map_err(|error| format!("无法打开调试报告：{error}"))?;
            std::thread::spawn(move || {
                let _ = child.wait();
            });
            Ok(())
        }
    })
    .await
    .map_err(|error| error.to_string())?
}

/// 查询归档根目录并交给系统文件管理器打开。
///
/// Args:
///     state: 保存鉴权后端连接的桌面状态。
///
/// Returns:
///     Ok(())  // 已提交系统文件管理器打开请求
///     Err("...")  // 查询路径或系统打开失败的具体提示
#[tauri::command]
async fn open_archive_directory(state: State<'_, DesktopState>) -> Result<(), String> {
    // 读取当前后端连接。
    let connection = state.supervisor.connection()?;
    tauri::async_runtime::spawn_blocking(move || {
        // 路径由鉴权后端按配置文件解析并确保目录存在。
        let endpoint = reqwest::Url::parse(&format!(
            "{}/configuration/archive-directory",
            connection.base_url
        ))
        .map_err(|_| "本机接口地址无效。")?;
        let client = reqwest::blocking::Client::builder()
            .no_proxy()
            .timeout(std::time::Duration::from_secs(10))
            .build()
            .map_err(|error| error.to_string())?;
        let response = client
            .get(endpoint)
            .bearer_auth(&connection.token)
            .send()
            .map_err(|_| "无法读取归档目录，请确认后端仍在运行。")?;
        if !response.status().is_success() {
            return Err(format!(
                "归档目录不可用（HTTP {}）。",
                response.status()
            ));
        }

        // 检查返回的绝对目录路径有效并规范化。
        let payload: ArchiveDirectoryResponse = response.json().map_err(|_| "归档目录响应无效。")?;
        if !payload.success {
            return Err(
                payload
                    .message
                    .filter(|text| !text.is_empty())
                    .unwrap_or_else(|| "归档目录不可用。".into()),
            );
        }
        let archive_directory = payload.data.ok_or("归档目录不可用。")?.directory;
        if !archive_directory.is_absolute() || !archive_directory.is_dir() {
            return Err("后端返回的归档目录不存在或无效。".into());
        }
        let archive_directory =
            dunce::canonicalize(archive_directory).map_err(|_| "无法访问归档目录。")?;

        // 通过系统文件管理器打开归档根目录。
        #[cfg(target_os = "windows")]
        return open_windows_path(&archive_directory);

        #[cfg(not(target_os = "windows"))]
        {
            #[cfg(target_os = "macos")]
            let mut opener = Command::new("/usr/bin/open");
            #[cfg(target_os = "linux")]
            let mut opener = Command::new("xdg-open");
            let mut child = opener
                .arg(archive_directory)
                .spawn()
                .map_err(|error| format!("无法打开归档目录：{error}"))?;
            std::thread::spawn(move || {
                let _ = child.wait();
            });
            Ok(())
        }
    })
    .await
    .map_err(|error| error.to_string())?
}

#[cfg(test)]
mod abnormal_event_log_tests {
    use super::resolve_abnormal_event_log;

    /// 验证合法日期、历史文件和闰日的固定路径。
    ///
    /// Args:
    ///     无外部参数。
    ///
    /// Returns:
    ///     ()  // 日期均定位到根目录下的当天文件
    #[test]
    fn resolves_existing_daily_logs() {
        // 为普通日期和闰日创建独立测试日志。
        let directory =
            std::env::temp_dir().join(format!("belt-daily-log-{}", rand::random::<u64>()));
        for date in ["2026-10-05", "2024-02-29", "2000-02-29"] {
            let expected_path = directory.join(format!("{date}.log"));
            std::fs::create_dir_all(expected_path.parent().unwrap()).unwrap();
            std::fs::write(&expected_path, "测试日志").unwrap();
            assert_eq!(
                resolve_abnormal_event_log(&directory, date).unwrap(),
                expected_path
            );
        }

        // 同时存在两种日志时打开详细文件。
        let debug_log_path = directory.join("debug").join("2026-10-05.log");
        std::fs::create_dir_all(debug_log_path.parent().unwrap()).unwrap();
        std::fs::write(&debug_log_path, "完整堆栈").unwrap();
        assert_eq!(
            resolve_abnormal_event_log(&directory, "2026-10-05").unwrap(),
            debug_log_path
        );

        // 仅删除本次测试创建的临时目录。
        std::fs::remove_dir_all(directory).unwrap();
    }

    /// 验证不合法的日期不能进入文件路径解析。
    ///
    /// Args:
    ///     无外部参数。
    ///
    /// Returns:
    ///     ()  // 路径注入和无效日期均被拒绝
    #[test]
    fn rejects_invalid_log_dates() {
        let directory = std::env::temp_dir();
        for date in [
            "../2026-10-05",
            "2026/10/05",
            "2026\\10\\05",
            "2026-10-05/..",
            "2026-1-05",
            "2026-10-05 ",
            "2026-02-29",
            "1900-02-29",
            "2026-04-31",
            "2026-00-01",
            "2026-13-01",
            "2026-01-00",
            "0000-01-01",
            "２０２６-10-05",
            "",
            "2026-10-..",
        ] {
            assert_eq!(
                resolve_abnormal_event_log(&directory, date).unwrap_err(),
                "日志日期无效。"
            );
        }
    }

    /// 验证不存在的历史日志返回明确错误。
    ///
    /// Args:
    ///     无外部参数。
    ///
    /// Returns:
    ///     ()  // 文件缺失不会报告打开成功
    #[test]
    fn reports_missing_log_file() {
        let directory =
            std::env::temp_dir().join(format!("belt-missing-log-{}", rand::random::<u64>()));
        assert_eq!(
            resolve_abnormal_event_log(&directory, "2026-10-05").unwrap_err(),
            "该异常事件对应的日志文件不存在。"
        );
    }
}

/// 解析当前运行模式下的后端程序和配置路径。
///
/// Args:
///     app: 当前桌面应用句柄。
///
/// Returns:
///     Ok(LaunchConfig {
///         executable: PathBuf::from("C:/Python312/python.exe"),  // 后端程序路径
///         virtual_environment_executable: Some(PathBuf::from("D:/project/.venv/Scripts/python.exe")),  // 虚拟环境入口
///         arguments: vec!["-m".into(), "src.api".into(), "--desktop".into()],  // 启动参数
///         working_directory: PathBuf::from("D:/project"),  // 后端工作目录
///         config_directory: PathBuf::from("D:/project/config"),  // 业务配置目录
///         log_directory: PathBuf::from("D:/project/log"),  // 正式日志根目录
///     })
///     Err("...")  // 后端路径或配置解析失败
fn resolve_launch(app: &tauri::AppHandle) -> Result<LaunchConfig, String> {
    // 开发模式使用仓库专属 Python 3.12；发布模式只运行随包提供的 sidecar。
    let (executable, virtual_environment_executable, arguments, working_directory, default_config) =
        if cfg!(debug_assertions) {
            let root = PathBuf::from(env!("CARGO_MANIFEST_DIR"))
                .parent()
                .unwrap()
                .parent()
                .unwrap()
                .to_path_buf();
            let (python, virtual_environment_executable) = resolve_development_python(&root)?;
            let config = root.join("config");
            (
                python,
                virtual_environment_executable,
                vec!["-m".into(), "src.api".into(), "--desktop".into()],
                root,
                config,
            )
        } else {
            let resources = app
                .path()
                .resource_dir()
                .map_err(|error| error.to_string())?;
            let config = app
                .path()
                .app_config_dir()
                .map_err(|error| error.to_string())?;
            let runtime = resources.join("backend-runtime");
            let binary = if cfg!(target_os = "windows") {
                "beltvision-backend.exe"
            } else {
                "beltvision-backend"
            };
            (
                runtime.join(binary),
                None,
                vec!["--desktop".into()],
                runtime,
                config.clone(),
            )
        };

    // 操作者可在启动应用前指定配置；相对环境路径一律拒绝。
    let config_directory = std::env::var_os("BELTVISION_CONFIG_DIR")
        .map(PathBuf::from)
        .unwrap_or(default_config);
    if !config_directory.is_absolute() {
        return Err("BELTVISION_CONFIG_DIR 必须使用绝对路径。".into());
    }

    // 按运行模式确定正式日志根目录。
    let log_directory = if cfg!(debug_assertions) {
        working_directory.join("log")
    } else {
        app.path()
            .app_log_dir()
            .map_err(|error| error.to_string())?
    };
    Ok(LaunchConfig {
        executable,
        virtual_environment_executable,
        arguments,
        working_directory,
        config_directory,
        log_directory,
    })
}

/// 启动桌面窗口和本机后端，并在退出时等待资源清理。
///
/// Args:
///     无外部参数。
///
/// Returns:
///     ()  // 桌面事件循环结束，后端已完成退出流程
pub fn run() {
    // Windows 开发版在初始化回调中创建主窗口。
    let context = tauri::generate_context!();
    #[cfg(all(debug_assertions, target_os = "windows"))]
    let context = {
        let mut context = context;
        context.config_mut().app.windows[0].create = false;
        context
    };

    tauri::Builder::default()
        .plugin(tauri_plugin_single_instance::init(
            |app, _arguments, _directory| {
                // 重复启动仅聚焦已存在的窗口，不启动第二个后端。
                if let Some(window) = app.get_webview_window("main") {
                    let _ = window.unminimize();
                    let _ = window.set_focus();
                }
            },
        ))
        .setup(|app| {
            #[cfg(all(debug_assertions, target_os = "windows"))]
            {
                // 将开发窗口的 WebView2 数据保存到项目运行目录。
                let project_directory = PathBuf::from(env!("CARGO_MANIFEST_DIR"))
                    .parent()
                    .unwrap()
                    .parent()
                    .unwrap()
                    .to_path_buf();
                let data_directory = project_directory.join("runtime/desktop-webview2");

                // 使用主窗口配置创建窗口，并在失败时输出缓存路径。
                tauri::WebviewWindowBuilder::from_config(
                    app.handle(),
                    &app.config().app.windows[0],
                )?
                .data_directory(data_directory.clone())
                .build()
                .map_err(|error| {
                    format!(
                        "无法创建桌面窗口（WebView2 数据目录 {}）：{error}",
                        data_directory.display()
                    )
                })?;
            }

            // 创建后端状态通知和退出控制器。
            let handle = app.handle().clone();
            let exit_handle = handle.clone();
            let allow_exit = Arc::new(AtomicBool::new(false));
            let exit_gate = allow_exit.clone();

            // 解析启动配置并保存正式日志根目录。
            let launch = resolve_launch(&handle);
            let log_directory = launch
                .as_ref()
                .map(|configuration| configuration.log_directory.clone())
                .map_err(|error| error.clone());

            // 创建后端进程管理器并接通状态和退出回调。
            let supervisor = Supervisor::create(
                launch,
                Arc::new(move |status| {
                    let _ = handle.emit("backend-status", status);
                }),
                Arc::new(move || {
                    exit_gate.store(true, Ordering::SeqCst);
                    exit_handle.exit(0);
                }),
            );

            // 注册桌面状态并启动本机后端。
            app.manage(DesktopState {
                supervisor: supervisor.clone(),
                allow_exit,
                log_directory,
            });
            let _ = supervisor.start();
            Ok(())
        })
        .invoke_handler(tauri::generate_handler![
            get_backend_connection,
            get_backend_status,
            retry_backend,
            request_shutdown,
            open_evidence_folder,
            open_abnormal_event_log,
            open_cycle_debug_report,
            open_archive_directory
        ])
        .on_window_event(|window, event| {
            // 用户关闭窗口时先请求后端清理，清理结束前保留窗口。
            if let tauri::WindowEvent::CloseRequested { api, .. } = event {
                let state = window.state::<DesktopState>();
                if !state.allow_exit.load(Ordering::SeqCst) {
                    api.prevent_close();
                    state.supervisor.request_exit();
                }
            }
        })
        .build(context)
        .expect("BeltVision desktop initialization failed")
        .run(|app, event| {
            // 应用退出同样等待后端进程管理器确认可以退出。
            if let tauri::RunEvent::ExitRequested { api, .. } = event {
                let state = app.state::<DesktopState>();
                if !state.allow_exit.load(Ordering::SeqCst) {
                    api.prevent_exit();
                    state.supervisor.request_exit();
                }
            }
        });
}
