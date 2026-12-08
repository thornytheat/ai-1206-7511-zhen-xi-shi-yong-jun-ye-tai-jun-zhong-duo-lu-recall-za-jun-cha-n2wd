# 接口与数据契约规范 (`mycelium_spawn_recall`)

## 1. 请求解析契约 (`spawn_req_parser`)

- **输入**：原始文本 `raw_text` 及可选覆盖字段 `room_demands`、`preferred_substrates`。
- **字符与字节偏移守恒**：所有抽取 `CharByteSpan` 必须满足 `raw_text[char_start:char_end] == raw_text.encode("utf-8")[byte_start:byte_end].decode("utf-8")`。
- **单位折算**：
  - 接种量：`mL/L`、`cc/L`、`毫升/升` 直接取数值；`%`（体积比）乘以 `10.0` 折算为 `ml_per_liter`。有效区间 `(0.0, 250.0]`。
  - 冷链温度：`°C`/`℃`/`度` 直接取数值；`°F` 按 `(f - 32) * 5 / 9` 折算；`K` 按 `k - 273.15` 折算。有效区间 `[-20.0, 45.0]`。

## 2. 三路召回与融合契约 (`strain_lot_recall`)

- **三路通道**：`substrate_dense`（稠密余弦）、`morphology_sparse`（稀疏 BM25）、`fruiting_yield_hist`（历史出菇先验）。
- **校准与融合**：支持 `quantile`、`zscore` 与 `hybrid` 三种单通道分数校准；融合分采用加权 RRF（`weight / (rrf_k + rank)`）。
- **尺度不变性**：将任一通道原始得分整体乘以正标量 `100.0`，各候选的校准后名次与最终 RRF 排序顺序保持严格一致。

## 3. 杂菌批检与冷链半开窗门控契约 (`trichoderma_expiry_gate`)

- **时间窗语义**：全部时间戳经 `datetime.fromisoformat` 解析后折算至 UTC；有效放行区间定义为半开区间 `[valid_from_utc, valid_until_utc)`。
  - `check_time_utc == valid_from_utc` → 允许放行（若未触发其他拦截）。
  - `check_time_utc == valid_until_utc` → 判为过期拦截 (`SHELF_LIFE_EXPIRED`)。
- **重叠冲突**：同批号多条检验/有效窗存在交集（`max(start_a, start_b) < min(end_a, end_b)`）时，抛出或标记 `OVERLAP_WINDOW_CONFLICT`。
- **禁售原因枚举**：`TRICHODERMA_CONTAMINATED`、`SEAL_COMPROMISED`、`COLD_CHAIN_EXCURSION`、`COLD_FREEZE_INJURY`、`SHELF_LIFE_EXPIRED`、`NOT_YET_RELEASED`、`OVERLAP_WINDOW_CONFLICT`。

## 4. IPS 去偏、数值稳定与 OOD 契约 (`mycelium_ips_scorer`)

- **IPS 去偏**：采用截断逆倾向权重 `1.0 / max(propensity, min_propensity)`，支持自归一化（SNIPS）。
- **数值稳定**：在 Logits 绝对值达 `500` 时，执行 `m = max(scaled); m + log(sum(exp(x - m)))`，相对 50 位 `Decimal` 基准绝对误差 `< 1e-6`。
- **OOD 拒识**：计算 Helmholtz 自由能 `free_energy = -temperature * stable_logsumexp(logits / temperature)`，当 `free_energy > ood_energy_threshold` 时输出 `ood_rejected = True` 及 `OOD_REJECTED` 标记。

## 5. 最大余额菌袋配额契约 (`bag_quota_balancer`)

- **守恒不变量**：若所有参与分配菇房的需求总量为 `D`，且合格菌种批号的总可用袋数为 `C`，则最终 `sum(plan.allocated_bags) == min(D, C)`，且每个批号分配袋数不超过其 `available_bags`。

## 6. 规则版本乐观锁与台账哈希链契约

- **乐观锁**：`publish` / `rollback` 在 `BEGIN IMMEDIATE` 内校验 `expected_version == active_version_seq`；不匹配时回滚事务并抛出 `StaleVersionConflictError`（HTTP 409）。
- **缓存失效**：每次状态变更计算新 `config_hash`（SHA-256），同步调用门控、打分与台账模块的 `invalidate_cache(new_config_hash)`。
- **哈希链**：台账第 `n` 条记录的 `prev_hash` 必须等于第 `n - 1` 条记录的 `entry_hash`（首条为 64 个 `'0'`），`entry_hash` 由 `seq_no`、`event_type`、`config_hash`、`payload_json`、`created_at_utc`、`prev_hash` 规范序列化后取 SHA-256 得到。

## 7. 菌种调拨月报契约 (`monthly_report`)

- **精排顺序冻结**：`SPAWN_DISPATCH_AND_GATE` 台账事件载荷必须包含 `fine_ranking`（按融合名次升序的 `{rank, lot_id, strain_code, strain_name, rrf_score, raw_logit_estimate}`）、`ranking_rule`（发单时 `version_seq`、`config_hash`、`calibration_mode`、`rrf_k`）、`check_time_utc` 与 UTC `period`（`YYYY-MM`）。月报构造 `EvalQueryCase.predicted_ids` 时只允许读取该快照，禁止用当前规则重新召回排序。
- **复核幂等**：复核记录以 `review_id` 为幂等键写入 `dispatch_reviews`（主键）。并发或重试提交同一 `review_id`：内容哈希一致时仅首条插入并追加一条 `REVIEW_SUPPLEMENT_RECORDED` 台账事件，其余返回 `applied=false, duplicate=true`；内容哈希不一致抛出 `ReviewIdempotencyConflictError`（HTTP 409）。同一 `dispatch_id` 多份复核按 `rowid`（到达）顺序合并 `relevance_map`，同一 `lot_id` 以最新复核成绩为准。
- **菌株发布闸门**：期内派发单按 `strain_code` 分桶。菌株下全部派发单均存在至少一份含非空 `items` 的复核时 readiness=`READY`（可发布）；部分覆盖为 `PARTIAL`，无复核为 `MISSING`。发布版 `published_strains` 仅含 `READY` 菌株，其余进入 `withheld_strains`（含 `reason` 与覆盖计数）；无任何 `READY` 菌株时 `publish` 抛出 `NO_PUBLISHABLE_STRAIN`（HTTP 422），不产生空月报。
- **报告编号与不可变版本**：报告号 `MR-YYYYMM-NNN`，`NNN` 为该期 `edition`（从 001 单调递增，`(period, edition)` 唯一）。快照（`cases` 冻结输入、逐例诊断、桶与总指标、菌株分区、发布/扣发清单、队列引用）以规范 JSON 存储于 `monthly_report_snapshots` 并带 `content_hash`（对除 `content_hash`、`ledger_seq_no` 外的主体取 SHA-256），同时追加 `MONTHLY_REPORT_PUBLISHED` 台账事件。已发布报告只能按原编号 `GET` 取回；`reproduce` 必须用快照内嵌 `cases` 经 `MyceliumRecallEvaluator` 重算并与存储 `metrics` 完全一致。迟到复核触发的再发布生成新编号新版本，旧编号快照与得分保持不变。
- **固定队列对比**：`compare_reports` / `compare_periods` 必须接收 `cohort_id`（`report_cohorts` 中经台账校验的有序派发单集合）或显式 `dispatch_ids`；两侧对齐与队列聚合都只使用这同一组派发单 ID。某版本未纳入的派发单在对齐表中标记 `NOT_INCLUDED` 并给出扣发原因，不得用其他派发单替代；返回 `membership_consistent` 与逐单 `metric_delta`。
