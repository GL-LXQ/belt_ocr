#!/bin/zsh

# 将当前用户安装的 Node.js 和 Rust 加入命令搜索路径。
export PATH="$HOME/.local/bin:$HOME/.cargo/bin:$PATH"

# 切换到启动脚本所在项目的桌面目录。
project_directory="${0:A:h}"
if cd "$project_directory/desktop"; then
    # 启动开发版并保存退出状态。
    npm run tauri:dev
    launch_exit_code=$?
else
    launch_exit_code=1
fi

# 启动失败时保留窗口中的错误信息。
if (( launch_exit_code != 0 )); then
    printf '\n桌面程序启动失败，退出码：%s\n' "$launch_exit_code"
    read -r "reply?按回车键关闭窗口……"
fi

exit "$launch_exit_code"
