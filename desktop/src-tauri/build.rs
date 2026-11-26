fn main() {
    // 为 Windows 测试程序启用命令分发依赖的公共控件。
    #[cfg(all(target_env = "msvc", feature = "desktop"))]
    println!(concat!(
        "cargo:rustc-link-arg-tests=/MANIFESTDEPENDENCY:type='win32' ",
        "name='Microsoft.Windows.Common-Controls' version='6.0.0.0' ",
        "processorArchitecture='*' publicKeyToken='6595b64144ccf1df' language='*'"
    ));
    #[cfg(feature = "desktop")]
    tauri_build::try_build(tauri_build::Attributes::new().app_manifest(
        tauri_build::AppManifest::new().commands(&[
            "get_backend_connection",
            "get_backend_status",
            "retry_backend",
            "request_shutdown",
            "open_evidence_folder",
            "open_abnormal_event_log",
            "open_cycle_debug_report",
            "open_archive_directory",
        ]),
    ))
    .expect("Tauri build configuration failed");
}
