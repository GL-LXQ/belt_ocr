# 进度快照（2026-11-27）

## 当前任务：完成 Windows 工控机首次真机联调前的视觉与检索链路加固，收尾「停拍与覆盖」策略并输出真机验收清单

- [x] 收紧 OCR 人工复核底线（8 位 0 条才触发、取消平票复核）并上线 `>8位`/`8位` 备用检索文字（每类 ≤3 条、月库升至 v3、仅改频率保留备用字、改字或清空即失效），同步放宽 DET 窄组宽度至 `10 px`、二检高宽比至 `1.5`（`a94354d`）
- [x] 全仓移除历史查询「模糊 / 精确（`text_match_mode`）」切换，统一字面包含匹配（保留 `8/3/2` 满位等值索引与 `≥3` 字符 FTS5），收紧列表 `备用字命中` 仅针对正式字未满足条件，修复已应用标签关闭 Bug（`336e619`；基线验证：后端 1678 passed / 1 skipped，桌面端 618 passed，TS 与 Tauri 构建通过）
- [ ] **【下一步】** 评估并敲定「停拍与覆盖」策略（涉及 `config/config.yaml`、`src/camera/camera.py:CaptureTask.run_capture`、`src/frame_screening.py:FrameScreeningWorker._screen_frame`）：先向用户确认工厂最长皮带印字分布、有字总长及检测周期时长，再决定保持现状、将 `camera.displacement_filter.min_shift_px` 从 `100` 调大至 `150` 左右，或调整停拍条件
- [ ] 输出可执行的 Windows 工控机首次真机联调验收清单（覆盖旧月库 v3 清理、海康并发脚本压测、3 机 5 秒 SLA 与关键阈值实测核对）
- [ ] `[待定]` 现场采集 Gates 508C 表屏 0～9 实拍样本并接入频率数字识别模板（`src/frequency_vision.py`、`config/frequency_templates/`）

## 卡点与试错（没卡住就留空）

- **满 24 帧停拍在长皮带或起步慢速段可能未覆满一圈即早停**（定位：`config/config.yaml`、`src/camera/camera.py:CaptureTask.run_capture`、`src/frame_screening.py:FrameScreeningWorker._screen_frame`）
  - 现象：满足 `capture_qualified_frame_count: 24`、`capture_timeout_ms: 5000` 或 `CLOSE` 任一条件即停拍；按生产顺序在 `clean/`（271 帧）实测，`min_shift_px: 100` 下稳速 1 圈产出 15～17 张合格帧（24 张仅覆盖约 1.5～2 圈），`min_shift_px: 150` 下稳速 1 圈降至 9～10 张（覆盖约 2.5 圈）。
  - 已试过且无效：暂无（尚未改动停拍逻辑）。
  - 待验证方向：先向用户确认 ① 最长皮带 4 类印字是紧凑成段还是分散印制、相对 `clean/` 有字总长几倍；② `START` 到 `CLOSE` 周期时长、转一圈耗时及开拍时是否已稳速；若印字紧凑仅需调大 `min_shift_px`，若超长分散再评估调整停拍机制。

- **Windows 工控机尚未首次真机联调，多项硬件与并发阈值待实测确认**（定位：`src/camera/hikrobot_sdk.py:21,264`、`config/config.yaml`、`src/repo/cycle_record_repo.py:112`）
  - 现象：目前仅基于 `clean/` 离线样本与单元测试验证，未在目标工控机（Windows + RTX 5070 + 海康 MV-CU013-A0UM）实机跑通。
  - 已试过且无效：暂无。
  - 待验证方向：
    1. 用 `tests/test_mvs_hardware_capture.py` 实测 80/160 FPS 下 `CAPTURE_FPS_RELATIVE_TOLERANCE = 0.0001`（0.01%）读回容差是否偏紧；
    2. 核对海康相机 Line1 是否已设为 `Strobe`（因 `camera_line_mode: null`）；
    3. 实测 3 机并发下 `recognition_batch_size: 1` 是否会突破单轮 5 秒 SLA（若超时优先调大测试）；
    4. 核对真机亮字下 `final_text_min_confidence: 0.9` 对 2/3 位短字是否偏严、装机 ROI 是否避开边缘固定反光点；
    5. 启动前删除旧测试月库 `cycles/YYYY-MM.sqlite3` 以适配 v3 结构。

- **初筛替换探索中已证伪的方案（防重复踩坑）**（定位：`src/ocr_pipeline/image_filters.py:76,160,418`）
  - 现象：曾评估是否替换现有 2D 连通域初筛以防误杀弱字或提速。
  - 已试过且无效：
    - 竖向笔画梯度（`|∂I/∂x|`）+ 1D 列能量投影（在 `clean/` 实测丢失 2D 几何约束，被右侧斜向反光欺骗误杀 29 张正常图且把空白反光帧判为有字，已彻底否定）；
    - 传统文字模板匹配（四类字随皮带变化、耗时几十至上百 ms、怕字号变化/180°/切边）；
    - 立即训练/替换轻量检测小模型（工厂真皮带比 `clean/` 横纹更少字更亮，现有 2D 连通域 ~3 ms/帧已足够稳，仅作远期备选）。
  - 待验证方向：维持现有 2D 连通域算法不变，真机上仅需确认装机 ROI 避开边缘固定反光点。

- **历史查询演进中已排除的过度设计（防重复踩坑）**（定位：`src/repo/cycle_record_repo.py:828`、`desktop/src/components/RecordFilters.vue`）
  - 现象：围绕“多试几次模糊查询总能查到”评估过多种搜索增强方案。
  - 已试过且无效：
    - 0 条结果全自动切备用字查询（若正式字碰巧命中另一条无关记录则结果非 0、不触发兜底，已改用显式「包含备用字」勾选框 + 0 条提示）；
    - 多条件 OR 切换（增加界面理解成本，换输皮带上另一条编号仅需 2 秒）；
    - 立即实现编辑距离容错 1 字查询（SQLite 无原生索引支持且显著增加复杂度，现有多编号 + 备用字 + 截断包含匹配已够用）。
  - 待验证方向：先以当前包含匹配 + 备用字开关上真机试用，后续确有高频痛点再评估容错匹配。

- **Gates 508C 频率数字识别待现场样本 & 本机沙箱无 Node 工具链**（定位：`src/frequency_vision.py`、`config/frequency_templates/`）
  - 现象：频率框架与表屏归档已就位，但缺少实拍 0～9 数字模板前正式监测会在模板/取流占位处拦截；当前沙箱无 `uv`/`node`/`npm`。
  - 已试过且无效：暂无。
  - 待验证方向：后端回归使用 `.venv/bin/python -m pytest`；前端多文件变更及 Vitest / TS / Tauri 构建交由具备 Node 环境侧验证；待现场采集频率表屏样本后补齐 0～9 模板。
