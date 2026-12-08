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
- `configs/`：默认无菌拦截规则与液态菌种批次种子数据
- `sample_data/`：含 BOM、零宽字符、跨时区、绿霉超标与脏字段的混合测试样例

## 快速运行

```bash
# 运行全部单元测试
PYTHONPATH=src python3 -m unittest discover -s tests -v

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
