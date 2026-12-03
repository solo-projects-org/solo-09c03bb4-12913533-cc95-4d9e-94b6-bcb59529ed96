#!/usr/bin/env bash
# 移交 + 跨站续取演示（真实 curl，配合 docker-compose 双实例）。
#
# 拓扑（docker-compose.yml）：
#   旧岸站 ice-old : http://127.0.0.1:8081  独立卷 sea-ice-old-data
#   新岸站 ice-new : http://127.0.0.1:8082  独立卷 sea-ice-new-data
#
# 用法：
#   docker compose up --build -d          # 启动两个实例
#   bash scripts/handover_demo.sh         # 完整演示：旧站造回执→打包→新站整包导入→
#                                         #   幂等重导→篡改/冲突整包退回→新站发日档→
#                                         #   原回执续取→新签回执续取→船端缓存核对
#
#   docker compose restart ice-new         # 重启新站（数据在命名卷）
#   bash scripts/handover_demo.sh continue  # 重启后用状态文件里的回执复核仍可续取
#
# 本机双 uvicorn 自测时可覆盖地址与状态文件：
#   OLD_BASE_URL=http://127.0.0.1:8091 NEW_BASE_URL=http://127.0.0.1:8092 \
#   STATE_FILE=/tmp/icerun/handover_state.json bash scripts/handover_demo.sh
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SAMPLES="$ROOT/samples"
OLD_BASE="${OLD_BASE_URL:-http://127.0.0.1:8081}"
NEW_BASE="${NEW_BASE_URL:-http://127.0.0.1:8082}"
STATE_FILE="${STATE_FILE:-/tmp/handover_demo_state.json}"
WORK="${STATE_FILE%.json}_work"

if [ -t 1 ]; then C_Y=$'\033[33m'; C_G=$'\033[32m'; C_R=$'\033[31m'; C_B=$'\033[36m'; C_0=$'\033[0m'; else C_Y=""; C_G=""; C_R=""; C_B=""; C_0=""; fi

step() {
  echo
  echo "${C_G}======================================================================${C_0}"
  echo "${C_Y}[$1] $2${C_0}"
  echo "${C_G}======================================================================${C_0}"
}

note() { echo "${C_B}>> $*${C_0}"; }

j() { python3 -m json.tool; }

wait_health() {
  local base="$1" label="$2" i
  for i in $(seq 1 40); do
    if curl -fsS --max-time 3 "$base/healthz" >/dev/null 2>&1; then
      echo "${C_G}${label} 就绪: ${base}${C_0}"
      return 0
    fi
    sleep 1
  done
  echo "${C_R}${label} 未就绪: ${base}${C_0}" >&2
  exit 2
}

jget() {  # jget FILE JSON_KEY
  python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))[sys.argv[2]])' "$1" "$2"
}

summary_line() {  # 打印 delta 响应的 mode/summary/receipt
  python3 -c 'import json,sys; d=json.load(open(sys.argv[1])); print(json.dumps({"mode":d.get("mode"),"date":d.get("date"),"version":d.get("version"),"base_origin":(d.get("base") or {}).get("origin"),"base_version":(d.get("base") or {}).get("version"),"summary":d.get("summary"),"receipt":d.get("receipt")}, ensure_ascii=False, indent=2))' "$1"
}

# ---------------------------------------------------------------------------
# continue 模式：新站重启后，用上次演示保存的回执复核持久化与续取
# ---------------------------------------------------------------------------
continue_after_restart() {
  wait_health "$NEW_BASE" "新站 NEW（重启后）"
  [ -f "$STATE_FILE" ] || { echo "缺少状态文件 $STATE_FILE，请先运行 bash scripts/handover_demo.sh"; exit 2; }
  read -r R1 RN3 < <(python3 -c 'import json,sys; s=json.load(open(sys.argv[1])); print(s["receipts"]["R1"], s["receipts"]["RN3"])' "$STATE_FILE")

  step "R-1" "重启后查询移交回执 R1（导入的 receipt_cells + receipts 都在 SQLite 卷里）"
  curl -sS "$NEW_BASE/api/v1/receipts/${R1}" | j

  step "R-2" "用重启前新站签发的最新回执 RN3 原样请求 D2/W2：缓存已是目标态，应空增量"
  curl -sS "$NEW_BASE/api/v1/ice?date=2026-12-02&lat_min=71&lat_max=76&west=352&span=30&receipt=${RN3}" \
    -o "$WORK/restart_replay_rn3.json"
  summary_line "$WORK/restart_replay_rn3.json"
  python3 - "$WORK/restart_replay_rn3.json" <<'PY'
import json, sys
d = json.load(open(sys.argv[1]))
assert d["mode"] == "delta" and d["changes"] == [], d
assert d["summary"]["result_count"] == 17 and d["summary"]["change_count"] == 0, d["summary"]
print("ASSERT OK: RN3 重启后仍可续取，空增量")
PY

  step "R-3" "用原移交回执 R1 在重启后的新站续取 D1/W1：基准仍是包内实领格，仍是 3 条增量"
  curl -sS "$NEW_BASE/api/v1/ice?date=2026-12-01&lat_min=70&lat_max=75&west=350&span=20&receipt=${R1}" \
    -o "$WORK/restart_replay_r1.json"
  summary_line "$WORK/restart_replay_r1.json"
  python3 - "$WORK/restart_replay_r1.json" <<'PY'
import json, sys
d = json.load(open(sys.argv[1]))
assert d["base"]["origin"] == "handover", d["base"]
assert [(c["op"], c["lat"], c["lon"]) for c in d["changes"]] == [
    ("add", 70, 352), ("update", 70, 350), ("remove", 72, 355)], d["changes"]
assert d["summary"] == {"added": 1, "updated": 1, "removed": 1, "change_count": 3, "result_count": 11}, d["summary"]
print("ASSERT OK: 原移交回执 R1 重启后续取结果不变")
PY

  echo
  echo "${C_G}重启持久化复核通过：移交回执与新站签发回执在重启后均可继续续取。${C_0}"
}

# ---------------------------------------------------------------------------
# 主演示
# ---------------------------------------------------------------------------
main_demo() {
  mkdir -p "$WORK"
  echo "旧站 OLD = $OLD_BASE"
  echo "新站 NEW = $NEW_BASE"
  wait_health "$OLD_BASE" "旧站 OLD"
  wait_health "$NEW_BASE" "新站 NEW"

  # ---- 1. 旧站业务准备：上传样例日档并产生三张船端回执 ---------------------
  step 1 "旧站上传 2026-12-01 v1（multipart）"
  curl -sS -X POST "$OLD_BASE/api/v1/archives" \
    -F "date=2026-12-01" -F "file=@${SAMPLES}/ice_2026-12-01_v1.csv;type=text/csv" \
    -o "$WORK/old_up1.json"
  jget "$WORK/old_up1.json" version | sed 's/^/  旧站 2026-12-01 当前版号: /'
  j < "$WORK/old_up1.json"

  step 2 "船端在旧站首次取数 W1（lat 70..75, west 350, span 20，跨 360）→ 原回执 R1"
  curl -sS "$OLD_BASE/api/v1/ice?date=2026-12-01&lat_min=70&lat_max=75&west=350&span=20" \
    -o "$WORK/old_snap1.json"
  python3 -c 'import json; d=json.load(open("'"$WORK"'/old_snap1.json")); print("  mode=%s version=%s count=%s receipt=%s" % (d["mode"], d["version"], d["count"], d["receipt"]))'
  R1=$(jget "$WORK/old_snap1.json" receipt)
  note "R1=$R1（钉住旧站 2026-12-01 v1 / W1，11 个实领格）"

  step 3 "旧站同日换版 2026-12-01 v2（改值/新增/缺测）"
  curl -sS -X POST "$OLD_BASE/api/v1/archives" \
    -F "date=2026-12-01" -F "file=@${SAMPLES}/ice_2026-12-01_v2.csv;type=text/csv" \
    -o "$WORK/old_up2.json"
  j < "$WORK/old_up2.json"

  step 4 "船端带 R1 在旧站取 v2 增量 → 3 条变化，拿到新回执 R2"
  curl -sS "$OLD_BASE/api/v1/ice?date=2026-12-01&lat_min=70&lat_max=75&west=350&span=20&receipt=${R1}" \
    -o "$WORK/old_delta1.json"
  summary_line "$WORK/old_delta1.json"
  R2=$(jget "$WORK/old_delta1.json" receipt)
  note "R2=$R2（钉住旧站 2026-12-01 v2 / W1）"

  step 5 "旧站上传 2026-12-02 v1，并带 R2 换日 + 移窗口 W2 → 11/4/5 增量，拿到 R3"
  curl -sS -X POST "$OLD_BASE/api/v1/archives?date=2026-12-02" \
    -H "Content-Type: text/csv; charset=utf-8" \
    --data-binary "@${SAMPLES}/ice_2026-12-02_v1.csv" -o "$WORK/old_up_d2.json"
  curl -sS "$OLD_BASE/api/v1/ice?date=2026-12-02&lat_min=71&lat_max=76&west=352&span=30&receipt=${R2}" \
    -o "$WORK/old_delta2.json"
  summary_line "$WORK/old_delta2.json"
  R3=$(jget "$WORK/old_delta2.json" receipt)
  note "R3=$R3（钉住旧站 2026-12-02 v1 / W2，17 个实领格）"

  # ---- 2. 旧站按给定回执名单打包移交包 -------------------------------------
  step 6 "旧站按回执名单 [R1, R2, R3] 打包：POST /api/v1/handover/export"
  python3 - "$WORK/export_req.json" "$R1" "$R2" "$R3" <<'PY'
import json, sys
out, r1, r2, r3 = sys.argv[1:5]
json.dump({"source_station": "shore-old-01", "receipts": [r1, r2, r3]},
          open(out, "w"), ensure_ascii=False, indent=2)
print("  名单已写入", out)
PY
  curl -sS -X POST "$OLD_BASE/api/v1/handover/export" \
    -H "Content-Type: application/json; charset=utf-8" \
    --data-binary @"$WORK/export_req.json" -o "$WORK/package.json"
  python3 - "$WORK/package.json" <<'PY'
import json, sys
p = json.load(open(sys.argv[1]))
print("  package_format:", p["package_format"])
print("  package_id    :", p["package_id"])
print("  source_station:", p["source_station"], " exported_at:", p["exported_at"])
print("  receipt_count :", p["receipt_count"])
for it in p["receipts"]:
    print("   - %s  date=%s version=%s window=(lat %s..%s, west=%s span=%s) "
          "result_count=%s sha256=%s… cells=%d"
          % (it["receipt"], it["date"], it["version"],
             it["window"]["lat_min"], it["window"]["lat_max"],
             it["window"]["west"], it["window"]["span"],
             it["result_count"], it["snapshot_sha256"][:16], len(it["cells"])))
PY
  note "移交包完整内容（含每条回执的实领格与摘要）已保存: $WORK/package.json"
  j < "$WORK/package.json" > "$WORK/package.pretty.json"
  echo "  （完整 JSON 见 $WORK/package.pretty.json，下面展示前 60 行）"
  head -60 "$WORK/package.pretty.json"

  # ---- 3. 新站导入前：回执尚不存在 -----------------------------------------
  step 7 "新站导入前查询 R1：预期 404 UNKNOWN_RECEIPT"
  curl -sS -w '\n  HTTP_STATUS:%{http_code}\n' "$NEW_BASE/api/v1/receipts/${R1}"

  # ---- 4. 新站核对格数/摘要并整包导入 --------------------------------------
  step 8 "新站整包导入：POST /api/v1/handover/import（核对格数与 SHA-256 摘要）"
  curl -sS -X POST "$NEW_BASE/api/v1/handover/import" \
    -H "Content-Type: application/json; charset=utf-8" \
    --data-binary @"$WORK/package.json" | j

  step 9 "新站查询导入后的 R1：origin=handover，version_id=null（移交不发布日档）"
  curl -sS "$NEW_BASE/api/v1/receipts/${R1}" | j

  step 10 "同包再次导入：已存在回执内容完全一致 → 全部沿用（reused=3）"
  curl -sS -X POST "$NEW_BASE/api/v1/handover/import" \
    -H "Content-Type: application/json; charset=utf-8" \
    --data-binary @"$WORK/package.json" | python3 -c '
import json,sys
d=json.load(sys.stdin)
print(json.dumps({k:d[k] for k in ("ok","receipt_count","imported","reused","results")}, ensure_ascii=False, indent=2))'

  step 11 "导入审计记录 GET /api/v1/handover/imports"
  curl -sS "$NEW_BASE/api/v1/handover/imports" | j

  # ---- 5. 失败整包退回演示 --------------------------------------------------
  step 12 "篡改包内一个实领格但不改摘要 → 新站摘要核对失败，400 整包退回"
  PYTHONPATH="$ROOT" python3 - "$WORK" <<'PY'
import copy, json, sys
from app import core  # 仅用纯标准库领域规则，与服务端同一摘要算法
work = sys.argv[1]
pkg = json.load(open(f"{work}/package.json"))
bad = copy.deepcopy(pkg)
bad["receipts"][0]["cells"][0]["concentration"] += 1
json.dump(bad, open(f"{work}/package_tampered.json", "w"), ensure_ascii=False, indent=2)

# 冲突包：把 R1 的 (70,350) 由 3 改成 7，并按真实算法重算摘要/保持格数自洽，
# 同时夹带一个包内全新回执探针——若不是整包事务回滚，探针会落库。
conf = copy.deepcopy(pkg)
conf["package_id"] = "handoff_demo_conflict"
r1_item = conf["receipts"][0]
for c in r1_item["cells"]:
    if (c["lat"], c["lon"]) == (70, 350):
        c["concentration"] = 7
r1_map = {(c["lat"], c["lon"]): c["concentration"] for c in r1_item["cells"]}
r1_item["snapshot_sha256"] = core.snapshot_sha256(r1_map)
probe_cells = {(60, 100): 5}
conf["receipts"].append({
    "receipt": "rcpt_demoatomicprobe01",
    "date": "2099-01-01", "version": 1,
    "window": {"lat_min": 60, "lat_max": 61, "west": 100, "span": 2},
    "result_count": 1,
    "snapshot_sha256": core.snapshot_sha256(probe_cells),
    "cells": [{"lat": 60, "lon": 100, "concentration": 5}],
})
json.dump(conf, open(f"{work}/package_conflict.json", "w"), ensure_ascii=False, indent=2)
print("  已生成篡改包 package_tampered.json 与冲突包 package_conflict.json")
PY
  set +e
  code_tamper=$(curl -sS -o "$WORK/resp_tamper.json" -w '%{http_code}' \
    -X POST "$NEW_BASE/api/v1/handover/import" \
    -H "Content-Type: application/json; charset=utf-8" \
    --data-binary @"$WORK/package_tampered.json")
  set -e
  echo "  HTTP_STATUS: $code_tamper（期望 400）"
  python3 -c 'import json; d=json.load(open("'"$WORK"'/resp_tamper.json")); print(json.dumps({"error": d["error"]}, ensure_ascii=False, indent=2))'
  [ "$code_tamper" = "400" ]

  step 13 "冲突包（R1 内容与库内不一致，摘要自洽）→ 409 HANDOVER_CONFLICT，整包退回"
  set +e
  code_conflict=$(curl -sS -o "$WORK/resp_conflict.json" -w '%{http_code}' \
    -X POST "$NEW_BASE/api/v1/handover/import" \
    -H "Content-Type: application/json; charset=utf-8" \
    --data-binary @"$WORK/package_conflict.json")
  set -e
  echo "  HTTP_STATUS: $code_conflict（期望 409）"
  python3 -c 'import json; d=json.load(open("'"$WORK"'/resp_conflict.json")); e=d["error"]; print(json.dumps({"code": e["code"], "message": e["message"], "conflict_count": e["details"]["conflict_count"], "first": e["details"]["conflicts"][0]}, ensure_ascii=False, indent=2))'
  [ "$code_conflict" = "409" ]

  step 14 "确认整包回滚：冲突包夹带的探针回执不存在，R1 仍是导入时的原内容"
  set +e
  probe_code=$(curl -sS -o "$WORK/resp_probe.json" -w '%{http_code}' "$NEW_BASE/api/v1/receipts/rcpt_demoatomicprobe01")
  set -e
  echo "  探针回执查询 HTTP_STATUS: $probe_code（期望 404）"
  [ "$probe_code" = "404" ]
  curl -sS "$NEW_BASE/api/v1/receipts/${R1}" \
    | python3 -c 'import json,sys; d=json.load(sys.stdin); print("  R1 仍在新站:", d["receipt"], "origin=", d["origin"], "sha=", d["snapshot_sha256"][:24], "…")'

  # ---- 6. 新站发布自己的当前日档（续取目标）--------------------------------
  step 15 "新站发布自己的当前日档：2026-12-01 用修正版样例 → 新站版号也是 1（与旧站 R1 钉住的版号相同）"
  curl -sS -X POST "$NEW_BASE/api/v1/archives" \
    -F "date=2026-12-01" -F "file=@${SAMPLES}/ice_2026-12-01_v2.csv;type=text/csv" \
    -o "$WORK/new_up_d1.json"
  j < "$WORK/new_up_d1.json"
  note "注意：新站该日首个版本 version=1，与旧站 R1 所钉旧站 2026-12-01 v1 的版号相同；"
  note "      但续取基准是移交包内经摘要核对的实领格，绝不按 (日期,版号) 关联新站日档。"

  step 16 "新站发布 2026-12-02 当前档 v1"
  curl -sS -X POST "$NEW_BASE/api/v1/archives?date=2026-12-02" \
    -H "Content-Type: text/csv; charset=utf-8" \
    --data-binary "@${SAMPLES}/ice_2026-12-02_v1.csv" -o "$WORK/new_up_d2.json"
  j < "$WORK/new_up_d2.json"

  # ---- 7. 船端用原接口 + 原回执在新站续取 ----------------------------------
  step 17 "船端用【原接口 /api/v1/ice + 原回执 R1】在新站续取 D1/W1"
  curl -sS "$NEW_BASE/api/v1/ice?date=2026-12-01&lat_min=70&lat_max=75&west=350&span=20&receipt=${R1}" \
    -o "$WORK/new_delta_r1.json"
  j < "$WORK/new_delta_r1.json"
  RN1=$(jget "$WORK/new_delta_r1.json" receipt)
  note "新站据此签发新回执 RN1=$RN1（origin=local，钉新站自己的 D1 当前档）"

  step 18 "模拟船端应用增量，并与新站无回执全量快照逐格核对"
  curl -sS "$NEW_BASE/api/v1/ice?date=2026-12-01&lat_min=70&lat_max=75&west=350&span=20" \
    -o "$WORK/new_snap_t1.json"
  python3 - "$WORK" "$R1" <<'PY'
import json, sys
work, r1 = sys.argv[1], sys.argv[2]
pkg = json.load(open(f"{work}/package.json"))
r1_cells = {(c["lat"], c["lon"]): c["concentration"]
            for c in next(it for it in pkg["receipts"] if it["receipt"] == r1)["cells"]}
delta = json.load(open(f"{work}/new_delta_r1.json"))
snap = json.load(open(f"{work}/new_snap_t1.json"))
cache = dict(r1_cells)
for ch in delta["changes"]:
    k = (ch["lat"], ch["lon"])
    if ch["op"] in ("add", "update"):
        cache[k] = ch["concentration"]
    elif ch["op"] == "remove":
        cache.pop(k, None)
target = {(c["lat"], c["lon"]): c["concentration"] for c in snap["cells"]}
assert cache == target, (cache, target)
print(f"  ASSERT OK: 应用 {delta['summary']['change_count']} 条增量后，船端缓存 {len(cache)} 格 "
      f"== 新站 D1/W1 全量快照 {len(target)} 格")
print("  增量明细:", [(c["op"], c["lat"], c["lon"], c.get("concentration")) for c in delta["changes"]])
PY

  step 19 "船端改用新站签出的 RN1，换日 + 移窗口到 D2/W2 继续续取"
  curl -sS "$NEW_BASE/api/v1/ice?date=2026-12-02&lat_min=71&lat_max=76&west=352&span=30&receipt=${RN1}" \
    -o "$WORK/new_delta_rn1.json"
  summary_line "$WORK/new_delta_rn1.json"
  RN2=$(jget "$WORK/new_delta_rn1.json" receipt)
  python3 - "$WORK/new_delta_rn1.json" <<'PY'
import json, sys
d = json.load(open(sys.argv[1]))
assert d["summary"] == {"added": 11, "updated": 4, "removed": 5,
                       "change_count": 20, "result_count": 17}, d["summary"]
assert d["base"]["origin"] == "local", d["base"]
print("  ASSERT OK: 新站回执 RN1 续取得到 11 add / 4 update / 5 remove / 17 结果格")
PY

  step 20 "用最新回执 RN2 原样重放：空增量（幂等轮询/重试），签发 RN3"
  curl -sS "$NEW_BASE/api/v1/ice?date=2026-12-02&lat_min=71&lat_max=76&west=352&span=30&receipt=${RN2}" \
    -o "$WORK/new_delta_rn2.json"
  summary_line "$WORK/new_delta_rn2.json"
  RN3=$(jget "$WORK/new_delta_rn2.json" receipt)

  step 21 "回执查询总览：R1 为 handover，RN3 为新站 local"
  curl -sS "$NEW_BASE/api/v1/receipts/${R1}" | python3 -c 'import json,sys; d=json.load(sys.stdin); print("  R1 :", d["receipt"], "origin="+d["origin"], "version="+str(d["version"]), "version_id="+str(d["version_id"]))'
  curl -sS "$NEW_BASE/api/v1/receipts/${RN3}" | python3 -c 'import json,sys; d=json.load(sys.stdin); print("  RN3:", d["receipt"], "origin="+d["origin"], "version="+str(d["version"]), "version_id="+str(d["version_id"]))'

  # ---- 8. 保存状态，给出重启复核命令 ----------------------------------------
  python3 - "$STATE_FILE" "$R1" "$R2" "$R3" "$RN1" "$RN2" "$RN3" <<'PY'
import json, sys
path, r1, r2, r3, rn1, rn2, rn3 = sys.argv[1:8]
json.dump({
    "old_base": __import__("os").environ.get("OLD_BASE_URL", "http://127.0.0.1:8081"),
    "new_base": __import__("os").environ.get("NEW_BASE_URL", "http://127.0.0.1:8082"),
    "receipts": {"R1": r1, "R2": r2, "R3": r3, "RN1": rn1, "RN2": rn2, "RN3": rn3},
}, open(path, "w"), ensure_ascii=False, indent=2)
print("  状态已保存:", path)
PY

  echo
  echo "${C_G}======================================================================${C_0}"
  echo "${C_G}演示完成。移交与续取全部符合预期。${C_0}"
  echo "重启持久化复核（Docker Compose 环境）："
  echo "  docker compose restart ice-new"
  echo "  bash scripts/handover_demo.sh continue"
  echo "完整断言套件（73 项）："
  echo "  OLD_BASE_URL=${OLD_BASE} NEW_BASE_URL=${NEW_BASE} python3 scripts/handover_test.py"
}

case "${1:-demo}" in
  demo) main_demo ;;
  continue) continue_after_restart ;;
  *) echo "用法: bash scripts/handover_demo.sh [demo|continue]"; exit 2 ;;
esac
