# Redis Cluster 扩槽迁槽 · 双节点演练（FastAPI + 双 SQLite）

值班视角的迁槽清点演练：模拟 Redis Cluster 扩容时把槽从**源节点 `node-a`** 迁到
**目标节点 `node-b`**。两个逻辑节点各用一个独立的 SQLite 库存存放“已归槽的样例键”。
复制与删源是两个独立步骤，**目标端有键才允许删源**；清点时每个槽返回三份同点名单：

| 名单 | 含义 | 迁槽中的典型时刻 |
|---|---|---|
| `source_only` | 只在源端 node-a | 已归槽但**还没复制** |
| `both` | 两边都有 | **已复制、仍留在源节点**（值班最关心的状态） |
| `target_only` | 只在目标端 node-b | 源键已删、槽已切到目标 |

无法核实的槽返回 `status: "pending_check"`（待查），三份名单为 `null`，其余槽照常返回。

## 快速开始（Docker Compose，推荐）

```bash
docker compose up --build
# 打开交互式文档： http://localhost:8000/docs
# 首页清点面板：     http://localhost:8000/
# 健康检查：         http://localhost:8000/health
```

数据保存在命名卷 `redis-slot-drill-data`（容器内 `/app/data`，含
`node-a.sqlite3`、`node-b.sqlite3`、`control.sqlite3`）。复位演练：

```bash
curl -X POST http://localhost:8000/api/drill/reset -H 'Content-Type: application/json' -d '{}'
```

停止：`docker compose down`（保留数据）；彻底清空：`docker compose down -v`。

## 本地直接运行（无 Docker）

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
export DRILL_DATA_DIR=./data          # 可选，默认 ./data
uvicorn app.main:app --host 0.0.0.0 --port 8000
```

> 本仓库在 Python 3.11 上开发与自测；Docker 镜像使用 `python:3.12-slim`。
> 注意：容器 CMD 为单 uvicorn worker，这是“同点快照”进程内锁成立的前提。

## 在 /docs 试跑（推荐顺序）

打开 <http://localhost:8000/docs>，按标签分组操作；或直接用脚本：

```bash
bash scripts/smoke.sh                 # 自动等待服务并跑 43 项端到端断言（含删源原子性）
# 或： python3 scripts/smoke.py
```

手工 curl 主线（样例键 `order:{batch-001}:meta` 用 Redis CRC16 算法落在槽 **4877**，
同 tag 的 4 个键同槽）：

```bash
B=http://localhost:8000
curl -s -X POST $B/api/drill/reset -H 'Content-Type: application/json' -d '{}'
curl -s $B/api/inventory/slots/4877 | python3 -m json.tool      # 初始：4 键全在 source_only

# 步骤一：复制（不删源）
curl -s -X POST $B/api/migration/replicate \
  -H 'Content-Type: application/json' -d '{"key":"order:{batch-001}:meta"}'
curl -s $B/api/inventory/slots/4877 | python3 -m json.tool      # meta 出现在 both

# 守卫：目标端没有 items 键，删源被 409 拒绝，源键不动
curl -s -i -X POST $B/api/migration/delete-source \
  -H 'Content-Type: application/json' -d '{"key":"order:{batch-001}:items"}'

# 步骤二：目标已有 meta，删源成功 -> meta 进入 target_only
curl -s -X POST $B/api/migration/delete-source \
  -H 'Content-Type: application/json' -d '{"key":"order:{batch-001}:meta"}'

# 整槽批量：先整槽复制，再逐键守卫删源（未复制的键进 blocked）
curl -s -X POST $B/api/slots/4877/replicate
curl -s -X POST $B/api/slots/4877/delete-source

# 待查演练：把槽 1425 在 node-b 上注入读故障 -> 该槽 pending_check，其余槽正常
curl -s -X POST $B/api/drill/faults -H 'Content-Type: application/json' \
  -d '{"scope":"slot","slot":1425,"node":"node-b","mode":"block_read"}'
curl -s $B/api/inventory | python3 -m json.tool
curl -s -X DELETE $B/api/drill/faults
```

## API 一览

| 方法与路径 | 作用 |
|---|---|
| `GET /health` | 健康检查、版本、数据目录、台账版本 |
| `GET /` | 内置清点面板（三份名单 + 一键迁移/故障演示，原生 JS） |
| `GET /docs` / `/redoc` / `/openapi.json` | Swagger / ReDoc / OpenAPI |
| `GET /api/overview` | 双节点键数、槽数、故障、跟踪槽数 |
| `GET /api/slots` / `GET /api/slots/{slot}` | 槽位阶段与计数摘要/详情 |
| `GET /api/keys?node=node-a\|node-b&slot=&key=` | 直接查看某节点 SQLite 库存 |
| `GET /api/inventory[?slot=N]` | **同点清点全部（或单个）已跟踪槽**，返回快照信封 |
| `GET /api/inventory/slots/{slot}` | 单槽同点清点 |
| `POST /api/migration/replicate` | 复制单键 源→目标（不删源，幂等） |
| `POST /api/migration/delete-source` | 删源单键；目标无键 → `409 target_key_missing`；可选 `require_value_match`；**源删/版本/成功流水/槽位切换原子入账，台账失败可重试、重复提交幂等** |
| `POST /api/slots/{slot}/replicate` | 整槽复制源端全部键 |
| `POST /api/slots/{slot}/delete-source` | 整槽逐键守卫删源，未满足者列入 `blocked`（每键独立原子，中断后可整槽重试） |
| `POST /api/drill/reset` | 清空库存/台账/故障并重新灌入 21 个样例键（17 个槽） |
| `POST /api/drill/seed` | 幂等补齐样例键 |
| `POST /api/drill/keys` | 追加自定义样例键（自动 CRC16 算槽并登记） |
| `GET/POST/DELETE /api/drill/faults` | 查看/注入/解除故障：库存读故障（待查）与**台账写故障（`scope=ledger`，验证删源原子性）** |
| `GET /api/audit/events` | 复制、删源、守卫拦截、故障注入的审计流水 |

## 删源的原子性是怎么保证的（三阶段协调事务）

三个 SQLite 文件（node-a、node-b、control）无法用单条数据库事务覆盖，删源改用
**台账里的持久化删源意向（`delete_journal` 表）做协调者**，每个键一次删源分三阶段：

1. **阶段一·意向落盘**：先在台账写一条 `pending` 意向并提交。台账不可写时在触碰源键
   之前就报错（`503 ledger_unavailable`），源键、槽位状态、版本、成功流水全部原样保留。
2. **阶段二·源端删除**：删除 node-a 上的键（SQLite 单库原子事务）。删除失败则撤销意向，
   回到完整提交前状态。
3. **阶段三·台账入账**：在台账的**单个事务**里同时完成 版本 +1、（槽内最后一个源键时）
   槽位切换 `target_owned`、意向转 `committed`、写一条 `delete_source/deleted` 成功流水。
   任一步失败整体回滚，意向保持 `pending`。

保证的性质：

- **一起生效**：源端删除、版本递增、成功流水同生共死；删的是槽内最后一个源键时，
  槽位切换也在同一事务入账，不会出现“键没了但槽还挂在源端”。
- **失败可重试**：台账写入失败接口报错且现场完整，故障解除后原样重试即可。
- **重启可恢复**：服务启动时扫描 `pending` 意向——源键还在就撤销（提交前），
  源键已删就幂等补入账（提交后）。每个键重启后只可能处于完整的提交前/提交后状态。
- **重复提交只记一次**：意向主键保证成功流水唯一；对已提交的删源再次调用，返回
  `outcome=already_deleted` 的幂等回放，不新增版本与流水。
- **规则不变**：目标键检查（409）、单键可选 `require_value_match` 值校验、
  整槽逐键处理（未满足者进 `blocked`）全部保留。

台账故障演练（`POST /api/drill/faults`）：

- `{"scope":"ledger","mode":"block_write"}`：台账持续写失败，删源在阶段一被拒、
  现场完整保留；`DELETE /api/drill/faults` 解除后重试成功。
- `{"scope":"ledger","mode":"fail_commit"}`：仅让下一次删源的阶段三提交失败一次
  （模拟提交途中掉电/退出），用于验证重启恢复与幂等续做。

## 同点时点是怎么保证的

1. **进程内可重入锁**：所有迁槽写步骤与每次清点都在同一把 `threading.RLock` 内，
   清点计算三份名单期间不会有任何复制/删源插入（线性化时点）。
2. **跨库单读事务**：清点用一条 SQLite 连接 `ATTACH` 两个节点库，显式 `BEGIN` 后
   在同一读事务里读取同槽两边数据（WAL + busy_timeout）。
3. **快照信封**：每次清点返回唯一 `snapshot_id`、UTC `taken_at` 和台账单调
   `cluster_version`，便于核对与审计。
4. **待查不编造**：任一边读取被故障开关阻断或抛出 SQLite 错误时，该槽
   `status=pending_check`、三份名单与计数为 `null`；逐槽捕获，不影响其他槽。

槽位号使用与 Redis 一致的 CRC16（`CRC16(key) % 16384`，支持 `{hash tag}`），
已用 `crc16("123456789")==0x31C3`、`KEYSLOT foo==12182`、`KEYSLOT hello==866` 核对。

## 测试

```bash
pip install -r requirements-dev.txt
pytest tests/ -v          # 38 个用例：算法、流程、守卫、待查、并发交错、删源原子性/崩溃恢复、冒烟子进程
bash scripts/smoke.sh     # 对已启动服务的 43 项端到端断言
ruff check app tests scripts/smoke.py scripts/crash_driver.py   # lint（B008 为 FastAPI Depends 惯用法，已配置忽略）
```

### 删源原子性手工验证（台账失败重试 + 提交中断恢复）

```bash
B=http://localhost:8000
curl -s -X POST $B/api/drill/reset -H 'Content-Type: application/json' -d '{}'
curl -s -X POST $B/api/slots/4877/replicate
# 删到槽内只剩 meta 一个源键（最后一键删除时应连同槽位切换一起入账）
for k in items payment shipping; do
  curl -s -X POST $B/api/migration/delete-source -H 'Content-Type: application/json' \
    -d "{\"key\":\"order:{batch-001}:$k\"}" >/dev/null
done

# 1) 台账持续写故障：删源 503，源键/版本/槽位/流水全保留
curl -s -X POST $B/api/drill/faults -H 'Content-Type: application/json' \
  -d '{"scope":"ledger","mode":"block_write"}'
curl -s -i -X POST $B/api/migration/delete-source -H 'Content-Type: application/json' \
  -d '{"key":"order:{batch-001}:meta"}'   # 503 ledger_unavailable
curl -s -X DELETE $B/api/drill/faults
curl -s -X POST $B/api/migration/delete-source -H 'Content-Type: application/json' \
  -d '{"key":"order:{batch-001}:meta"}'   # 解除后重试成功

# 2) 一次性提交失败：模拟提交途中退出，重试幂等续做，成功流水只一条
curl -s -X POST $B/api/drill/reset -H 'Content-Type: application/json' -d '{}'
curl -s -X POST $B/api/migration/replicate -H 'Content-Type: application/json' \
  -d '{"key":"order:{batch-001}:meta"}'
curl -s -X POST $B/api/drill/faults -H 'Content-Type: application/json' \
  -d '{"scope":"ledger","mode":"fail_commit"}'
curl -s -i -X POST $B/api/migration/delete-source -H 'Content-Type: application/json' \
  -d '{"key":"order:{batch-001}:meta"}'   # 503（源删已落盘、台账未入账）
curl -s -X POST $B/api/migration/delete-source -H 'Content-Type: application/json' \
  -d '{"key":"order:{batch-001}:meta"}'   # 续做成功
curl -s -X POST $B/api/migration/delete-source -H 'Content-Type: application/json' \
  -d '{"key":"order:{batch-001}:meta"}'   # already_deleted，幂等回放
```

> 进程在提交中途被杀死（`DRILL_CRASH_POINT=after_intention|after_source_delete`，
> 见 `scripts/crash_driver.py`）后重启，服务在启动时自动收敛 `pending` 意向；
> 对应自动化用例见 `tests/test_delete_atomicity.py`。

详细实现说明、实测结果与未完成项见 **[DELIVERY.md](DELIVERY.md)**。
