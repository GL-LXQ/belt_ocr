# OCR 历史筛选模拟数据

脚本使用固定随机种子，按本地完成时间写入 `cycles/YYYY-MM.sqlite3` 中的 `cycle_records`，由现有数据库触发器维护 `cycle_text_index` 和 FTS5。可将模拟记录追加到开发阶段正在使用的业务数据库，也可生成独立测试数据库。

## 直接导入开发阶段业务数据库

在仓库根目录执行：

```powershell
# 读取 config/config.yaml，向当前业务数据库追加 410 条模拟记录
uv run python scripts/generate_ocr_history_data.py --production --mode basic
```

数据库路径读取自 `config/config.yaml`，当前默认是 `database/beltvision.sqlite3`。已有记录保留，脚本复用现有机器，数量不足 4 台时补齐到 4 台。基础模式追加 410 条记录；压力模式将 `basic` 改为 `stress`，追加 3410 条记录。命令输出本次导入数量和数据库总记录数量。

导入前通过 SQLite 备份已有数据库，主库和各月库快照保存在 `runtime/ocr-history-production/before-import-<时间>/`，查询预期清单保存为 `runtime/ocr-history-production/expected_results.json`。备份和清单均是运行产物，无需提交 Git。

导入后按平常方式启动桌面程序：

```powershell
.\start-desktop.cmd
```

打开“历史记录”即可筛选，无需设置 `BELTVISION_CONFIG_DIR`。若此前为独立测试设置过该环境变量，先在当前终端执行 `Remove-Item Env:BELTVISION_CONFIG_DIR -ErrorAction SilentlyContinue`，再启动桌面程序。

业务数据库模式不支持 `--force` 或 `--clean`。周期编号固定，重复导入或先导入基础模式再导入压力模式会遇到重复编号，本次记录和新增机器全部回滚，已有数据保留。需要重新导入时，应先自行清理已导入的模拟记录；此脚本不提供业务数据库清空命令。

清单中的预期数量针对本次生成的记录。业务库原有数据如果也满足查询条件，页面总数会包含这些原有记录；核对时以清单中的周期编号为准。实际机器编号保存在清单中。

## 生成和清理独立测试数据库

不带 `--production` 时，脚本在 `runtime/ocr-history-test/` 下创建独立配置、SQLite 数据库、空证据目录和 `expected_results.json`。新增测试机器显式保存生成配置中 `roi` 的默认值；已有机器的独立 ROI 不覆盖。旧库初始化仅补缺失区域列，迁移默认值为 `(0,436,1280,192)`，重复初始化保留已有值。`--production` 新增的机器使用项目当前 YAML 默认 ROI，测试配置中的 ROI 仅用于新建默认值和离线调试。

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

重复生成同一目录时使用 `--force`。测试主库的位置是 `runtime/ocr-history-test/data/history.sqlite3`，月库保存在其同目录的 `cycles/` 中，预期结果清单是 `runtime/ocr-history-test/expected_results.json`。

## 连接独立测试数据库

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

独立测试模式不要把生成目录改成 `database/`。脚本只为 T01～T10 创建空证据目录，不生成周期证据图片。

## 重点筛选预期

`expected_results.json` 的 `query_cases` 保存完整参数和预期周期编号，分页专项数据为 `PAGE001`～`PAGE045`。历史页面每页 20 条时，分页专项组合条件的总数为 45，三页分别为 20、20、5 条。

固定记录可直接验证：

- 8 位输入 `2926214C`、3 位输入 `832`、长文本输入 `BATCH20261016`，命中 T01、T06、T07。
- 再增加 2 位条件 `14`，命中 T01、T07。
- 8 位包含 `832` + 3 位包含 `832`：0 条固定记录。
- 长文本包含 `BATCH20261017` 且 3 位输入 `832`，命中 T05。
- T07 原始 8 位为 `2926214D`，人工最终文字为 `2926214C`；T08 原始 3 位为 `832`，人工最终文字为 `834`；T09 OCR 文字为空且待复核。

随机记录覆盖长文本连续批次、跨机器相同批次、重复位数、前导零（包括 `07`、`032`）、缺失文字、截断或错误文字、OCR 全失败、缺失最终频率和东京当地 23:59/次日 00:01 对应的 UTC 时间。`status_counts`、`cross_day_record_ids` 和全部周期编号可从清单读取。

建议依次检查 8、3、2、long 类别中的 1～4 字符片段、固定类别输满位数、机器/日期/复核状态组合、空附加条件、无结果、重置条件，以及按 `finish_time` 倒序的分页去重。压力模式用于观察同一组查询在 3410 条记录下的响应时间。
