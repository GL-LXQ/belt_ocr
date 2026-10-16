# OCR 历史筛选模拟数据

脚本会在 `runtime/ocr-history-test/` 下创建独立配置、SQLite 数据库、空证据目录和机器可读的 `expected_results.json`。它使用固定随机种子，直接写入 `cycle_records`，由现有数据库触发器维护 `cycle_text_index` 和 FTS5。

## 生成和清理

```powershell
# 基础模式：400 条生产记录 + 10 条固定记录，共 410 条
uv run python scripts/generate_ocr_history_data.py `
  --output-root runtime/ocr-history-test `
  --mode basic

# 压力模式：3400 条生产记录 + 10 条固定记录，共 3410 条
uv run python scripts/generate_ocr_history_data.py `
  --output-root runtime/ocr-history-test `
  --mode stress `
  --force

# 清理独立测试目录，不触碰 database/ 下的现场数据库
uv run python scripts/generate_ocr_history_data.py `
  --output-root runtime/ocr-history-test `
  --clean
```

重复生成同一目录时使用 `--force`。测试数据库的位置是 `runtime/ocr-history-test/data/history.sqlite3`，预期结果清单是 `runtime/ocr-history-test/expected_results.json`。

## 连接后端和桌面程序

直接启动后端时显式指定脚本生成的配置目录：

```powershell
uv run python -m src.api `
  --config-dir (Resolve-Path 'runtime/ocr-history-test/config').Path `
  --port 8765
```

桌面开发版从独立配置目录启动，退出后清除环境变量：

```powershell
$env:BELTVISION_CONFIG_DIR = (Resolve-Path 'runtime/ocr-history-test/config').Path
.\start-desktop.cmd
Remove-Item Env:BELTVISION_CONFIG_DIR
```

测试期间不要把 `BELTVISION_CONFIG_DIR` 指向现场配置，也不要把生成目录改成 `database/`。脚本只为 T01～T10 创建空证据目录；不生成全部周期的证据图片。

## 重点筛选预期

`expected_results.json` 的 `query_cases` 保存完整参数和预期周期编号，分页专项数据为 `PAGE001`～`PAGE045`。历史页面每页 20 条时，分页专项组合条件的总数为 45，三页分别为 20、20、5 条。

固定记录可直接验证：

- 8 位整行 `2926214C` + 3 位整行 `832` + 长文本整行 `BATCH20261016`：T01、T06、T07。
- 再增加 2 位整行 `14`：T01、T07。
- 8 位包含 `832` + 3 位包含 `832`：0 条固定记录。
- 长文本整行 `BATCH20261017` + 3 位整行 `832`：T05。
- T07 原始 8 位为 `2926214D`，人工最终文字为 `2926214C`；T08 原始 3 位为 `832`，人工最终文字为 `834`；T09 OCR 文字为空且待复核。

随机记录覆盖长文本连续批次、跨机器相同批次、重复位数、前导零（包括 `07`、`032`）、缺失文字、截断或错误文字、OCR 全失败、缺失最终频率和东京当地 23:59/次日 00:01 对应的 UTC 时间。`status_counts`、`cross_day_record_ids` 和全部周期编号可从清单读取。

建议依次检查文字长度 8、3、2、long，1～4 字符包含，包含与整行相等，机器/日期/复核状态组合，空附加条件、无结果、重置条件，以及按 `finish_time` 倒序的分页去重。压力模式用于观察同一组查询在 3410 条记录下的响应时间。
