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
