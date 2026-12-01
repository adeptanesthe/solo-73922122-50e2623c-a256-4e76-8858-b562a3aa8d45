# 双边交割（settlement）的 curl 请求集

假设服务运行在 http://localhost:8000（`docker compose up --build`）。
交割 = 值班员把手里的**一张去程单 + 一张回程单**一次性结清：两位收款人
各自在自己的链上按单入账，两张发款单一同结清。两笔要么都办成，要么都不
由本次交割入账（进程中途退出会在重启后自动补齐）。

## 0. 准备：铸币并让 bob 在 chain-b 上持有 TKB

```bash
curl -s -X POST localhost:8000/chains/chain-a/faucet \
  -H 'Content-Type: application/json' \
  -d '{"account":"alice","amount":1000}'

FUND=$(curl -s -X POST localhost:8000/chains/chain-a/orders \
  -H 'Content-Type: application/json' \
  -d '{"sender":"alice","receiver":"bob","amount":200,
       "dest_chain":"chain-b","deadline_block":100}')
FOID=$(echo "$FUND" | python3 -c 'import sys,json;print(json.load(sys.stdin)["order_id"])')
curl -s -X POST localhost:8000/chains/chain-b/receive \
  -H 'Content-Type: application/json' \
  -d "{\"order_id\":\"$FOID\",\"sender\":\"alice\",\"receiver\":\"bob\",
       \"src_chain\":\"chain-a\",\"amount\":200,\"deadline_block\":100}"
```

## 1. 两张待发单：去程 X（锁 120 TKA）、回程 Y（烧 70 TKB）

```bash
X=$(curl -s -X POST localhost:8000/chains/chain-a/orders \
  -H 'Content-Type: application/json' \
  -d '{"sender":"alice","receiver":"dave","amount":120,
       "dest_chain":"chain-b","deadline_block":50}' \
  | python3 -c 'import sys,json;print(json.load(sys.stdin)["order_id"])')

Y=$(curl -s -X POST localhost:8000/chains/chain-b/orders \
  -H 'Content-Type: application/json' \
  -d '{"sender":"bob","receiver":"carol","amount":70,
       "dest_chain":"chain-a","deadline_block":60}' \
  | python3 -c 'import sys,json;print(json.load(sys.stdin)["order_id"])')
```

## 2. ★ 提交交割：一个交割号 + 两张单号 ★

```bash
curl -s -X POST localhost:8000/settlements \
  -H 'Content-Type: application/json' \
  -d "{\"settlement_id\":\"stl-0001\",\"order_ids\":[\"$X\",\"$Y\"]}"
# => 201 {"status":"settled","already_settled":false,"orders":{...}}
# dave 在 chain-b 到账 120 TKB，carol 在 chain-a 到账 70 TKA，
# X、Y 两张发款单同时变为 completed。

curl -s localhost:8000/chains/chain-b/accounts/dave   # => 120
curl -s localhost:8000/chains/chain-a/accounts/carol  # => 70
curl -s localhost:8000/chains/chain-a/orders/$X       # outbox: completed
curl -s localhost:8000/chains/chain-b/orders/$Y       # outbox: completed
```

## 3. 幂等：原样重送取回执；换单拒绝

```bash
# 原样重送（顺序换一下也行）=> 200 already_settled=true，不会二次入账
curl -s -X POST localhost:8000/settlements \
  -H 'Content-Type: application/json' \
  -d "{\"settlement_id\":\"stl-0001\",\"order_ids\":[\"$Y\",\"$X\"]}"

# 同一个交割号换单子 => 409 settlement_conflict
curl -s -X POST localhost:8000/settlements \
  -H 'Content-Type: application/json' \
  -d "{\"settlement_id\":\"stl-0001\",\"order_ids\":[\"$X\",\"ord-other\"]}"

# 回执随时可查
curl -s localhost:8000/settlements/stl-0001
```

## 4. 交割后补送的消息都不能再动账

```bash
# 迟到的收单 => duplicate，不铸造
curl -s -X POST localhost:8000/chains/chain-b/receive \
  -H 'Content-Type: application/json' \
  -d "{\"order_id\":\"$X\",\"sender\":\"alice\",\"receiver\":\"dave\",
       \"src_chain\":\"chain-a\",\"amount\":120,\"deadline_block\":50}"

# 迟到的回执 => duplicate
curl -s -X POST localhost:8000/chains/chain-a/receipts \
  -H 'Content-Type: application/json' \
  -d "{\"order_id\":\"$X\",\"dest_chain\":\"chain-b\",\"status\":\"delivered\"}"

# 退款 => 4xx（单已结清；且收款链已有到账记录，开不出未到账证明）
curl -s -X POST localhost:8000/chains/chain-a/refunds \
  -H 'Content-Type: application/json' \
  -d "{\"order_id\":\"$X\",\"non_arrival_proof\":{}}"
```

## 5. 反面对照：普通收单抢先 → 整组退回，另一单照常中继

```bash
X2=$(curl -s -X POST localhost:8000/chains/chain-a/orders \
  -H 'Content-Type: application/json' \
  -d '{"sender":"alice","receiver":"dave","amount":30,
       "dest_chain":"chain-b","deadline_block":50}' \
  | python3 -c 'import sys,json;print(json.load(sys.stdin)["order_id"])')
Y2=$(curl -s -X POST localhost:8000/chains/chain-b/orders \
  -H 'Content-Type: application/json' \
  -d '{"sender":"bob","receiver":"carol","amount":20,
       "dest_chain":"chain-a","deadline_block":60}' \
  | python3 -c 'import sys,json;print(json.load(sys.stdin)["order_id"])')

# X2 先被普通收单办妥
curl -s -X POST localhost:8000/chains/chain-b/receive \
  -H 'Content-Type: application/json' \
  -d "{\"order_id\":\"$X2\",\"sender\":\"alice\",\"receiver\":\"dave\",
       \"src_chain\":\"chain-a\",\"amount\":30,\"deadline_block\":50}"

# 交割整组退回 => 409 order_already_received，不落任何状态
curl -s -X POST localhost:8000/settlements \
  -H 'Content-Type: application/json' \
  -d "{\"settlement_id\":\"stl-0002\",\"order_ids\":[\"$X2\",\"$Y2\"]}"

# Y2 不受影响，照常收单 + 回执结清
curl -s -X POST localhost:8000/chains/chain-a/receive \
  -H 'Content-Type: application/json' \
  -d "{\"order_id\":\"$Y2\",\"sender\":\"bob\",\"receiver\":\"carol\",
       \"src_chain\":\"chain-b\",\"amount\":20,\"deadline_block\":60}"
curl -s -X POST localhost:8000/chains/chain-b/receipts \
  -H 'Content-Type: application/json' \
  -d "{\"order_id\":\"$Y2\",\"dest_chain\":\"chain-a\",\"status\":\"delivered\"}"
```

## 6. 中断恢复（可选演示）

交割进行到一半时 `docker compose kill bridge`，再 `docker compose start bridge`：
启动时会把只落了一半的交割自动补齐（日志打印 `startup recovery: completed ...`），
两笔最终都办成；重送同一交割号即可取回已办回执。
