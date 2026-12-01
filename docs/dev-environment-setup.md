# 开发环境搭建与一键启动

本文给第一次接触本仓库的人，或代替人执行安装的 AI 代理使用。照做完应得到：

- 仓库根目录的 `.venv`（Python 3.12 + 全部锁定依赖）和 `desktop/node_modules`；
- 一个打开的 BeltVision 窗口，Vite 在 `127.0.0.1:1421` 返回 200；
- 后端把 `Application startup complete.` 写进 `log/YYYY-MM-DD.log`；
- `database/beltvision.sqlite3` 已创建或已打开。

全程约 10 分钟（含约 1.1 GB 下载）。首次 Rust 编译多见于全新机器，依赖 CPU 核数，通常数分钟；本机因已有构建缓存，冷编译耗时未实测。

本文所有命令在 Windows 11（10.0.26200）+ PowerShell 5.1、仓库位于纯 ASCII 路径的机器上实测通过（2026-12-01）。

## 0. 一页速通

```powershell
git clone <仓库地址> <REPO>
cd <REPO>

# 1) 只读自检：缺什么、版本够不够、端口是否被占
powershell -ExecutionPolicy Bypass -File scripts\check_dev_env.ps1

# 2) 装依赖（首次必须联网）
uv sync --locked
npm.cmd --prefix desktop ci

# 3) 后台启动并自动验收
powershell -ExecutionPolicy Bypass -File scripts\dev_desktop.ps1 -Action start

# 4) 以后需要时
powershell -ExecutionPolicy Bypass -File scripts\dev_desktop.ps1 -Action status
powershell -ExecutionPolicy Bypass -File scripts\dev_desktop.ps1 -Action stop
```

`check_dev_env.ps1` 退出码 0 表示无失败项，1 表示有失败项（按输出提示修复后重跑）。
`dev_desktop.ps1 -Action start` 退出码 0 表示四项验收全过，1 表示失败（会自动打印日志尾部）。

## 1. 适用范围

| 平台 | 支持 | 说明 |
| --- | --- | --- |
| Windows x64 | 是 | `uv.lock` 锁定 `win_amd64` wheel |
| macOS Apple Silicon（macOS 11+） | 是 | 走 `arm64` wheel，构建步骤见第 10 节 |
| Linux | 否 | 未验证。`pyproject.toml` 里 Paddle 依赖带 `sys_platform` 标记，Linux 上 `paddlepaddle-gpu` 与 `paddlepaddle` 都不会安装，装出来是缺 OCR 引擎的环境 |
| Intel Mac / Windows ARM64 | 否 | 同上 |

检测：

```powershell
$env:PROCESSOR_ARCHITECTURE; [System.Environment]::OSVersion.VersionString
```

平台不符时停止执行并汇报，不要尝试用其他平台凑。

## 2. 给 AI 代理的执行顺序

1. 跑 `scripts\check_dev_env.ps1`。**有 FAIL 项就停下，把失败项原文汇报给用户**，不要跳过、不要用 `pip install` 之类的替代方案绕。
2. 按 FAIL 项的提示补装（第 3 节给了安装命令）。
3. `uv sync --locked`（首次约 1.1 GB 下载，必须联网）。
4. `npm.cmd --prefix desktop ci`。
5. `scripts\dev_desktop.ps1 -Action start`，等它返回退出码。
6. 汇报四项验收结果；失败时把 `runtime\tauri-dev.log` 最后 40 行贴出来。
7. 涉及相机序列号、ROI、串口、频率模板等现场参数时**先问用户**，不要自行修改 `config/config.yaml`。

约束（都是踩过坑才写下来的）：

- 后端只允许 `uv sync --locked`，禁止 `pip`、禁止自建其他虚拟环境；桌面端直接读 `.venv/pyvenv.cfg`。
- 前端只允许 `npm ci`，禁止改 `package-lock.json`。
- 自动化里**不要**跑 `start-desktop.cmd`（见 KI-07）。
- 不要用 `uv sync --locked --offline` 做首次安装（见 KI-02）。

## 3. 硬性条件

| 项目 | 通过标准 | 检测命令 | 缺了怎么装 |
| --- | --- | --- | --- |
| 平台 | Windows x64 / macOS arm64 | 见第 1 节 | 换机器 |
| 仓库路径 | 纯 ASCII，无中文、空格 | `$PWD.Path` | 换到 `D:\projects\...` 这类路径 |
| 仓库盘空间 | ≥ 12 GB | `Get-PSDrive D` | 清理磁盘 |
| C 盘空间 | ≥ 12 GB（缓存盘） | `Get-PSDrive C` | 见第 4 节改目录 |
| git | 任意新版本 | `git --version` | `winget install --id Git.Git -e` |
| uv | 近期版本均可（实测 0.13.7） | `uv --version` | `winget install --id astral-sh.uv -e` |
| Node.js | `^20.19.0` 或 `>=22.12.0` | `node -v` | `winget install --id OpenJS.NodeJS.LTS -e` |
| npm | 随 Node 安装 | `npm.cmd -v` | 随 Node |
| Rust | ≥ 1.85，默认 `stable-x86_64-pc-windows-msvc` | `rustc --version` | `rustup-init` 安装 stable-msvc |
| MSVC C++ 生成工具 | 含 “使用 C++ 的桌面开发” | `vswhere -latest -products * -requires Microsoft.VisualStudio.Component.VC.Tools.x86.x64 -property installationPath` | 安装 VS Build Tools |
| WebView2 运行时 | 任意 Evergreen 版本 | 注册表 `HKLM\SOFTWARE\WOW6432Node\Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}` 的 `pv` | 微软 WebView2 Evergreen Runtime |
| 图形会话 | 有可交互桌面（非纯 SSH/服务会话） | 能打开任意 GUI 程序 | 在登录桌面后执行 |

Python 3.12 不用手装：`uv sync` 会自动下载由 uv 托管的 CPython 3.12（本机为 3.12.16）。

## 4. 磁盘预算（实测，容易被忽略）

仓库放在数据盘也挡不住下面两项落到 **C 盘**：

| 内容 | 体积（实测） | 默认位置 |
| --- | --- | --- |
| `.venv`（Python 依赖，含 Paddle + CUDA 运行库） | 4.65 GB | 仓库根目录 |
| `desktop/node_modules` | 0.21 GB | 仓库内 |
| cargo 编译产物 | 4.8 GB | `%LOCALAPPDATA%\BeltVision\cargo-target` |
| uv 下载缓存 | 6.83 GB | `%LOCALAPPDATA%\uv\cache` |

合计约 16.5 GB，其中 **约 11.6 GB 在 C 盘**。C 盘空间不足时，典型症状是 cargo 编译到一半报 IO 错误、uv 解包失败，报错信息完全看不出是空间问题。

装前可以把两个目录改到数据盘（当前会话生效）：

```powershell
$env:UV_CACHE_DIR        = 'D:\develop\uv-cache'
$env:CARGO_TARGET_DIR    = 'D:\develop\beltvision-cargo'
```

永久生效（新开终端也有效，需要重启终端）：

```powershell
[Environment]::SetEnvironmentVariable('UV_CACHE_DIR', 'D:\develop\uv-cache', 'User')
[Environment]::SetEnvironmentVariable('CARGO_TARGET_DIR', 'D:\develop\beltvision-cargo', 'User')
```

改完后 `dev_desktop.ps1` 会沿用 `CARGO_TARGET_DIR`，也可以用 `-CargoTargetDir` 单次覆盖。

## 5. 安装依赖

### 5.1 后端

```powershell
uv sync --locked
```

- 首次需联网下载 `paddlepaddle-gpu==3.3.0`（703.5 MiB）以及 CUDA 12.9 运行库（合计约 1.1 GB），本机 5 分钟内完成。
- 缓存已热时换一个空目录重建 `.venv` 只要约 6 秒（uv 从缓存硬链接，不再下载），体积仍是 4.6 GB。所以“装得快”不代表“不用下载”，判断标准是缓存而非耗时。
- 成功标志：输出 `Checked N packages`（已是最新时也会这样，属正常，不是“什么都没装”）。
- `--locked` 表示“锁文件与 `pyproject.toml` 必须一致”，一致才安装；不一致会报错，不要手改锁文件，先确认 git 拉完整。
- 自检：`uv lock --check` 退出码 0。
- 依赖变更（`pyproject.toml` / `uv.lock` 有更新）后**必须重启桌面端**：仍在运行的进程还加载着旧模块，不重启会出现“装了新版却还是旧行为”。
- `.venv` 里记录了绝对路径，整个仓库目录改名或移动后要删掉 `.venv` 重新 `uv sync --locked`。

### 5.2 前端

```powershell
npm.cmd --prefix desktop ci
```

- 必须用 `npm.cmd`：PowerShell 的 `npm.ps1` 可能被执行策略拦截。
- 本机实测：173 个包，11 秒。
- 会打印 `1 package has install scripts not yet covered by allowScripts: esbuild@...`，见 KI-04，通常可忽略。
- 自检：`desktop\node_modules\.bin\tauri.cmd --version` 能输出版本号。

## 6. 启动

推荐用脚本，它会把前置检查、日志落盘、验收一次做完：

```powershell
powershell -ExecutionPolicy Bypass -File scripts\dev_desktop.ps1 -Action start
```

等价的手动命令（脚本内部就是这个）：

```powershell
$env:CARGO_TARGET_DIR = "$env:LOCALAPPDATA\BeltVision\cargo-target"
npm.cmd --prefix desktop run tauri:dev > runtime\tauri-dev.log 2>&1
```

要点：

- Vite 固定 `127.0.0.1:1421` 且 `strictPort: true`，端口被占时**直接失败**，不会自动换端口。
- 桌面端有单实例锁，已有 `beltvision-desktop` 进程时新实例会退出。启动前必须确认 1421 空闲、无残留进程。
- 输出重定向到 `runtime/tauri-dev.log`（已被 `.gitignore` 忽略），方便失败后排查。该文件含 cargo 输出的 ANSI 颜色码，`dev_desktop.ps1` 打印时会剥掉；直接用编辑器看会见到 `[1m[92m` 一类的转义字符，属正常。
- 运行 `tauri:dev` 前不要用 `start-desktop.cmd`：它失败时会 `pause` 卡住终端。

## 7. 验收

`dev_desktop.ps1 -Action start` 已自动完成下面四项，也可以手工复核：

| # | 检查 | 命令/位置 | 通过标准 |
| --- | --- | --- | --- |
| 1 | Vite 直连 | `curl.exe -s -o NUL -w "%{http_code}" --noproxy "*" http://127.0.0.1:1421/` | `200` |
| 2 | 桌面进程 | `Get-Process beltvision-desktop` | 进程存活、`MainWindowTitle` 为 `BeltVision`、`Responding=True` |
| 3 | 后端就绪 | `runtime/tauri-dev.log` 或 `log/YYYY-MM-DD.log` | 出现 `Application startup complete.`，且本次启动后没有真正的 ERROR 级别记录 |
| 4 | 数据库 | `database/beltvision.sqlite3` | 文件存在（首次启动会自动创建，目录由 `config/config.yaml` 的相对路径决定） |

补充：

- PowerShell 5.1 的 `Invoke-WebRequest` 没有 `-NoProxy` 参数，用 `curl.exe --noproxy "*"` 最稳。
- 后端端口是**随机端口**，由桌面进程注入（实测示例 64091，每次启动可能不同），不是 8765。8765 只在单独跑 `uv run --locked python -m src.api` 时是默认值。
- 直连后端 `/api/health` 返回 **401 属正常**，接口需要 token；401 说明服务活着。

## 8. 停止与清理

```powershell
# 优先关窗口让后端优雅退出（释放设备锁、等在途周期落库）
powershell -ExecutionPolicy Bypass -File scripts\dev_desktop.ps1 -Action stop
```

脚本行为：先 `CloseMainWindow()` 等 20 秒；窗口不退出才 `taskkill /T /F` 结束进程树；再释放 1421；最后打开一次数据库让 SQLite 回收 `-wal` / `-shm`。

- 优雅关闭会在日志里留下 `Shutting down` / `Application shutdown complete.`；强杀则没有，属预期。
- 强杀后可能残留 `beltvision.sqlite3-wal` / `-shm`，SQLite 下次打开会自动恢复；数据库完好性可用
  `uv run --locked python -c "import sqlite3; print(sqlite3.connect('database/beltvision.sqlite3').execute('pragma integrity_check').fetchone())"` 复核，正常输出 `('ok',)`。
- 不再需要时：删除 `runtime/` 下的日志、`Remove-Item -Recurse $env:CARGO_TARGET_DIR`、`uv cache prune`。
  注意 `runtime/`、`log/`、`database/` 都是现场数据，删除前确认。

## 9. 坑位档案

### KI-01 C 盘被悄悄吃掉 11 GB

**现象**：仓库明明放在 D 盘，C 盘却掉得很厉害，cargo 编译中途报 IO 错误。
**原因**：cargo 编译目录默认在 `%LOCALAPPDATA%\BeltVision\cargo-target`（4.8 GB），uv 缓存在 `%LOCALAPPDATA%\uv\cache`（6.8 GB），都与仓库位置无关。
**处理**：设 `CARGO_TARGET_DIR` / `UV_CACHE_DIR` 到数据盘（第 4 节），或先清理 C 盘。
**预防**：`check_dev_env.ps1` 会在 C 盘剩余低于 12 GB 时 WARN、低于 6 GB 时 FAIL。

### KI-02 首次安装必须联网，`--offline` 会失败

**现象**：`uv sync --locked --offline` 报 `Failed to download paddlepaddle-gpu==3.3.0 ... Network connectivity is disabled, but the requested data wasn't found in the cache`。
**原因**：`uv.lock` 里的 wheel 不在本机缓存，Paddle 的 wheel 只能从 `paddlepaddle.org.cn` / `paddle-whl.cdn.bcebos.com` 下载，离线无解。
**处理**：联网执行；纯离线部署要把整个 uv 缓存目录一起拷到目标机（`uv cache dir` 查看位置），不要只拷模型。
**预防**：本仓库“离线”只指 OCR 模型（`.cache/paddlex/`），Python 依赖不在此列。

### KI-03 PowerShell 把 uv 的成功显示成红色失败

**现象**：`uv sync --locked 2>&1` 抛 `NativeCommandError`、退出码 1，实际依赖已装好。
**原因**：uv 把进度和 `Resolved/Checked` 信息写到 stderr，PowerShell 5.1 把原生程序的 stderr 当错误记录。
**处理**：看输出里有没有 `Checked N packages`，有就是成功；需要可靠退出码时用 `cmd /c "uv sync --locked > log.txt 2>&1"` 再读 `%ERRORLEVEL%`。
**预防**：本文所有脚本都用 `cmd /c` 取退出码，不要用 `uv ... 2>&1` 后判断 `$LASTEXITCODE`。

### KI-04 npm 11 的 allowScripts 警告

**现象**：`npm ci` 输出 `1 package has install scripts not yet covered by allowScripts: esbuild@...`，看起来像安装失败。
**原因**：npm 11 默认拦截依赖的 postinstall 脚本；esbuild 的平台二进制实际由可选依赖 `@esbuild/win32-x64` 提供，所以仍可用。
**处理**：确认 `desktop\node_modules\@esbuild\win32-x64\esbuild.exe` 存在、`desktop\node_modules\.bin\vite.cmd --version` 正常，即可忽略。
**预防**：不要为此执行 `npm install-scripts approve` 或 `npm audit fix --force`；本仓库锁定依赖不需要这些脚本。

### KI-05 控制台里的中文日志是乱码

**现象**：`【系统】` 显示成 `銆愮郴缁熴€`，像日志损坏。
**原因**：日志文件是 UTF-8，PowerShell 控制台按 GBK 解码。
**处理**：用编辑器打开，或 `Get-Content log\2026-12-01.log -Encoding UTF8`。
**预防**：日志内容以文件为准，控制台显示不作判据。

### KI-06 `INFO error 【系统】` 不是错误

**现象**：`grep ERROR` 一堆命中，误以为启动失败。
**原因**：格式是 `%(asctime)s %(levelname)s %(module_name)s %(message)s`。第三列是模块/日志器短名，`error` 来自 uvicorn 的 `uvicorn.error` 日志器（负责服务器与系统消息），与级别无关。真正的级别是第二列 `INFO`。
**处理**：只看第二列级别。判定方法是 `^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2} (ERROR|CRITICAL)`，本次启动命中 0 条即正常。
**预防**：不要把第三列当级别做告警规则。

### KI-07 `start-desktop.cmd` 会卡住自动化终端

**现象**：脚本失败后终端停在 `请按任意键继续...`，CI/AI 会话被挂起。
**原因**：脚本最后有 `if not "%launch_exit_code%"=="0" pause`。
**处理**：自动化里直接跑 `npm.cmd --prefix desktop run tauri:dev`，或用 `scripts\dev_desktop.ps1`。
**预防**：`start-desktop.cmd` 只给人双击用。

### KI-08 端口 1421 被占 / 旧实例残留

**现象**：启动即失败或新窗口一闪而过。
**原因**：Vite `strictPort: true`；`tauri-plugin-single-instance` 会拒绝第二个实例。
**处理**：`scripts\dev_desktop.ps1 -Action stop`，或手工结束占用 1421 的进程；确认 `Get-Process beltvision-desktop` 为空。
**预防**：每次启动前用 `check_dev_env.ps1` 的“端口 1421 / 桌面端进程”两项确认。

### KI-09 8765 端口和“后端是不是好了”

**现象**：按 8765 探测后端，发现没人监听，或 `/api/health` 返回 401。
**原因**：Tauri 开发版的后端由桌面进程拉起并注入随机端口；8765 只是单独 `python -m src.api` 的默认值；`/api/health` 需要鉴权。
**处理**：以 1421 返回 200 + 日志 `Application startup complete.` 作为后端就绪判据，不要用 8765。
**预防**：`vite.config.ts` 里的 `/api → 8765` 代理只在“单独跑前端 + 独立后端”时有意义。

### KI-10 路径含中文导致 Paddle/OpenCV 崩溃

**现象**：OCR 初始化或读图时异常退出，堆栈在 C++ 层。
**原因**：Paddle、OpenCV 的 Windows 原生库对非 ASCII 路径处理不稳。
**处理**：把仓库移到纯英文路径后重装 `.venv`（venv 里记录了绝对路径，不能只改目录名）。
**预防**：`check_dev_env.ps1` 会直接 FAIL。

### KI-11 `Checked N packages` 不是“没装上”

**现象**：第二次 `uv sync --locked` 只输出 `Resolved ... / Checked ...`，看起来什么都没做。
**原因**：环境已与锁文件一致，这是幂等结果。
**处理**：用 `uv run --locked python -c "import paddle; print(paddle.__version__)"` 验证。
**预防**：把 `Checked` 当作成功标志之一。

### KI-12 强制停止后的 SQLite 旁文件

**现象**：强杀后出现 `beltvision.sqlite3-wal` / `-shm`，担心数据损坏。
**原因**：WAL 模式下的正常旁文件，最后一个连接关闭时自动清理。
**处理**：`dev_desktop.ps1 -Action stop` 会重试清理；也可以自己 `python -c "import sqlite3; sqlite3.connect('database/beltvision.sqlite3').close()"`。
**预防**：优先关窗口（优雅退出），强杀只在脚本里兜底。

### KI-13 环境被沙箱/权限拦住时先怀疑环境，不是项目

**现象**：命令还没执行就报 `windows-acl workspace grant failed` 或“拒绝访问”。
**原因**：执行环境对工作区的写入授权失败，与仓库无关。
**处理**：申请完整文件访问权限，或先修好工作区 ACL，再重跑；不要据此改动项目配置。
**预防**：先跑 `check_dev_env.ps1`，它不写文件，能区分“环境不通”和“依赖缺失”。

## 10. macOS 差异

- 入口是 `./start-desktop.command`，但自动化里同样建议直接 `npm --prefix desktop run tauri:dev`（脚本失败时会 `read` 等回车）。
- 依赖：`xcode-select --install`、Rust（`aarch64-apple-darwin`）、Node 同版本要求。
- 检查脚本目前是 PowerShell，macOS 上按第 3 节表格手工核对。
- `pyproject.toml` 在 macOS 上装 `paddlepaddle==3.3.0`（CPU 版），GPU 走 CPU 路径；`config/config.yaml` 的 `ocr.device` 需为 `cpu`。

## 11. 现场与硬件相关（默认不做）

单机只起界面不需要相机、串口、GPU 或 OCR 模型，也**不需要改** `config/config.yaml`。以下只在用户明确要求时执行，且涉及现场参数前先问用户：

- 跑 OCR：模型不在仓库内，首次自动下载 PP-OCRv6 到 `.cache/paddlex/`，离线机需提前拷入。
- 接显卡：先按第 12 节采集现场机器的型号与驱动版本，再决定 `ocr.device` 用 `gpu:0` 还是 `cpu`。
- 仓库 `config/config.yaml` 里是 `ocr.device: gpu:0`（代码里的字段默认值则是 `cpu`）；没有满足第 12 节要求的 NVIDIA 驱动时改成 `cpu`。
- 连真机：装海康 MVS SDK 并改 `camera.mvs_development_directory`、核对 `io.modbus_serial_port` / `modbus_baudrate` / `io_machine_channels`。
- 频率模式：仓库默认 `capture_only`（模板目录只有占位文件）；要切 `enabled` 需先补 0～9 实拍模板，否则启动监测会被拦截。
- 新库无机台，需在「机器管理」新建并启用至少 1 台。

## 12. 现场采集显卡信息（接真机前先做）

先拿到两个数：**显卡型号**和**驱动版本**（顺带算力 `sm_XX`）。它们决定：能不能用 `gpu:0`、要不要先升驱动、要不要换 CUDA 构建。

```powershell
# 把 scripts\collect_gpu_info.ps1 拷到现场机器任意目录，然后执行（不依赖本仓库、不依赖 Python）
powershell -ExecutionPolicy Bypass -File collect_gpu_info.ps1 -OutFile D:\gpu-info.txt
```

本机输出示例：

```
=== NVIDIA（nvidia-smi） ===
NVIDIA GeForce RTX 5070 | 驱动 591.86 | 算力 12.0 | 显存 12227 MiB
驱动支持的 CUDA API 上限：13.1

=== 判定（基准：Paddle CUDA 12.9 构建，Windows 驱动 >= 576.02） ===
[PASS] 驱动 591.86 满足 CUDA 12.9 的最低要求 576.02
[PASS] 算力 12.0（sm_120，Blackwell）需要较新的 cu12x 构建，本项目的 cu129 构建可用
```

判定规则：

| 采集结果 | 结论 | 动作 |
| --- | --- | --- |
| 驱动 ≥ 576.02，算力 12.x / 9.0 / 8.9 | 可以直接用 `ocr.device: gpu:0` | 无需改动 |
| 驱动 < 576.02 | 驱动低于本项目 cu129 构建的最低要求 | 优先升级驱动；升不动再换更低 CUDA 构建（改 index + `nvidia-*` 版本并重新 `uv lock`） |
| 算力 8.0 / 8.6 / 7.5 或更老 | 可能报 `no kernel image is available` | 确认该 wheel 的架构列表是否包含；不在则换卡或换构建 |
| 没有 NVIDIA 显卡 | 只能走 CPU | `ocr.device: cpu`，性能下降，单轮 5 秒目标大概率保不住 |

两个容易混淆的点：

- WMI 里的驱动版本（如 `32.0.15.9186`）是内部版本号，对外版本以 `nvidia-smi` 的 `591.86` 为准。
- `nvidia-smi` 显示的 “CUDA Version” 是驱动支持的**上限**，不代表装了该版本的 CUDA。

把整段报告发回即可判断，不需要在现场装 Python 或本仓库。

## 13. 本文的验证范围

写文档的人容易把“跑通过一次”当成“新机器也行”，这里把边界说清楚。

**已实测（2026-12-01，Windows 11 + PowerShell 5.1，工具链齐全的本机）**

| 场景 | 结果 |
| --- | --- |
| `git clone` 全新检出（无 `.venv`、无 `node_modules`、无 `database/`、无 `log/`）后跑 `check_dev_env.ps1` | 14 项通过、2 项失败（正是缺少 `.venv` 与前端依赖），退出码 1，提示可直接照做 |
| 同一检出上 `uv sync --locked` | 6 秒（缓存命中），`.venv` 4.6 GB |
| 同一检出上 `npm.cmd --prefix desktop ci` | 7.5 秒，173 个包 |
| 同一检出上 `dev_desktop.ps1 -Action start` | 四项验收全过，退出码 0；**首次启动自动创建数据库**（`integrity_check` = ok，3 张表、0 台机器） |
| 同一检出上 `-Action stop` | 端口释放、无残留进程、`-wal`/`-shm` 已清理，日志留 `Application shutdown complete.` |
| 已装好依赖的目录重复启停 | 全过（脚本幂等） |
| 冷缓存安装（临时目录模拟） | 需下载约 1.1 GB，5 分钟内完成；`--offline` 明确失败 |

**未实测，不要当成已验证**

- 完全没有 uv / Node / Rust / MSVC / WebView2 的裸机：第 3 节的安装命令按官方方式给出，未逐条执行过。
- 真·全新 Agent 会话：本轮验证仍在本机同一会话内完成，但流程只依赖磁盘上的脚本和 git 内容，不依赖会话状态。
- macOS 全流程（第 10 节仅按配置与脚本推断）。
- 首次 Rust 冷编译耗时：本机始终复用 cargo 构建缓存。
- C 盘空间不足时的具体报错：文档里的描述是推断，不是复现记录。

**结论**：从全新检出开始，“装依赖 → 启动 → 验收 → 停止”这条链路成立；工具链自身的安装属于未验证部分，缺工具时按第 3 节逐项装好再重跑自检。

## 14. 维护记录

| 日期 | 变更 |
| --- | --- |
| 2026-12-01 | 初版。记录完整安装链路、实测磁盘分布、13 条坑位与两个脚本（`check_dev_env.ps1`、`dev_desktop.ps1`）。 |
| 2026-12-01 | 增加第 12 节现场显卡采集与判定表，配套脚本 `collect_gpu_info.ps1`（可在无 Python 的工控机上独立运行）。 |
| 2026-12-01 | 增加第 13 节验证范围：补做全新 `git clone` 端到端验证（含首次自动建库），并列出未验证项。 |
