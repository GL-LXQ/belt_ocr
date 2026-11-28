# BeltVision：多皮带机工业视觉监测、印字识别与张力频率追溯系统

- **技术栈**：
  - 后端：Python 3.12 / FastAPI / Uvicorn / Pydantic v2 / SQLite（WAL + FTS5 `trigram`）/ OpenCV `4.10.0.84` / pymodbus / 海康 MVS SDK
  - 推理：PaddlePaddle `3.3.0`（Win GPU CUDA 12.9，RTX 5070 验证）+ PaddleOCR `>=3.7`（`PP-OCRv6_medium_det` / `PP-OCRv6_medium_rec`）
  - 桌面端：Vue 3.5 / TypeScript 5.9 / Element Plus 2.14 / Vite 7.1 / Tauri 2.8 / Vitest 3.2
- **常用命令**：
  - 安装与启动：`uv sync --locked` ｜ `npm.cmd --prefix desktop ci` ｜ `.\start-desktop.cmd`（`BELTVISION_CONFIG_DIR` 可指定含 `config.yaml` 的绝对目录）
  - 离线演示导入：`uv run --locked python scripts/import_demo_data.py`，按导入时的本地日历生成跨月记录、证据和可定位的异常日志。
  - 后端测试：`uv run --locked pytest`（无 `uv` 沙箱用 `.venv/bin/python -m pytest`）
  - 海康真机并发验收：设 `$env:BELT_OCR_MVS_TEST = "1"` 后执行 `uv run --locked python -m pytest -q -s tests/test_mvs_hardware_capture.py`
  - 前端检查与构建（`desktop/` 下）：测试 `npm run test` ｜ 类型检查 `npm run typecheck` ｜ 构建 `npm run build` ｜ 打包 `npm run tauri:build`
  - 离线调试：位移 `python ocr_debug/debug_displacement_filter.py` ｜ 逐图 OCR `python ocr_debug/debug_ocr_image.py --input <目录> --input-is-roi` ｜ 周期模拟 `python scripts/simulate_cycle.py`

## 1. 系统逻辑与代码地图

**整体运行逻辑**：
> 一台工控机同时管理多台皮带机，每台机器独立绑定海康工业相机、Modbus DI 启停通道和 Gates 508C 表屏 UVC 摄像头。
> 现场 Modbus DI 去抖上升沿触发 `START` 后，系统为本轮分配独立 `cycle_id`，并行启动“皮带拍照 + 实时初筛”和“频率表屏采集”两条分支。
> 相机按单机 ROI 和固定帧率连续抓拍，后台初筛线程实时过滤无字帧、边缘踩线帧与低位移重复帧，满 24 张合格帧（或超 5 秒或收到 `CLOSE`）即停拍。
> 合格帧经图像增强后送入独立 OCR 子进程池，执行“一检判向 → 裁剪摆正补边 → 二检碎框合并 → REC 识别 → 归列投票终选”，产出正式文字与备用检索文字。
> 频率分支按 `frequency.mode` 识别读数、只留 `CLOSE` 表屏截图或跳过设备。收到 `CLOSE` 并完成停拍、OCR 和频率收尾后先落盘证据原图，再写入当月 SQLite 分库并由触发器同步 FTS5 索引。
> 仅未识别出 8 位编号、全空、无合格图、判向失败或缺少频率的周期会标为待复核；操作员在桌面端按任意文字片段（含可选备用字）跨月检索记录、查原图或修订复核。
> 相机、IO、OCR 或周期超时等执行故障会写入主库异常表，持续性设备故障在未处理前按同因累计次数供排查。

**核心流程与对应入口**：
1. **周期启动与边拍边筛**：
   - Modbus DI 去抖上升沿触发 `MachineRuntime.handle_machine_start`。`SystemRuntime.listen_io` 统一处理 IO 中断确认与重连节奏。中断确认后释放串口，恢复首读重建基线。
   - 海康相机按单机 ROI 和曝光完成连接后预检固定帧率，取流前每轮复核。运行中参数拒绝产生机台告警，复位后可重试。采集时丢弃丢包或长度异常帧（`src/camera/hikrobot_sdk.py:prepare_capture_fps`、`src/camera/camera.py:CaptureTask.run_capture`）。
   - 单机初筛线程实时做 Mono8 转换、无字/边缘初筛与锚点相位位移去重（`src/frame_screening.py:FrameScreeningWorker._screen_frame` -> `src/text_recognizer.py:TextRecognizer._filter_frame_for_ocr` -> `src/ocr_pipeline/image_filters.py` / `displacement_filter.py:CycleDisplacementFilter.evaluate_frame`）。
   - 凑满 `capture_qualified_frame_count`（默认 24）、达到 `capture_timeout_ms`（默认 5000 ms）或收到 `CLOSE` 时停拍。
2. **两阶段 DET、判向、REC 与文字终选**：
   - 停拍且初筛收尾后将合格帧增强并提交独立 OCR 子进程池（`MachineRuntime.run_ocr_pipeline` -> `TextRecognizer.recognize_qualified_frames_async` -> `src/ocr_pipeline/image_preprocess.py:ImagePreprocessor` / `ocr_worker_pool.py`）。
   - 推理后端执行一检 DET、文字组投票判向（`group_orientation.py:determine_group_orientation`）、横向裁剪/180° 旋转/上下补 200 px 齐 32 倍（`second_detection_image.py`）、二检 DET、同行碎框合并（`second_detection_box_merge.py`）与高宽比过滤及 REC（`src/ocr_pipeline/ocr_engine.py:process_preprocessed_cycle` -> `src/ocr_pipeline/backends/paddle_ocr_backend.py:PaddleOCRBackend.predict_cycle`）。
   - 终选完成单行字符白名单清洗、单图横向重叠归列、全周期计票生成正式字与备用字，并判定 OCR 复核原因（`TextRecognizer.generate_final_text_and_images`）。
3. **频率采集与结算**：
   - `enabled` 为默认模式。启动校验 0～9 模板，周期内跟踪期初基准、测量波浪与连续一致读数。正常 `CLOSE` 依据入队快照结算，正在测量或当场补读后仍无读数时可进入从停拍起算的短尾窗（默认最多 1200 ms）。尾窗超时或截断且无新稳数时转缺频率复核，保留收尾截图和历史测量明细（`src/frequency_adapter.py`、`src/frequency_vision.py`、`MachineRuntime.begin_onsite_close` / `finish_frequency_tail`）。
   - `capture_only` 共用正式 UVC 校验和设备故障处理，仅保留 `CLOSE` 到达时的表屏 ROI。`disabled` 跳过模板、频率设备、快照及频率进度。两档均跳过基准和短尾窗，沿用 `缺少频率` 复核规则。
4. **证据保存与周期落库**：
   - 停拍、OCR 完成且频率收尾后，汇总复核原因并选择留存图片（`MachineRuntime.try_finalize_cycle_result`）。
   - 先落盘皮带原图与表屏截图 `frequency/frequency.jpg`；皮带或表屏图片编码失败仅结束本轮，不中断其他机台（`MachineRuntime.store_cycle_result`、`src/evidence_storage.py`）。
   - 经写锁建/验当月库并幂等写入记录，由触发器同步 `cycle_text_index` 与 `cycle_text_fts`；首次发布月库遇短暂 `PermissionError` 有限重试并允许空临时目录延后清理，月库版本冲突或写入/发布失败均回滚本轮新图、按机台和周期单次记异常后触发停机保护（`src/database.py:Database.write_cycle_record` -> `src/repo/cycle_record_repo.py:ensure_month_database` / `insert_or_verify_record`）。
5. **历史检索、人工复核与事后编辑**：
   - 桌面端提交跨月筛选条件（文字、位数、追加条件、日期、机台、复核状态、「包含备用字」）（`desktop/src/views/HistoryView.vue`、`desktop/src/composables/useRecords.ts`、`desktop/src/components/RecordFilters.vue`）。
   - 接口层受理查询、复核和事后编辑（`src/api/cycle_record_routes.py`：`GET /api/v1/records`、`GET /records/{cycle_id}`、`POST /records/{cycle_id}/review`、`PUT /records/{cycle_id}`、`PUT /records/{cycle_id}/frequency`）。
   - 服务层标准化搜索词、计算仅由备用字补足的命中项、校验人工修订并触发未选图清理（`src/service/cycle_record_service.py:list_records` / `find_backup_matches` / `complete_review` / `update_record`）。
   - 仓储层跨月倒序分页检索或事务更新（`src/repo/cycle_record_repo.py:get_record_page` / `_build_text_condition`）。
6. **异常事件与设备保护**：
   - 采集/IO/OCR/周期超时故障写入主库异常表并按需触发设备保护（`MachineRuntime.handle_capture_failed` / `handle_cycle_failure` / `handle_machine_failure` -> `Database.save_abnormal_event` -> `src/repo/abnormal_event_repo.py`）。
   - 桌面端按日期/状态/关键词检索、定位当日日志并批量标记已处理（`src/api/abnormal_event_routes.py`、`desktop/src/views/AbnormalView.vue`）。

7. **三工位检测总览**：
   - `GET /api/v1/overview`（`CycleRecordService.get_overview_summary`）支持 `today`、`week` 和 `month`，按未删除机台编号取前三台，计入停用机台的历史产量。按本地完成时刻分桶，上期同期累计用于环比，完整上期序列用于单机对照。
   - `CycleRecordRepo.read_overview_records` 在相交月库的同一只读事务中读取数量和工位最新记录，仅为仍缺记录的机台向旧月库按索引回查。全线播报复用三个工位的最新记录。
   - `OverviewView.vue` 订阅全局运行快照并按周期编号识别入库，驱动三联屏与 `overviewTwinEngine.ts`。激活态每 45 秒校准，隐藏或切离即暂停校准与渲染。

**核心目录分工**：
- `src/runtime/`：监测总控与多机周期状态机编排（`system_runtime.py`、`runtime_host.py`、`machine_runtime.py`、`hardware_lock.py`），不写视觉算法或 SQL。
- `src/camera/`：海康 MVS SDK 封装（`hikrobot_sdk.py`）、抓拍任务控制（`camera.py`）与频率 UVC 摄像头绑定（`uvc.py`），只管设备取流与坏帧拦截。
  - Windows 使用官方 Python 绑定。macOS 无该绑定时，`mvs_macos.py` 对接本机安装的 MVS 4.7 Framework，设备操作仍走同一相机封装。
- `src/frame_screening.py`：单机固定初筛线程、有界队列与全局原图内存预算（`FrameMemoryBudget`）。
- `src/text_recognizer.py`：串联单帧初筛、增强交接、OCR 进程池调用与全周期文字终选。
- `src/ocr_pipeline/`：纯视觉初筛（`image_filters.py`）、相位位移去重（`displacement_filter.py`）、图像增强（`image_preprocess.py`）、判向与二检切图合并、多进程 PaddleOCR 后端（`backends/paddle_ocr_backend.py`、`ocr_engine.py`、`ocr_worker_pool.py`）。
- `src/frequency_adapter.py` + `src/frequency_vision.py`：Gates 508C 频率状态机与表屏视觉框架（数字模板识别待现场实拍样本接入）。
- `src/service/`：业务服务层与外部校验边界（机台、配置、历史记录、证据、异常事件、磁盘/GPU 状态）。
- `src/repo/` + `src/database.py`：SQLite 主库/月库建表、索引触发器、查询与统一写锁 `DATABASE_WRITE_LOCK`。
- `src/api/`：本机 FastAPI 路由（前缀 `/api/v1`）与全局异常映射：
  - 路由分布：`machine_routes.py`、`configuration_routes.py`、`camera_debug_routes.py`、`belt_camera_debug_routes.py`、`cycle_record_routes.py`、`evidence_routes.py`、`abnormal_event_routes.py`、`disk_status_routes.py`、`gpu_memory_routes.py`。
  - 错误码约定：业务错误 `400/403/404/409`（含 `MonthSchemaError` 返回 `409`），模型校验/证据不可识别 `422`，DB 故障 `500`。
- `src/debug/`：开启 `diagnostics.enabled` 时，在 OCR 结束处提交离线周期 HTML 报告。原图、增强图和页面齐备后发布 `report.json`，索引更新与滚动清理共用一次扫描。停止监测时仅等待在途写入。
  - 调试工作台通过 `frequency_camera.py` 管理 UVC 预览，通过 `belt_camera.py` 管理海康全幅与硬件 ROI 预览。海康取流线程只交付原始帧，JPEG 随页面低频拉取编码，`belt_samples.py` 顺序写入无损 PNG 和连拍参数。
- `desktop/src/`：Tauri 前端页面（`views/` 含数据总览（承载 3D 产线统计与实时监测展示）、历史记录、异常事件、调试相机、机器管理、系统配置）、状态管理（`composables/`）、公共组件（`components/`）与高亮/分槽工具（`lib/historySearch.ts`、`lib/overview.ts`、`lib/ocrSlots.ts`）。
- `config/config.yaml`：系统全局配置及新建机台/离线调试默认值（正式运行单机 ROI、位移条带、固定帧率与频率相机参数均以主库 `machine` 表为准）。
- `tests/`：后端 pytest 回归集（`testpaths = ["tests"]`）；其中 `tests/test_mvs_hardware_capture.py` 为独立真机测试，默认跳过、设 `BELT_OCR_MVS_TEST=1` 启用。

## 2. 核心数据与术语

- **数据路径约定**（相对 `config.yaml` 目录）：
  - 主库：`../database/beltvision.sqlite3`；月库：`../database/cycles/YYYY-MM.sqlite3`（按本地完成月份自动建库）。
  - 证据图：`../evidence/YYYY/MM/DD/<machine_id>/<cycle_id>/`（表屏截图存 `frequency/frequency.jpg`）。
  - 调试样本：`../camera_debug/belt_samples/` 与 `../camera_debug/frequency_samples/`，每次连拍使用独立目录并保存 `parameters.json`。
  - 运行日志：桌面把日志目录通过 `BELTVISION_LOG_DIRECTORY` 传给后端，后端优先使用该路径。显式指定 `BELTVISION_CONFIG_DIR` 时，桌面和导入器均使用 `<配置目录>/log/`。普通开发版使用仓库 `log/`，安装版使用系统应用日志目录。开发版周期时序日志为 `runtime/cycle-timing.log`。
- **主库 `machine` 表**：
  - 身份与状态：`id`、`machine_name`、`camera_serial`、`frequency_meter_serial`、`enabled`（`0停用 | 1启用`）、`is_deleted`（`0正常 | 1已删除`）；未删除记录上名称与两相机标识唯一。
  - 单机参数：海康 ROI（`roi_x/y/width/height`）、位移条带（`motion_roi_top/bottom`）、`capture_fps`、频率 ROI 与曝光（`frequency_roi_x/y/width/height`、`frequency_exposure`）。
- **主库 `abnormal_events` 表**：
  - `abnormal_event_id`、`machine_id`、`cycle_id`、`event_type`、`reason`、`detail`、`handling_status`（`pending待处理 | handled已处理`）、`create_time`、`last_occurred_time`。
- **月库 `cycle_records` 表**（`CycleRecordRepo.TEXT_INDEX_SCHEMA_VERSION = 3`）：
  - 周期身份：`cycle_id`（PK）、`machine_id`、`machine_name`（写入快照）、`start_time` / `finish_time`（UTC ISO）。
  - 文字字段：`recognized_lines`（正式 OCR JSON）、`backup_lines`（备用检索文字 JSON，默认 `'[]'`）、`reviewed_lines`（`NULL` 未人工改字 | `'[]'` 人工主动清空 | JSON 分类对象数组）。
  - 频率字段：`final_frequency_hz`、`original_frequency_hz`、`reviewed_frequency_hz`（生成列）、`frequency_reviewed`（`0未改 | 1已人工处理`）。
  - 复核与证据：`needs_review`（`0正常 | 1待复核或已复核`）、`review_reason`、`reviewed_at`、`evidence_directory`、`frequency_image_path`、`retained_evidence_filenames`、`evidence_cleanup_pending`。
- **月库索引 `cycle_text_index` + `cycle_text_fts`**（FTS5 `trigram` 外部内容表）：
  - 字段：`(cycle_id, text_category, text_value, text_source)`；`text_category` 取 `long | 8 | 3 | 2 | NULL`，`text_source` 取 `formal | backup`；由 `cycle_records` 触发器自动同步。
- **关键配置默认值**（`config/config.yaml`）：
  - 采集与位移：`capture_qualified_frame_count: 24`、`capture_timeout_ms: 5000`、`camera_pixel_format: Mono8`、`camera_exposure_time_us: 80`、`camera_line_selector: Line1`、`camera_line_mode: null`、`min_shift_px: 100`、`min_response: 0.45`、默认条带 `[465, 580)`。
  - 初筛资源：`frame_screening_queue_capacity: 1024` 帧/机，`frame_screening_memory_limit_mib: 4096` 供所有机台共用。
  - OCR 与频率：`worker_count: 3`、`image_batch_size: 8`、`recognition_batch_size: 1`、`final_text_min_confidence: 0.9`、`det_initial_group_min_width_px: 10`、`det_initial_group_min_height_px: 30`、`det_crop_margin_px: 40`、`start_ignore_ms: 0`、`close_tail_window_ms: 1200`。
- **核心枚举**（`src/enums.py`）：
  - `CycleState`：`RUNNING | SAVING_RESULT | COMMITTED | FAILED`；`OCRState`：`WAITING | RUNNING | COMPLETED | FAILED | TIMED_OUT`；`FrequencyState`：`RUNNING | SUCCESS | FAILED | SKIPPED`。
  - `MachineOverallStatus`：`offline | online | fault`；`AbnormalHandlingStatus`：`pending | handled`。
  - `ProgressStage`：`cycle_start | image_capture | frequency_collection | character_recognition | evidence_storage`；`ProgressStatus`：`running | success | failed`。
- **易混术语与文字规格**：
  - **一轮周期**：指从有效 `START` 到结果落库或故障结束，**不等于皮带转一圈**；停拍、现场结束、OCR 完成、结果保存完成是四个独立时间点。
  - **皮带四类文字组**：皮带恒从左向右运动，全周期朝向统一（0° 或 180°）；0° 从左到右依次为 `>8位`、`8位`（`[0-9]{7}[A-Z]`，≤6 行且各行不同）、`3位`（`[0-9]{3}`）、`2位`（`[0-9]{2}`），纯 ASCII 字母数字无标点；180° 顺序相反；首尾 `2位` 与 `>8位` 不同框。
  - **正式字 / 备用字 / 复核底线**：`>8位 / 3位 / 2位` 按“票数降序 → 最高置信度降序 → 文字升序”取第 1 名（取消平票复核），`8位` 取前 6 名按编号升序；`>8位` 第 2～4 名与 `8位` 第 7～9 名（各 ≤3 条）存为 `backup_lines`，正常记录只存正式文字证据帧；OCR 仅在 `初筛无合格图片`、`无法确定文字方向`、`未识别出有效文字`、`缺少 8位` 时触发复核（≥1 条 8 位即过），`缺少频率` 独立触发。

## 3. 决策与红线

- **单轮 OCR 5 秒 SLA 与初筛不可跳过**：
  - 采集必须先过无字/边缘/位移初筛控制送模帧数，严禁全量抓拍直通 OCR；RTX 5070 3 机并发若超时，优先评估调大 `recognition_batch_size`（当前为 `1`）。
- **严禁省略第二次 DET**：
  - 即使判向 0°，也必须裁掉左右多余背景（留 40 px）、180° 摆正、上下各补 200 px 背景并补齐 32 倍高度后再二检，否则宽背景/倒置会多行粘连、窄 ROI 会同行碎框。
- **已验证放宽的 DET 阈值不可回缩**：
  - `det_initial_group_min_width_px = 10`（高度保留 `30`），`SECOND_DETECTION_MAX_HEIGHT_WIDTH_RATIO = 1.5`（防瘦窄 `11` 等 2 位数被误当粘连框跳过）；判向平票保持按组高差取最规整图。
  - 二检合并配对、裁剪和周期诊断汇总均排除无面积或坐标非有限的框。
- **停机清理与设备锁**：
  - 排空结束后先中止 OCR，再进入资源释放。迟到的业务异常保留为首因或清理诊断。资源回收步骤报告失败时置 `cleanup_failed` 并保留设备锁。
  - MVS 初始化和反初始化都是进程级操作。正式监测启动、运行、停止清理及清理失败期间禁止调试枚举和预览。两类预览共用宿主命令锁、跨进程设备锁和租约；活动皮带会话刷新设备时复用当前 SDK。
- **坚持 2D 连通域初筛，严禁改用 1D 梯度投影**：
  - 工厂真皮带比 `clean/` 横纹少、字更亮，现有 2D 局部高斯背景差 + 连通域几何（`宽 ≤ 1.3 × 高`）抗斜向反光强；1D 列投影已在 `clean/` 实测证伪（误杀 29 帧）。
- **位移条带单机强校验，严禁静默截断**：
  - 横向位移过滤始终启用；每台机须满足 `roi_height >= 32`、`roi_y <= motion_roi_top < motion_roi_bottom <= roi_y + roi_height` 且 `bottom - top >= 32`，越界直接报错定位。
  - 皮带 ROI 和条带按相机步进与绝对行号校验后一起写机台。固定帧率须先通过当前硬件 ROI 的读回校验，ROI 有变化时须连同条带在同一事务确认写入。
- **备用字失效严格以 `reviewed_lines` 为准**：
  - 只改/补频率时前端不提交 `reviewed_items`（`HistoryView.vue:completeReview` / `submitRecordEdit`），保持 `reviewed_lines = NULL`，旧 OCR 备用字继续有效。
  - 人工改字或主动清空（`'[]'`）均令旧备用字立即从检索与详情失效。
- **历史查询统一包含匹配，不再恢复「模糊 / 精确」切换**：
  - 全仓已移除 `text_match_mode` 防一线误切精确忘切回；修改 `_build_text_condition` 须保留三条索引路径：指定 `8/3/2` 位且输满字数走 `text_value = ?` 等值索引、≥3 字符走 FTS5 `trigram` + `instr`、1～2 字符走 `instr`。
  - 勾选「包含备用字」时仅正式文字未满足的条件才在列表标 `备用字命中`（`CycleRecordService` -> `find_backup_matches`）。
- **数据库兼容与联动修改红线**：
  - 主库含旧版周期表时拒绝自动迁移；月库所有读写入口须经 `CycleRecordRepo.open_month_database` 校验 `PRAGMA user_version == 3`，不兼容旧开发月库直接抛 `MonthSchemaError`（HTTP 409）指明月份提示换新库；写库统一走 `DATABASE_WRITE_LOCK`。
  - 增改 `cycle_records` 或筛选字段必须同步核对 `CycleRecord`、`serialize_record_values`、`insert_or_verify_record`、FTS5 触发器、`decode_record_fields`、API 路由及 `desktop/src/lib/types.ts` / `useRecords.ts`。
- **海康 MVS SDK 硬限制**：
  - 返回码必须 `& 0xFFFFFFFF` 无符号屏蔽；设帧率前先开启并确认 `AcquisitionFrameRateEnable`，读回容差 `0.01%`；连接申请 16 缓存节点。
  - `nLostPacket > 0` 或 Mono8 长度异常帧须在像素复制前丢弃并严格 `FreeImageBuffer`；`camera_line_mode: null` 依赖相机 Line1 已处于 `Strobe` 模式。
  - 硬件 ROI 连拍按原速将有效帧投入有界队列。发现坏帧、帧号跳变或写盘队列满即停止取样，保留连续前段并登记终止原因。
- **开发沙箱环境红线**：
  - 无 `uv`/`node`/`npm` 环境仅用 `.venv/bin/python -m pytest` 回归后端，切勿在无法跑 Vitest / `vue-tsc` / Tauri 构建的环境中盲改大面积桌面端代码。
