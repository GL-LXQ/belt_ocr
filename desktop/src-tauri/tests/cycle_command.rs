// 使用实际桌面命令和宿主代码验证 IPC 参数。
#[path = "../src/backend.rs"]
mod backend;
include!("../src/desktop.rs");

#[cfg(test)]
mod cycle_command_tests {
    use super::*;

    /// 验证证据和日志命令的 Vue 参数可通过真实 IPC 分发。
    ///
    /// Args:
    ///     无外部参数。
    ///
    /// Returns:
    ///     ()  // 新参数进入命令，旧参数在解析时失败，未启动后端或文件管理器
    #[test]
    fn dispatches_desktop_commands() {
        // 注入未启动的宿主，阻止测试访问实际后端和系统目录。
        let supervisor = Supervisor::create(
            Err("隔离测试".into()),
            Arc::new(|_| {}),
            Arc::new(|| {}),
        );
        let app = tauri::test::mock_builder()
            .manage(DesktopState {
                supervisor,
                allow_exit: Arc::new(AtomicBool::new(false)),
                log_directory: Err("隔离测试".into()),
            })
            .invoke_handler(tauri::generate_handler![open_evidence_folder, open_abnormal_event_log])
            .build(tauri::test::mock_context(tauri::test::noop_assets()))
            .unwrap();
        let webview = tauri::WebviewWindowBuilder::new(&app, "main", Default::default())
            .build()
            .unwrap();

        // 使用当前平台的桌面页面地址发起 IPC 请求。
        let webview_origin = if cfg!(any(windows, target_os = "android")) {
            "http://tauri.localhost"
        } else {
            "tauri://localhost"
        };

        // 通过正式命令宏解析 Vue 使用的驼峰字段。
        for (command_name, argument_name, argument_value, expected_error) in [
            ("open_evidence_folder", "cycleId", "retained-id", "后端尚未就绪，请查看连接状态。"),
            ("open_evidence_folder", "sessionId", "retained-id", "cycleId"),
            ("open_abnormal_event_log", "logDate", "2026-10-05", "隔离测试"),
        ] {
            let response = tauri::test::get_ipc_response(
                &webview,
                tauri::webview::InvokeRequest {
                    cmd: command_name.into(),
                    callback: tauri::ipc::CallbackFn(0),
                    error: tauri::ipc::CallbackFn(1),
                    url: webview_origin.parse().unwrap(),
                    body: tauri::ipc::InvokeBody::Json(serde_json::json!({argument_name: argument_value})),
                    headers: Default::default(),
                    invoke_key: tauri::test::INVOKE_KEY.into(),
                },
            );
            let error = response.unwrap_err();
            if argument_name == "sessionId" {
                assert!(error.as_str().unwrap().contains(expected_error));
            } else {
                assert_eq!(error, serde_json::json!(expected_error));
            }
        }
    }
}
