@echo off
setlocal
chcp 65001 >nul

rem 设置当前用户的桌面编译目录。
set "CARGO_TARGET_DIR=%LOCALAPPDATA%\BeltVision\cargo-target"

rem 切换到启动脚本所在项目的桌面目录。
pushd "%~dp0desktop" || exit /b 1

rem 启动开发版并保存退出状态。
call npm run tauri:dev
set "launch_exit_code=%errorlevel%"
popd

rem 启动失败时保留窗口中的错误信息。
if not "%launch_exit_code%"=="0" pause
endlocal & exit /b %launch_exit_code%
