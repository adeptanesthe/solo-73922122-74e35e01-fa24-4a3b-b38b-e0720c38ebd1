# 组合 NFT 整包交割账本（FastAPI + SQLite 离线 API）

> 场景：组合 NFT 整包转手后，交割员要凭**装备号 + 流水号**核对其中某一件装备
> **在该笔入账之后属于谁、装配链是什么样**；组合出售时卖方还可在整包过户请求里
> 填报**待分版税**，账本按成交时点包内装备「均分 + 装备号升序尾差补一 + 按期初
> 持有人合计」生成离线分账，各收款人凭自己的地址和成交流水领款、取得回执，
> 重送幂等、零额退回，成交后的拆包/转售/重启都不改变该笔分账。
>
> 本项目用 FastAPI 提供离线 API，SQLite 持久化合成装备的期初持有人、全部入账流水、
> 版本化装配边、根归属版本与版税分账/回执，并保证：装配不成环、只有最外层能过户、
> 子件随包换主、拆出件及其下属归拆出前持有人、操作地址按入账时点持有人核验
> （无效请求整笔退回）、重启后旧账可查、**整包过户与版税登记的写入记录数均与
> 包内件数无关、查旧账无须从头重放**。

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
| 按入账时持有人核验操作地址，无效整笔退回 | 四个写接口 + `writing_conn()` | 每个请求一个 `BEGIN IMMEDIATE` 事务；任何校验失败抛 `DomainError` → ROLLBACK，流水/边/归属/版税记录均不落库 |
| 凭装备号 + 流水号查该笔入账后的装配链与持有人 | `GET /api/query/chain`（`chain_at`/`package_at`） | 版本化边区间 + 根归属版本时点查询，返回根→目标链、每节点持有人、整包成员 |
| 重启后也能查 | SQLite 文件 + Docker 命名卷 `nft-ledger-data:/data` | 测试 `test_persistence_survives_restart`、版税重启测试与独立进程重启验证均通过 |
| 整包过户写入量与包内件数无关 | `transfer` 只 `INSERT` 一条 `root_ownership` + 一条流水 | 不遍历、不更新任何子件；测试断言过户前后 `assembly_edges` 行数不变、归属版本仅 +1 |
| 查旧账无须从头重放 | 版本化边（`attached_seq/detached_seq`）+ 归属版本表 + 索引 | 历史还原只沿目标装备自己的父链逐跳做索引查询；`EXPLAIN QUERY PLAN` 确认走索引 |
| **过户请求可填待分版税（最小单位正整数，可不填）** | `TransferIn.royalty_amount`（`app/schemas.py`）+ `transfer` | 字段 `royalty_amount`，兼容别名 `royalty/royalty_units/pending_royalty`；`ge=1` 且拒绝布尔；不填则普通过户，响应 `royalty=null` |
| **按成交入账时包内装备均分，根件算一份** | `compute_royalty_schedule`（`app/service.py`） | 以成交流水 `seq` 为时点用版本化边还原整包成员，`n=成员数`（含根），`base, rem = divmod(R, n)` |
| **余下单位按装备号升序每件补一** | 同上 | 成员按 `eq_id` 字典序升序，前 `rem` 件 `share=base+1`，其余 `base`；`tail_eq_ids` 落响应/快照 |
| **再按各件期初持有人地址合计** | 同上 | 逐件份额累加进 `equipment.initial_holder`（合成时归一、永不改变），输出 `by_address` |
| **版税分账随成交冻结，拆包/转售/重启不变** | `royalty_deals.allocation_json` 快照 + 领款时按 `deal.seq` 确定性重算 | 分账时点固定为成交流水序号；之后边/归属变化不影响该笔；`test_split_resale_and_later_assembly...` 与重启测试覆盖 |
| **过户新增的版税写入量与包内件数无关** | 一笔带版税过户只 INSERT **一行** `royalty_deals`（分账方案以一个 JSON 快照存放） | 不逐件写分配行；`test_royalty_write_volume_constant_in_package_size` 断言 7 件包过户后 `royalty_deals +1`、流水 +1、归属 +1、边不变 |
| **凭地址 + 成交流水领款，回执给实领额** | `POST /api/royalty/claim`（`claim_royalty`） | 服务端按冻结方案算该地址合计；新回执 `RCPT-XXXXXXXX`，响应含 `amount` 与逐件明细；另提供 `GET /api/royalty/deals/{txn_no}`、`GET /api/royalty/claims/{receipt_no}`、台账过滤 |
| **同地址重送同笔只取原回执** | `royalty_claims UNIQUE(txn_no,address)` + 事务内先查 | 重放返回同一 `receipt_no/amount/created_at` 与 `replayed=true`（HTTP 200），不新增行；并发由唯一索引兜底 |
| **金额为零则退回，账面照旧** | 合计为 0 抛 `ROYALTY_ZERO_ENTITLEMENT(409)` | 不插入回执；健康计数前后一致；零额重送仍拒绝；`test_remainder_smaller_than_count...` 覆盖 R<n 时真实期初持有人合计为 0 |
| **分摊期间装拆/过户照常入账** | 版税表与装备表无锁耦合 | 演示第 9 章在版税成交后先拆包、转售再领款；测试同样在成交后 detach/transfer/attach 并照常领款 |
| Docker Compose 启动 + 拆包后领款演示 | `Dockerfile`、`docker-compose.yml`、`demo.sh`、`scripts/demo.py`、`scripts/royalty_tail_demo.py`、`demo/requests.http` | `docker compose up --build` 起服务；`bash demo.sh` 跑 99+45 项断言；`demo/requests.http` 第 24–50 段是手工版「拆包后领款」 |

---

## 2. 领域模型与核心语义

### 2.1 核心账本表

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
- **`royalty_deals`（本次新增）**：带版税的成交记录，一笔 `TRANSFER` 且 `royalty_amount>0` 一行：
  `txn_no UNIQUE`、`seq UNIQUE`（分账时点）、`root_eq_id`、`royalty_amount`（总额，最小单位正整数）、
  `member_count`（成交时点包内件数，根算一份）、`allocation_json`（逐件分配 + 按地址合计的落账快照）。
  **不按件建行**，所以版税登记的新增记录数恒为 1，与包内件数无关。
- **`royalty_claims`（本次新增）**：领款回执：`receipt_no = RCPT-00000001… UNIQUE`、`txn_no`、`deal_seq`、
  `address`（归一小写）、`amount>0`（实领额）、`items_json`（该地址各装备贡献明细）、`created_at`，
  以及 **`UNIQUE(txn_no, address)`** —— 同一地址对同一笔成交只有一份回执，重送即取原回执。

子件**没有**独立持有人字段：它属于所在根包，历史时点的持有人由“当时的根 + 根归属版本”推导；
版税的收款人则直接锚定每件装备**永不改变的期初持有人**，与成交后谁持有无关。

### 2.2 历史时点如何还原（不重放）

对流水 `TX-…`（内部 seq = S）之后的状态：

- 某条边在 S 时点有效 ⇔ `attached_seq <= S AND (detached_seq IS NULL OR detached_seq > S)`
  （拆出笔本身之后，被闭的边立即失效）。
- 从目标装备沿“当时有效边”的父指针逐跳到根，即得**装配链**（根 → 目标）。
- 根在 S 时点的持有人 = `root_ownership` 中 `root_eq_id = 根 AND since_seq <= S` 的最新一版。

整条路径是 O(链深) 次索引查询，与流水总量、包内总件数无关。

### 2.3 版税分账算法（确定性整数运算）

对一笔带 `R = royalty_amount` 的整包过户（内部序号 S、根 `root`）：

1. 用 2.2 的时点还原取出 S 时点根包全部成员 `M`，**根在 M 内**，`n = |M| ≥ 1`；
2. 装备号升序排列 `m_0 < m_1 < … < m_{n-1}`（TEXT 字典序，与 SQLite `ORDER BY eq_id ASC` 一致）；
3. `base, rem = divmod(R, n)`：每件先得 `base`；
4. 尾差：`m_0 … m_{rem-1}` 每件再补 1（`rem < n`，故每件至多补 1）；
5. 逐件份额 `share_i = base + (1 if i < rem else 0)`；
6. 按 `equipment.initial_holder` 归并：`entitlement[a] = Σ share_i`（同一期初持有人持有多件时相加）。

守恒：`Σ share_i = n·base + rem = R`。因此所有回执领完后 `claimed_total = R`。

**算例 A（演示主章，R=12，n=5）**：成员升序 `RT-A1(Alice,根) < RT-A2(Alice) < RT-B1(Bob) < RT-C1(Carol) < RT-E1(Erin)`；
`12 = 5×2 + 2` → 尾差补 `RT-A1、RT-A2`：

| 装备 | 期初持有人 | 基础 | 尾差 | 单件分得 |
| --- | --- | --- | --- | --- |
| EQ-…-RT-A1（根） | Alice | 2 | 1 | **3** |
| EQ-…-RT-A2 | Alice | 2 | 1 | **3** |
| EQ-…-RT-B1 | Bob | 2 | 0 | 2 |
| EQ-…-RT-C1 | Carol | 2 | 0 | 2 |
| EQ-…-RT-E1 | Erin | 2 | 0 | 2 |

按地址合计：**Alice = 6，Bob = 2，Carol = 2，Erin = 2**。

**算例 B（尾差边界专项，R=3，n=5）**：`3 = 5×0 + 3` → 前 3 件 `T-01/T-02(Alice)、T-03(Bob)` 各 1，
`T-04(Carol)、T-05(Erin)` 得 0；合计 **Alice=2、Bob=1、Carol=0、Erin=0**。
Carol/Erin 与陌生地址领款即触发零额退回，不落回执。

### 2.4 领款幂等与零额语义

- 领款在一个 `BEGIN IMMEDIATE` 写事务内完成：载入 `royalty_deals` → 用同一算法重算方案
  （与成交快照互为印证）→ 查该地址合计；
- `amount = 0`：抛 `ROYALTY_ZERO_ENTITLEMENT(409)` 并回滚，**不写 `royalty_claims`**，账本计数不变；
- `amount > 0` 且已有 `(txn_no, address)` 回执：直接返回该行原回执，`replayed=true`，HTTP 200；
- 否则分配下一个 `RCPT-XXXXXXXX` 并插入；`UNIQUE` 索引 + 写锁保证并发重送也只会有一份回执。
- 回执与分账行都在 SQLite 文件 / 命名卷中，容器重启后可查；重送永远取回首份回执。

### 2.5 一笔典型业务时间线（基础演示数据）

| 流水 | 操作 | 结果 |
| --- | --- | --- |
| TX-00000001~05 | Alice 合成 ARMOR/CORE/GEM/CLOAK，Bob 合成 RING | 各装备期初持有人入账 |
| TX-00000006 | CORE 装入 ARMOR | ARMOR→CORE |
| TX-00000007 | GEM 装入 CORE | ARMOR→CORE→GEM（三层链） |
| TX-00000008 | CLOAK 装入 ARMOR | ARMOR→{CORE→GEM, CLOAK} |
| TX-00000009 | Alice 把 ARMOR 整包过户给 Bob | 仅 ARMOR 加归属版本；CORE/GEM/CLOAK 随包归 Bob（**未填版税**） |
| TX-00000010 | Bob 拆出 CORE | CORE+GEM 成为独立根包，持有人仍是拆出前的 Bob；ARMOR+CLOAK 仍归 Bob |
| TX-00000011 | Bob 把 CORE 包过户给 Carol | CORE→GEM 归 Carol |

版税演示在全新库上接续编号 TX-00000012 起（见 `demo/requests.http` 第 24–50 段）：
5 件混合期初持有人装备 → 各自卖给商户 → 装成 `EQ-RT-A1` 根包 →
**TX-00000026 商户带 `royalty_amount=12` 整包卖给 buyer** → TX-00000027 买家拆出 RT-C1 →
TX-00000028 RT-C1 转售 Carol → 四个期初持有人凭 TX-00000026 领款（RCPT-00000001…04），
Alice 重送取回 RCPT-00000001，陌生地址零额被拒。

---

## 3. API 一览

所有写接口均为 JSON；错误统一为：

```json
{ "ok": false, "error": { "code": "OPERATOR_NOT_HOLDER", "message": "…", "details": {} } }
```

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/health` | 健康检查 + 各表计数（含 `royalty_deals`、`royalty_claims`） |
| POST | `/api/equipment/synthesize` | 合成登记：`{eq_id,name,initial_holder,operator}`（operator 须等于期初持有人） |
| POST | `/api/assembly/attach` | 装配：`{child_eq_id,parent_eq_id,operator}` |
| POST | `/api/assembly/detach` | 拆出：`{eq_id,operator}` |
| POST | `/api/transfer` | 整包过户：`{root_eq_id,operator,to_address,royalty_amount?}`；`royalty_amount` 为可选正整数（最小单位），另接受别名 `royalty/royalty_units/pending_royalty` |
| **POST** | **`/api/royalty/claim`** | **版税领款：`{txn_no,address}`（别名 `transaction_no/deal_txn_no/txn`、`payee/payee_address/claimant/holder`）；新领与重放均 HTTP 200，`replayed` 区分；复数路径 `POST /api/royalty/claims` 同义** |
| **GET** | **`/api/royalty/deals/{txn_no}`** | **查一笔带版税成交的完整分账方案（逐件/尾差/按地址合计）与各地址领取状态、已领/未领合计** |
| **GET** | **`/api/royalty/claims?txn_no=&address=&limit=&offset=`** | **领款回执台账（倒序，可过滤）** |
| **GET** | **`/api/royalty/claims/{receipt_no}`** | **按回执号查回执** |
| GET | `/api/query/chain?equipment_id=&txn_no=` | **历史装配链与持有人核对** |
| GET | `/api/equipment/{eq_id}` | 装备当前根包/持有人/当前链 |
| GET | `/api/equipment?limit=&offset=` | 装备台账 |
| GET | `/api/transactions?limit=&offset=` | 流水列表（倒序） |
| GET | `/api/transactions/{txn_no}` | 单笔流水详情 |
| GET | `/docs` | Swagger 交互文档（含 `royalty` 分组） |

`POST /api/transfer` 带版税时响应新增 `royalty` 对象（不填为 `null`）：

```json
{
  "ok": true, "txn_no": "TX-00000026", "seq": 26, "type": "TRANSFER",
  "message": "整包 EQ-RT-A1 已过户：0xffff…ffff -> 0x9999…9999；已登记待分版税 12 个最小单位：…",
  "result": { "root_eq_id": "EQ-RT-A1", "holder": "0x9999…9999", "royalty": { …按地址汇总… } },
  "royalty": {
    "royalty_amount": 12, "amount_unit": "token_smallest_unit",
    "root_eq_id": "EQ-RT-A1", "member_count": 5,
    "base_per_item": 2, "remainder_units": 2,
    "tail_rule": "余下单位按装备号升序每件补一单位",
    "tail_eq_ids": ["EQ-RT-A1", "EQ-RT-A2"],
    "items": [ { "eq_id": "EQ-RT-A1", "order_index": 0, "initial_holder": "0xaaa…",
                 "base_share": 2, "tail_extra": 1, "share": 3 }, … ],
    "by_address": [
      { "address": "0xaaa…", "amount": 6, "item_count": 2, "eq_ids": ["EQ-RT-A1","EQ-RT-A2"] },
      { "address": "0xbbb…", "amount": 2, "item_count": 1, "eq_ids": ["EQ-RT-B1"] }, …
    ]
  }
}
```

领款响应（首次与重放同构）：

```json
{
  "ok": true, "type": "ROYALTY_CLAIM", "replayed": false,
  "message": "领款成功：地址 0xaaa… 凭成交 TX-00000026 实领 6 个最小单位，回执 RCPT-00000001",
  "receipt": {
    "receipt_no": "RCPT-00000001", "txn_no": "TX-00000026", "deal_seq": 26,
    "address": "0xaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", "amount": 6,
    "amount_unit": "token_smallest_unit",
    "items": [ {"eq_id": "EQ-RT-A1", "share": 3}, {"eq_id": "EQ-RT-A2", "share": 3} ],
    "created_at": "2026-12-02T03:42:10Z"
  },
  "receipt_no": "RCPT-00000001", "txn_no": "TX-00000026",
  "address": "0xaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", "amount": 6
}
```

常见错误码：`EQUIPMENT_NOT_FOUND(404)`、`TXN_NOT_FOUND(404)`、`RECEIPT_NOT_FOUND(404)`、
`EQUIPMENT_NOT_YET_BOOKED(409)`、`EQUIPMENT_EXISTS(409)`、`CHILD_NOT_OUTERMOST(409)`、
`NOT_ASSEMBLED(409)`、`NOT_OUTERMOST(409)`、`ROYALTY_NOT_ATTACHED(409)`（对无版税成交领款/查方案）、
`ROYALTY_ZERO_ENTITLEMENT(409)`（该地址本笔合计为 0，退回且不落回执）、
`HOLDER_MISMATCH(403)`、`OPERATOR_NOT_HOLDER(403)`、`CYCLE_DETECTED(400)`、`SELF_ASSEMBLY(400)`、
`INVALID_ADDRESS/INVALID_REQUEST(422)`（含 `royalty_amount` 为 0/负数/布尔/非整数）、`DB_BUSY(503)`。

地址说明：离线账本不校验链上签名，只做“请求操作地址 == 入账时点持有人”的同一性核验；
地址接受 EVM 风格 `0x…` 或 `alice`、`holder-1` 等字符串，服务端统一 trim + 小写归一
（`Alice` 与 `alice` 视为同一地址；版税领款地址按同一规则归一后与期初持有人合计匹配）。
注意请求体中的地址字符本身受格式约束（不含空白），大小写与 `0x` 十六进制大小写均可。

---

## 4. 快速开始

### 4.1 Docker Compose（交付主推方式）

```bash
# 在仓库根目录 /workspace
docker compose up --build -d          # 构建并后台启动，首次需拉 python:3.12-slim 与 pip 依赖
docker compose ps                     # 健康检查通过后即可访问
curl -s http://127.0.0.1:8000/health  # 期望 status=ok，counts 含 royalty_deals/royalty_claims

bash demo.sh                          # 依次跑 scripts/demo.py（完整故事含第 9 章版税拆包后领款，99 项断言）
                                      # 与 scripts/royalty_tail_demo.py（R=3/n=5 尾差+零额+重送专项，45 项断言）
```

- 账本文件在命名卷 `nft-ledger-data` 内的 `/data/nft.db`；`docker compose restart nft-ledger`
  重启后历史账、版税分账与回执仍在；`docker compose down` 保留卷，`docker compose down -v` 才删除账本。
- 宿主机端口可用 `NFT_HOST_PORT=8001 docker compose up --build` 修改。
- 也可用 VS Code REST Client 逐段发送 `demo/requests.http`（50 段；全新库按顺序执行时
  基础故事编号 TX-00000001…011，版税章 TX-00000012…028、回执 RCPT-00000001…04，文件内有逐段预期注释）。

### 4.2 本地直接运行（无 Docker 时）

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt
NFT_DB_PATH=./data/nft.db uvicorn app.main:app --host 0.0.0.0 --port 8000
# 另开终端：
bash demo.sh
```

> 本交付环境无 `pip`/无 root，实测用 `uv` 拉取 CPython 3.12.16 建 `.venv` 并安装
> `requirements.txt` / `requirements-dev.txt`，再用与容器完全相同的
> `uvicorn app.main:app` 入口做真实 HTTP 实测（见第 6 节）。

### 4.3 跑测试

```bash
pip install -r requirements-dev.txt   # pytest + httpx（TestClient）
python -m pytest tests/ -q             # 24 passed：13 个基线用例 + 11 个版税用例
```

---

## 5. 演示请求

- **`demo.sh` → `scripts/demo.py`**：纯 Python 标准库端到端脚本，自动等待健康检查，
  先按 2.5 节时间线走基础故事并断言链结构/持有人/负例；**第 9 章**用带时间戳批次后缀的
  5 件混合期初持有人装备，完整演示「商户归集 → 装包 → 填 12 单位版税整包出售 →
  成交后拆出 RT-C1 并转售 → Alice/Bob/Carol/Erin 凭 TX 领款 → Alice 大写地址重送取原回执 →
  陌生地址零额 409 → 回执台账/回执号查询 → 无版税过户不可领」，共 **99 项断言**。
- **`scripts/royalty_tail_demo.py`**：尾差专项，R=3/n=5 精确验证
  `[1,1,1,0,0]` 逐件份额、`Alice=2/Bob=1/Carol=0/Erin=0` 合计、零份额期初持有人与陌生地址
  三类零额退回、各自重送仍拒绝、Alice/Bob 重送取原回执、成交视图 `claimed_total=3`，共 **45 项断言**。
- **`demo/requests.http`**：50 段可手工发送的 REST Client 请求；第 24–50 段是固定编号的
  「拆包后领款」剧本（含 §38 带版税过户、§39/40 拆包转售、§41 分账查询、§42–46 四个地址领款、
  §43 重送、§47 零额、§48/49 台账与回执、§50 无版税负例）。

手工核对示例：

```bash
# 看一笔版税成交的完整分账与领取状态
curl -s "http://127.0.0.1:8000/api/royalty/deals/TX-00000026" | python3 -m json.tool

# Alice 凭地址 + 成交流水领款（首次）
curl -s -X POST http://127.0.0.1:8000/api/royalty/claim \
  -H 'Content-Type: application/json' \
  -d '{"txn_no":"TX-00000026","address":"0xaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"}' | python3 -m json.tool

# 同地址重送 -> 同一回执（replayed=true）
curl -s -X POST http://127.0.0.1:8000/api/royalty/claim \
  -H 'Content-Type: application/json' \
  -d '{"txn_no":"TX-00000026","address":"0xAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"}' | python3 -m json.tool
```

---

## 6. 本次交付的实测结果（真实执行记录）

> 交付环境为 Linux 容器（Python 3.11.2 系统解释器，无 pip、**无 docker 二进制与
> `/var/run/docker.sock`**，且无 root 安装条件），因此本机仍**未能实际执行
> `docker compose build/up`**；已用 PyYAML 解析校验 `docker-compose.yml`、逐项核对
> `Dockerfile`（`python:3.12-slim`、`COPY requirements.txt`、`COPY app ./app`、
> `CMD ["uvicorn","app.main:app",…]`、HEALTHCHECK），并用 uv 安装 **CPython 3.12.16**
> 与 `requirements*.txt` 依赖，以与容器相同的 ASGI 入口在多个真实端口做了 HTTP 实测。
> Docker 路径在有 Docker 的机器上按第 4.1 节执行即可；服务运行本身完全离线。

1. **单元/接口测试：`24 passed`**（`python -m pytest tests/ -q`，约 4.5s）。
   - 基线 `tests/test_api.py` 的 **13 个用例原样全部通过**（生命周期/历史时点/回滚原子性/
     常数写入/长台账/重启持久化/错误码/地址归一），证明新功能未破坏既有语义；
   - 新增 `tests/test_royalty.py` **11 个用例**覆盖：
     R=12/n=5 尾差顺序与按期初持有人合计（Alice 两件合计 6、守恒 12）；
     R=3<n 的零份额期初持有人（Carol/Erin）零额 409 且不落回执、重送仍拒；
     整除无尾差（R=9/n=3）；回执 200/幂等重放（别名+大写归一、回执号/时间不变）、
     回执查询与台账过滤、`RECEIPT_NOT_FOUND`；错误码（`TXN_NOT_FOUND`/`ROYALTY_NOT_ATTACHED`/422）；
     `royalty_amount` 的 0/负数/布尔 422 且失败不落流水、`royalty` 别名、缺省不建 deal；
     成交后拆包+转售+新增装配不改变原分账且仍可领；7 件大包带版税过户的写入常数
     （`transactions+1、ownership_versions+1、assembly_edges 不变、royalty_deals+1`，
     并核对升序尾差落在 RC1/RC2、根 ROOT 得基础 14）；
     **同一 SQLite 文件第二个 `create_app()` 实例重启后分账/回执仍在、Alice 重送返回原回执、
     Bob 重启后首领取 RCPT-00000002**；两笔版税成交互不串账；复数路径 `POST /api/royalty/claims` 别名。
2. **最终代码真实 uvicorn + `bash demo.sh` 端到端：两轮脚本全部通过**
   （全新库 `/tmp/nft-final/nft.db`，端口 8002，启动时各表计数为 0）：
   - `scripts/demo.py`：**`DEMO RESULT: PASS —— 全部 99 项断言通过`**；
   - `scripts/royalty_tail_demo.py`：**`TAIL DEMO RESULT: PASS —— 尾差分配与重送全部 45 项断言通过`**；
   - 日志中 `[PASS]` 共 144 行、`[FAIL]` 0 行，`demo.sh` 退出码 0，无 Traceback/500。
   - 实测关键数字：版税成交恰为 `TX-00000026`；方案打印
     `按地址合计：0xaaaaaaaa…=6, 0xbbbbbbbb…=2, 0xcccccccc…=2, 0xeeeeeeee…=2`，
     尾差 `['…-RT-A1','…-RT-A2']`；Alice 首领 `RCPT-00000001/6`，大写重送 200 同回执
     `replayed=true`；Bob/Carol/Erin 各 `RCPT-00000002..04/2`；陌生地址两次 409
     `ROYALTY_ZERO_ENTITLEMENT`；台账 `total=4`；无版税自过户后的领款 409 `ROYALTY_NOT_ATTACHED`。
   - 尾差专项实测逐件份额 `{T-01:1,T-02:1,T-03:1,T-04:0,T-05:0}`、合计
     `{Alice:2,Bob:1,Carol:0,Erin:0}`；Alice 重送取回全局回执 `RCPT-00000005`
     （与主章回执序号接续），Bob 为 `RCPT-00000006`；三类零额地址各两次 409；
     成交视图 `claimed_total=3/unclaimed_total=0/claim_count=2`。
3. **交付的 `demo/requests.http` 原件被真实执行**：用标准库解析器按文件顺序执行全部请求
   （变量替换、多请求段、JSON 体解析），对全新库 `/tmp/nft-http/nft.db`（端口 8003）运行：
   **`HTTP-FILE RUN: PASS —— 17 项文档断言`**。文件中写明的固定编号全部兑现：
   §38 版税过户 = `TX-00000026` 且分账 `{Alice:6,Bob:2,Carol:2,Erin:2}`；
   §42 Alice = `RCPT-00000001/6`；§43 大写重送同回执 `replayed=true`；
   §44–46 = `RCPT-00000002..04` 各 2；§47 零额 409；§48 台账 total=4；§49 回执查询 6；
   §50 对 `TX-00000009`（无版税）领款 409；§9–15 六个基础负例错误码全部符合预期。
   另用静态检查确认文件 9 个 `@变量` 全部有定义、41 个 JSON 请求体替换变量后均可解析。
4. **独立进程重启验证（最终代码）**：
   - 首次全量演示遗留库 `/tmp/nft-live3/nft.db`，用全新 uvicorn 进程开在端口 8001：
     健康计数 `equipment=15/transactions=44/edges=11/ownership=33/royalty_deals=2/royalty_claims=6`；
     重启后重送 `TX-00000026` Alice → 200 `RCPT-00000001/6/replayed=true`，
     尾差笔 `TX-00000044` Alice → `RCPT-00000005/2`；分账金额与领取状态不变；零额仍 409；
     **`RESTART VERIFY: PASS —— 12 项检查`**。
   - 对 `requests.http` 全新库再用最终代码起第三个进程（端口 8004，同一 `/tmp/nft-http/nft.db`）：
     计数 `10/28/7/21/1/4` 原样；大写地址重送 `TX-00000026` → `RCPT-00000001/6/replayed=true`；
     零额 409 后 `royalty_claims` 仍为 4 —— **`FINAL-CODE RESTART REPLAY: PASS`**。
5. **静态检查**：`python -m compileall app scripts tests` 全部通过；`docker-compose.yml` YAML 解析通过；
   运行中服务的 `/openapi.json` 含 `royalty` 标签与 4 个版税路径，`TransferIn` 含 `royalty_amount`、
   `RoyaltyClaimIn` 含 `txn_no/address`。
6. **查询计划（基线既有，未改动相关表）**：持有人版本定位走 `ix_ownership_root_since`；
   历史边还原走 `ix_edge_child_time`；流水号走 `transactions` 唯一索引；版税回执走
   `UNIQUE(txn_no,address)` 与 `ix_royalty_claims_txn/address`。

---

## 7. 交付物清单

```
app/
  __init__.py        包信息
  config.py          NFT_DB_PATH / NFT_HOST / NFT_PORT 环境配置
  errors.py          DomainError（状态码 + 错误码 + 消息）
  db.py              SQLite 连接、WAL、建表与索引（幂等 init_db）；新增 royalty_deals / royalty_claims
  schemas.py         Pydantic 请求模型；TransferIn 增加可选 royalty_amount（别名/正整数/拒布尔）；
                     新增 RoyaltyClaimIn（txn_no/address + 兼容别名）；422 错误细节 JSON 安全序列化
  service.py         全部领域规则、事务边界、历史链还原、版税分账引擎、领款幂等与回执查询
                     （约 1080 行，含注释）
  main.py            FastAPI 工厂、路由、统一错误处理、lifespan 建表；新增 /api/royalty/* 四个路由
tests/
  conftest.py        隔离临时库配置
  test_api.py        13 个基线 pytest 用例（未改动，全部通过）
  test_royalty.py    11 个版税用例（尾差/零额/幂等/重启/常数写入/多笔独立/别名等，459 行）
scripts/demo.py      标准库端到端演示 + 99 项断言（新增第 9 章版税拆包后领款）
scripts/royalty_tail_demo.py  尾差分配 + 重送 + 零额专项实测（45 项断言，新增）
demo.sh              演示入口：依次运行 demo.py 与 royalty_tail_demo.py
demo/requests.http   50 段 REST Client 请求（新增第 24–50 段版税剧本与变量）
Dockerfile           python:3.12-slim + uvicorn + 健康检查（未改，依赖集合不变）
docker-compose.yml   服务 + 命名卷持久化 + 端口/环境变量（未改）
requirements.txt      运行依赖（fastapi / uvicorn / pydantic，未新增依赖）
requirements-dev.txt  测试依赖（+ pytest / httpx）
.dockerignore .gitignore
README.md            本文档（已更新版税语义、API、实测结果）
DELIVERY.md          本次交付报告（完成内容 / 实测结果 / 余项）
```

---

## 8. 余项与边界（如实说明）

1. **Docker Compose 未在本环境实跑**（环境无 docker 二进制、无 docker socket、无 root）；
   已校验 compose 语法与 Dockerfile，并以 CPython 3.12.16（与 `python:3.12-slim` 同一次版本线）
   安装同一依赖集合，运行与容器内完全相同的 `uvicorn app.main:app` 入口完成多轮真实 HTTP 实测。
   首次 `docker compose up --build` 需联网拉基础镜像与 pip 包；**服务运行本身完全离线**。
2. **版税是离线台账的分账与领款记录，不触碰真实代币**：`royalty_amount` 是申报的最小单位整数，
   账本负责“算清每人应领多少、发回执、防重领”；实际链上/钱包转账由离线渠道完成，回执不构成
   链上交易。当前没有版税资金池/余额账户，也没有“超额领取”问题（每地址每笔至多一张正额回执，
   所有回执额之和恒等于申报总额）。
3. **地址核验仍是应用层同一性核验**（请求地址 == 期初持有人/入账时点持有人），不含链上签名/
   nonce/重放保护；领款接口同样假定运行在受信任本地或内网。若面向不可信客户端，应在前置网关
   加签名验签或对接链上只读节点（可把 `RoyaltyClaimIn.address` 替换为签名恢复地址）。
4. **单机 SQLite 单写者**：`BEGIN IMMEDIATE` + `busy_timeout=30s` 保证并发写串行与原子性，
   适合离线交割台/演示/小规模台账；多实例高并发需迁移 Postgres（service 层 SQL 均为标准写法，
   新增两表为普通表 + 唯一索引）。
5. **写操作仍未做客户端幂等键**：设备操作的网络重试会生成多笔流水（业务上每笔都是独立入账）；
   版税**领款**的幂等是业务键 `(txn_no, address)` 级别的，与设备写接口不同。
6. **装备号排序按 TEXT 字典序**（SQLite `ORDER BY eq_id ASC`）；若业务要求按装备号中的
   数字段数值排序，需要求装备号零填充（演示与测试均使用零填充/同前缀设计以保证两种直觉一致），
   或后续增加 `eq_sort_key` 列。
7. 历史查询返回根→目标链与当时根包完整成员平铺；超大规模包的成员列表/分账明细可再加分页或懒加载
   （版税方案当前以一个 JSON 快照存放，单包规模在演示/台账量级无压力）。
8. 本环境用 uv 在 `/workspace/.venv` 建了虚拟环境（已被 `.gitignore`/`.dockerignore` 排除），
   并在 `/tmp` 下留有实测数据库与日志（`/tmp/nft-live3`、`/tmp/nft-final`、`/tmp/nft-http`），
   均不在交付仓库内；运行中的临时 uvicorn 进程由任务超时机制回收。
