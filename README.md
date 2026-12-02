# 组合 NFT 整包交割账本（FastAPI + SQLite 离线 API）

> 场景：组合 NFT 整包转手后，交割员要凭**装备号 + 流水号**核对其中某一件装备
> **在该笔入账之后属于谁、装配链是什么样**。
> 本项目用 FastAPI 提供离线 API，SQLite 持久化合成装备的期初持有人与全部入账流水，
> 并保证：装配不成环、只有最外层能过户、子件随包换主、拆出件及其下属归拆出前持有人、
> 操作地址按入账时点持有人核验（无效请求整笔退回）、重启后旧账可查、
> **整包过户写入量与包内件数无关、查旧账无须从头重放**。

---

## 1. 需求 → 实现对照

| 需求 | 实现位置 | 说明 |
| --- | --- | --- |
| FastAPI 离线 API | `app/main.py` | 运行期不访问任何外部服务；自带 `/docs` Swagger |
| SQLite 保存期初持有人 + 入账流水 | `app/db.py`、`equipment.initial_holder`、`transactions` | 每件装备的期初持有人永久保留；每笔被接受的操作一条流水 |
| 最外层可装进同一持有人的其他装备 | `POST /api/assembly/attach`（`app/service.py:attach`） | 子件必须当前无根父边；双方根包持有人必须相同 |
| 装配不能成环 | `attach` 中的父链回溯 + `CYCLE_DETECTED(400)` | 新增边 `child→parent` 前，沿 parent 父链若能走到 child 即拒绝 |
| 只有最外层能过户，子件随包换主 | `POST /api/transfer` | 根装备存在有效父边即 `NOT_OUTERMOST(409)`；归属只挂在根上 |
| 拆出一件，它和下属归拆出前持有人 | `POST /api/assembly/detach` | 闭当前边 + 为新根写一条 `since=本笔` 的归属版本，持有人取拆出前持有人；下属边不动，整棵子树随独立 |
| 按入账时持有人核验操作地址，无效整笔退回 | 四个写接口 + `writing_conn()` | 每个请求一个 `BEGIN IMMEDIATE` 事务；任何校验失败抛 `DomainError` → ROLLBACK，流水/边/归属版本均不落库 |
| 凭装备号 + 流水号查该笔入账后的装配链与持有人 | `GET /api/query/chain`（`chain_at`/`package_at`） | 版本化边区间 + 根归属版本时点查询，返回根→目标链、每节点持有人、整包成员 |
| 重启后也能查 | SQLite 文件 + Docker 命名卷 `nft-ledger-data:/data` | 测试 `test_persistence_survives_restart` 与独立进程重启验证均通过 |
| 整包过户写入量与件数无关 | `transfer` 只 `INSERT` 一条 `root_ownership` + 一条流水 | 不遍历、不更新任何子件；测试断言过户前后 `assembly_edges` 行数不变、归属版本仅 +1 |
| 查旧账无须从头重放 | 版本化边（`attached_seq/detached_seq`）+ 归属版本表 + 索引 | 历史还原只沿目标装备自己的父链逐跳做索引查询；`EXPLAIN QUERY PLAN` 确认走索引 |
| Docker Compose 启动 + 演示请求 | `Dockerfile`、`docker-compose.yml`、`demo.sh`、`scripts/demo.py`、`demo/requests.http` | 一条 `docker compose up --build` 起服务，`bash demo.sh` 跑完整故事并自动断言 |

---

## 2. 领域模型与核心语义

### 2.1 三张核心账本表

- **`equipment`**：装备号 `eq_id`（主键）、名称、**`initial_holder` 期初持有人**、合成流水。
- **`transactions`**：入账流水。内部单调 `seq`（同时作为历史时点）、业务流水号 `txn_no = TX-00000001…`、
  类型 `SYNTHESIZE / ASSEMBLE / DETACH / TRANSFER`、`operator` 操作地址、`payload` 请求快照、`result` 结果。
- **`assembly_edges`**：版本化装配边 `child_eq_id → parent_eq_id`。
  - 装入：插入 `attached_seq = 本笔 seq`、`detached_seq IS NULL` 的边；
  - 拆出：把该子件当前有效边的 `detached_seq` 闭为本笔 seq（**不删历史**）；
  - 部分唯一索引 `ux_edge_active_child` 保证同一子件至多一条有效边。
- **`root_ownership`**：**最外层根装备**的持有人版本 `(root_eq_id, owner, since_seq, txn_no)`。
  - 合成：每件装备出生即根，写第 1 版（期初持有人）；
  - 过户：只给当前根追加一版（O(1)）；
  - 拆出：新根（被拆子件）追加一版，owner = 拆出前持有人（O(1)）。

子件**没有**独立持有人字段：它属于所在根包，历史时点的持有人由“当时的根 + 根归属版本”推导。

### 2.2 历史时点如何还原（不重放）

对流水 `TX-…`（内部 seq = S）之后的状态：

- 某条边在 S 时点有效 ⇔ `attached_seq <= S AND (detached_seq IS NULL OR detached_seq > S)`
  （拆出笔本身之后，被闭的边立即失效）。
- 从目标装备沿“当时有效边”的父指针逐跳到根，即得**装配链**（根 → 目标）。
- 根在 S 时点的持有人 = `root_ownership` 中 `root_eq_id = 根 AND since_seq <= S` 的最新一版。

整条路径是 O(链深) 次索引查询，与流水总量、包内总件数无关。

### 2.3 一笔典型业务时间线（演示数据）

| 流水 | 操作 | 结果 |
| --- | --- | --- |
| TX-00000001~05 | Alice 合成 ARMOR/CORE/GEM/CLOAK，Bob 合成 RING | 各装备期初持有人入账 |
| TX-00000006 | CORE 装入 ARMOR | ARMOR→CORE |
| TX-00000007 | GEM 装入 CORE | ARMOR→CORE→GEM（三层链） |
| TX-00000008 | CLOAK 装入 ARMOR | ARMOR→{CORE→GEM, CLOAK} |
| TX-00000009 | Alice 把 ARMOR 整包过户给 Bob | 仅 ARMOR 加归属版本；CORE/GEM/CLOAK 随包归 Bob |
| TX-00000010 | Bob 拆出 CORE | CORE+GEM 成为独立根包，持有人仍是拆出前的 Bob；ARMOR+CLOAK 仍归 Bob |
| TX-00000011 | Bob 把 CORE 包过户给 Carol | CORE→GEM 归 Carol |

交割员查 `EQ-GEM`：

- `txn_no=TX-00000007` → 链 `ARMOR→CORE→GEM`，持有人 **Alice**
- `txn_no=TX-00000009` → 链不变，持有人 **Bob**
- `txn_no=TX-00000010` → 链 `CORE→GEM`，持有人 **Bob**
- `txn_no=TX-00000011` → 链 `CORE→GEM`，持有人 **Carol**

---

## 3. API 一览

所有写接口均为 JSON；错误统一为：

```json
{ "ok": false, "error": { "code": "OPERATOR_NOT_HOLDER", "message": "…", "details": {} } }
```

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/health` | 健康检查 + 各表计数 |
| POST | `/api/equipment/synthesize` | 合成登记：`{eq_id,name,initial_holder,operator}`（operator 须等于期初持有人） |
| POST | `/api/assembly/attach` | 装配：`{child_eq_id,parent_eq_id,operator}` |
| POST | `/api/assembly/detach` | 拆出：`{eq_id,operator}` |
| POST | `/api/transfer` | 整包过户：`{root_eq_id,operator,to_address}` |
| GET | `/api/query/chain?equipment_id=&txn_no=` | **历史装配链与持有人核对** |
| GET | `/api/equipment/{eq_id}` | 装备当前根包/持有人/当前链 |
| GET | `/api/equipment?limit=&offset=` | 装备台账 |
| GET | `/api/transactions?limit=&offset=` | 流水列表（倒序） |
| GET | `/api/transactions/{txn_no}` | 单笔流水详情 |
| GET | `/docs` | Swagger 交互文档 |

常见错误码：`EQUIPMENT_NOT_FOUND(404)`、`TXN_NOT_FOUND(404)`、`EQUIPMENT_NOT_YET_BOOKED(409)`、
`EQUIPMENT_EXISTS(409)`、`CHILD_NOT_OUTERMOST(409)`、`NOT_ASSEMBLED(409)`、`NOT_OUTERMOST(409)`、
`HOLDER_MISMATCH(403)`、`OPERATOR_NOT_HOLDER(403)`、`CYCLE_DETECTED(400)`、`SELF_ASSEMBLY(400)`、
`INVALID_ADDRESS/INVALID_REQUEST(422)`、`DB_BUSY(503)`。

历史核对响应节选（`GET /api/query/chain?equipment_id=EQ-GEM&txn_no=TX-00000009`）：

```json
{
  "ok": true,
  "txn": { "seq": 9, "txn_no": "TX-00000009", "type": "TRANSFER",
           "operator": "0xaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa" },
  "query": { "equipment_id": "EQ-GEM", "txn_no": "TX-00000009" },
  "equipment_id": "EQ-GEM", "as_of_seq": 9,
  "root_eq_id": "EQ-ARMOR", "holder": "0xbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
  "chain": [
    { "eq_id": "EQ-ARMOR", "parent_eq_id": null, "holder": "0xbbbb…bbbb" },
    { "eq_id": "EQ-CORE",  "parent_eq_id": "EQ-ARMOR", "holder": "0xbbbb…bbbb" },
    { "eq_id": "EQ-GEM",   "parent_eq_id": "EQ-CORE",  "holder": "0xbbbb…bbbb" }
  ],
  "package": { "root_eq_id": "EQ-ARMOR", "owner": "0xbbbb…bbbb", "member_count": 4,
               "members": [ … ARMOR/CORE/GEM/CLOAK … ] }
}
```

地址说明：离线账本不校验链上签名，只做“请求操作地址 == 入账时点持有人”的同一性核验；
地址接受 EVM 风格 `0x…` 或 `alice`、`holder-1` 等字符串，服务端统一 trim + 小写归一
（`Alice` 与 `alice` 视为同一地址）。

---

## 4. 快速开始

### 4.1 Docker Compose（交付主推方式）

```bash
# 在仓库根目录 /workspace
docker compose up --build -d          # 构建并后台启动，首次需拉 python:3.12-slim 与 pip 依赖
docker compose ps                     # 健康检查通过后即可访问
curl -s http://127.0.0.1:8000/health  # 期望 status=ok

bash demo.sh                          # 跑完整演示 + 51 项自动断言（可用 BASE_URL 改地址）
```

- 账本文件在命名卷 `nft-ledger-data` 内的 `/data/nft.db`；`docker compose restart nft-ledger`
  重启后历史账仍在；`docker compose down` 保留卷，`docker compose down -v` 才删除账本。
- 宿主机端口可用 `NFT_HOST_PORT=8001 docker compose up --build` 修改。
- 也可用 VS Code REST Client 逐段发送 `demo/requests.http`（其中按全新库编号了 TX-00000001…011）。

### 4.2 本地直接运行（无 Docker 时）

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt
NFT_DB_PATH=./data/nft.db uvicorn app.main:app --host 0.0.0.0 --port 8000
# 另开终端：
bash demo.sh
```

### 4.3 跑测试

```bash
pip install -r requirements-dev.txt   # pytest + httpx（TestClient）
python -m pytest tests/ -q
```

---

## 5. 演示请求

- **`demo.sh` → `scripts/demo.py`**：纯 Python 标准库的端到端脚本，自动等待健康检查，
  按第 2.3 节时间线发请求，打印每个请求/响应，并对链结构、持有人、负例错误码做断言；
  装备号带时间戳批次后缀，可对同一服务反复运行；退出码 0 = 全部通过。
- **`demo/requests.http`**：23 段可手工发送的 HTTP 请求（含全部负例与 4 个交割核对查询）。
- 手工核对示例：

```bash
curl -s "http://127.0.0.1:8000/api/query/chain?equipment_id=EQ-GEM&txn_no=TX-00000011" | python3 -m json.tool
```

---

## 6. 本次交付的实测结果（真实执行记录）

> 交付环境为 Linux + Python 3.11.2，**未安装 Docker**（`docker: command not found`），
> 因此本机未能实际执行 `docker compose build/up`；已用 PyYAML 校验 compose 语法，
> 并用与容器内完全相同的 `uvicorn app.main:app` ASGI 入口做了等价的真实 HTTP 实测。
> Docker 路径在有 Docker 的机器上按第 4.1 节执行即可。

1. **单元/接口测试：`13 passed`**（`pytest tests/ -q`，约 2.5s），覆盖：
   - 合成与期初持有人/流水落账、重复装备 409；
   - 完整生命周期：三层装配链、重复装配 409、成环 400、跨持有人 403、冒名过户 403、
     子件直接过户 409、旧持有人地址被拒、拆出语义、拆出后旧包成员、两次历史时点核对、
     失败请求后流水总数恰为 11；
   - 无效操作整笔回滚（健康计数前后完全一致、装备持有人不变、失败合成不留装备）；
   - **过户写入量常数**：7 件/6 边的包过户后 `transactions +1、ownership_versions +1、assembly_edges 不变`；
   - 20 次来回过户的长台账中查最早/中间/最新流水均正确（版本定位）；
   - 拆出后重新装配的边版本区间与历史还原；
   - 错误码（流水不存在、装备不存在、装备早于流水）、422 统一格式、地址大小写归一；
   - **重启持久化**：同一 SQLite 文件上用第二个 `create_app()` + TestClient 新实例查询并继续操作。
2. **真实 uvicorn + HTTP 端到端：`DEMO RESULT: PASS —— 全部 51 项断言通过`**
   （两轮：开发中服务一轮、最终代码全新库一轮，首轮启动时各表计数为 0）。
   四个交割核对时点实测持有人依次为 `Alice → Bob → Bob → Carol`，链结构与设计完全一致。
3. **独立进程重启验证：`RESTART VERIFY: PASS`（10 项检查全部通过）**：
   用全新 uvicorn 子进程打开演示遗留的同一 `/tmp/nft-live/nft.db`（端口 8001），
   新进程 `/health` 即见 5 装备 / 11 流水 / 3 边 / 8 归属版本（2 项计数检查），
   四个历史时点查询的链与持有人各 2 项断言（共 8 项）全部正确。
4. **查询计划**（`EXPLAIN QUERY PLAN`）：
   - 持有人版本定位：`SEARCH root_ownership USING INDEX ix_ownership_root_since`；
   - 历史边还原：`SEARCH assembly_edges USING INDEX ix_edge_child_time`；
   - 流水号：走 `transactions` 的唯一索引。
5. **静态检查**：`python -m compileall app scripts tests` 全部通过；`docker-compose.yml` YAML 解析通过。

---

## 7. 交付物清单

```
app/
  __init__.py        包信息
  config.py          NFT_DB_PATH / NFT_HOST / NFT_PORT 环境配置
  errors.py          DomainError（状态码 + 错误码 + 消息）
  db.py              SQLite 连接、WAL、建表与索引（幂等 init_db）
  schemas.py         Pydantic 请求模型与字段约束
  service.py         全部领域规则、事务边界、历史链还原（约 700 行，含注释）
  main.py            FastAPI 工厂、路由、统一错误处理、 lifespan 建表
tests/
  conftest.py        隔离临时库配置
  test_api.py        13 个 pytest 用例（416 行）
scripts/demo.py      标准库端到端演示 + 51 项断言
demo.sh              演示入口包装
demo/requests.http   23 段 REST Client 请求
Dockerfile           python:3.12-slim + uvicorn + 健康检查
docker-compose.yml   服务 + 命名卷持久化 + 端口/环境变量
requirements.txt      运行依赖（fastapi / uvicorn / pydantic）
requirements-dev.txt 测试依赖（+ pytest / httpx）
.dockerignore .gitignore
README.md            本文档
```

---

## 8. 余项与边界（如实说明）

1. **Docker Compose 未在本环境实跑**（环境无 docker 二进制且无 root 安装条件）；
   已验证 compose 文件语法、Dockerfile 与本地 uvicorn 运行的是同一入口与依赖集合。
   首次 `docker compose up --build` 需要联网拉基础镜像与 pip 包；**服务运行本身完全离线**。
2. **地址核验是应用层同一性核验**（请求地址 == 入账时点持有人），不含链上签名/nonce/重放保护；
   若面向不可信客户端，应在前置网关加签名验签或对接链上只读节点。
3. **单机 SQLite 单写者**：`BEGIN IMMEDIATE` + `busy_timeout=30s` 保证并发写串行与原子性，
   适合离线交割台/演示/小规模台账；多实例高并发需迁移 Postgres（service 层 SQL 均为标准写法）。
4. **未做客户端幂等键**：网络重试导致的重复提交会生成多笔流水（业务上每笔都是独立入账）；
   如需幂等可在 `transactions` 增加 `idempotency_key UNIQUE`。
5. **无认证/鉴权/操作审计登录**，API 假定运行在受信任的本地或内网；未提供前端页面
   （可用 `/docs`、`demo/requests.http` 或 `demo.sh` 操作）。
6. 历史查询返回目标装备的根→目标链与当时根包完整成员平铺；超大规模包的成员列表可再加分页/懒加载。
