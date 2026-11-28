// 让测试调用桌面程序实际使用的命令。
#[path = "../src/backend.rs"]
mod backend;
include!("../src/desktop.rs");

#[cfg(test)]
mod cycle_command_tests {
    use super::*;

    /// 检查页面调用打开目录和日志的命令时，参数名是否正确。
    ///
    /// Args:
    ///     无外部参数。
    ///
    /// Returns:
    ///     无返回值。命令收到的参数不符合预期时测试失败。
    #[test]
    fn dispatches_desktop_commands() {
        // 模拟后台尚未启动的桌面程序。
        let supervisor = Supervisor::create(
            Err("隔离测试".into()),
            Arc::new(|_| {}),
            Arc::new(|| {}),
        );

        // 在测试窗口中登记三个实际命令。
        let app = tauri::test::mock_builder()
            .manage(DesktopState {
                supervisor,
                allow_exit: Arc::new(AtomicBool::new(false)),
                log_directory: Err("隔离测试".into()),
            })
            .invoke_handler(tauri::generate_handler![
                open_evidence_folder,
                open_abnormal_event_log,
                open_camera_debug_folder
            ])
            .build(tauri::test::mock_context(tauri::test::noop_assets()))
            .unwrap();

        let webview = tauri::WebviewWindowBuilder::new(&app, "main", Default::default())
            .build()
            .unwrap();

        // 选择本机桌面窗口使用的页面地址。
        let webview_origin = if cfg!(any(windows, target_os = "android")) {
            "http://tauri.localhost"
        } else {
            "tauri://localhost"
        };

        // 使用页面实际发送的参数名逐个调用命令。
        for (command_name, argument_name, argument_value, expected_error) in [
            ("open_camera_debug_folder", "", "", "后端尚未就绪，请查看连接状态。"),
            ("open_camera_debug_folder", "camera", "belt", "后端尚未就绪，请查看连接状态。"),
            ("open_camera_debug_folder", "camera", "frequency", "后端尚未就绪，请查看连接状态。"),
            ("open_camera_debug_folder", "camera", "../samples", "unknown variant"),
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

            // 用错误消息判断命令是否收到了预期参数。
            let error = response.unwrap_err();
            if argument_name == "sessionId" || argument_value == "../samples" {
                assert!(error.as_str().unwrap().contains(expected_error));
            } else {
                assert_eq!(error, serde_json::json!(expected_error));
            }
        }
    }
}
