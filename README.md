> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# 珍稀食用菌液态菌种多路召回与杂菌超温禁售联动引擎 (`mycelium_spawn_recall`)

面向珍稀食用菌（猴头菇、羊肚菌、赤灵芝、蛹虫草、灰树花、银耳等）工厂化液态菌种车间的纯标准库 Python 3.11 后端服务，实现从接种请求解析、三路异构召回校准融合、绿霉杂菌批检与冷链半开窗超温拦截、IPS 曝光去偏与 OOD 拒识打分、Hamilton 最大余额菌袋配额分配，到 SQLite WAL 乐观锁规则换版及 SHA-256 哈希链审计台账的完整调度链路。

## 核心特性

- **零第三方依赖**：严格基于 Python 3.11 标准库实现（`sqlite3`、`http.server`、`decimal`、`hashlib`、`math`、`json`、`argparse`、`unittest`），容器镜像无需联网装包。
- **三路异构召回与尺度不变融合**：基质适配稠密向量检索、菌株形态稀疏匹配与历史出菇生物转化率先验三路并行召回，经分位数/Z-score 校准与 RRF 融合，单路分数放大 100 倍不改变最终排序。
- **绿霉杂菌与冷链半开窗禁售门控**：统一将多时区时间戳归一化至 UTC 半开区间 `[valid_from_utc, valid_until_utc)`，显式检出重叠窗口冲突，并依据绿霉 CFU/mL、冷链峰温、低温冻害与超温时长自动生成禁售拦截单。
- **数值稳定打分与 OOD 拒识**：IPS 逆倾向曝光去偏配合 `±500` 平移 LogSumExp/Softmax（相对 50 位 `Decimal` 误差 `< 1e-6`）、温度缩放 ECE 校准与 Helmholtz 自由能 OOD 拒识。
- **最大余额菌袋配额守恒**：按 Hamilton 最大余额法将可用菌种袋精准分配至各出菇房，严格保证总配额整数守恒与库存上限不溢出。
- **SQLite WAL 乐观锁与防篡改台账**：规则发版与回滚使用 `BEGIN IMMEDIATE` 校验 `expected_version` 并广播更新 `config_hash` 失效下游缓存；不可写路径自动降级内存/临时库；台账按 SHA-256 哈希链落盘并支持原子临时文件 `fsync` + `os.replace` 导出。

## 目录结构

- `src/mycelium_spawn_recall/spawn_req_parser/`：液态菌种接种请求规范化与字符/字节偏移对齐解析
- `src/mycelium_spawn_recall/strain_lot_recall/`：三路异构菌种批号召回、分位数/Z-score 校准与 RRF 融合
- `src/mycelium_spawn_recall/trichoderma_expiry_gate/`：绿霉污染批检、冷链超温失活与 UTC 半开窗拦截门控
- `src/mycelium_spawn_recall/mycelium_ips_scorer/`：IPS 曝光去偏、稳定 LogSumExp/Softmax 校准与自由能 OOD 拒识
- `src/mycelium_spawn_recall/bag_quota_balancer/`：出菇房菌袋配额 Hamilton 最大余额守恒分配
- `src/mycelium_spawn_recall/sterile_rule_registry/`：SQLite WAL 乐观锁无菌规则版本库与缓存失效广播
- `src/mycelium_spawn_recall/spawn_trace_ledger/`：SHA-256 哈希链派发/禁售审计台账与原子导出
- `src/mycelium_spawn_recall/mycelium_recall_eval/`：空集/全负分桶安全的离线 Recall@k、NDCG@k 与 MRR 评测探针
- `src/mycelium_spawn_recall/monthly_report/`：基于台账冻结精排顺序的菌种调拨月报——复核幂等补录、菌株补齐度发布闸门、原编号不可变报告版本、迟到复核追入新版、固定派发队列跨版/跨期对比与并发去重
- `configs/`：默认无菌拦截规则与液态菌种批次种子数据
- `sample_data/`：含 BOM、零宽字符、跨时区、绿霉超标与脏字段的混合测试样例，以及猴头菇/羊肚菌两批复核的月报验收夹具

## 快速运行

```bash
# 运行全部单元测试
PYTHONPATH=src python3 -m unittest discover -s tests -v

# 月报验收：猴头菇、羊肚菌派发单各一张，分两批补复核，打印各版样本与得分
python3 scripts/acceptance_monthly_report.py
# （产物落在 tmp/monthly_acceptance/：两版报告 JSON、队列对比、台账导出、acceptance_result.json）

# 月报 CLI 单步操作（数据库用全局 --db-path 指定，需放在 monthly 子命令之前）
PYTHONPATH=src python3 -m mycelium_spawn_recall.cli --db-path tmp/monthly.sqlite monthly acceptance
PYTHONPATH=src python3 -m mycelium_spawn_recall.cli monthly review --input sample_data/monthly_reviews_acceptance.json
PYTHONPATH=src python3 -m mycelium_spawn_recall.cli monthly publish --period 2026-12 --k 3 --cohort COHORT-ACCEPT-202612
PYTHONPATH=src python3 -m mycelium_spawn_recall.cli monthly show --report-no MR-202612-001
PYTHONPATH=src python3 -m mycelium_spawn_recall.cli monthly reproduce --report-no MR-202612-001
PYTHONPATH=src python3 -m mycelium_spawn_recall.cli monthly compare --a MR-202612-001 --b MR-202612-002 --cohort COHORT-ACCEPT-202612

# 运行 CLI 演示与各子命令
PYTHONPATH=src python3 -m mycelium_spawn_recall.cli demo
PYTHONPATH=src python3 -m mycelium_spawn_recall.cli degraded
PYTHONPATH=src python3 -m mycelium_spawn_recall.cli recall --query "猴头菇 木屑 接种量 20ml/L 冷链 3°C 120袋"
PYTHONPATH=src python3 -m mycelium_spawn_recall.cli rules show
PYTHONPATH=src python3 -m mycelium_spawn_recall.cli eval

# 启动 HTTP JSON API（默认监听 0.0.0.0:8000，Compose 映射至宿主机 20011）
PYTHONPATH=src python3 -m mycelium_spawn_recall.server
```

## HTTP API 端点

- `GET /healthz`：服务健康检查、SQLite WAL 状态、降级标记与当前 `config_hash`
- `GET /routes`：可用路由列表
- `POST /api/recall/dispatch`：执行接种请求解析、三路召回、杂菌/超温拦截、IPS/OOD 打分、配额分配与台账落盘
- `POST /api/gate/inspect`：独立批量核验绿霉杂菌批检与冷链半开窗有效期
- `POST /api/scorer/calibrate`：独立执行 IPS 去偏、稳定 Softmax 与 Helmholtz OOD 拒识
- `GET /api/rules/active` / `POST /api/rules/publish` / `POST /api/rules/rollback`：规则查询、乐观锁发版与回滚
- `GET /api/ledger/entries` / `GET /api/ledger/verify` / `POST /api/ledger/export`：台账查询、哈希链验真与原子 JSON 导出
- `POST /api/eval/run`：运行离线检索评测切片
- `POST /api/monthly/reviews` / `GET /api/monthly/reviews`：复核记录幂等补录（同 `review_id` 并发重试只生效一次，内容冲突返回 409）与查询
- `POST /api/monthly/reports/publish` / `GET /api/monthly/reports` / `GET /api/monthly/reports/{report_no}` / `POST /api/monthly/reports/{report_no}/reproduce`：月报版本发布、按原编号取冻结快照与重算复现
- `POST /api/monthly/cohorts` / `GET /api/monthly/cohorts` / `GET /api/monthly/cohorts/{cohort_id}`：固定派发单队列定义与查询
- `POST /api/monthly/compare`：两份月报版本在同一组派发单队列上的逐单对齐与队列聚合对比

## 菌种调拨月报契约（`monthly_report`）

- **精排顺序入台账**：每次 `POST /api/recall/dispatch` 的哈希链事件 `SPAWN_DISPATCH_AND_GATE` 载荷新增 `fine_ranking`（按融合名次的 `lot_id`/`rrf_score`）与 `ranking_rule`（发单时的 `version_seq`、`config_hash`、`calibration_mode`、`rrf_k`）及 UTC `period`。月报只用这份快照构造 `EvalQueryCase.predicted_ids`；规则换版后用新规则重算旧单得到的顺序即使不同，也不会改写旧单月报。
- **复核幂等**：复核以客户端 `review_id` 为主键落 `dispatch_reviews` 表并追加一条 `REVIEW_SUPPLEMENT_RECORDED` 台账事件；并发/重试同一份复核仅首条生效，其余返回 `duplicate=true`；同号不同内容返回 409。同一派发单的多份复核按到达顺序合并，同批号成绩以最新复核为准（迟到复核可修订）。
- **部分菌株发布闸门**：按 `YYYY-MM` 期内派发单分组到菌株（bucket = strain_code）。某菌株的全部派发单都有复核才判 `READY` 并纳入本期发布；`PARTIAL`/`MISSING` 菌株进入 `withheld_strains` 并写明原因，其成绩不进发布版。评测仍复用 `mycelium_recall_eval` 的空集/全负安全口径。
- **编号即版本、原号可复现**：每次发布分配 `MR-YYYYMM-NNN`（期内单调 edition），完整快照（纳入样本、冻结顺序、合并后 relevance、逐例诊断、桶/总指标、内容哈希）落 `monthly_report_snapshots` 并追加 `MONTHLY_REPORT_PUBLISHED` 台账事件。已发布版本不可变；`GET /api/monthly/reports/{report_no}` 凭原编号取回同一快照，`reproduce` 用快照内嵌用例重跑评测并比对指标。迟到复核触发的再发布产生新编号新版本，旧编号版本原样可查。
- **跨期/跨版同一组派发单**：对比必须带 `cohort_id`（或显式 `dispatch_ids`），队列是一组经台账校验的固定派发单；对比两侧都只在该 ID 集合上聚合评测，缺失样本逐单对齐为 `NOT_INCLUDED`，绝不静默换样。`compare_periods` 可按两个月份的最新版本做跨期对比。

验收脚本 `scripts/acceptance_monthly_report.py` 用 `sample_data/monthly_reviews_acceptance.json` 走完整链路：两张派发单（猴头菇 `DISP-HERI-202612-01`、羊肚菌 `DISP-MORC-202612-01`）→ 规则 v2 换版并重算对比 → 8 线程并发提交猴头菇复核（仅生效 1 次）→ 发布 `MR-202612-001`（仅 HERI-01：Recall@3=1.0、NDCG@3≈0.665315、MRR=0.5）→ 第二批迟到羊肚菌复核 + 重复重试 → 发布 `MR-202612-002`（HERI 同分 + MORC-07 1.0/1.0/1.0，总 NDCG≈0.832658、MRR=0.75）→ 原号复现与固定队列对比，12 项检查全部通过。
