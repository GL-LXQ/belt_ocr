// 使用实际桌面命令和宿主代码验证 IPC 参数。
#[path = "../src/backend.rs"]
mod backend;
include!("../src/desktop.rs");

#[cfg(test)]
mod cycle_command_tests {
    use super::*;

    /// 验证真实命令分发接受 cycleId，并拒绝旧周期参数。
    ///
    /// Args:
    ///     无外部参数。
    ///
    /// Returns:
    ///     ()  // 新参数进入命令，旧参数在解析时失败，未启动后端或文件管理器
    #[test]
    fn evidence_command_requires_cycle_id() {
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
            .invoke_handler(tauri::generate_handler![open_evidence_folder])
            .build(tauri::test::mock_context(tauri::test::noop_assets()))
            .unwrap();
        let webview = tauri::WebviewWindowBuilder::new(&app, "main", Default::default())
            .build()
            .unwrap();

        // 通过正式命令宏解析 Vue 使用的驼峰字段。
        for identity_key in ["cycleId", "sessionId"] {
            let response = tauri::test::get_ipc_response(
                &webview,
                tauri::webview::InvokeRequest {
                    cmd: "open_evidence_folder".into(),
                    callback: tauri::ipc::CallbackFn(0),
                    error: tauri::ipc::CallbackFn(1),
                    url: "http://tauri.localhost".parse().unwrap(),
                    body: tauri::ipc::InvokeBody::Json(serde_json::json!({identity_key: "retained-id"})),
                    headers: Default::default(),
                    invoke_key: tauri::test::INVOKE_KEY.into(),
                },
            );
            let error = response.unwrap_err();
            if identity_key == "cycleId" {
                assert_eq!(error, serde_json::json!("后端尚未就绪，请查看连接状态。"));
            } else {
                assert!(error.as_str().unwrap().contains("cycleId"));
            }
        }
    }
}
