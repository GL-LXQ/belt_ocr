# BeltVision：多皮带机工业视觉监测、印字识别与张力频率追溯系统

- **技术栈**：Python 3.12 / FastAPI / Pydantic v2 / SQLite（WAL + FTS5 `trigram`）/ `opencv-contrib-python 4.10.0.84` / pymodbus / 海康 MVS SDK；PaddlePaddle `3.3.0`（Windows CUDA 12.9，macOS CPU）+ PaddleOCR `3.7.0`（`PP-OCRv6_medium_det/rec`）；Vue 3.5 / TypeScript 5.9 / Element Plus 2.14 / Three.js 0.187 / Vite 7.3 / Tauri 2.12 / Vitest 3.2。
- **常用命令**：
  - 安装与启动：`uv sync --locked` ｜ `npm --prefix desktop ci` ｜ `.\start-desktop.cmd`（`BELTVISION_CONFIG_DIR` 指定含 `config.yaml` 的绝对目录）
  - 测试与构建：后端 `uv run --locked pytest`（真机验收设 `BELT_OCR_MVS_TEST=1` 跑 `tests/test_mvs_hardware_capture.py`）｜ 前端（`desktop/`）`npm run test` / `typecheck` / `build` / `tauri:build`
  - 离线调试：位移 `python ocr_debug/debug_displacement_filter.py --input <目录>` ｜ OCR `python ocr_debug/debug_ocr_image.py --input <目录> --input-is-roi` ｜ 模拟 `python scripts/simulate_cycle.py normal`

## 1. 系统逻辑与代码地图

**整体运行逻辑**：
> 工控机管理多台皮带机，每机独立绑定海康工业相机、Modbus DI 启停通道和 Gates 508C 表屏 UVC 摄像头。
> Modbus DI 去抖上升沿触发 `START` 分配 `cycle_id`，并行执行“海康硬裁抓拍 → 冷启动抽帧 → 实时初筛（无字/边缘/位移去重，满额、超时 5 秒或 `CLOSE` 停拍）→ 图像增强与独立 OCR 进程池（两阶段 DET/判向/REC/投票）”和“频率表屏采集”。
> 现场结束且停拍、OCR、频率收尾后，先落盘证据原图，再按本地完成月份写入 SQLite 分库并由触发器同步 FTS5 索引；OCR 异常或缺少频率均标记待复核。
> 桌面端提供三工位 3D 总览、跨月历史检索、人工复核、手动及定时离线重扫、异常事件排查与双相机调试工作台。

**核心流程与对应入口**：
1. **周期启动与边拍边筛**：`src/runtime/system_runtime.py:listen_io` -> `src/runtime/machine_runtime.py:MachineRuntime.handle_machine_start`；海康抓拍与冷启动抽帧（`src/camera/hikrobot_sdk.py:prepare_capture_fps`、`src/camera/camera.py:CaptureTask.run_capture`）交单机初筛线程执行 Mono8 转换、无字/边缘初筛与相位位移去重（`src/frame_screening.py:FrameScreeningWorker._screen_frame` -> `src/text_recognizer.py:TextRecognizer._filter_frame_for_ocr` -> `src/ocr_pipeline/image_filters.py` / `displacement_filter.py`）。
2. **两阶段 DET、判向、REC 与终选**：主力图优先入选、备用帧补齐名额，按采集顺序做白顶帽/去横线/双边滤波后送 OCR 进程池（`MachineRuntime.run_ocr_pipeline` -> `src/ocr_pipeline/image_preprocess.py` / `ocr_worker_pool.py`）；后端执行一检 DET、文字组判向（`group_orientation.py`）、裁边摆正补边（`second_detection_image.py`）、二检 DET、黑缝拆框（`second_detection_box_split.py`）、同行合框（`second_detection_box_merge.py`）、高宽比过滤与 REC（`ocr_engine.py` -> `backends/paddle_ocr_backend.py`）；`TextRecognizer.generate_final_text_and_images` 完成清洗、单图归列与全周期投票。
3. **频率采集与结算**：`src/frequency_adapter.py` / `src/frequency_vision.py` 与 `MachineRuntime.begin_onsite_close` / `finish_frequency_tail`。`enabled` 校验 0～9 模板，跟踪基准、波浪与稳数，无新稳数时按需进短尾窗（默认 1200 ms）并在 `CLOSE` 补读；`capture_only` 仅保存表屏 ROI、`disabled` 跳过设备，两档均转缺频复核。
4. **证据保存与周期落库**：`MachineRuntime.try_finalize_cycle_result` / `store_cycle_result` -> `src/evidence_storage.py` 先存皮带原图（JPG/BMP）与表屏图 `frequency/frequency.jpg`，再经 `DATABASE_WRITE_LOCK` 建/验当月库并幂等落库（`src/database.py:write_cycle_record` -> `src/repo/cycle_record_repo.py:ensure_month_database` / `insert_or_verify_record`）。
5. **历史检索、人工复核与离线重扫**：
   - 历史与复核：`desktop/src/views/HistoryView.vue` + `composables/useRecords.ts` -> `src/api/cycle_record_routes.py`（`POST /records/{cycle_id}/review`、`PUT /records/{cycle_id}` 及 `/frequency`）-> `src/service/cycle_record_service.py` -> `src/repo/cycle_record_repo.py`（`get_record_page`、`_build_text_condition`）。状态统一为正常（`needs_review = 0`）、待复核（`needs_review = 1 AND reviewed_at IS NULL`）、已复核（`needs_review = 1 AND reviewed_at IS NOT NULL`）；人工复核提交后按留存清单清理未选原图，正常/已复核支持事后编辑。
   - 手动一键重扫：`POST /api/v1/rescan/start` & `/rescan/stop` -> `src/runtime/runtime_host.py:RuntimeHost` -> `src/service/cycle_rescan_service.py:CycleRescanService` -> `src/ocr_pipeline/rescan.py`。扫描近 30 天含 OCR 复核原因且 `reviewed_lines IS NULL` 的待复核周期，原因按 `；` 拆分匹配。单 OCR 子进程按 `image_batch_size` 单遍全帧处理、每批限时 `ocr_result_timeout_ms`（末批含终选）。各方向独立执行 0°/180° 一检，淘汰无有效文字组或有效组左右贴边的整帧，其余进二检与 REC。周期级择优顺序为 OCR 双码通过、类别数、正式字票数、平均置信度。仅严格胜出且 OCR 通过时回传正式字和去重来源帧索引，按推理使用的原图列表定位文件，并条件写 `reviewed_lines`。保留采集原值与原复核原因。
   - 重扫自动结案：有最终频率且原原因不含 `缺少频率` 时，同事务保存 `reviewed_at`、正式字来源帧清单和待清理标记。提交及推理后的即时删图共用周期清理锁，再按需取数据库写锁。详情立即按清单显示皮带图，表屏截图独立保留。提交后停止或清理失败时保留已结案结果，待清理图片交由启动、每小时巡检或手动重试处理。仍待复核或旧版结案无留存清单的周期保留全部原图。
   - 定时离线重扫经 `src/runtime/rescan_scheduler.py` 按本地时钟触发，共用宿主和重扫服务，候选按 UTC 向前取 48 小时。`scheduled_rescan` 默认关闭，`start_time` 默认 `02:00`，`end_time` 默认 `06:00`。时刻须为不同的 `HH:MM`，保存后立即更新，磁盘段缺失或无效时告警并停用。启动或改配错过开始时刻直接排下次。计划仅在开始当天、5 分钟容错及截止前尝试，进程内按目标日期和开始时刻防重，时钟大幅回拨时重排。截止早于开始时顺延一天，宿主按本地时钟只停止本轮定时任务。已写回结果保留，正常到点停止回 `idle`，人工或关窗先发出的停止沿用自身文案。占用冲突仅记 INFO，整批失败或清理失败按现有机制写系统异常、合并并推送 SSE。单条证据故障留在重扫进度。普通页与 3D 总览共享进度提示及历史跳转。
6. **异常事件、三工位总览与相机调试**：
   - 异常事件：`src/repo/abnormal_event_repo.py` -> `src/api/abnormal_event_routes.py` -> `desktop/src/views/AbnormalView.vue`。
   - 三工位总览：`GET /api/v1/overview`（`CycleRecordService.get_overview_summary` -> `CycleRecordRepo.read_overview_records`，按数字 ID 升序取前三台未删除机台）-> `desktop/src/composables/useOverviewFeed.ts`（`/state` + `/events` SSE）-> `OverviewView.vue` / `overviewTwinEngine.ts` / `lib/workshop/`。
   - 调试工作台：`src/api/camera_debug_routes.py` / `belt_camera_debug_routes.py` -> `src/debug/frequency_camera.py` / `belt_camera.py` / `belt_samples.py` -> `desktop/src/views/CameraDebugView.vue`。

**核心目录分工**：
- `src/runtime/`：总控、宿主锁、跨进程设备锁与多机状态机（`system_runtime.py`、`runtime_host.py`、`machine_runtime.py`、`hardware_lock.py`），不含视觉算法或 SQL。
- `src/camera/`：海康 MVS（`hikrobot_sdk.py`，macOS 回退 `mvs_macos.py`）、采图交接（`camera.py`）与 UVC 绑定（`uvc.py`）。
- `src/frame_screening.py` / `src/text_recognizer.py` / `src/ocr_pipeline/`：初筛与内存预算、增强、两阶段 DET/判向/REC 多进程池、离线重扫与投票终选。
- `src/frequency_adapter.py` / `src/frequency_vision.py`：Gates 508C 状态机与表屏视觉识别框架（0～9 模板待实拍接入）。
- `src/api/` / `src/service/` / `src/repo/` / `src/database.py`：FastAPI 路由（`/api/v1`）、业务校验、主/月库 SQLite 读写与 `DATABASE_WRITE_LOCK`。
- `src/debug/`：周期诊断 HTML 报告（默认关闭，保留最近 20 轮）与双相机调试；`desktop/src/`：Tauri 前端；`config/config.yaml`：全局及新建默认值（单机参数以主库 `machine` 表为准）。

## 2. 核心数据与术语

- **数据路径**（相对 `config.yaml` 目录）：主库 `../database/beltvision.sqlite3`；月库 `../database/cycles/YYYY-MM.sqlite3`；证据图 `../evidence/YYYY/MM/DD/<machine_id>/<cycle_id>/`（表屏 `frequency/frequency.jpg`）；调试样本 `../camera_debug/{belt_samples,frequency_samples}/`；时序日志 `<log>/runtime/cycle-timing.log`。
- **主库 `machine` 表**：`id`、`machine_name`、`camera_serial`、`frequency_meter_serial`、`di_channel`（0～1999）、`enabled`、`is_deleted`（未删除记录名称、两相机标识及非空 DI 通道唯一）；单机参数 `roi_x/y/width/height`、`motion_roi_top/bottom`、`capture_fps`（启用机台启动监测前须配置）、`cold_start_duration_ms`（1500）、`cold_start_interval_ms`（50）、`frequency_roi_x/y/width/height`、`frequency_exposure`。
- **主库 `abnormal_events` 表**：`abnormal_event_id`、`machine_id`、`cycle_id`、`event_type`、`event_id`、`reason`、`detail`、`traceback_text`、`frequency_meter_serial`、`frequency_value_hz`、`capacity`、`occupied`、`handling_status`（`pending|handled`）、`occurrence_count`、`create_time`、`update_time`、`last_occurred_time`。
- **月库 `cycle_records` 表**（`CycleRecordRepo.TEXT_INDEX_SCHEMA_VERSION = 3`）：`cycle_id`（PK）、`machine_id`、`machine_name`、`start_time` / `finish_time`（UTC ISO）；`recognized_lines`、`backup_lines`（默认 `'[]'`）、`reviewed_lines`（`NULL` 未改 | `'[]'` 主动清空 | JSON 分类数组）；`final_frequency_hz`、`original_frequency_hz`、`frequency_reviewed`（`0|1`）、`reviewed_frequency_hz`（生成列）、`measurement_frequencies`；`needs_review`（`0|1`）、`review_reason`、`reviewed_at`、`evidence_directory`、`frequency_image_path`、`retained_evidence_filenames`、`evidence_cleanup_pending`、`evidence_cleanup_failed_count`。
- **月库索引 `cycle_text_index` + `cycle_text_fts`**（FTS5 `trigram`）：外部内容表保存 `id, cycle_id, text_category (long|8|3|2|NULL), text_value, text_source (formal|backup)`，同周期同类去重，触发器同步维护。
- **关键默认值**（`config/config.yaml`）：采集 `capture_qualified_frame_count: 32`、`capture_timeout_ms: 5000`、`Mono8`、曝光 `80 μs`、`Line1`、`camera_line_mode: null`、`min_shift_px: 100`、`min_response: 0.45`、条带 `[465, 580)`；初筛队列 `1024` 帧/机、全局内存 `4096 MiB`；OCR `worker_count: 3`、`image_batch_size: 8`、`recognition_batch_size: 1`、`ocr_result_timeout_ms: 30000`、`final_text_min_confidence: 0.9`、`det_initial_group_min_width_px: 10`、`det_initial_group_min_height_px: 30`、`det_crop_margin_px: 40`、`second_det_max_height_width_ratio: 1.2`（缺省 1.5）；默认皮带 ROI `(0,436,1280,192)`、频率 `capture_only` / ROI `(0,0,640,480)` / 曝光 −6 / 尾窗 `1200 ms`；DI COM8 / 轮询 `50 ms` / 去抖 `150 ms`；每机最多 8 在途周期、现场关闭上限 `60 s`、停监排空 `30 s`。
- **核心枚举**（`src/enums.py`）：
  - `CycleState`：`RUNNING | SAVING_RESULT | COMMITTED | FAILED`；`OCRState`：`WAITING | RUNNING | COMPLETED | FAILED | TIMED_OUT`；`FrequencyState`：`RUNNING | SUCCESS | FAILED | SKIPPED`。
  - `MachineOverallStatus`：`offline | online | fault`；`AbnormalHandlingStatus`：`pending | handled`；`ProgressStage`：`cycle_start | image_capture | frequency_collection | character_recognition | evidence_storage`；`ProgressStatus`：`running | success | failed`。
- **易混术语与文字规格**：
  - **一轮周期**：有效 `START` 到落库或故障结束，**不等于皮带转一圈**；停拍、现场结束、OCR 完成、落库相互独立。
  - **四类文字组**：恒从左向右运动，全周期朝向统一（0° 或 180°）；0° 从左到右为 `>8位`、`8位`（`[0-9]{7}[A-Z]`，≤6 行且各异）、`3位`（`[0-9]{3}`）、`2位`（`[0-9]{2}`），纯 ASCII 字母数字无标点，180° 相反，首尾 `2位` 与 `>8位` 不同框。
  - **正式字 / 备用字 / 复核证据**：`>8/3/2位` 按“票数↓ → 置信度↓ → 文字↑”取第 1 名，`8位` 取前 6 名升序。`>8位` 第 2～4 名与 `8位` 第 7～9 名存 `backup_lines`。正式字同时含合法 `>8位` 长码和 `8位` 编号才通过，留正式字去重帧。OCR 复核原因包括 `初筛无合格图片`、`无法确定文字方向`、`未识别出有效文字`、`缺少 >8位`、`缺少 8位`，多个缺项以 `；` 拼接。OCR 复核统一保留首帧起 3 秒内初筛原图与 DET 帧（去重），`缺少频率` 独立触发复核并与已有原因拼接。采集窗内连续缺帧达 `max(1s, 3×帧周期)` 记主库断帧异常事件。

## 3. 决策与红线

- **DI 启动与恢复**：首读仅建基线；启动前校验串口、通道完整性、唯一性与地址上限 65535；中断恢复须各通道独立确认基线且稳定低电平才解除等待复位。
- **OCR 性能与两阶段 DET 红线**：现场验收目标 5 秒（RTX 5070 三机并发超时优先评估调大 `recognition_batch_size`）。**严禁省略第二次 DET**：按组左右留 `40 px` 背景，180° 旋转摆正，有一检框时上下各留 `200 px` 并补至 32 倍数高度后再二检。
- **DET 筛选、判向与离线贴边口径**：初步组最小宽高保持 `10×30 px`；调低 `second_det_max_height_width_ratio` 须核对瘦窄短码 `11`。在线判向以首尾唯一最宽组投票（优先三组图，其次宽度比 ≥1.5 的两组图）。离线重扫贴边仅校验已过宽高筛选且扩边前的有效组边界（`edge_width = max(4, round(width * 0.03))`，`width` 为增强图宽），任一组碰边整帧跳过，不影响在线判向与零框兜底。
- **二检后处理顺序与黑缝拆框红线**：严格按「黑缝上下拆框 → 左右碎框合并 → 高宽比过滤」执行，禁将合框提前。拆框须保持 `≥ 3 px` 连续暗排、斜框顶点逆变换后限在原框外接矩形与画幅交集内防邻行串入 REC、切不开安全退回原框。
- **坚持 2D 连通域初筛，禁改 1D 梯度投影**：2D 高斯背景差 + 连通域几何（`宽 ≤ 1.3 × 高`）抗斜向反光；1D 列投影已在 `clean/` 证伪。
- **互斥、设备锁与关窗清理**：监测、离线重扫、配置写入及双相机预览共用 `RuntimeHost.command_lock` 与跨进程 `HardwareOwnershipLock` 互斥；MVS `Initialize/Finalize` 为进程级全局操作，监测或重扫活跃/清理失败期间禁止海康调试与预览；排空先中止 OCR 再释放资源，清理失败置 `cleanup_failed` 并保留设备锁。关窗先停定时入口，再等待现场收尾、落库及重扫子进程退出，最后结束 SSE。
- **位移条带强校验与单机参数原子写入**：强校验 `roi_height >= 32`、`roi_y <= motion_roi_top < motion_roi_bottom <= roi_y + roi_height`、`bottom - top >= 32`，禁静默截断；硬件 ROI、条带及经读回校验的固定帧率须同事务写入机台。
- **备用字失效与人工复核基线**：`reviewed_lines` 为 `NULL` 时备用字有效；人工改字、清空（`'[]'`）及重扫写 `reviewed_lines` 均令原备用字退出检索；仅补频须省略 `reviewed_items` 保留已有 `reviewed_lines`，人工提交校验读取基线防覆盖重扫写回。手动清理证据图仅处理 `evidence_cleanup_pending = 1` 的记录。
- **历史查询统一包含匹配，禁恢复模糊/精确切换**：`_build_text_condition` 须保留三条索引路径（`8/3/2` 输满等值、≥3 字 FTS5 `trigram` + `instr`、1～2 字 `instr`）；勾选「包含备用字」仅正式字未满足项标 `备用字命中`。
- **月库版本、写入锁与故障边界**：主库 `user_version == 0`（含旧周期表拒自动迁移）；月库读写验 `PRAGMA user_version == 3`（不兼容抛 `MonthSchemaError` / HTTP 409），写库统一走 `DATABASE_WRITE_LOCK`。历史分页（上限 10000 条）可跳过部分不可读月并报 `unavailable_months`（全不可读或未命中且漏月返 503）；总览统计窗、当日汇总及重扫候选扫描遇到不可读月库直接上抛。改 `cycle_records` 或筛选字段须联动核对 `CycleRecord`、序列化、幂等写入、FTS5 触发器、解码、路由及前端 `types.ts` / `useRecords.ts`。
- **总览实时口径与 3D 无损 GPU 红线**：仅在线新入库驱动抛带，重扫写回版本只刷新统计不触发抛带；月库展示仅当最终频率为空且仍待复核才标「缺频」；页面隐藏暂停渲染。阴影贴图按需重绘（`shadowMap.autoUpdate = false`），悬浮标注保持 `1:1` 整像素居中（禁 `will-change: transform` / `scale()` / `translateX(-50%)`），黑晶屏用 4 级自定义 POT Mipmap（`toneMapped: false`），`HIGH` 档 DPR ≤ 2、阴影 2048²。
- **海康 MVS SDK 硬限制**：返回码必做 `& 0xFFFFFFFF`；设帧率前开 `AcquisitionFrameRateEnable` 并校验读回（容差 `0.01%`），取流中禁改帧率；申请 16 缓存节点；`nLostPacket > 0` 或 Mono8 长度异常须拷贝前丢弃并 `FreeImageBuffer`；`camera_line_mode: null` 依赖 `Line1` 已处 `Strobe` 模式。
