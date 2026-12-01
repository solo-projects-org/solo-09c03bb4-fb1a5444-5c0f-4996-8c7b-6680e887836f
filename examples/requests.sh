#!/usr/bin/env bash
# 可试跑的 API 请求示例。
# 先启动服务：docker compose up --build   （或本地 uvicorn app.main:app --port 8000）
set -euo pipefail

BASE="${BASE:-http://localhost:8000}"

pp() { if command -v jq >/dev/null 2>&1; then jq .; else python3 -m json.tool; fi; }
jid() { if command -v jq >/dev/null 2>&1; then jq -r .archive_id; else python3 -c 'import sys,json;print(json.load(sys.stdin)["archive_id"])'; fi; }

echo "== 1. 查看固定管网与最少留存策略 =="
curl -s "$BASE/network" | pp

echo
echo "== 2. 提交失衡的一天（应被 400 退回，并列出失衡节点）=="
curl -s -w '\nHTTP %{http_code}\n' -X POST "$BASE/archives" -H 'Content-Type: application/json' -d '{
  "archive_date": "2026-11-29",
  "readings": {"M01":100,"M02":80,"M03":60,"M04":40,"M05":55,"M06":60,"M07":90,"M08":100,"M09":50,"M10":30,"M11":20}
}'

echo
echo "== 3. 提交配平的一天（201 入档，只存 7 条留存读数）=="
RESP=$(curl -s -X POST "$BASE/archives" -H 'Content-Type: application/json' -d '{
  "archive_date": "2026-11-29",
  "readings": {"M01":100,"M02":80,"M03":60,"M04":40,"M05":50,"M06":60,"M07":90,"M08":100,"M09":50,"M10":30,"M11":20}
}')
echo "$RESP" | pp
AID=$(echo "$RESP" | jid)

echo
echo "== 4. 按档号取回库中实际留存的内容 =="
curl -s "$BASE/archives/$AID" | pp

echo
echo "== 5. 按档号取回全套原始读数（留存 + 平衡等式唯一复原）=="
curl -s "$BASE/archives/$AID/full" | pp

echo
echo "== 6. 勘误：只改 M05（改后失衡，整批退回，不发新档号）=="
curl -s -w '\nHTTP %{http_code}\n' -X POST "$BASE/archives/$AID/corrections" -H 'Content-Type: application/json' -d '{
  "readings": {"M05": 55}
}'

echo
echo "== 7. 勘误：沿流向补偿后配平（另发档号，未列出的读数沿用原值）=="
RESP2=$(curl -s -X POST "$BASE/archives/$AID/corrections" -H 'Content-Type: application/json' -d '{
  "readings": {"M01":105,"M03":65,"M05":55,"M06":65,"M08":105}
}')
echo "$RESP2" | pp
CID=$(echo "$RESP2" | jid)

echo
echo "== 8. 勘误档的全套读数（M02/M04/M06 等由等式复原）=="
curl -s "$BASE/archives/$CID/full" | pp

echo
echo "== 9. 原档照常可查，内容不变 =="
curl -s "$BASE/archives/$AID/full" | pp

echo
echo "== 10. 全部档号一览 =="
curl -s "$BASE/archives" | pp

echo
echo "== 11. 抽查：只点名一只推算表 M01（只回它的整数读数与来源标记）=="
curl -s "$BASE/archives/$AID/full?meter_ids=M01" | pp

echo
echo "== 12. 抽查：多表混合（M01 推算 + M08 留存直取），逗号分隔 =="
curl -s "$BASE/archives/$AID/full?meter_ids=M01,M08" | pp

echo
echo "== 13. 抽查：逗号列表与重复参数两种写法、表号重复（自动去重）=="
curl -s "$BASE/archives/$AID/full?meter_ids=M01,M06,M01" | pp
curl -s "$BASE/archives/$AID/full?meter_ids=M01&meter_ids=M06&meter_ids=M01" | pp

echo
echo "== 14. 抽查勘误档（档号 $CID）：M06 推算、M03 留存 =="
curl -s "$BASE/archives/$CID/full?meter_ids=M06,M03" | pp

echo
echo "== 15. 抽查未知表号（400，列出 unknown）=="
curl -s -w '\nHTTP %{http_code}\n' "$BASE/archives/$AID/full?meter_ids=M99"

echo
echo "== 16. 不传表号仍按原方式回读整表（向后兼容）=="
curl -s "$BASE/archives/$AID/full" | pp
