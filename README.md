# 双链单桥离线 API（FastAPI + 双 SQLite 合成账本）

一个进程内托管两条相互独立的合成链（`chain-a` 原币 TKA / `chain-b` 映射币 TKB），
每条链各有一个 SQLite 账本文件。跨链消息（收单、回执）全部通过 HTTP 显式中继，
因此**消息丢失不会卡住任何一条链**：两边都能继续发单、推进块高，消息随时可以
补送，且所有中继接口幂等、状态持久化、重启后可恢复。

## 业务规则

| 方向 | 发款侧动作 | 收款侧动作 |
| --- | --- | --- |
| chain-a → chain-b（去程） | **锁定**原币 TKA | **铸造**等量映射币 TKB |
| chain-b → chain-a（回程） | **销毁**映射币 TKB | **解锁**等量原币 TKA |

- 金额必须是**正整数**（`StrictInt`，拒绝 0、负数、小数、数字字符串）。
- 每单携带收款链 `deadline_block`：收款链当前块高 > 截止块时，**首次收款被拒绝**
  （不铸造/不解锁）；块高恰好等于截止块仍可收款。
- 到账资产立即可用于下一笔发单（收到的 TKB 可直接烧掉发起回程）。
- 回执丢失：两链仍可各自发单、推进块高；回执可延迟补送。
- 超时退款：发款侧必须先拿到收款链在截止块之后出具的**未到账证明**，
  验证通过后才退回锁定资产；无证明或篡改证明一律拒绝。
- 重放保护：`dedup_events` 表按 `(链, 事件类型, 单号)` 去重，收单/回执/退款
  重送只入账一次，重启后依然有效。
- 双边交割：值班员的一张去程单 + 一张回程单可用 `POST /settlements`
  一次性原子结清（见下文「双边交割」）。

## 双边交割（settlement）

值班员提交**交割号 + 两张单号**（一去程一回程），满足以下条件时两单原子结清：

- 两单均已扣款、未结清（outbox 状态 `locked`）；
- 各自的收款链都还没记过收单（无 inbox/dedup 记录）；
- 两链当前块高都未超过各自单子的收款截止块。

交割按两单**原定金额和收款人**入账（chain-b 铸造 TKB / chain-a 解锁 TKA），
两张发款单一同变为 `completed`。保证：

- **整组退回**：任一单已被普通收单或退款抢先办妥（或已过截止块），整组拒绝
  （409），不落任何状态，另一单仍可照常中继。
- **迟到消息不动账**：交割后补送的收单/回执命中去重标记返回 `duplicate`，
  退款因单据已结清被拒绝，余额不再变化。
- **互不拖累**：交割需要同时拿到两条链的写锁，但采用 try-lock 轮询——等待
  某条链腾出写入机会时不持有任何锁，另一条链仍可发单、推进块高。
- **崩溃原子性**：每条链的腿与其 `settlements` 日志行在同一事务提交（仍是
  两个 SQLite 账本文件，每链各记一行）。进程在交割中途退出时，重启后启动
  恢复会把只落了一半的交割补齐——两笔要么都办成，要么都没由本次交割入账。
- **幂等**：同交割号原样重送返回已办回执（200 `already_settled`）；同交割号
  换单则 409 拒绝。

## 订单状态机

发款侧 outbox：`locked → completed`（送达回执）/ `rejected`（拒收回执，资产退回）
/ `refunded`（凭未到账证明退款）。
收款侧 inbox：`delivered` 或 `rejected`（终态，只记一次）。

## 启动（Docker Compose）

```bash
docker compose up --build
# 服务: http://localhost:8000  文档: http://localhost:8000/docs
# SQLite 数据保存在命名卷 bridge-data -> 容器内 /data
```

本地（无 Docker）：

```bash
pip install -r requirements.txt
BRIDGE_DATA_DIR=./data uvicorn app.main:app --host 0.0.0.0 --port 8000
```

## API 一览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/health` | 两链信息与当前块高 |
| POST | `/chains/{chain}/faucet` | 测试铸币（仅 chain-a 原币） |
| GET | `/chains/{chain}/accounts/{account}` | 查余额 |
| POST | `/chains/{chain}/blocks/advance?steps=n` | 推进该链块高（两链独立） |
| POST | `/chains/{chain}/orders` | 发单（锁定原币 / 销毁映射币），201 |
| POST | `/chains/{chain}/receive` | 中继首次收单（铸映射币 / 解锁原币，幂等） |
| POST | `/chains/{chain}/receipts` | 中继回执（幂等） |
| POST | `/chains/{chain}/orders/register` | 向收款链登记单号截止块（消息全丢时用于开证明） |
| POST | `/chains/{chain}/attestations/non-arrival` | 收款链过截止块后出具未到账证明 |
| POST | `/chains/{chain}/refunds` | 发款侧凭证明退款（幂等） |
| POST | `/settlements` | 双边交割：一去程单 + 一回程单原子结清（幂等），201 |
| GET | `/settlements/{id}` | 查询已办交割回执 |
| GET | `/chains/{chain}/orders` / `/orders/{id}` | 单据列表/进度 |
| GET | `/chains/{chain}/audit` | 账本守恒自检 |

## 模拟回执丢失的请求

完整可运行脚本：`scripts/demo_lost_receipt.py`（先启动服务再运行）：

```bash
python scripts/demo_lost_receipt.py
```

手工 curl 版本见 `scripts/lost_receipt.http.md`。核心手法：正常发单+收单后
**故意不发回执**，继续推进两链块高并发送新单，最后补送回执并再重送一次，
观察第二次返回 `duplicate`、余额不发生变化。

## 模拟双边交割的请求

完整可运行脚本：`scripts/demo_settlement.py`（先启动服务再运行）：

```bash
python scripts/demo_settlement.py
```

手工 curl 版本见 `scripts/settlement.http.md`：发出去程单与回程单后，
`POST /settlements` 一次结清两单；随后演示幂等重送、换单拒绝、迟到消息
不动账，以及「普通收单抢先 → 整组退回、另一单照常中继」的对照流程。

## 测试

```bash
pip install pytest httpx
python -m pytest -v
```

25 个用例覆盖：去程锁定/铸造、回程销毁/解锁、到账即可用、往返兑回守恒、
截止块边界、超时拒收、回执丢失下两链独立推进、收单/回执/退款幂等、
未到账证明的拒绝/出具/防伪、正整数校验、双端单据查询、重启后补送恢复；
双边交割的双边结清与守恒、幂等重送/换单拒绝、普通收单或退款抢先时整组
退回且另一单照常中继、过截止块拒绝、交割后迟到消息不动账、等待单链写锁
时另一链照常发单推进、交割中途崩溃的重启恢复。
