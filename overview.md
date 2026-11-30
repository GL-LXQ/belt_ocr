# BeltVision：多皮带机工业视觉监测、印字识别与张力频率追溯系统

- **技术栈**：后端 Python 3.12 / FastAPI / Pydantic v2 / SQLite（WAL + FTS5 `trigram`）/ OpenCV `4.10.0.84` / pymodbus / 海康 MVS SDK；推理 PaddlePaddle `3.3.0`（CUDA 12.9，RTX 5070）+ PaddleOCR `>=3.7`（`PP-OCRv6_medium_det/rec`）；桌面端 Vue 3.5 / TypeScript 5.9 / Element Plus 2.14 / Vite 7.1 / Tauri 2.8 / Vitest 3.2。
- **常用命令**：
  - 安装与启动：`uv sync --locked` ｜ `npm --prefix desktop ci` ｜ `.\start-desktop.cmd`（`BELTVISION_CONFIG_DIR` 指定配置目录）
  - 测试与构建：后端 `uv run --locked pytest`（真机验收设 `BELT_OCR_MVS_TEST=1` 跑 `tests/test_mvs_hardware_capture.py`）｜ 前端（`desktop/`）`npm run test` / `typecheck` / `build` / `tauri:build`
  - 离线调试：位移 `python ocr_debug/debug_displacement_filter.py` ｜ OCR `python ocr_debug/debug_ocr_image.py --input <目录> --input-is-roi` ｜ 模拟 `python scripts/simulate_cycle.py`

## 1. 系统逻辑与代码地图

**整体运行逻辑**：
> 工控机同时管理多台皮带机，每机独立绑定海康工业相机、Modbus DI 启停通道和 Gates 508C 表屏 UVC 摄像头。
> Modbus DI 去抖上升沿触发 `START` 后分配独立 `cycle_id`，并行执行“海康硬裁抓拍 → 冷启动节拍抽帧 → 实时初筛（无字/边缘/位移去重，满 24 张主力图、超 5 秒或 `CLOSE` 停拍）→ 图像增强与独立 OCR 进程池（两阶段 DET/判向/REC/归列投票）”和“频率表屏采集”。
> 单机运行时按入队序号判定启停先后，带周期号的 `CLOSE` 只对匹配周期停拍。海康以本轮 `CLOSE` 入队时刻为取帧截止，保留此前已发起读取的尾帧。现场结束且停拍、OCR、频率均收尾后，先落盘证据原图，再按本地完成月份写入 SQLite 分库并由触发器同步 FTS5 索引。采集中途断帧、OCR 需复核或缺少频率的周期标待复核。
> 桌面端提供三工位 3D 总览、跨月历史检索（含备用字）与人工复核编辑、异常事件排查，以及频率/皮带双相机调试工作台。

**核心流程与对应入口**：
1. **周期启动与边拍边筛**：DI 上升沿触发 `src/runtime/machine_runtime.py:MachineRuntime.handle_machine_start`（IO 监听与重连在 `src/runtime/system_runtime.py:listen_io`）；海康相机连接预检与每轮复核帧率（`src/camera/hikrobot_sdk.py:prepare_capture_fps`、`src/camera/camera.py:CaptureTask.run_capture`），在 `START` 起算的冷启动窗内按单机节拍放行有效帧并连续编号交接初筛；单机初筛线程做 Mono8 转换、无字/边缘初筛与锚点相位位移去重（`src/frame_screening.py:FrameScreeningWorker._screen_frame` -> `src/text_recognizer.py:TextRecognizer._filter_frame_for_ocr` -> `src/ocr_pipeline/image_filters.py` / `displacement_filter.py:CycleDisplacementFilter.evaluate_frame`）。
2. **两阶段 DET、判向、REC 与终选**：首张及横移达标帧作为主力图优先入选，低响应及纵移超限帧按剩余名额均匀补齐，按采集顺序增强后送独立 OCR 子进程池（`MachineRuntime.run_ocr_pipeline` -> `src/ocr_pipeline/image_preprocess.py` / `ocr_worker_pool.py`）；后端执行一检 DET、文字组投票判向（`group_orientation.py`）、裁边摆正补边（`second_detection_image.py`）、二检 DET、同行碎框合并（`second_detection_box_merge.py`）与 REC（`ocr_engine.py` -> `backends/paddle_ocr_backend.py`）；`TextRecognizer.generate_final_text_and_images` 完成清洗、单图归列与全周期投票生成正式字、备用字与 OCR 复核原因。
3. **频率采集与结算**：`enabled` 模式校验 0～9 模板，跟踪期初基准、测量波浪与连续稳数；正常 `CLOSE` 依据入队快照结算，测量中或补读无新数时进入停拍起算短尾窗（默认 1200 ms），超时未稳转缺频率复核（`src/frequency_adapter.py`、`src/frequency_vision.py`、`MachineRuntime.begin_onsite_close` / `finish_frequency_tail`）。`capture_only` 仅取 `CLOSE` 表屏 ROI，`disabled` 跳过设备，两档均转缺频率复核。补读与收尾截图共用取帧单调时间，限于本轮 START 起采到的画面；在线停帧时截图留空并提示所属机台。
4. **证据保存与周期落库**：`MachineRuntime.try_finalize_cycle_result` / `store_cycle_result` -> `src/evidence_storage.py` 先落盘皮带原图与 `frequency/frequency.jpg`，再经写锁建/验当月库并幂等落库（`src/database.py:write_cycle_record` -> `src/repo/cycle_record_repo.py:ensure_month_database` / `insert_or_verify_record`）。写盘或写库最终失败时尝试回滚本轮新图，所有机台立即停止受理 START，保留 CLOSE 和在途保存，登记异常后停机。
5. **历史检索、复核与事后编辑**：桌面端 `desktop/src/views/HistoryView.vue` + `composables/useRecords.ts` -> `src/api/cycle_record_routes.py`（`/records`、`/records/{cycle_id}`、`/review`、`/frequency`）-> `src/service/cycle_record_service.py`（搜索词标准化、`find_backup_matches`、修订校验与未选图清理）-> `src/repo/cycle_record_repo.py`（`get_record_page`、`_build_text_condition`）。
6. **异常事件、三工位总览与相机调试**：异常事件走 `src/repo/abnormal_event_repo.py` -> `src/api/abnormal_event_routes.py` -> `desktop/src/views/AbnormalView.vue`；三工位总览走 `GET /api/v1/overview`（`CycleRecordService.get_overview_summary` -> `CycleRecordRepo.read_overview_records`，取前三台按本地完成时刻分桶并回查旧月库最新记录）-> `desktop/src/composables/useOverviewFeed.ts`（首份统计前按实时快照映射，区分重连基线与在线提交，今日待复核取当日全部机台）-> `OverviewView.vue`、`overviewTwinEngine.ts` 与 `lib/workshop/`（本地场景，现场运动与满箱取箱分别驱动）；调试工作台走 `src/api/camera_debug_routes.py` / `belt_camera_debug_routes.py` -> `src/debug/frequency_camera.py` / `belt_camera.py` / `belt_samples.py` -> `desktop/src/views/CameraDebugView.vue` + `composables/useBeltCameraDebug.ts` + `components/CameraPreviewCanvas.vue`。

**核心目录分工**：
- `src/runtime/`：总控、宿主锁与多机周期状态机（`system_runtime.py`、`runtime_host.py`、`machine_runtime.py`、`hardware_lock.py`），不含视觉算法或 SQL。
- `src/camera/`：海康 MVS 封装（`hikrobot_sdk.py`，macOS MVS 4.7 回退 `mvs_macos.py`）、正式采图与冷启动交接（`camera.py`）、频率 UVC 绑定（`uvc.py`）。
- `src/frame_screening.py` / `src/text_recognizer.py` / `src/ocr_pipeline/`：单机初筛线程与内存预算、增强交接、两阶段 DET/判向/REC 多进程池及投票终选。关闭周期调试报告且文字通过时，终选后仅正式字证据继续占用原图预算。文字复核或开启报告时，全量预算保留至周期回收。
- `src/frequency_adapter.py` / `src/frequency_vision.py`：Gates 508C 频率状态机与表屏视觉识别框架（0～9 模板待实拍接入）。
- `src/api/` / `src/service/` / `src/repo/` / `src/database.py`：FastAPI 路由（前缀 `/api/v1`）、业务校验与主库/月库 SQLite 读写及 `DATABASE_WRITE_LOCK`。
- `src/debug/`：周期诊断 HTML 报告（`diagnostics.enabled`）与频率/皮带双相机调试预览及无损连拍（`frequency_camera.py`、`belt_camera.py`、`belt_samples.py`）。
- `desktop/src/`：Tauri 前端页面（`views/`）、状态组合（`composables/`）、公共组件（`components/`）与工具（`lib/`）；`config/config.yaml` 存全局配置与新建/离线默认值（单机运行参数以主库 `machine` 表为准）。

## 2. 核心数据与术语

- **数据路径**（相对 `config.yaml` 目录）：主库 `../database/beltvision.sqlite3`；月库 `../database/cycles/YYYY-MM.sqlite3`；证据图 `../evidence/YYYY/MM/DD/<machine_id>/<cycle_id>/`（表屏 `frequency/frequency.jpg`）；调试样本 `../camera_debug/belt_samples/` 与 `frequency_samples/`；日志优先 `BELTVISION_LOG_DIRECTORY`（默认 `log/`，时序日志 `runtime/cycle-timing.log`）。
- **主库 `machine` 表**：`id`、`machine_name`、`camera_serial`、`frequency_meter_serial`、`enabled`（`0|1`）、`is_deleted`（`0|1`，未删除记录名称与两相机标识唯一）；单机参数 `roi_x/y/width/height`、`motion_roi_top/bottom`、`capture_fps`、`cold_start_duration_ms`（默认 1500，0 关闭）、`cold_start_interval_ms`（默认 50）、`frequency_roi_x/y/width/height`、`frequency_exposure`。
- **主库 `abnormal_events` 表**：`abnormal_event_id`、`machine_id`、`cycle_id`、`event_type`、`reason`、`detail`、`handling_status`（`pending|handled`）、`occurrence_count`、`create_time`、`last_occurred_time`。每次 IO 中断独立记录实际中止的周期。机台在中断前确认为低、恢复后确认为高，且本次没有中止周期时，单独登记可能漏采。单机故障拒收新一轮 START 时仍按待处理事件累计次数。
- **月库 `cycle_records` 表**（`CycleRecordRepo.TEXT_INDEX_SCHEMA_VERSION = 3`）：`cycle_id`（PK）、`machine_id`、`machine_name`、`start_time` / `finish_time`（UTC ISO）；`recognized_lines`、`backup_lines`（默认 `'[]'`）、`reviewed_lines`（`NULL` 未改 | `'[]'` 主动清空 | JSON 分类数组）；`final_frequency_hz`、`original_frequency_hz`、`reviewed_frequency_hz`（生成列）、`frequency_reviewed`（`0|1`）；`needs_review`（`0|1`）、`review_reason`、`reviewed_at`、`evidence_directory`、`frequency_image_path`、`retained_evidence_filenames`、`evidence_cleanup_pending`。
- **月库索引 `cycle_text_index` + `cycle_text_fts`**（FTS5 `trigram` 外部内容表）：`(cycle_id, text_category, text_value, text_source)`，`text_category` 取 `long|8|3|2|NULL`，`text_source` 取 `formal|backup`，触发器自动同步。
- **关键默认值**（`config/config.yaml`）：采集 `capture_qualified_frame_count: 24`、`capture_timeout_ms: 5000`、`Mono8`、曝光 `80 μs`、`Line1`、`camera_line_mode: null`、`min_shift_px: 100`、`min_response: 0.45`、条带 `[465, 580)`；初筛队列 `1024` 帧/机、全局内存 `4096 MiB`；OCR `worker_count: 3`、`image_batch_size: 8`、`recognition_batch_size: 1`、`final_text_min_confidence: 0.9`、`det_initial_group_min_width_px: 10`、`det_initial_group_min_height_px: 30`、`det_crop_margin_px: 40`；频率 `start_ignore_ms: 0`、`close_tail_window_ms: 1200`。
- **核心枚举**（`src/enums.py`）：
  - `CycleState`：`RUNNING | SAVING_RESULT | COMMITTED | FAILED`；`OCRState`：`WAITING | RUNNING | COMPLETED | FAILED | TIMED_OUT`；`FrequencyState`：`RUNNING | SUCCESS | FAILED | SKIPPED`。
  - `MachineOverallStatus`：`offline | online | fault`；`AbnormalHandlingStatus`：`pending | handled`；`ProgressStage`：`cycle_start | image_capture | frequency_collection | character_recognition | evidence_storage`；`ProgressStatus`：`running | success | failed`。
- **易混术语与文字规格**：
  - **一轮周期**：有效 `START` 到落库或故障结束，**不等于皮带转一圈**；停拍、现场结束、OCR 完成、落库是四个独立时刻。
  - **皮带四类文字组**：恒从左向右运动，全周期朝向统一（0° 或 180°）；0° 从左到右为 `>8位`、`8位`（`[0-9]{7}[A-Z]`，≤6 行且各异）、`3位`（`[0-9]{3}`）、`2位`（`[0-9]{2}`），纯 ASCII 字母数字无标点，180° 相反，首尾 `2位` 与 `>8位` 不同框。
  - **正式字 / 备用字 / 复核底线**：`>8/3/2位` 按“票数↓ → 置信度↓ → 文字↑”取第 1 名，`8位` 取前 6 名按编号升序；`>8位` 第 2～4 名与 `8位` 第 7～9 名（各 ≤3 条）存 `backup_lines`。OCR 在 `初筛无合格图片`、`无法确定文字方向`、`未识别出有效文字`、`缺少 8位` 时触发复核并存全部原图。首张有效图之后，采集窗内连续缺帧达到 1 秒与三个配置帧周期中的较大值，标 `相机采集中途断帧`；`缺少频率` 独立触发。OCR 通过时仅存正式字的皮带证据帧。

## 3. 决策与红线

- **DI 中断确认从首次失败请求发起时计时**，失败后的首份成功也要检查期限。串口连续读成功满去抖时间才恢复连接，各通道独立确认恢复基线，稳定低电平才解除等待复位。
- **单轮 OCR 5 秒 SLA 与初筛不可跳过**：严禁全量抓拍直通 OCR；RTX 5070 三机并发超时优先评估调大 `recognition_batch_size`（当前 `1`）。
- **严禁省略第二次 DET**：即使判向 0° 也须裁左右多余背景（留 40 px）、180° 摆正、上下补 200 px 齐 32 倍高度再二检，防多行粘连与同行碎框。
- **已放宽的 DET 阈值不可回缩**：保持 `det_initial_group_min_width_px = 10`（高 `30`）、`SECOND_DETECTION_MAX_HEIGHT_WIDTH_RATIO = 1.5`（防瘦窄 `11` 被跳过）、判向平票按组高差取最规整图，且排除无面积/非有限坐标框。
- **坚持 2D 连通域初筛，禁改 1D 梯度投影**：2D 高斯背景差 + 连通域几何（`宽 ≤ 1.3 × 高`）抗斜向反光；1D 列投影已在 `clean/` 证伪（误杀 29 帧）。
- **停机清理、设备锁与 MVS 进程级互斥**：排空后先中止 OCR 再释放资源，回收失败置 `cleanup_failed` 并保留设备锁。桌面退出时等待现场收尾和周期落库，结束 SSE 推送后才进入 HTTP 的 10 秒优雅关闭等待。MVS `Initialize/Finalize` 为进程级全局操作，正式监测启动/运行/停止/清理失败期间严禁调试枚举与预览；双调试预览共用 `RuntimeHost.command_lock`、跨进程 `HardwareOwnershipLock` 与租约，活动皮带预览刷新设备复用当前 SDK。
- **位移条带强校验与皮带单机参数原子写入**：横向位移过滤始终启用，强校验 `roi_height >= 32`、`roi_y <= motion_roi_top < motion_roi_bottom <= roi_y + roi_height`、`bottom - top >= 32`，严禁静默截断；调试页 ROI 与条带按硬件步进校验后同事务写机台，固定帧率须先通过当前硬件 ROI 读回校验，ROI 变更时同事务一并确认写入。
- **备用字失效严格以 `reviewed_lines` 为准**：只改/补频率时不提交 `reviewed_items`（保持 `reviewed_lines = NULL`，备用字继续有效）；人工改字或清空（`'[]'`）均令旧备用字立即失效。
- **历史查询统一包含匹配，禁恢复模糊/精确切换**：修改 `_build_text_condition` 须保留三条索引路径（`8/3/2` 输满走 `text_value = ?` 等值、≥3 字走 FTS5 `trigram` + `instr`、1～2 字走 `instr`）；勾选「包含备用字」仅正式字未满足项标 `备用字命中`。
- **历史页的月库故障边界**：列表按可读月份分页，`unavailable_months` 只列出封顶前实际读取失败的月份，机台选项合并可读月库。目标月库全不可读或周期号未找到且有漏查月份时返回 HTTP 503 并指明月份。目录枚举失败和月库版本冲突始终上抛。
- **总览的月库故障边界**：统计窗口及今日待复核所需月库读取失败即上抛；仅回查末条记录时，旧月库的文件、I/O 或锁故障会中止回查，未找到的机台末条记录留空。目录枚举、版本及 SQL 程序错误始终上抛。
- **数据库兼容与联动修改红线**：主库含旧周期表拒绝自动迁移；所有月库读写须经 `CycleRecordRepo.open_month_database` 验 `PRAGMA user_version == 3`（不兼容抛 `MonthSchemaError` / HTTP 409）；写库统一走 `DATABASE_WRITE_LOCK`。正式监测在连接设备前只检查已有当月库，快速完整性检查在写锁外执行，零行试写与回滚在写锁内完成。月库目录尚未创建时按空目录处理，枚举失败须上报。改 `cycle_records` 或筛选字段须同步核对 `CycleRecord`、序列化、幂等写入、FTS5 触发器、解码、路由及前端 `types.ts` / `useRecords.ts`。
- **海康 MVS SDK 硬限制**：返回码必做 `& 0xFFFFFFFF`；设帧率前开启并确认 `AcquisitionFrameRateEnable`（读回容差 `0.01%`）；申请 16 缓存节点；取流中禁改 `AcquisitionFrameRate`；冷启动抽帧仅在正式采集有效帧后执行，调试预览与连拍按原速收帧；`nLostPacket > 0` 或 Mono8 长度异常帧须拷贝前丢弃并严格 `FreeImageBuffer`；`camera_line_mode: null` 依赖 `Line1` 已处 `Strobe` 模式；硬件 ROI 原速连拍遇坏帧、帧号跳变或写盘队列满立即中止，保留连续前段并写原因。
