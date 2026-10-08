# 运维与验证

[返回项目首页](../README.md)

以下命令均从仓库根目录执行，使用已按 README 准备好的 Python 环境。示例采用 Windows 路径，请替换为自己的路径；备份和恢复目标每次都使用全新名称。

## 备份业务记录和证据

```powershell
uv run --no-sync python scripts/backup_cycles.py --destination "D:\BeltBackups\snapshot-01"
```

默认读取 `config/config.yaml`，以只读连接生成业务库一致快照，包含机器、周期和人工复核信息，再复制快照引用目录中的全部 JPG/JPEG，而非界面预览的前四张。不会启动监测，也不依赖相机连接。

快照通过 SQLite `integrity_check` 后，文件大小、SHA-256、记录数量和图片映射写入 `manifest.json`。新备份使用 `format_version=2`、`cycle_count` 和 `records[*].cycle_id`，库内使用 `cycle_records/cycle_id`；固定文件名 `measurements.sqlite3` 保留。旧业务库只在快照副本内迁移。全部校验成功才将 `.partial` 暂存目录发布为正式备份；源库和源图片不修改、不清空，已有目标不覆盖。失败时保留暂存目录供检查，请换新目标重试。

可选来源和期限：

- `--config-dir "D:\BeltConfig"`：指定包含 `config.yaml` 的目录。
- `--database "D:\BeltData\measurements.sqlite3" --evidence-root "D:\BeltData\evidence"`：同时覆盖两个来源，不依赖默认配置。
- `--timeout-seconds 30`：调整 SQLite 快照最长等待时间，默认 10 秒。

命令行相对路径以当前工作目录为基准；配置内相对路径仍以配置文件所在目录为基准。

## 独立校验

```powershell
uv run --no-sync python scripts/backup_cycles.py --verify "D:\BeltBackups\snapshot-01"
```

校验不读取生产配置，也不修改备份。支持现有 v1（`measurement_count`、`records[*].session_id`、`measurement_records`）和新 v2 格式，校验输出统一使用 `cycle_count`。应在备份完成、传输到其他介质后，以及恢复前检查；失败的备份不得用于正式恢复。校验覆盖清单结构、数据库完整性、记录数量、文件哈希和证据映射。

## 恢复到新目录

```powershell
uv run --no-sync python scripts/backup_cycles.py --restore "D:\BeltBackups\snapshot-01" "D:\BeltRestore\snapshot-01"
uv run --no-sync python scripts/backup_cycles.py --verify "D:\BeltRestore\snapshot-01"
```

目标必须尚不存在，不能位于备份或原证据目录内部；已有目录（即使为空）、文件和链接均不覆盖。恢复不需要原数据库、原图片路径或生产配置，也不启动监测。

恢复先完整校验备份，再复制业务库和全部清单图片。v1 恢复副本先完成周期表、身份列和频率归属键迁移，再将每轮记录的 `evidence_directory` 改为新目标中的绝对路径。编号值、机器配置、文字、频率值、时间和复核信息保持原值；更新副本摘要并重新校验后生成 v2 清单。原库、原备份和生产配置均不自动切换。

恢复成功后，由操作者让独立测试配置指向新目录中的 `measurements.sqlite3`，核对查询和证据，再决定是否切换生产配置。失败时会保留不完整目标并报告路径，不能把失败目录用于查询；检查后换新目录重试。再次迁移时重新恢复到另一个新目录，不直接移动已恢复目录。

### 备份范围与限制

- 仅备份业务库及记录引用的证据，不包括独立异常运行库、模型和程序配置。
- 记录只保存证据目录，无法判断备份前是否已丢失其中某张图片；目录缺失、没有 JPG/JPEG、复制时文件内容变化或备份后文件损坏均会失败。证据目录中的嵌套目录和符号链接也会被拒绝。
- 恢复适用于当前无触发器的业务库，不对自行增加的数据库触发器副作用作专门隔离。
- 工具不执行定时备份、月度切换、分表或历史清理。

## 桌面与浏览器开发

桌面启动握手和健康接口的 `protocol` 均为 **2**，Tauri 只接受 protocol 2。HTTP/SSE 使用 `cycle_id`、`cycles`、`active_cycle_id`、`onsite_phase_closed` 和 `cycle_start`，证据 IPC 参数为 `cycleId`。URL 仍为 `/api/v1/...`；前端、后端和 Tauri 必须整体配套，不支持旧字段混用或兼容转换。

升级前先停止监测并等待完整资源清理，再退出全部旧桌面、API、OCR 进程及写入脚本，停用旧启动入口。保存配套业务库和异常库副本；上述备份命令不包含异常库，异常库必须单独用 SQLite 一致快照保存，不能遗漏 WAL 中已提交的数据。随后整体部署配套程序，再启动新版本。

API 启动和监测数据库初始化都会先识别旧结构再迁移；每个库的表、身份列、已知 JSON 字段和索引在同一事务中更新。新旧业务表或身份列冲突时停止初始化，不删库、不合并。单库失败回滚本库；一个库成功而另一个失败时，程序不进入正常业务，下次启动保留已完成库并重试未完成库。两个库不是一个跨库事务。原库迁移不改数据库路径、不移动证据，不重写原始文字、原因或 traceback。

protocol 检查不能阻止所有旧程序直接访问迁移后的库。迁移后禁止重启旧版本；回退须先退出新进程，再恢复配套的双库副本和旧程序，不能只回退可执行文件。历史日志保留原样，不改名、不回写。

Tauri 开发版只调用仓库 `.venv` 的 Python 3.12，源码入口是 `python -m src.api --desktop`，不是系统 `python`。启动前可设置以下绝对路径，分别覆盖业务配置目录和 OCR 配置文件；配置目录内必须已有 `config.yaml`：

```powershell
$env:BELTVISION_CONFIG_DIR = "D:\BeltDev\config"
$env:BELTVISION_OCR_CONFIG = "D:\BeltDev\ocr.yaml"
cd desktop
npm run tauri:dev
```

请使用独立开发配置，所有数据库、运行库、证据与模型路径都由操作者明确核对。软件会初始化配置指定的表，不会自动复制仓库生产数据或启动监测。

Tauri 开发版将后端诊断日志追加到项目 `runtime/cycle-timing.log`，保留业务控制台输出；后端时序 trace 使用 `cycle.timing` 的 DEBUG，仅写入专项文件，不进入正式日志或控制台。该文件继续收集 INFO 及以上日志，不收集普通模块的 DEBUG；发布版默认不启用这个文件。浏览器联调时，后端可通过绝对路径环境变量 `BELTVISION_DIAGNOSTIC_LOG` 指定日志文件。

排查后端 IO 与周期启动时序时，按 `trace=` 搜索关键日志：`IO_START_RECEIVED`、`START_SIGNAL_PROCESSING`、`CYCLE_STARTED`、`CYCLE_STATE_PUBLISHED`。按 `machine_id`、`cycle_id` 和 `sequence` 对照同轮状态；IO 接收时尚未生成 `cycle_id`，按机器编号和时间对应。后端 `observed_at`、`started_at`、`published_at` 使用 UTC。

仅需浏览器联调时，在仓库根目录开两个终端：

```powershell
uv run --no-sync python -m src.api --config-dir "D:\BeltDev\config" --ocr-config "D:\BeltDev\ocr.yaml" --port 8765
```

```powershell
cd desktop
npm run dev
```

访问 Vite 显示的本机地址，默认 `http://127.0.0.1:1420`。后端就绪时在第一个终端输出一次 JSON 握手；把其中 `token` 粘贴到页面连接框。令牌只在本次进程和页面内存中生效，刷新页面需重新输入；不要把握手重定向到日志、提交到仓库或写入 `VITE_*`、URL、localStorage。Vite 只把 `/api` 代理到 `127.0.0.1:8765`；若改变后端端口，同时修改开发代理或仅将非敏感接口地址配置为 `VITE_API_BASE_URL`。

浏览器持有令牌后有同样的本机业务操作权限，包括启动监测和写配置；它不是无副作用演示。浏览器不开放原生文件夹命令。接口、SSE 和图片均使用 Authorization Bearer 请求，图片通过鉴权读取后生成临时 blob URL。SSE 重连会重取当前状态，不能把连接中断期间的陈旧画面当作当前状态。

### 退出与故障处理

- Tauri 通过 stdin 传递一次性令牌，不将其放入命令行、环境变量或日志；仅在握手确认直接子进程 PID、回环地址及鉴权健康检查成功后交给页面。
- 实体 STOP/CLOSE 只结束现场阶段，后台 OCR 继续。界面正常停止监测先按 `shutdown_timeout_ms` 排空，配置和缺省值均为 30000ms，这是全部后台周期的总等待上限；提前完成即进入资源释放，已 CLOSE 的周期可继续提交，期限到后中止剩余 OCR。已开始的图片、数据库和审计保存继续安全收尾，安全清理可能超过 30 秒。系统故障、应用退出和初始化失败不进入该等待阶段。
- 正常关闭窗口调用鉴权 `/api/v1/shutdown`，立即请求终止 OCR（包括初始化），并等待后台相机释放、已开始的证据保存、数据库、异常审计及实际进程退出。等待期间保持窗口显示；不要把 Windows 的“结束任务”当作正常退出。
- 桌面父进程异常消失时，stdin EOF 触发相同清理；无响应的原生驱动或解释器崩溃仍可能无法完成。清理失败或进程异常退出会显示失败，不宣称数据已安全保存。
- 每次监测使用一个 `spawn` OCR 子进程，就绪后复用，停止后关闭。模型初始化独立使用 180 秒预算，允许停止或应用退出打断；桌面的 90 秒握手期限不覆盖监测初始化。`Process.start` 或 Job 归属调用自身阻塞仍可能使启动期限失效，尚未处理这一操作系统级边界。共享 OCR 排队不设固定超时，失效周期或系统退出通过现有任务取消机制结束等待；执行硬超时、通信错误、未知模型异常和空闲期崩溃停止全部监测；Runtime 接收 OCR 故障时同步绑定源周期首因，后续周期超时不覆盖它。此前已失败的周期保留原终态，并补记一次关联 OCR 异常；其他受影响周期中断，不自动恢复。
- `ocr_result_timeout_ms` 是整轮传输、推理与完整返回的硬期限，按一次绝对截止时间执行，不逐图重置。YAML 当前为 10000ms，AppConfig 缺省为 30000ms；超过会停止全部软件监测，十秒不是已验证的安全值，现场必须按正常整轮耗时核定。
- Windows 后端独占 OCR Job 句柄，保护建立后才放行模型初始化；后端被异常终止时由系统回收 OCR。内部终止、退出确认及通信收敛共用 5 秒预算，失败后禁止重启。OCR 初始化与识别由专属 daemon 线程执行；确认回收失败后结束业务侧等待，实际操作、载荷及未关闭资源仍由 OCR 管理器持有，迟到通信由原监督线程继续收尾。宿主保留运行对象、设备锁和真实残留周期快照，不把未完成数量归零，也不因迟到完成自动恢复。daemon 不代表清理成功，也不保证整个后端限时退出；Linux 仅保留通用单元测试。
- 异常审计在后台启动，不阻挡独立设备停止。最终清理先停止事件交付、回收 OCR，再停止设备监听、断开 Modbus 和停止相机采集；即使 OCR 回收失败，也继续执行这些独立清理。已经开始的正式保存和审计仍安全等待，图片编码结束前保持 SDK 可用，全部保存和审计结束后才关闭数据库。审计和清理错误作为附加诊断，不替换原始故障。
- 后端仍存活时禁用重试，不自动创建第二个实例。后端握手超时会请求清理但不会定时强杀整个后端。清理完成并确认旧 PID 已退出后才能重试；缺失的配置可修复后重试，修改环境路径须重启应用。
- “打开证据目录”只传 `cycle_id` 给 Rust。后端从该记录已保存路径解析并验证目录，Rust 再检查本机目录后调用固定文件管理器；不向页面开放任意路径、Shell 或文件系统权限。
- 不要通过 Uvicorn `--reload`、多个 workers 或多份进程包装器启动现场后端；开发热更新只用于 Vue 页面。设备占用锁覆盖本版本、同一用户临时目录下的多个配置和入口；无法约束尚未更新的旧客户端或其他系统用户会话。升级前完全退出旧程序，不得跨用户并行操作同一硬件。桌面单实例机制不能代替操作者核对资源。

## 打包与部署

先按 [Tauri 平台前提](https://v2.tauri.app/start/prerequisites/) 安装目标系统构建工具。PyInstaller 必须在目标 OS/架构上构建；Linux 构建成功不能证明 Windows 安装器、MVS DLL 或 GPU 原生库可用。

在 Python 3.12 环境同步项目依赖并打包，默认自动安装锁定的 CPU 版 PaddlePaddle：

```powershell
uv sync --frozen --group build
uv run --no-sync python scripts/build_backend.py --check
uv run --no-sync python scripts/build_backend.py
cd desktop
npm ci
npm run tauri:build -- --config src-tauri/tauri.bundle.conf.json
```

PaddlePaddle 由项目依赖和锁文件管理，无需单独安装。`--check` 仅检查解释器与模块是否存在，不加载模型或连接硬件。脚本调用 PyInstaller 单目录模式，将可执行文件和 `_internal` 依赖整体放在 `desktop/src-tauri/backend-runtime/`；已有暂存目录不会自动覆盖，重新构建前先移走旧产物。Tauri 的发布覆盖配置把整个目录按相同资源路径打包，Rust 只启动这个固定 sidecar，不调用目标机任意 Python。基础 Tauri 配置关闭安装器打包，适合开发编译；Windows NSIS 安装器必须显式传入上述发布配置。

开发环境未装 PaddlePaddle 时，可以加 `--development-without-ocr` 验证 API sidecar 打包；这种产物明确不能用于现场监测。正式包收集 Paddle/PaddleOCR/PaddleX 的 Python 与原生文件，但 GPU 驱动、CUDA/CUDNN、MVS Runtime、模型文件和许可证仍须按厂商要求在目标机准备与验收，不承诺自动携带所有外部依赖。当前没有已验证的 Windows 安装器或真机联调结论。

### 发布版配置位置

发布版不读取仓库路径，不自带现场配置、数据库、模型或证据。默认使用 Tauri `app_config_dir()` 下的 `config.yaml` 和 `ocr.yaml`，应用标识为 `com.beltvision.desktop`。Windows 默认是 `%APPDATA%\com.beltvision.desktop`；其他平台由系统应用配置目录决定。操作员需先准备文件，并为可写数据选择独立目录。也可在启动应用前用绝对路径 `BELTVISION_CONFIG_DIR` 和 `BELTVISION_OCR_CONFIG` 明确覆盖；Rust 会将解析后的路径通过 stdin 交给 sidecar。

安装目录中的 sidecar 与依赖只作为程序资源。业务配置内的相对路径继续以 `config.yaml` 所在目录为基准，不以安装目录或终端当前目录为基准。模型路径请配置为目标机可用的明确路径。升级前备份数据库和证据，先用独立配置验证，再由操作者切换。

## 开发验证

改了什么就测什么，选择覆盖本次改动的测试文件或节点，不默认运行全量 pytest。Python、前端和 Rust 可分别验证：

```powershell
uv run --no-sync python -m pytest -q tests/test_build_backend.py
cd desktop
npm run typecheck
npm test
npm run build
cargo test --manifest-path src-tauri/Cargo.toml --no-default-features
cargo check --manifest-path src-tauri/Cargo.toml
cd ..
git diff --check
```

Rust `--no-default-features` 只验证不依赖 WebView 的进程监督逻辑；完整 `cargo check`/`cargo build` 仍需平台 GTK/WebKit 或 Windows C++ 工具。单元测试不等于界面像素验收，也不代替相机、Modbus DI、模型、GPU 与真实设备联调。后端业务通过 `tests/` 中的服务层与 API 测试验证，桌面交互通过 `desktop/` 中的前端测试验证。项目不再依赖 PySide/PyQt 或 Fluent Widgets；PaddleX 官方要求的 OpenCV 发行包在部分平台可能携带原生 GUI 库，它不是旧 Python Qt 界面依赖。不要并装多个共享 `cv2` 命名空间的 OpenCV 发行包。

## 模拟一轮周期

**这不是只读演示：脚本调用真实 OCR，并将周期记录和 JPG 证据写入 `config/config.yaml` 指向的业务库、证据目录，同时使用配置中的运行库。运行前停止监测、备份数据，并确认目标；若需隔离，请在独立项目副本配置独立的数据库和证据路径。脚本没有切换配置目录的命令行参数。**

确保目标业务库至少有一台已启用机器，且项目环境中的 PaddlePaddle、模型与 `src/ocr/config.yaml` 可用后，按需要选择一个场景：

```powershell
uv run --no-sync python scripts/simulate_cycle.py normal
uv run --no-sync python scripts/simulate_cycle.py review
```

- `normal`：读取 `statistics/imgs` 中的 JPG。
- `review`：读取 `statistics/test_images_without_results` 中按文件名排序的首张 BMP。

脚本选择第一台启用机器，用 Mono8 图片帧替代相机取流，用模拟输入完成 START、50.0 Hz 频率和 CLOSE；图片编码由 OpenCV 替代，不启动真实 MVS 或 Modbus。相机、识别和单机事件处理仍沿现有业务流程执行，最终结果取决于真实 OCR 输出。

成功时终端输出周期编号、识别文字、频率、复核状态和证据目录，可在历史记录中核对对应记录，并在记录详情中查看证据图片。不要将模拟数据误认为现场实测数据。
