# 模拟回执丢失 / 超时退款的 curl 请求集

假设服务运行在 http://localhost:8000。

## 0. 健康检查与铸币

```bash
curl -s localhost:8000/health
curl -s -X POST localhost:8000/chains/chain-a/faucet \
  -H 'Content-Type: application/json' \
  -d '{"account":"alice","amount":1000}'
```

## 1. 去程发单：chain-a 锁定 100 TKA

```bash
curl -s -X POST localhost:8000/chains/chain-a/orders \
  -H 'Content-Type: application/json' \
  -d '{"sender":"alice","receiver":"bob","amount":100,
       "dest_chain":"chain-b","deadline_block":50}'
# 记下返回的 order_id，例如 ord-xxxx，导出为 shell 变量：
OID=ord-xxxx
```

## 2. 收款链收单：chain-b 铸造 100 TKB

```bash
curl -s -X POST localhost:8000/chains/chain-b/receive \
  -H 'Content-Type: application/json' \
  -d "{\"order_id\":\"$OID\",\"sender\":\"alice\",\"receiver\":\"bob\",
       \"src_chain\":\"chain-a\",\"amount\":100,\"deadline_block\":50}"
curl -s localhost:8000/chains/chain-b/accounts/bob   # => 100
```

## 3. ★ 模拟回执丢失：不调用 /receipts，两链照常推进并继续发单 ★

```bash
curl -s -X POST 'localhost:8000/chains/chain-a/blocks/advance?steps=7'
curl -s -X POST 'localhost:8000/chains/chain-b/blocks/advance?steps=9'

# 期间再发一单，证明业务不中断
curl -s -X POST localhost:8000/chains/chain-a/orders \
  -H 'Content-Type: application/json' \
  -d '{"sender":"alice","receiver":"bob","amount":20,
       "dest_chain":"chain-b","deadline_block":80}'
```

## 4. 补送迟到的回执，再重送一次（第二次只返回 duplicate）

```bash
curl -s -X POST localhost:8000/chains/chain-a/receipts \
  -H 'Content-Type: application/json' \
  -d "{\"order_id\":\"$OID\",\"dest_chain\":\"chain-b\",\"status\":\"delivered\"}"

curl -s -X POST localhost:8000/chains/chain-a/receipts \
  -H 'Content-Type: application/json' \
  -d "{\"order_id\":\"$OID\",\"dest_chain\":\"chain-b\",\"status\":\"delivered\"}"
# => {"status":"duplicate","already_recorded":true,...}
```

## 5. 到账后兑回：chain-b 销毁 TKB，chain-a 解锁 TKA

```bash
curl -s -X POST localhost:8000/chains/chain-b/orders \
  -H 'Content-Type: application/json' \
  -d '{"sender":"bob","receiver":"alice","amount":100,
       "dest_chain":"chain-a","deadline_block":90}'   # action=burned
# 用返回的新 order_id 在 chain-a 收单 => action=unlocked
```

## 6. 超时退款全流程（收单消息丢失场景）

```bash
# 6.1 发单锁定 55 TKA
RESP=$(curl -s -X POST localhost:8000/chains/chain-a/orders \
  -H 'Content-Type: application/json' \
  -d '{"sender":"alice","receiver":"carol","amount":55,
       "dest_chain":"chain-b","deadline_block":30}')
OID2=$(echo "$RESP" | python3 -c 'import sys,json;print(json.load(sys.stdin)["order_id"])')

# 6.2 收款链登记截止块（收单请求永远丢失时仍能开证明）
curl -s -X POST localhost:8000/chains/chain-b/orders/register \
  -H 'Content-Type: application/json' \
  -d "{\"order_id\":\"$OID2\",\"deadline_block\":30}"

# 6.3 截止块之前开证明 -> 409 deadline_not_reached；无证明退款 -> 422
curl -s -X POST localhost:8000/chains/chain-b/attestations/non-arrival \
  -H 'Content-Type: application/json' \
  -d "{\"order_id\":\"$OID2\",\"dest_chain\":\"chain-b\"}"
curl -s -X POST localhost:8000/chains/chain-a/refunds \
  -H 'Content-Type: application/json' \
  -d "{\"order_id\":\"$OID2\",\"non_arrival_proof\":{}}"

# 6.4 推进 chain-b 越过截止块，出具未到账证明
curl -s -X POST 'localhost:8000/chains/chain-b/blocks/advance?steps=40'
PROOF=$(curl -s -X POST localhost:8000/chains/chain-b/attestations/non-arrival \
  -H 'Content-Type: application/json' \
  -d "{\"order_id\":\"$OID2\",\"dest_chain\":\"chain-b\"}")

# 6.5 凭证明在 chain-a 退款；重放只返回 duplicate，不会二次入账
curl -s -X POST localhost:8000/chains/chain-a/refunds \
  -H 'Content-Type: application/json' \
  -d "$(python3 -c "import json,sys;print(json.dumps({'order_id':'$OID2','non_arrival_proof':json.loads(sys.argv[1])}))" "$PROOF")"
curl -s localhost:8000/chains/chain-a/accounts/alice
```

## 7. 查两端余额、单据进度与守恒审计

```bash
curl -s localhost:8000/chains/chain-a/audit
curl -s localhost:8000/chains/chain-b/audit
curl -s localhost:8000/chains/chain-a/orders/$OID
curl -s localhost:8000/chains/chain-b/orders/$OID
```
