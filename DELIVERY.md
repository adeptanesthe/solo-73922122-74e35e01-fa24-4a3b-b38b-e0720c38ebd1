# 交付报告：组合 NFT 出售待分版税分账与离线领款

日期：2026-12-02　分支：main（工作区改动，未提交）

## 一、完成内容

在既有「组合 NFT 整包交割账本」（FastAPI + SQLite）上新增**待分版税分账 / 离线领款**闭环，
全部需求条款均已实现并被测试与真实 HTTP 演练覆盖：

1. **过户请求可填版税**：`POST /api/transfer` 新增可选 `royalty_amount`
   （代币最小单位正整数，Pydantic `ge=1`、拒绝布尔/0/负数；兼容别名
   `royalty / royalty_units / pending_royalty`）。不填则与原普通过户完全一致
   （响应 `royalty=null`，不建分账记录）。
2. **成交入账时确定性分账**（`app/service.py: compute_royalty_schedule`）：
   - 以成交流水 `seq` 为历史时点，用版本化装配边还原当时整包成员，**根件算一份**，`n=件数`；
   - 每件均分 `base = R // n`；
   - 尾差 `rem = R % n` 个单位，按**装备号升序**前 `rem` 件每件补 1；
   - 再按各件不可变的 `equipment.initial_holder` 地址合计；分账守恒 `Σ份额=R`。
3. **写入量与包内件数无关**：一笔带版税过户在原事务内只新增 **1 行 `royalty_deals`**
   （总额/件数/分账 JSON 快照），不逐件建行；原过户仍只 +1 条根归属版本、+1 条流水、
   边零改动。
4. **离线领款与回执**：`POST /api/royalty/claim`（`{txn_no, address}`，兼容
   `transaction_no/payee` 等别名与地址大小写归一）返回 `RCPT-XXXXXXXX` 回执与**实领额**
   及逐件明细；另有 `GET /api/royalty/deals/{txn_no}`（方案+领取状态）、
   `GET /api/royalty/claims`（台账过滤）、`GET /api/royalty/claims/{receipt_no}`；
   复数路径 `POST /api/royalty/claims` 同义。
5. **幂等与零额**：`royalty_claims UNIQUE(txn_no,address)` + 事务内先查——
   同一地址重送同笔只返回**原回执**（同号/同额/同时间，`replayed=true`，HTTP 200）；
   合计为 0 返回 `409 ROYALTY_ZERO_ENTITLEMENT`，**不写回执、账面照旧**，重送仍拒绝；
   对无版税流水领款返回 `409 ROYALTY_NOT_ATTACHED`，流水不存在返回 `404 TXN_NOT_FOUND`。
6. **分账永久冻结**：分账时点锚定成交 seq 且依赖不可变期初持有人；成交后拆包、转售、
   再装配、进程/容器重启均不改变该笔分账（快照 + 重算双保险）。分摊期间装拆/过户/领款
   互不阻塞，照常入账。
7. **演示与请求集**：
   - `scripts/demo.py` 新增「第 9 章」混合期初持有人 5 件、R=12 拆包后领款完整剧本（99 项断言）；
   - 新增 `scripts/royalty_tail_demo.py`：R=3/n=5 尾差 `[1,1,1,0,0]` 与零额持有人专项（45 项断言）；
   - `demo.sh` 改为依次跑两个脚本；
   - `demo/requests.http` 新增第 24–50 段固定编号手工剧本（TX-00000012…028、RCPT-00000001…04）。
8. **测试**：新增 `tests/test_royalty.py` 11 个用例；基线 `tests/test_api.py` 13 个用例
   未改动且全部通过；合计 **24 passed**。
9. **文档**：`README.md` 全面更新（需求对照、算法算例、API 契约、实测记录、交付物、余项）；
   本报告 `DELIVERY.md`。`Dockerfile`/`docker-compose.yml`/依赖清单无需改动（未引入新依赖）。

## 二、实测结果（真实执行，非推断）

环境：Linux 容器；系统 Python 3.11.2 无 pip、无 docker/root。用 uv 0.13.12 安装
**CPython 3.12.16** 于 `/workspace/.venv` 并安装 `requirements.txt`+`requirements-dev.txt`
（fastapi、pydantic 2.14.4、uvicorn 0.55、pytest 9.2、httpx），与 Dockerfile 的
`python:3.12-slim` + 同一入口 `uvicorn app.main:app` 等价。

| 验证项 | 命令/方式 | 结果 |
| --- | --- | --- |
| 全量测试 | `.venv/bin/python -m pytest tests/ -q` | **24 passed**（基线 13 + 版税 11），约 4.5s |
| 编译检查 | `python -m compileall app scripts tests` | 通过 |
| Compose 语法 | PyYAML 解析 `docker-compose.yml` + 核对 Dockerfile | YAML/指令/卷/端口/环境变量正确（本机无 docker 守护进程，未实跑 compose） |
| 完整演示（最终代码） | 全新库 ` /tmp/nft-final/nft.db`，uvicorn 端口 8002，`BASE_URL=...:8002 bash demo.sh` | 退出 0；`demo.py` **99/99 PASS**；`royalty_tail_demo.py` **45/45 PASS**；日志 144 个 `[PASS]`、0 `[FAIL]` |
| 尾差分配（真实 HTTP） | 尾差专项脚本 | R=12/n=5 → 基础 2、尾差 2 补升序前两件，Alice=6/Bob=Carol/Erin=2；R=3/n=5 → 份额 `[1,1,1,0,0]`，合计 Alice=2/Bob=1/Carol=0/Erin=0；三类零额地址各两次 409 |
| 重送幂等（真实 HTTP） | 演示与专项 | Alice 大写地址重送 → 200 原 `RCPT-00000001/6`（专项为 `RCPT-00000005/2`），`replayed=true`，回执号/时间不变；回执总数不增加 |
| 交付的 requests.http 原件 | 标准库解析器按序执行全部 50 段于全新库端口 8003（`/tmp/nft-http/nft.db`） | **HTTP-FILE RUN: PASS — 17 项文档断言**；固定编号兑现：§38=`TX-00000026`、§42–46=`RCPT-00000001..04`、§47/§50 错误码、§9–15 负例码；静态检查 9 变量全定义、41 个 JSON 体合法 |
| 跨进程重启 | 新 uvicorn 进程端口 8001 打开 `/tmp/nft-live3/nft.db` | 计数 15/44/11/33/2/6 保留；重启后重送两笔成交均取原回执；**RESTART VERIFY PASS（12 项）** |
| 最终代码重启复验 | 新进程端口 8004 打开 requests.http 库 `/tmp/nft-http/nft.db` | 计数 10/28/7/21/1/4；重送 `TX-00000026` → `RCPT-00000001/6/replayed=true`；零额 409 后 `royalty_claims` 仍为 4；**FINAL-CODE RESTART REPLAY PASS** |
| OpenAPI | 运行中服务 `/openapi.json` | 含 `royalty` 标签与 4 个版税路径；`TransferIn` 含 `royalty_amount`；`RoyaltyClaimIn` 含 `txn_no/address` |

关键日志保存在 `/tmp/nft-final/demo-final.log`、`/tmp/nft-live3/demo-run.log`、
`/tmp/nft-http/http-run.log`（均在仓库外）。

## 三、改动文件

- 修改：`app/db.py`（两张新表+索引+注释）、`app/schemas.py`（版税字段/领款模型/别名/校验）、
  `app/service.py`（分账引擎、transfer 接线、领款幂等、三个查询、health 计数）、
  `app/main.py`（4 个路由、royalty 标签、422 错误细节 JSON 安全化）、
  `scripts/demo.py`（第 9 章）、`demo.sh`（双脚本入口）、`demo/requests.http`（§24–50）、`README.md`。
- 新增：`tests/test_royalty.py`（11 用例）、`scripts/royalty_tail_demo.py`、`DELIVERY.md`。
- 未改：`Dockerfile`、`docker-compose.yml`、`requirements*.txt`、`app/config.py`、`app/errors.py`、
  `app/__init__.py`、`tests/test_api.py`、`tests/conftest.py`。
- 工作区 git 状态保持任务开始时的归档形态（索引中基线文件为已暂存删除、工作树为未跟踪文件），
  本次**未执行 git commit**（用户未要求）。

## 四、余项与边界

1. 本机无 Docker 守护进程且无 root，`docker compose up --build` 未在此环境实跑；
   已用同版本 Python 3.12 + 同一 uvicorn 入口做等价真实 HTTP 验证。在有 Docker 的机器上
   按 `README.md` §4.1 执行即可（首次需联网拉镜像/依赖，运行期离线）。
2. 版税是离线台账的分账与回执记录，不发起真实代币转账、无资金池余额；链上兑付由线下完成。
3. 地址核验为应用层同一性核验，无签名/nonce；面向不可信客户端需在网关加签名验签。
4. SQLite 单机单写者适合离线台/演示/小规模；高并发多实例需迁 Postgres（SQL 均为标准写法）。
5. 装备号升序为 TEXT 字典序；非零填充编号的数值排序语义请以零填充/同前缀约定为准（文档已说明）。
6. 设备写接口仍无客户端幂等键（重试生成独立流水）；版税领款的幂等是业务键 `(txn_no,address)` 级。
7. 临时验证环境（`.venv/`、`/tmp/nft-*` 数据库与日志、后台 uvicorn 进程）均在仓库忽略列表或 `/tmp`，
   不影响交付物；后台临时进程随任务超时自动回收。
