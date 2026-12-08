# 架构设计与数据流 (`mycelium_spawn_recall`)

## 系统定位

`mycelium_spawn_recall` 为菌菇工厂生产计划员与无菌质检员提供纯后端液态菌种调度与风险拦截服务。上游提交带菌种名称/代号、接种量（mL/L）、冷链目标温度（°C）、栽培基质与出菇房需求袋数的文本或结构化请求后，系统协同完成多路候选检索与质检禁售联动，输出分数校准后的可用菌种池、明确归因的禁售拦截单及不可篡改的审计凭证。

## 子包分层与无环依赖（DAG）

系统严格划分 8 个物理隔离的业务子包及顶层编排入口，跨子包仅通过 `contracts.py`、`service.py` 或 `__init__.py` 衔接，不存在反向依赖或循环引用：

1. **`spawn_req_parser`**（无跨子包依赖）：处理 UTF-8 BOM、零宽不可见字符、全角数字及多字节 Emoji，保留原始字符与 UTF-8 字节起止偏移，提取菌株代号、接种速率（折算为 `ml_per_liter`）、冷链温度（折算为 `target_temp_c`）、基质偏好及菇房需求量。
2. **`strain_lot_recall`**（依赖 `spawn_req_parser.contracts`）：对候选液态菌种批号运行三路异构召回——基质物理特征稠密余弦通道、菌株与菌丝形态稀疏 BM25 通道、历史出菇生物转化率先验通道；各通道独立进行分位数/Z-score 校准后执行加权 RRF 融合，保障任意单通道尺度缩放不影响最终排序。
3. **`trichoderma_expiry_gate`**（无跨子包依赖）：将各类 ISO-8601 时区时间戳统一折算为 UTC 半开区间 `[valid_from_utc, valid_until_utc)`，显式检出策略或批检记录的重叠窗口冲突；同时依据激活规则拦截绿霉菌落超标、封口破损、冷链高温超温或低温冻伤批号，生成结构化禁售拦截单；规则及判别结果按 `config_hash` 缓存。
4. **`mycelium_ips_scorer`**（依赖 `strain_lot_recall.contracts`）：对通过质检门控的菌种候选执行 IPS 逆倾向曝光去偏，避免高频常规菌株挤压珍稀品种曝光；在 `±500` 极端 Logits 下采用最大值平移 LogSumExp/Softmax 避免浮点溢出；基于温度缩放与 Helmholtz 自由能识别分布外异常批号并触发 OOD 拒识；结果按 `config_hash` 缓存。
5. **`bag_quota_balancer`**（依赖 `mycelium_ips_scorer.contracts`）：依据各出菇房菌袋需求与可用批号的剩余库存上限，使用 Hamilton 最大余额法分配整数菌袋配额，配合容量封顶重分配逻辑，严格满足总分配袋数守恒不变量。
6. **`spawn_trace_ledger`**（无跨子包依赖，复用 `sterile_wal_db`）：将派发单、禁售拦截单与规则变更以 SHA-256 哈希链形式写入 SQLite WAL 台账，提供全链验真、按 `config_hash` 绑定的摘要缓存，以及通过临时文件 `flush + os.fsync + os.replace` 实现的原子 JSON 导出。
7. **`sterile_rule_registry`**（依赖 `trichoderma_expiry_gate.service`、`mycelium_ips_scorer.service`、`spawn_trace_ledger.service`）：维护无菌规则与冷链阈值版本库；所有发版与回滚均在 SQLite WAL `BEGIN IMMEDIATE` 事务中核验 `expected_version` 乐观锁，并重新计算 `config_hash` 后向门控、打分与台账三个下游缓存广播失效。
8. **`mycelium_recall_eval`**（无跨子包依赖）：离线计算 Recall@k、NDCG@k 与 MRR，对空相关集、空预测列表与全负分桶分别建档计数，杜绝除零异常或指标虚高。
9. **`monthly_report`**（依赖 `mycelium_recall_eval`、`spawn_trace_ledger`、`sterile_wal_db` 与 `trichoderma_expiry_gate.service` 的 UTC 时间归一）：菌种调拨月报编排层。从哈希链派发事件的 `fine_ranking` 冻结快照构造评测用例（规则换版不重算旧单顺序）；以 `review_id` 主键 + `BEGIN IMMEDIATE` 事务实现复核并发补录的同一份只生效一次与内容冲突检测；按菌株复核覆盖度执行发布闸门；将每期报告写为带 `content_hash` 的不可变 `MR-YYYYMM-NNN` 版本并追加台账事件，支持原编号取回与内嵌用例重算复现；通过 `report_cohorts` 固定派发单集合，对任意两个报告版本/月份做同队列逐单对齐与聚合对比。验收走查见 `monthly_report/acceptance.py` 与 `scripts/acceptance_monthly_report.py`。

## 持久化与降级策略

- 顶层 `sterile_wal_db.py` 封装 SQLite WAL 初始化（`journal_mode=WAL`、`busy_timeout=5000`）与 `BEGIN IMMEDIATE` 事务上下文。
- 同一 SQLite 库内新增三张月报表：`dispatch_reviews`（`review_id` 主键幂等、按派发单/期索引）、`monthly_report_snapshots`（`report_no` 主键、`(period, edition)` 唯一、`content_hash` 与完整快照 JSON）、`report_cohorts`（固定派发单集合）；三张表与 `spawn_audit_chain` 同库同事务机制，月报发布与复核补录同时向哈希链追加事件。
- 当配置路径指向只读位置或被常规文件阻塞（无法创建父目录或打开数据库文件）时，系统自动切换至隔离临时目录或内存数据库，置 `degraded = True` 并记录 `fallback_reason`，确保无菌拦截与打分链路持续可用。
