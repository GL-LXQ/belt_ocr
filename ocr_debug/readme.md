# OCR 调试输出说明

在项目根目录运行：

```powershell
uv run python ocr_debug/debug_ocr_image.py
```

默认读取脚本顶部的 `DEFAULT_INPUT_PATH`，固定使用文字组判向的两阶段 DET，输出到 `ocr_debug/output/`。可用 `--input` 指定图片或同一条皮带的图片文件夹，用 `--output` 指定输出目录。DET 尺寸沿用现有 OCR 配置。再次运行只清理所选输出目录中本工具管理的旧调试结果，不迁移或删除历史 `scale_*` 实验目录。

正式相机 ROI 保存在各机器的数据库记录中；这些离线工具不自动读取单机配置。全幅输入按 YAML 的默认／调试 ROI 裁剪，复现某台机器的位移过滤时，应将调试 YAML 的 ROI 和位移条带设为该机的传感器绝对坐标。相机已经裁剪的证据图片加 `--input-is-roi`，保持图片实际尺寸和局部坐标，不重复裁剪。位移调试工具的 `--config` 指定含默认调试 ROI 的 YAML，OCR 调试默认读取 `BELTVISION_CONFIG_DIR` 或项目配置目录。

## 输出根目录

| 文件或目录 | 用途 |
|---|---|
| `summary.json` | 本次所有图片的状态、批次和耗时汇总。 |
| `debug.log` | 本次完整调试日志。 |
| `image_001_图片名/` | 单张图片的全部处理结果，以下路径均相对于此目录。 |
| `det_probability/` | 概率导出的临时目录；两阶段正常输出归档到逐图 `det/probability/`，无法确认归属的文件保留在这里。单次模式的概率图也保存在这里。 |

## 逐图预处理与识别结果

| 文件或目录 | 用途 |
|---|---|
| `00_original.png` | 原始图片。 |
| `01_roi.png` | 默认调试 ROI 处理后的图片；已裁剪输入保持原区域。 |
| `02_no_text_filter.png` | 无字帧初筛标注。 |
| `03_edge_filter.png` | 通过无字过滤后生成。绿线标记边缘区，红框圈出进入边缘区的完整字块。 |
| `04_*.png`、`05_*.png` 等 | 各项已启用的增强步骤，按执行顺序编号。 |
| `model_input.png` | 预处理完成后交给 OCR 后端的完整增强图，也是第一次 DET 的接口输入。 |
| `cls/input_XX.png` | 实际送入方向分类模型的文字裁剪图，补判继续编号；未执行时不生成。 |
| `ocr_result.png` | 在原始图片上标出的最终 OCR 结果。 |
| `result.json` | 本图状态、文字、坐标、方向、耗时、裁剪依据和各产物的相对路径。 |

## 两阶段检测：`det/`

| 文件或目录 | 用途 |
|---|---|
| `first_det_resized_input.png` | 第一次 DET 经批次补边及 PaddleX 缩放后的图片，位于归一化之前；可能与 `model_input.png` 相同。 |
| `first_det_result.png` | 第一次检测框绘制在完整增强图上的结果，用于粗定位。 |
| `first_det_boxes.json` | 第一次检测返回的全部四边形坐标。 |
| `group_result.png` | 横向分组结果：绿色为初步文字组，橙色为最终裁剪组。 |
| `second_det_crop_bounds.png` | 完整增强图上的实际裁剪边界，包含左右边距。 |
| `second_det_groups/group_XX/input.png` | 实际第二次 DET 输入：沿用左右裁剪，完成周期方向校正、上下各200px背景处理及高度补齐。 |
| `second_det_groups/group_XX/resized_input.png` | 该组经 PaddleX 缩放后、归一化前的图片。 |
| `second_det_groups/group_XX/raw_det_result.png` | 左右合并的实际输入框，启用上下拆分时为拆分后的框。 |
| `second_det_groups/group_XX/det_result.png` | 左右合并输出的框，随后执行高宽比过滤和裁剪。 |
| `second_det_mapped_result.png` | 各组的第二次检测框还原坐标后，汇总绘制在完整增强图上的结果。 |
| `second_det_mapped_boxes.json` | 第二次检测的原始框、还原框、最终有效框及来源组索引。 |
| `second_det_crops/crop_XX.png` | 已矫正方向的文字行裁剪图，直接送入 REC，不再旋转。 |

`group_XX` 编号表示最终裁剪组，`crop_XX` 编号表示本图的最终文字框，两者独立编号。JSON 中的 `crop_index` 从 0 开始，对应文件中的 `group_01`、`group_02` 等。

`result.json` 的 `ocr.two_stage_det` 保存各裁剪组的合并输入 `raw_boxes`、合并输出 `boxes` 及合并来源 `source_box_indices`。来源索引对应 `raw_boxes`。`second` 分别汇总二检原框数 `second_det_raw_box_count`、拆后框数 `second_det_split_box_count` 和合并后框数 `second_det_merged_box_count`。REC 切图对应通过过滤的最终框。

需要回归两个完整测试目录及固定验收输入时，运行 `uv run python ocr_debug/verify_second_detection_box_merge.py --output ocr_debug/output/second_det_merge_regression`。输出目录必须尚不存在。该脚本复用正式流程，生成全部合并对的核查图和 `regression.json`。核查状态初始为 `pending`，需逐对检查后记录结果。

需要直观看三阶段效果时，运行 `uv run python ocr_debug/compare_detection_stages.py --output ocr_debug/output/det_comparison`，然后打开输出根目录的 `index.html`。该入口回放 `test_cls` 和 `test_cls_rotated_180`。每张图片按裁剪组保存 `first_det.png`、`second_det.png`、`merged.png`、三栏并排的 `compare.png` 和实际 `rec_input_*.png`。本图 `result.json` 保留各阶段框及坐标变换。三栏共用实际第二次 DET 输入，第一次框映射到该输入后展示，显示范围统一裁到文字附近。总览支持目录、文件名和是否发生合并筛选，合并样本优先排列。

回放其他目录时添加 `--input`，例如 `uv run python ocr_debug/compare_detection_stages.py --input images/clean --output ocr_debug/output/clean_comparison`。总览的目录筛选项会根据本轮输入生成。

首次零框的图片仅在其他图片已可靠判向时才用完整增强图重检。整个周期无法判向时保留首次检测与分组信息，跳过第二次 DET 和 REC。首次完全漏掉远处文字组时，安全边距不能保证找回，排查时结合裁剪边界和实际输入图查看。

## 概率图：`det/probability/`

第一次保存在 `first_det/`，第二次按组保存在 `second_det/group_XX/`。每个目录包含：

| 文件 | 用途 |
|---|---|
| `det_probability.npy` | 模型输出的原始浮点概率图。 |
| `det_probability.png` | 概率热力图。 |
| `det_binary_0.25.png` 等 | 按 0.25、0.30、0.35、0.40 阈值生成的二值图，不代表本次模型实际采用的阈值。 |

缩放图仅在取得真实 PaddleX 输出时保存。概率导出依赖本机 PaddleX 的临时研发修改；正式部署前需恢复官方源码或移除无条件写盘逻辑。

判向依据保存在逐图 `result.json` 的 `ocr.orientation` 和 `summary.json` 的 `cycles[].orientation`。包括选中图片编号、有效组数、整组宽高、X范围、排序规则和各候选拒绝原因；不创建额外中间文件。模型输入图、首次框和裁剪计划均使用未旋转坐标，第二次检测局部框对应已旋转裁剪图，最终标注框恢复到原增强图坐标。
