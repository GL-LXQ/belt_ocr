# BeltVision：多皮带机工业视觉监测、印字识别与张力频率追溯系统

- **技术栈**：后端 Python 3.12 / FastAPI / Pydantic v2 / SQLite（WAL + FTS5 `trigram`）/ `opencv-contrib-python 4.10.0.84` / pymodbus / 海康 MVS SDK；推理 PaddlePaddle `3.3.0`（Windows GPU / CUDA 12.9，macOS CPU）+ PaddleOCR `3.7.0`（`PP-OCRv6_medium_det/rec`）；桌面端 Vue 3.5 / TypeScript 5.9 / Element Plus 2.14 / Three.js 0.187 / Vite 7.3 / Tauri 2.12 / Vitest 3.2（锁文件版本）。
- **常用命令**：
  - 安装与启动：`uv sync --locked` ｜ `npm --prefix desktop ci` ｜ `.\start-desktop.cmd`（`BELTVISION_CONFIG_DIR` 指定含 config.yaml 的绝对目录）
  - 测试与构建：后端 `uv run --locked pytest`（真机验收设 `BELT_OCR_MVS_TEST=1` 跑 `tests/test_mvs_hardware_capture.py`）｜ 前端（`desktop/`）`npm run test` / `typecheck` / `build` / `tauri:build`
  - 离线调试：位移 `python ocr_debug/debug_displacement_filter.py --input <目录>` ｜ OCR `python ocr_debug/debug_ocr_image.py --input <目录> --input-is-roi` ｜ 模拟 `python scripts/simulate_cycle.py normal`（需本地 `statistics/imgs/` 样本，`review` 场景读 `statistics/test_images_without_results/`）

## 1. 系统逻辑与代码地图

**整体运行逻辑**：
> 工控机同时管理多台皮带机，每机独立绑定海康工业相机、Modbus DI 启停通道和 Gates 508C 表屏 UVC 摄像头。
> Modbus DI 去抖上升沿触发 `START` 后分配独立 `cycle_id`，并行执行“海康硬裁抓拍 → 冷启动节拍抽帧 → 实时初筛（无字/边缘/位移去重，达到主力图目标、取流就绪满 5 秒或 `CLOSE` 停拍）→ 图像增强与独立 OCR 进程池（两阶段 DET/判向/REC/归列投票）”和“频率表屏采集”。
> 单机运行时按入队序号判定启停先后，带周期号的 `CLOSE` 只对匹配周期停拍。海康以本轮 `CLOSE` 入队时刻为取帧截止，保留此前已发起读取的尾帧。现场结束且停拍、OCR、频率均收尾后，先落盘证据原图，再按本地完成月份写入 SQLite 分库并由触发器同步 FTS5 索引。OCR 需复核或缺少频率的周期标待复核。有效采图收尾时，采集中途断帧异步记入主库异常事件，机台保持在线并继续处理本轮。
> 桌面端提供三工位 3D 总览、跨月历史检索（含备用字）与人工复核编辑、异常事件排查，以及频率/皮带双相机调试工作台。

**核心流程与对应入口**：
1. **周期启动与边拍边筛**：DI 上升沿触发 `src/runtime/machine_runtime.py:MachineRuntime.handle_machine_start`（IO 监听与重连在 `src/runtime/system_runtime.py:listen_io`）；海康相机连接预检与每轮复核帧率（`src/camera/hikrobot_sdk.py:prepare_capture_fps`、`src/camera/camera.py:CaptureTask.run_capture`），在 `START` 起算的冷启动窗内按单机节拍放行有效帧并连续编号交接初筛；单机初筛线程做 Mono8 转换、无字/边缘初筛与锚点相位位移去重（`src/frame_screening.py:FrameScreeningWorker._screen_frame` -> `src/text_recognizer.py:TextRecognizer._filter_frame_for_ocr` -> `src/ocr_pipeline/image_filters.py` / `displacement_filter.py:CycleDisplacementFilter.evaluate_frame`）。
2. **两阶段 DET、判向、REC 与终选**：首张通过无字与边缘初筛的帧及横移达标帧作为主力图优先入选，低响应及纵移超限帧更新位移基准，作为备用帧按剩余名额均匀补齐，入选帧按采集顺序做白顶帽、去横线、双边滤波（默认启用项）后送独立 OCR 子进程池（`MachineRuntime.run_ocr_pipeline` -> `src/ocr_pipeline/image_preprocess.py` / `ocr_worker_pool.py`）；后端执行一检 DET、文字组投票判向（`group_orientation.py`）、裁边摆正补边（`second_detection_image.py`）、二检 DET、黑缝上下拆框（`second_detection_box_split.py`）、同行碎框合并（`second_detection_box_merge.py`）、高宽比过滤与 REC（`ocr_engine.py` -> `backends/paddle_ocr_backend.py`）；`TextRecognizer.generate_final_text_and_images` 完成清洗、单图归列与全周期投票生成正式字、备用字与 OCR 复核原因。
3. **频率采集与结算**：`enabled` 模式校验 0～9 模板，跟踪期初基准、测量波浪与连续稳数。正常 `CLOSE` 依据入队快照结算，已有稳数且没有新测量时取最后一次确认值。无稳数时仅从本轮非波浪快照补读与有效基准不同的读数。在本轮快照非黑屏、已过忽略期且无需等待上轮波浪时，正在测量或仍无读数才进入短尾窗，从正常 `CLOSE` 的采集截止时刻起算，默认 1200 ms。尾窗超时或被截断时，本轮无新稳数则留空，早先读数保留在明细中（`src/frequency_adapter.py`、`src/frequency_vision.py`、`MachineRuntime.begin_onsite_close` / `finish_frequency_tail`）。`capture_only` 持续取流，在正常 `CLOSE` 保存可用的表屏 ROI，`disabled` 跳过设备，两档均转缺频率复核。补读与收尾截图共用取帧单调时间，限于本轮 START 起采到的画面；在线停帧时截图留空并提示所属机台。
4. **证据保存与周期落库**：`MachineRuntime.try_finalize_cycle_result` / `store_cycle_result` -> `src/evidence_storage.py` 先落盘皮带原图（默认 JPG，可配 BMP）及可用的表屏截图 `frequency/frequency.jpg`，再经写锁建/验当月库并幂等落库（`src/database.py:write_cycle_record` -> `src/repo/cycle_record_repo.py:ensure_month_database` / `insert_or_verify_record`）。写盘或写库最终失败时仅尝试清理本次新建的图片与空目录，所有机台立即停止受理 START，保留 CLOSE 和在途保存，登记异常后停机。图片编码错误单独按本轮失败处理。
5. **历史检索、复核与事后编辑**：桌面端 `desktop/src/views/HistoryView.vue` + `composables/useRecords.ts` -> `src/api/cycle_record_routes.py`（列表与详情、`POST /records/{cycle_id}/review`、`PUT /records/{cycle_id}` 或其 `/frequency` 子路径）-> `src/service/cycle_record_service.py`（搜索词标准化、`find_backup_matches`、修订校验与未选图清理）-> `src/repo/cycle_record_repo.py`（`get_record_page`、`_build_text_condition`）。待复核记录先提交人工结果与留图清单，再清理未选皮带图，失败可按清单重试。正常或已复核记录允许事后编辑文字和频率，保留复核时间与证据。
   - 记录状态分为正常（`needs_review = 0`）、待复核（`needs_review = 1 AND reviewed_at IS NULL`）和已复核（`needs_review = 1 AND reviewed_at IS NOT NULL`）。历史筛选、总览的落库记录状态与今日待复核数、当日记录汇总使用同一判定口径。
   - 历史页手动重扫经 `POST /api/v1/rescan/start` 或 `/rescan/stop` → `RuntimeHost` → `CycleRescanService`。严格读取近 30 天的待复核月库，只处理有 OCR 复核原因且 `reviewed_lines IS NULL` 的周期。单个 OCR 子进程按 `image_batch_size` 单遍处理全部原图，每帧只读一次并完成 0° 和 180° 一检。一检各方向独立筛图。没有通过宽高筛选的文字组，或任一有效组在扩充裁剪边距前满足 `x_min < edge_width` 或 `x_max > width - edge_width`，该方向整帧跳过二检和 REC。`width` 取当前增强图宽度，`edge_width` 复用在线边缘宽度规则 `max(4, round(width * 0.03))`。每批以 `ocr_result_timeout_ms` 为硬期限，覆盖读图、传输和双向推理，最后一批同时覆盖整轮终选。周期级比较合法 8 位、类别数、有效票数和平均置信度。严格胜出且 OCR 通过才条件写入 `reviewed_lines`，频率齐备时同时写入 `reviewed_at`。双向均无有效识别结果时继续待人工复核。保留采集原值、原复核原因和全部原图。人工复核校验读取基线，重扫写回版本只刷新历史和总览统计。
6. **异常事件、三工位总览与相机调试**
   - 异常事件走 `src/repo/abnormal_event_repo.py` -> `src/api/abnormal_event_routes.py` -> `desktop/src/views/AbnormalView.vue`，支持按机台、周期和发生日期筛选、查看日志上下文与标记处理。
   - 三工位总览走 `GET /api/v1/overview`（`CycleRecordService.get_overview_summary` -> `CycleRecordRepo.read_overview_records`，按数字 ID 升序取前三台未删除机台，含停用机。今日按本地完成小时分桶，周/月按自然日分桶，环比取上期同进度）-> `desktop/src/composables/useOverviewFeed.ts`（沿用 `useRuntime.ts` 的 `/state` 基线与 `/events` SSE 快照，可见且激活时每 45 秒校准统计）-> `OverviewView.vue`、`overviewTwinEngine.ts` 与 `lib/workshop/`。滚带跟随未关闭的现场周期，在线入库驱动抛带，双 AGV 认领满箱。默认 HIGH、60 FPS 上限、3 条满箱。独立车间预览位于 `docs/factory-agv-preview.html`。
   - 调试工作台走 `src/api/camera_debug_routes.py` / `belt_camera_debug_routes.py` -> `src/debug/frequency_camera.py` / `belt_camera.py` / `belt_samples.py` -> `desktop/src/views/CameraDebugView.vue` + `composables/useBeltCameraDebug.ts` + `components/CameraPreviewCanvas.vue`。

**核心目录分工**：
- `src/runtime/`：总控、宿主锁与多机周期状态机（`system_runtime.py`、`runtime_host.py`、`machine_runtime.py`、`hardware_lock.py`），不含视觉算法或 SQL。
- `src/camera/`：海康 MVS 封装（`hikrobot_sdk.py`，macOS MVS 4.7 回退 `mvs_macos.py`）、正式采图与冷启动交接（`camera.py`）、频率 UVC 绑定（`uvc.py`）。
- `src/frame_screening.py` / `src/text_recognizer.py` / `src/ocr_pipeline/`：单机初筛线程与内存预算、增强交接、两阶段 DET/判向/REC 多进程池及投票终选。关闭周期调试报告时，OCR 完成后立即归还留存证据以外的原图预算。开启报告时，报告使用本轮交给初筛的全部原图和逐帧初筛明细，全量预算保留至周期回收。
- `src/frequency_adapter.py` / `src/frequency_vision.py`：Gates 508C 频率状态机与表屏视觉识别框架（0～9 模板待实拍接入）。
- `src/api/` / `src/service/` / `src/repo/` / `src/database.py`：FastAPI 路由（前缀 `/api/v1`）、业务校验与主库/月库 SQLite 读写及 `DATABASE_WRITE_LOCK`。
- `src/debug/`：周期诊断 HTML 报告（默认关闭，开启时保留最近 20 轮；帧级暗房按无/初筛/一检/二检/拆框/合框/REC 展示 7 个独立图层，快捷键 1～7）与双相机调试。频率预览从新画面抽取 PNG，最多 20 张/秒、30 秒或 600 张。皮带 Mono8 PNG 连拍最多 5 秒或 600 张，全幅最多约 20 张/秒，硬件 ROI 按原速保存。
- `desktop/src/`：Tauri 前端页面（`views/`）、状态组合（`composables/`）、公共组件（`components/`）与工具（`lib/`）；`config/config.yaml` 存全局配置与新建/离线默认值（单机运行参数以主库 `machine` 表为准）。

## 2. 核心数据与术语

- **数据路径**（相对 `config.yaml` 目录）：主库 `../database/beltvision.sqlite3`；月库 `../database/cycles/YYYY-MM.sqlite3`；证据图 `../evidence/YYYY/MM/DD/<machine_id>/<cycle_id>/`（表屏 `frequency/frequency.jpg`）；调试样本在 `../camera_debug/` 下的 `belt_samples/` 与 `frequency_samples/`。日志目录由桌面启动方传入，显式配置目录用其 `log/`，普通开发版用仓库 `log/`，安装版默认用系统应用日志目录。独立后端优先取 `BELTVISION_LOG_DIRECTORY`，时序日志位于日志目录下的 `runtime/cycle-timing.log`。
- **主库 `machine` 表**：`id`、`machine_name`、`camera_serial`、`frequency_meter_serial`、`enabled`（`0|1`）、`is_deleted`（`0|1`，未删除记录名称、两相机标识及非空 DI 通道分别唯一）；`created_at`、`updated_at`、`remark`。“机器管理”维护 `di_channel`（0～1999，旧库补列留空）。单机参数 `roi_x/y/width/height`、`motion_roi_top/bottom`、`capture_fps`（库中可空，启用机台启动监测前须配置）、`cold_start_duration_ms`（默认 1500，0 关闭）、`cold_start_interval_ms`（默认 50）、`frequency_roi_x/y/width/height`、`frequency_exposure`。
- **主库 `abnormal_events` 表**：`abnormal_event_id`、`machine_id`、`cycle_id`、`event_type`、`event_id`、`reason`、`detail`、`traceback_text`、`frequency_meter_serial`、`frequency_value_hz`、`capacity`、`occupied`、`handling_status`（`pending|handled`）、`occurrence_count`、`create_time`、`update_time`、`last_occurred_time`。每次 IO 中断独立记录实际中止的周期。机台在中断前确认为低、恢复后确认为高，且本次没有中止周期时，单独登记可能漏采。单机故障拒收新一轮 START 时仍按待处理事件累计次数。
- **月库 `cycle_records` 表**（`CycleRecordRepo.TEXT_INDEX_SCHEMA_VERSION = 3`）。主键为 `cycle_id`，机台为 `machine_id`、`machine_name`，`start_time` / `finish_time` 用 UTC ISO。文字字段为 `recognized_lines`、`backup_lines`（默认 `'[]'`）、`reviewed_lines`（`NULL` 未改，`'[]'` 主动清空，其余为 JSON 分类数组）。频率字段为 `final_frequency_hz`、`original_frequency_hz`、`reviewed_frequency_hz`（生成列，仅在 `frequency_reviewed` 为真时取最终值）、`frequency_reviewed`（`0|1`）、`measurement_frequencies`（本轮测量明细）。复核和证据字段为 `needs_review`（`0|1`）、`review_reason`、`reviewed_at`、`evidence_directory`、`frequency_image_path`、`retained_evidence_filenames`、`evidence_cleanup_pending`、`evidence_cleanup_failed_count`。
- **月库索引 `cycle_text_index` + `cycle_text_fts`**（FTS5 `trigram`）：普通表 `cycle_text_index` 保存 `id, cycle_id, text_category, text_value, text_source`，FTS 以其为外部内容表，以 `id` 对应 rowid、索引 `text_value`，`text_category` 取 `long|8|3|2|NULL`，`text_source` 取 `formal|backup`，同周期同类别的相同文字去重，触发器同步维护索引。
- **关键默认值**（`config/config.yaml`）：采集 `capture_qualified_frame_count: 32`、`capture_timeout_ms: 5000`、`Mono8`、曝光 `80 μs`、`Line1`、`camera_line_mode: null`、`min_shift_px: 100`、`min_response: 0.45`、条带 `[465, 580)`；初筛队列 `1024` 帧/机、全局内存 `4096 MiB`；OCR `worker_count: 3`、`image_batch_size: 8`、`recognition_batch_size: 1`、`final_text_min_confidence: 0.9`、`det_initial_group_min_width_px: 10`、`det_initial_group_min_height_px: 30`、`det_crop_margin_px: 40`；二检拆框 `second_det_box_split`（默认开启，`min_split_box_height: 24`、`max_skew_angle: 6.0`、`valley_ratio: 0.25`、`min_gap_height: 3`、`min_line_height: 11`、`min_height_ratio: 0.68`，内部 `min_contrast: 15.0`）与左右合并 `second_det_box_merge`（默认开启，横向重叠上限 `0.35`）开关独立。
  - 单机新建默认皮带 ROI 为 `(0,436,1280,192)`，频率 ROI 为 `(0,0,640,480)`、手动曝光 −6。频率默认 `capture_only`，请求 1920×1080、每秒取样 10 次，识别范围 0.01～10000 Hz，`start_ignore_ms: 0`、`close_tail_window_ms: 1200`。
  - DI 默认 COM8、115200、轮询 50 ms、去抖 150 ms，中断确认和重连间隔各 1000 ms。每机最多 8 个在途周期，等现场关闭上限 60 秒，停止监测排空超时 30 秒。
- **核心枚举**（`src/enums.py`）：
  - `CycleState`：`RUNNING | SAVING_RESULT | COMMITTED | FAILED`；`OCRState`：`WAITING | RUNNING | COMPLETED | FAILED | TIMED_OUT`；`FrequencyState`：`RUNNING | SUCCESS | FAILED | SKIPPED`。
  - `MachineOverallStatus`：`offline | online | fault`；`AbnormalHandlingStatus`：`pending | handled`；`ProgressStage`：`cycle_start | image_capture | frequency_collection | character_recognition | evidence_storage`；`ProgressStatus`：`running | success | failed`。
- **易混术语与文字规格**：
  - **一轮周期**：有效 `START` 到落库或故障结束，**不等于皮带转一圈**；停拍、现场结束、OCR 完成、落库是四个独立时刻。
  - **皮带四类文字组**：恒从左向右运动，全周期朝向统一（0° 或 180°）；0° 从左到右为 `>8位`、`8位`（`[0-9]{7}[A-Z]`，≤6 行且各异）、`3位`（`[0-9]{3}`）、`2位`（`[0-9]{2}`），纯 ASCII 字母数字无标点，180° 相反，首尾 `2位` 与 `>8位` 不同框。
  - **正式字 / 备用字 / 复核底线**：`>8/3/2位` 按“票数↓ → 置信度↓ → 文字↑”取第 1 名，`8位` 取前 6 名按编号升序；`>8位` 第 2～4 名与 `8位` 第 7～9 名（各 ≤3 条）存 `backup_lines`。无原图或 OCR 执行失败、超时的周期按故障结束。OCR 通过时仅存正式字的去重皮带证据帧。`缺少频率` 独立触发复核，表屏截图按频率结算规则保存。
  - **OCR 复核证据**：`初筛无合格图片`、`无法确定文字方向`、`未识别出有效文字`、`缺少 8位` 均保留首张有效帧起至 3 秒边界内交给初筛的全部周期帧，以及本轮送入 DET 的帧，并按采集顺序去重。
  - **相机采集中途断帧**：首张有效帧后，采集窗内连续缺帧达到 1 秒与三个配置帧周期中的较大值时，异步记录主库 `abnormal_events`。冷启动主动跳过的有效帧参与计时。有效采图完成时记录最长间隔、阈值、目标帧率和收帧统计。

## 3. 决策与红线

- **DI 启动首读只建立基线**。正式监测从启用机台的主库快照取通道，连接设备前检查串口、通道完整性、唯一性与起始地址加通道索引的上限 65535。首读覆盖全部启用通道后按去抖边沿启停。中断确认从首次失败请求发起时计时，失败后的首份成功也要检查期限。串口连续读成功满去抖时间才恢复连接，各通道独立确认恢复基线，稳定低电平才解除等待复位。
- **单轮 OCR 的现场验收目标为 5 秒**，配置中的 OCR 结果等待超时 `ocr_result_timeout_ms` 为 30000 ms，采集安全超时为 5000 ms。采集先做初筛，入选帧才送 OCR。RTX 5070 三机并发超时优先评估调大 `recognition_batch_size`（当前 `1`）。
- **严禁省略第二次 DET**：两种朝向都按组裁左右背景（默认留 40 px），180° 图额外旋转摆正。有一检框时在文字上下各留 200 px 背景，裁补至 32 的倍数高度后再二检。
- **DET 尺寸筛选与判向**：初步组最小宽度保持 10 px、高度 30 px。二检框高宽比上限由 `ocr.second_det_max_height_width_ratio` 控制，仓库配置为 1.2，缺省为 1.5；现场调低时需核对瘦窄短码 `11`。以首尾唯一最宽组判向，优先三组图投票，无合格三组图时才用宽度比 ≥1.5 的两组图。平票先按组高差择图，且排除无面积/非有限坐标框。
- **二检后处理顺序与黑缝拆框边界**：二检框严格按「黑缝上下拆框 → 左右碎框合并 → 高宽比过滤」执行，先拆后合避免单侧粘连触发左右合并唯一搭档拒合，且在高宽比过滤前救回粘连短码；拆框采用「P95-P5 对比度校验 → 去背景与 `(13, 21)` 局部自适应二值化 → 搜角仅算方差分、选定角度后找行 → 白点占比邻域阈值与 `≥ 3 px` 连续暗排切缝 → 候选跨度中位数标尺配旋转有效行宽（`full_rows`）滤残字」，窄框（20～44 px）仅 0° 未切开时补搜微角；子框在局部摆正坐标内限位上下留边、横向取有效列并集，逆变换后限制在原框外接矩形与画幅交集内防邻行像素串入 REC，切不开安全退回原框。
- **坚持 2D 连通域初筛，禁改 1D 梯度投影**：2D 高斯背景差 + 连通域几何（`宽 ≤ 1.3 × 高`）抗斜向反光；1D 列投影已在 `clean/` 证伪（误杀 29 帧）。
- **停机清理、设备锁与 MVS 进程级互斥**：排空后先中止 OCR 再释放资源，回收失败置 `cleanup_failed` 并保留设备锁。手动重扫与正式监测、配置写入及相机预览互斥，须确认专属子进程退出后才解锁。桌面退出时等待现场收尾、周期落库和重扫回收，结束 SSE 推送后才进入 HTTP 的 10 秒优雅关闭等待。MVS `Initialize/Finalize` 为进程级全局操作，正式监测启动、运行、停止清理或清理失败时禁止海康调试枚举及两类相机预览。UVC 设备列表可独立枚举。两类预览通过 `RuntimeHost.command_lock`、跨进程 `HardwareOwnershipLock` 和会话租约互斥，切换前释放旧预览，连拍中禁止切换。活动皮带预览刷新设备复用当前 SDK。
- **位移条带强校验与皮带单机参数原子写入**：横向位移过滤始终启用，强校验 `roi_height >= 32`、`roi_y <= motion_roi_top < motion_roi_bottom <= roi_y + roi_height`、`bottom - top >= 32`，严禁静默截断；调试页按设备范围与步进校验硬件 ROI，按 ROI 范围和最小高度校验软件条带，两者同事务写机台，可单存 ROI 与条带。写固定帧率须先在相同硬件 ROI 下通过读回校验，机台已存 ROI 与实测范围不同时，需确认后将范围与帧率同事务写入。
- **备用字失效严格以 `reviewed_lines` 为准**：只改/补频率时省略 `reviewed_items`，保留已有 `reviewed_lines`。该字段为 NULL 时备用字有效。人工改字、清空（`'[]'`）及重扫写回复核文字均令原 OCR 备用字退出检索。
- **历史查询统一包含匹配，禁恢复模糊/精确切换**：修改 `_build_text_condition` 须保留三条索引路径（`8/3/2` 输满走 `text_value = ?` 等值、≥3 字走 FTS5 `trigram` + `instr`、1～2 字走 `instr`）；勾选「包含备用字」仅正式字未满足项标 `备用字命中`。
- **历史页的月库故障边界**：列表按完成时间、周期号倒序在可读月份分页，最多展示前 10000 条，`unavailable_months` 只列出封顶前实际读取失败的月份，机台选项合并可读月库。目标月库全不可读或周期号未找到且有漏查月份时返回 HTTP 503 并指明月份。目录枚举失败、月库版本冲突，以及 SQLite 接口、编程和完整性异常均上抛。独立的当日汇总接口读取目标月库失败也会上抛。
- **总览的月库故障边界**：统计窗口及今日待复核所需月库读取失败即上抛；仅回查末条记录时，旧月库的文件、I/O、锁或已识别的 WAL 读取故障会告警并中止回查。保留已查实的统计和末条记录，未找到的机台留空。目录枚举、版本及 SQL 程序错误始终上抛。
- **工位映射与统计有效期**。首份统计未到或失败时，按快照中的数字 ID 升序映射前三台机台，在线状态、滚带、OCR、频率和故障入口仍可用。两份数据均为空时显示三个未配置工位。服务端返回 `summary.slots` 后以它为准，后续刷新失败保留该映射和末条记录并显示读取错误。切期未就绪或读取失败时，数量与占比同显 `—`，进度条归零。趋势图与对比图按最大刻度文本宽度留边，绘制与悬停命中共用该边距。
- **总览实时与历史口径**。首份快照、重连、订阅首帧和页面恢复时只同步已有周期。实时新入库按周期去重，映射未就绪时先排队，确认属于三个工位后逐笔播放。黑晶屏在识别中压暗旧字，成功时更新，失败、无字或人工清空时显示 `—`。展示月库记录时，最终频率为空且仍待复核才显示「缺频」。已人工复核留空、正常记录事后编辑清空都显示 `—`，与是否命中周期缓存无关。本轮失败时诊断卡仍展示该轮，前一轮的待复核标记不继承。全局「今日待复核」计当日全部机台，入口跳到 `/history?review_status=pending`，查全部日期。
- **WebGL 降级与交互**。页面未激活或隐藏时暂停渲染和统计轮询。初始化不可用时显示静态工位卡，上下文丢失时先释放旧引擎再切到静态卡。降级或关闭标注会终止频率滚转并显示结算值。「3D 控制 → 重新加载 3D 视图」按需重建，沿用当前工位、画质、帧率上限、满箱阈值、AGV 暂停、标注、巡屏与相机选择。重建失败时保持静态，按需再试。点击画布空白回全景。可见模态弹窗隔离总览快捷键，面板控件内 Esc 可收起面板，浏览器可识别的已展开原生下拉框优先收起选项。
- **3D 总览清晰度与无损 GPU 红线**：阴影贴图按需重绘（`shadowMap.autoUpdate = false`，首帧、滑台、抛带、AGV、料箱等投影物体变化或切换画质时重绘），零透明扫光网格关 `visible`，环境指示灯实例色按 20 Hz 节流上传，静止帧跳过重复 DOM/平线 SVG 写入；悬浮标注保持 1:1 整像素 `left/top` 居中，禁加 `will-change: transform`、`scale()` 或 `translateX(-50%)`；黑晶屏按 4 级 POT 分辨率分别栅格化文字，并在内容变化时上传自定义 Canvas Mipmap（`2048×256`～`256×32`、`LinearMipmapNearestFilter`、`toneMapped: false`），皮带喷码用 `2048×256` POT，各向异性按设备能力封顶 16；HIGH 的 DPR 上限为 2，阴影贴图为 2048²。
- **数据库兼容与联动修改红线**。新主库的 `user_version` 为 0，含旧周期表时拒绝自动迁移。新月库在临时目录建表后发布。已有月库读写经 `CycleRecordRepo.open_month_database` 验 `PRAGMA user_version == 3`（不兼容抛 `MonthSchemaError` / HTTP 409）。写库统一走 `DATABASE_WRITE_LOCK`。正式监测在连接设备前只检查已有当月库，快速完整性检查在写锁外执行，零行试写与回滚在写锁内完成。月库目录尚未创建时按空目录处理，枚举失败须上报。改 `cycle_records` 或筛选字段须同步核对 `CycleRecord`、序列化、幂等写入、FTS5 触发器、解码、路由及前端 `types.ts` / `useRecords.ts`。
- **海康 MVS SDK 硬限制**：返回码必做 `& 0xFFFFFFFF`；设帧率前开启并确认 `AcquisitionFrameRateEnable`，再校验 `AcquisitionFrameRate` 设定值（读回容差 `0.01%`）；申请 16 个缓存节点，绑定缺少接口或设备明确不支持时告警并沿用 SDK 默认值；取流中禁改 `AcquisitionFrameRate`；冷启动抽帧仅在正式采集有效帧后执行，调试预览与连拍按原速收帧；`nLostPacket > 0` 或 Mono8 长度异常帧须拷贝前丢弃并严格 `FreeImageBuffer`；`camera_line_mode: null` 依赖 `Line1` 已处 `Strobe` 模式；硬件 ROI 原速连拍遇坏帧、帧号跳变或写盘队列满立即中止，保留连续前段并写原因。
