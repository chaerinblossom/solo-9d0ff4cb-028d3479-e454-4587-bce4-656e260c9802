# Dependency Alert API

值班工程师面对一串服务故障告警时，需要先处理真正的**上游根因故障**，同时保留尚未恢复的
下游告警但予以抑制。本服务用 **FastAPI + SQLite（WAL）** 实现：

- 整版提交服务依赖图（`A` 依赖 `B`，则 `B` 是 `A` 的上游）；
- 带**每服务递增正整数序号**上报故障 / 恢复，支持幂等重试、冲突拒绝、迟到不回退；
- **按服务的采集器租约**：首次领取返回递增任期号、到期时间与当前上报序号；只有持有人可
  续期，只有过期后其他采集器才能接手并取得更高任期；旧任期的高序号 / 同号重试一律拒绝
  且不改动任何状态；
- 查询时动态计算**需处理故障**与**被抑制故障**及其上游根因；
- 替换依赖图时按服务名保留状态与租约，恢复后下游自动重新归类，无需重报；
- 所有写操作走序列化事务，并发上报 / 换版 / 领取 / 续期 / 查询不会混合不同已提交状态。

## 运行

### Docker Compose（推荐）

```bash
docker compose up --build
# API:   http://localhost:8000
# 文档:  http://localhost:8000/docs   （Swagger UI，可直接操作）
# 健康:  http://localhost:8000/health
```

SQLite 数据文件保存在命名卷 `alert-data`（容器内 `/data/alerts.db`）。

### 本地直接运行

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
ALERT_DB_PATH=./data/alerts.db uvicorn app.main:app --host 0.0.0.0 --port 8000
```

## 接口

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `POST` | `/graph` | 整版替换依赖图。校验失败（环路 / 未知引用 / 重名 / 重边 / 自依赖）返回 `422` 并**保留旧版** |
| `GET` | `/graph` | 读取当前已提交图（含内部修订号 `revision`） |
| `POST` | `/reports` | 上报故障 / 恢复（已领取租约的服务必须携带当前任期与持有人） |
| `POST` | `/services/{service}/lease/claim` | 领取 / 接手服务的采集租约，返回任期、到期时间与当前序号 / 状态 |
| `POST` | `/services/{service}/lease/renew` | 持有人续期（任期不变） |
| `GET` | `/services/{service}/lease` | 查看当前租约（持有人、任期、是否仍有效） |
| `GET` | `/alerts` | 查询告警分类（需处理 / 被抑制 / 根因 / 路径） |
| `POST` | `/admin/reset` | 清空全部数据（测试 / 运维辅助） |
| `GET` | `/health` | 健康检查 |

### 提交依赖图

```json
POST /graph
{
  "version": "v1",
  "services": [
    {"name": "A", "dependencies": ["B", "C"]},
    {"name": "B", "dependencies": ["D"]},
    {"name": "C", "dependencies": ["D"]},
    {"name": "D", "dependencies": []}
  ]
}
```

`dependencies` 中列出的是**上游**服务；所有被引用服务必须在同一次提交中出现，
整图必须是 DAG（Kahn 算法检环）。每次成功提交 `revision` 递增。

### 上报故障 / 恢复

```json
POST /reports
{"service": "B", "seq": 7, "status": "fault"}
```

序号 `seq` 为**每个服务各自维护的严格递增正整数**，规则：

| 情况 | 结果 |
| --- | --- |
| `seq > last_seq` | 应用新状态 |
| `seq == last_seq` 且内容相同 | 幂等重试，`applied=false, duplicate=true`，状态不变 |
| `seq == last_seq` 但内容不同（fault/recover 互斥） | `409 conflict`，状态不变 |
| `seq < last_seq`（迟到上报） | `409 conflict`，**绝不回退状态** |
| 服务不在当前图中 | `404 unknown_service` |
| `seq <= 0` | `422`（请求体校验） |

序号允许有空洞（如 1 之后直接 3）。每次上报（含被拒绝的）都写入 `events` 审计表。

服务领取租约后，上报需额外携带**当前任期**（`collector_id` 可选，若提供必须是持有人；
未领取的服务可省略两者）：

```json
POST /reports
{"service": "B", "seq": 7, "status": "fault", "term": 3, "collector_id": "collector-1"}
```

## 采集租约（按服务，主备切换防回摆）

一台采集器开始负责某服务前先**领取租约**。租约按**服务名**持久化在 SQLite 中，与图版本
无关；进程重启、换图都不会丢失租约或任期历史。

```json
POST /services/A/lease/claim
{"collector_id": "collector-1", "ttl_seconds": 30}
```

```json
{
  "service": "A", "term": 3, "collector_id": "collector-1",
  "expires_at": "2026-11-18T09:31:40.205Z", "expires_at_ms": 1794994300205,
  "ttl_seconds": 30.0, "server_now": "2026-11-18T09:31:10.205Z",
  "server_now_ms": 1794994270205,
  "last_seq": 100, "status": "down", "renewed": false
}
```

领取 / 续期规则：

| 情况 | 结果 |
| --- | --- |
| 该服务从未被领取 | 创建租约，`term = 1` |
| 租约有效，持有人为自己 | 续期，`term` **不变** |
| 租约有效，持有人是其他实例 | `409 lease_held`，任何状态都不变 |
| 租约已过期 | 接手成功，`term = 旧 term + 1` |
| 续期时 term / collector 不匹配 | `409 lease_invalid` |
| 续期时租约已过期 | `409 lease_expired`，必须重新 claim 取得更高任期 |
| 服务不在当前图中 | `404 unknown_service` |

上报（`/reports`）的围栏规则：

| 情况 | 结果 |
| --- | --- |
| 服务**从未被领取** | 按原方式上报，无需 term（兼容旧行为） |
| 服务已被领取，但未带 `term` | `409 lease_required` |
| `term` 不是当前任期（旧的或从未签发） | `409 lease_invalid` |
| `term` 正确，但随附的 `collector_id` 不是持有人 | `409 lease_invalid`（`collector_id` 可省略，任期本身就是围栏） |
| 当前任期已到期 | `409 lease_expired`（同号幂等重试也不接受） |
| 当前任期有效 | 按原序号 / 幂等 / 冲突规则处理 |

关键保证：

- **旧实例补发更高序号也不能重新触发故障。** 围栏校验在读写序号**之前**、在同一个
  `BEGIN IMMEDIATE` 事务内完成；被拒的上报不会写 `service_state`、不会推进序号、不会写
  `events`，因此 `/alerts` 完全不变。
- **任期只增不减，且就地更新。** 接手把 `service_leases` 的同一行更新为 `term + 1`；
  旧任期不存在可被“复活”的副本。
- **时钟不回退。** 到期判断使用数据库中的单调高水位 `lease_clock`（取持久值与当前时钟的
  较大者）。观察到期的一方会把该观察随事务提交，所以进程重启或系统时钟回拨都不会让刚
  过期的任期重新生效。
- **换图保留同名服务租约**，包括服务被移除后重新加入的情况。
- **原子性。** 领取 / 续期 / 上报都在单个事务内完成；写入失败整体回滚，不会留下半份租约
  或半份上报。

`POST /admin/reset` 会清空全部数据，包括租约（任期编号从 1 重新开始，等价于全新部署）；
`lease_clock` 的单调高水位刻意保留，保证与时间相关的到期判断不会回退。

### 查询告警

```json
GET /alerts
{
  "graph_revision": 1,
  "graph_version": "v1",
  "services": ["A", "B", "C", "D"],
  "actionable_faults": [{"service": "D", "last_seq": 1}],
  "suppressed_faults": [
    {
      "service": "B",
      "last_seq": 1,
      "root_causes": ["D"],
      "paths": [["B", "D"]]
    }
  ],
  "down_services": ["B", "D"],
  "unreported_services": ["C"],
  "healthy_services": []
}
```

## 抑制规则（核心语义）

1. 只有当前仍处于故障（down）状态的服务才会出现在 `actionable_faults` 或
   `suppressed_faults` 中，两类互斥且并集恰为全部 down 服务。
2. **根因**：故障且没有任何故障上游的服务。根因永远是需处理故障。
3. 一个非根因故障被抑制，当且仅当存在一条到达某根因的依赖路径，且**路径上每个节点都
   处于故障中**。
4. 健康节点或**从未上报**的节点会截断路径：其下游即使故障也不能经由该路径被抑制；
   若所有路径都被截断，该故障仍归入需处理。
5. 分类是查询时根据当前图 + 当前状态**动态计算**的。服务恢复、依赖图换版后立即重新
   归类，不需要下游重新上报。

## 换版与状态保留

- 服务状态（up/down、最后序号）独立于图存储，按服务名为主键。换版后同名服务的状态与
  序号历史原样保留；被移除服务的状态行不删除但不会出现在查询中，将来重新加入时恢复可见。
- 采集租约同样按服务名存储，换图保留；被移除服务的租约在重新加入时仍生效（任期不变），
  旧任期依然被围栏拒绝。
- 新图中首次出现的服务归入 `unreported_services`，且处于“未领取”状态，可按原方式上报，
  也可先领取租约。

## 并发模型

- SQLite 开启 WAL；每个写事务以 `BEGIN IMMEDIATE` 开始，写者全局串行化，遇
  `SQLITE_BUSY` 短时重试。领取、续期、接手与上报因此共享同一串行化边界：任一瞬间只有
  一个租约代际可见。
- 读事务持有单一已提交快照，因此换版与查询并发时，每次 `/alerts` 看到的节点集、边与
  修订号必然属于同一个已提交版本，不会出现混合状态。
- 每个请求使用独立的线程级连接，请求结束即关闭。

## 自测

三组自测，均不引入额外依赖：

```bash
# 1) 端到端 HTTP 自测（需先启动服务）
python3 tests/selftest.py
BASE_URL=http://localhost:8000 python3 tests/selftest.py

# 2) 服务层直接调用：写失败回滚、时钟回拨、换图保留租约等
PYTHONPATH=.:.pylibs python3 tests/unit_check.py

# 3) 真实进程重启：同一 SQLite 文件上先后启动三个服务进程
PYTHONPATH=.:.pylibs python3 tests/restart_check.py
```

`tests/selftest.py` 覆盖：图校验与原子替换、序号幂等 / 冲突 / 迟到语义、全故障路径抑制与
健康 / 未上报截断、恢复即时重分类、换版状态保留、**租约领取 / 续期 / 到期接手 / 旧任期
高序号拒绝 / 换图保留任期**，以及并发场景：多采集器抢领、接手与旧任期上报竞争、多代
领取代际竞争、同序号并发重试、多序号乱序竞争、并发换版、换版与查询交错。

`tests/unit_check.py` 用真实事务验证：注入写失败后无半份租约 / 无半份上报、被拒任期不写
事件表、过期任期在时钟回拨后仍失效、换图（含删除后重加）保留租约。

`tests/restart_check.py` 结束旧进程再起新进程，验证租约、任期、序号跨重启保持，旧任期在
重启后仍不能上报，接手后任期严格递增。

## 目录结构

```
app/
  main.py            FastAPI 路由与异常映射
  database.py        SQLite 连接、schema（含租约表）、事务管理
  graph_service.py   图校验、整版替换、告警分类
  lease_service.py   按服务采集租约：领取 / 续期 / 到期接手 / 上报围栏
  report_service.py  上报序号语义 + 租约校验
  schemas.py         Pydantic 模型
  errors.py          领域错误
tests/
  selftest.py        端到端自测（标准库，需运行中的服务）
  unit_check.py      服务层原子性 / 时钟 / 换图检查
  restart_check.py   跨进程重启检查
Dockerfile, docker-compose.yml, requirements.txt
```
