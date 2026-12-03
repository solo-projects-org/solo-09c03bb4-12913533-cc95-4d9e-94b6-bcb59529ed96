#!/usr/bin/env bash
# 附给用户的试跑请求：用 curl 走一遍完整业务流程。
# 用法：
#   1) 启动服务：docker compose up --build   （或本地 uvicorn，见 README）
#   2) bash scripts/trial.sh
# 可选：BASE_URL=http://127.0.0.1:8080 bash scripts/trial.sh
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
BASE="${BASE_URL:-http://127.0.0.1:8080}"
SAMPLES="$ROOT/samples"

if [ -t 1 ]; then C_Y=$'\033[33m'; C_G=$'\033[32m'; C_R=$'\033[31m'; C_0=$'\033[0m'; else C_Y=""; C_G=""; C_R=""; C_0=""; fi

step() {
  echo
  echo "${C_G}======================================================================${C_0}"
  echo "${C_Y}[$1] $2${C_0}"
  echo "${C_G}======================================================================${C_0}"
}

j() { python3 -m json.tool; }

echo "目标服务: $BASE"
curl -fsS "$BASE/healthz" | j

step 1 "上传 2026-12-01 日档 v1（multipart：date 表单字段 + file CSV）"
curl -sS -X POST "$BASE/api/v1/archives" \
  -F "date=2026-12-01" -F "file=@${SAMPLES}/ice_2026-12-01_v1.csv;type=text/csv" | j

step 2 "首次取数：日期 2026-12-01，纬度 [70,75]，西端 350，向东跨度 20（含西端不含东端，跨 360）"
curl -sS "$BASE/api/v1/ice?date=2026-12-01&lat_min=70&lat_max=75&west=350&span=20" \
  | tee /tmp/ice_trial_snap1.json | j
R1=$(python3 -c 'import json;print(json.load(open("/tmp/ice_trial_snap1.json"))["receipt"])')
echo "${C_G}>> 拿到旧回执 R1=$R1${C_0}"

step 3 "上传坏 CSV（非整数经度 + 越界纬度）：应 400 拒绝，旧版继续服务"
set +e
curl -sS -w '\nHTTP_STATUS:%{http_code}\n' -X POST "$BASE/api/v1/archives" \
  -F "date=2026-12-01" -F "file=@${SAMPLES}/ice_bad.csv;type=text/csv"
set -e

step 4 "确认 2026-12-01 当前仍是 v1，版本历史可见"
curl -sS "$BASE/api/v1/days/2026-12-01" | j

step 5 "同日换版：上传 2026-12-01 v2（(70,350) 改值、新增 (70,352)、(72,355) 改缺测）"
curl -sS -X POST "$BASE/api/v1/archives" \
  -F "date=2026-12-01" -F "file=@${SAMPLES}/ice_2026-12-01_v2.csv;type=text/csv" | j

step 6 "带 R1 重取同一日期同一窗口：基准钉在当时实领的 v1，只回 3 条增量 + 新回执 R2"
curl -sS "$BASE/api/v1/ice?date=2026-12-01&lat_min=70&lat_max=75&west=350&span=20&receipt=${R1}" \
  | tee /tmp/ice_trial_delta1.json | j
R2=$(python3 -c 'import json;print(json.load(open("/tmp/ice_trial_delta1.json"))["receipt"])')
echo "${C_G}>> 拿到新回执 R2=$R2（钉住 2026-12-01 v2 / W1）${C_0}"

step 7 "上传 2026-12-02 日档 v1（raw CSV 体 + ?date= 查询参数）"
curl -sS -X POST "$BASE/api/v1/archives?date=2026-12-02" \
  -H "Content-Type: text/csv; charset=utf-8" \
  --data-binary "@${SAMPLES}/ice_2026-12-02_v1.csv" | j

step 8 "带 R2 换日期并移动窗口到 W2：纬度 [71,76]，西端 352，跨度 30 → 只回 add/update/remove"
curl -sS "$BASE/api/v1/ice?date=2026-12-02&lat_min=71&lat_max=76&west=352&span=30&receipt=${R2}" \
  | tee /tmp/ice_trial_delta2.json | j
R3=$(python3 -c 'import json;print(json.load(open("/tmp/ice_trial_delta2.json"))["receipt"])')
echo "${C_G}>> 拿到新回执 R3=$R3${C_0}"

step 9 "用 R3 原样再请求一次：缓存已是目标态，增量应为空"
curl -sS "$BASE/api/v1/ice?date=2026-12-02&lat_min=71&lat_max=76&west=352&span=30&receipt=${R3}" \
  | python3 -c 'import sys,json; d=json.load(sys.stdin); print(json.dumps({"mode":d["mode"],"summary":d["summary"],"receipt":d["receipt"]}, ensure_ascii=False, indent=2))'

step 10 "查看已发布日档总览"
curl -sS "$BASE/api/v1/days" | j

echo
echo "${C_G}试跑完成。完整协议断言请运行: python3 scripts/self_test.py${C_0}"
