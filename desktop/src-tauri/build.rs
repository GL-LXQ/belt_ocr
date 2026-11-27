fn main() {
    // 让 Windows 上的桌面命令测试能使用系统控件。
    #[cfg(all(target_env = "msvc", feature = "desktop"))]
    println!(concat!(
        "cargo:rustc-link-arg-tests=/MANIFESTDEPENDENCY:type='win32' ",
        "name='Microsoft.Windows.Common-Controls' version='6.0.0.0' ",
        "processorArchitecture='*' publicKeyToken='6595b64144ccf1df' language='*'"
    ));

    // 在构建时登记桌面页面可以调用的命令。
    #[cfg(feature = "desktop")]
    tauri_build::try_build(tauri_build::Attributes::new().app_manifest(
        tauri_build::AppManifest::new().commands(&[
            "get_backend_connection",
            "get_backend_status",
            "retry_backend",
            "request_shutdown",
            "open_evidence_folder",
            "open_camera_debug_folder",
            "open_abnormal_event_log",
            "open_cycle_debug_report",
        ]),
    ))
    .expect("Tauri build configuration failed");
}
