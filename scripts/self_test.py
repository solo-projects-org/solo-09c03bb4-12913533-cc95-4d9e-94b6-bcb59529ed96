#!/usr/bin/env python3
"""端到端自测：对运行中的 FastAPI 服务执行完整协议断言。

用法：
    # 先启动服务（任选其一）：
    #   docker compose up --build
    #   或：python3 -m uvicorn app.main:app --host 127.0.0.1 --port 8080
    python3 scripts/self_test.py
    BASE_URL=http://127.0.0.1:8080 python3 scripts/self_test.py

脚本只使用 Python 标准库；可重复运行（每次上传都会产生新版本，断言按响应中的
版本号动态核对，不依赖“第一次运行”的版本号）。
"""
from __future__ import annotations

import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

BASE_URL = os.environ.get("BASE_URL", "http://127.0.0.1:8080").rstrip("/")

PASS = 0
FAILURES: list[str] = []


def check(name: str, cond: bool, detail: Any = None) -> None:
    global PASS
    if cond:
        PASS += 1
        print(f"  PASS  {name}")
    else:
        FAILURES.append(f"{name} :: {detail}")
        print(f"  FAIL  {name} -> {detail}")


def call(
    method: str,
    path: str,
    body: bytes | None = None,
    content_type: str | None = None,
) -> tuple[int, Any]:
    url = BASE_URL + path
    headers = {}
    data = None
    if body is not None:
        data = body
        headers["Content-Type"] = content_type or "text/csv; charset=utf-8"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = resp.read().decode("utf-8")
            status = resp.status
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        status = exc.code
    try:
        return status, json.loads(raw) if raw else None
    except json.JSONDecodeError:
        return status, {"_raw": raw}


def q(params: dict[str, Any]) -> str:
    return "?" + urllib.parse.urlencode({k: str(v) for k, v in params.items() if v is not None})


def wait_for_health(timeout_s: float = 20.0) -> None:
    deadline = time.time() + timeout_s
    last = None
    while time.time() < deadline:
        try:
            status, body = call("GET", "/healthz")
            if status == 200 and body.get("status") == "ok":
                print(f"服务就绪: {BASE_URL} (version={body.get('version')})")
                return
            last = (status, body)
        except Exception as exc:  # noqa: BLE001
            last = repr(exc)
        time.sleep(0.5)
    print(f"服务未就绪: {last}")
    sys.exit(2)


D1 = "2099-03-01"
D2 = "2099-03-02"
D3 = "2099-03-04"

D1_V1_CSV = """lat,lon,concentration
70,350,3
70,351,4
70,369,4
70,370,5
70,349,99
71,-10,22
72,355,11
72,360,11
73,355,
73,356,30
74,352,0
74,353,0
75,358,6
75,359,7
80,355,40
60,355,41
65,100,12
"""

D1_V2_CSV = """lat,lon,concentration
70,350,9
70,351,4
70,352,8
70,369,4
70,370,5
70,349,99
71,-10,22
72,355,
72,360,11
73,355,
73,356,30
74,352,0
74,353,0
75,358,6
75,359,7
80,355,40
60,355,41
65,100,12
"""

D2_CSV = """lat,lon,concentration
72,360,13
73,356,30
74,352,3
74,353,2
75,358,6
75,359,9
76,355,5
76,360,7
76,381,10
71,355,15
71,20,16
72,20,18
73,21,19
74,21,20
75,21,21
72,355,14
71,352,33
73,357,
71,351,77
71,382,78
70,355,79
77,355,80
60,100,1
80,200,2
"""

BAD_CSV = """lat,lon,concentration
70,350,3
70,35a,5
99,356,12
"""

CONFLICT_CSV = """lat,lon,concentration
70,350,1
70,710,2
"""

ZH_CSV = "纬度,经度,浓度\n60,120,5\n70,360,0\n71,10,\n"

W1 = {"date": D1, "lat_min": 70, "lat_max": 75, "west": 350, "span": 20}
W2 = {"date": D2, "lat_min": 71, "lat_max": 76, "west": 352, "span": 30}

# D1 v1 在 W1 内的期望实测格（canonical lon）
EXPECTED_SNAPSHOT_V1 = {
    (70, 350): 3,
    (70, 351): 4,
    (70, 9): 4,      # 原始经度 369 = 360+9，含东端前一格
    (71, 350): 22,   # 原始经度 -10 ≡ 350
    (72, 355): 11,
    (72, 0): 11,     # 原始经度 360 ≡ 0
    (73, 356): 30,
    (74, 352): 0,    # 0 = 无冰，仍是实测格
    (74, 353): 0,
    (75, 358): 6,
    (75, 359): 7,
}

# R1 -> D1 v2 / W1 增量后，船端缓存应有的状态（即 R2 所代表的结果）
EXPECTED_CACHE_AFTER_R2 = {
    (70, 350): 9,
    (70, 351): 4,
    (70, 352): 8,
    (70, 9): 4,
    (71, 350): 22,
    (72, 0): 11,
    (73, 356): 30,
    (74, 352): 0,
    (74, 353): 0,
    (75, 358): 6,
    (75, 359): 7,
}

# R2 -> D2 / W2 后缓存应有的完整结果
EXPECTED_CACHE_AFTER_R3 = {
    (72, 0): 13,
    (73, 356): 30,
    (74, 352): 3,
    (74, 353): 2,
    (75, 358): 6,
    (75, 359): 9,
    (76, 355): 5,
    (76, 0): 7,
    (76, 21): 10,
    (71, 355): 15,
    (71, 20): 16,
    (72, 20): 18,
    (73, 21): 19,
    (74, 21): 20,
    (75, 21): 21,
    (72, 355): 14,
    (71, 352): 33,
}

EXPECTED_D2_ADDS = {
    (71, 20): 16, (71, 352): 33, (71, 355): 15,
    (72, 20): 18, (72, 355): 14,
    (73, 21): 19, (74, 21): 20, (75, 21): 21,
    (76, 0): 7, (76, 21): 10, (76, 355): 5,
}
EXPECTED_D2_UPDATES = {(72, 0): 13, (74, 352): 3, (74, 353): 2, (75, 359): 9}
EXPECTED_D2_REMOVES = {(70, 9), (70, 350), (70, 351), (70, 352), (71, 350)}


def cells_to_map(cells: list[dict[str, Any]]) -> dict[tuple[int, int], int]:
    return {(c["lat"], c["lon"]): c["concentration"] for c in cells}


def apply_changes(cache: dict[tuple[int, int], int], changes: list[dict[str, Any]]) -> None:
    for ch in changes:
        key = (ch["lat"], ch["lon"])
        if ch["op"] in ("add", "update"):
            cache[key] = ch["concentration"]
        elif ch["op"] == "remove":
            cache.pop(key, None)
        else:
            raise AssertionError(f"未知 op: {ch['op']}")


def main() -> int:
    wait_for_health()

    print("\n[1] 健康检查与根索引")
    st, body = call("GET", "/healthz")
    check("GET /healthz 200", st == 200 and body["status"] == "ok", (st, body))
    st, body = call("GET", "/")
    check("GET / 返回接口索引", st == 200 and "endpoints" in body, (st, body))

    print("\n[2] 上传 D1 v1（raw CSV，含跨 360/负经度/缺测/0 值/边界）")
    st, up1 = call("POST", "/api/v1/archives?" + q({"date": D1})[1:], D1_V1_CSV.encode())
    check("上传返回 201", st == 201, (st, up1))
    check("版本号 >=1 且标记 current", up1.get("version", 0) >= 1 and up1.get("current") is True, up1)
    check("格点统计 17 格 / 16 实测 / 1 缺测",
          up1.get("counts") == {"raw_rows": 17, "grid_cells": 17, "measured": 16, "missing": 1},
          up1.get("counts"))
    d1_v1_version_id = up1["version_id"]

    print("\n[3] 首次取数 W1：全量实测格 + 回执")
    st, snap = call("GET", "/api/v1/ice" + q(W1))
    check("快照 200 mode=snapshot", st == 200 and snap.get("mode") == "snapshot", (st, snap))
    check("目标档就是刚发布的版本", snap.get("version_id") == d1_v1_version_id,
          (snap.get("version_id"), d1_v1_version_id))
    snap_map = cells_to_map(snap.get("cells", []))
    check("窗口内实测格与逐格期望值完全一致", snap_map == EXPECTED_SNAPSHOT_V1,
          {"got": snap_map, "want": EXPECTED_SNAPSHOT_V1})
    check("count=11", snap.get("count") == 11, snap.get("count"))
    check("0 浓度格保留为实测格", (74, 352) in snap_map and snap_map[(74, 352)] == 0)
    check("缺测格 (73,355) 不返回", (73, 355) not in snap_map)
    check("西端含 (70,350)、东端不含 (70,10)", (70, 350) in snap_map and (70, 10) not in snap_map)
    check("经度 360 归一为 0 且命中", snap_map.get((72, 0)) == 11)
    check("负经度 -10 归一为 350 且命中", snap_map.get((71, 350)) == 22)
    check("回执格式 rcpt_...", isinstance(snap.get("receipt"), str) and snap["receipt"].startswith("rcpt_"),
          snap.get("receipt"))
    r1 = snap["receipt"]

    print("\n[3b] 只移窗口不换日期（同一版本）：窗口平移差异即增量")
    w3 = {"date": D1, "lat_min": 70, "lat_max": 75, "west": 300, "span": 60}
    st, move = call("GET", "/api/v1/ice" + q({**w3, "receipt": r1}))
    check("移窗 delta 200 mode=delta", st == 200 and move.get("mode") == "delta", (st, move))
    check("目标版本与 R1 相同（未换日档）",
          move.get("version_id") == d1_v1_version_id
          and move.get("base", {}).get("version_id") == d1_v1_version_id, move.get("base"))
    expected_move_changes = [
        {"op": "add", "lat": 70, "lon": 349, "concentration": 99},
        {"op": "remove", "lat": 70, "lon": 9},
        {"op": "remove", "lat": 72, "lon": 0},
    ]
    check("移窗增量 = 新增 (70,349)，移除滑出弧外的 (70,9)/(72,0)",
          move.get("changes") == expected_move_changes, move.get("changes"))
    check("移窗 summary 1/0/2/10",
          move.get("summary") == {"added": 1, "updated": 0, "removed": 2,
                                  "change_count": 3, "result_count": 10},
          move.get("summary"))
    moved_cache = dict(EXPECTED_SNAPSHOT_V1)
    apply_changes(moved_cache, move["changes"])
    expected_w3_map = {
        (70, 349): 99, (70, 350): 3, (70, 351): 4,
        (71, 350): 22, (72, 355): 11,
        (73, 356): 30, (74, 352): 0, (74, 353): 0,
        (75, 358): 6, (75, 359): 7,
    }
    check("应用移窗增量后缓存 == W3 完整结果", moved_cache == expected_w3_map,
          {"got": moved_cache, "want": expected_w3_map})

    print("\n[4] 参数与资源错误")
    bad_cases = [
        ("/api/v1/ice" + q({"date": D1, "lat_min": 70, "lat_max": 75, "west": 350, "span": 0}), 400, "INVALID_SPAN"),
        ("/api/v1/ice" + q({"date": D1, "lat_min": 70, "lat_max": 75, "west": 350, "span": 361}), 400, "INVALID_SPAN"),
        ("/api/v1/ice" + q({"date": D1, "lat_min": 75, "lat_max": 70, "west": 350, "span": 20}), 400, "LAT_RANGE"),
        ("/api/v1/ice" + q({"date": D1, "lat_min": 91, "lat_max": 95, "west": 350, "span": 20}), 400, "INVALID_LAT"),
        ("/api/v1/ice" + q({"date": "2099-13-01", "lat_min": 70, "lat_max": 75, "west": 350, "span": 20}), 400, "INVALID_DATE"),
        ("/api/v1/ice" + q({"lat_min": 70, "lat_max": 75, "west": 350, "span": 20}), 400, "MISSING_DATE"),
        ("/api/v1/ice" + q({"date": D1, "lat_min": "x", "lat_max": 75, "west": 350, "span": 20}), 400, "INVALID_PARAM"),
    ]
    for path, want_status, want_code in bad_cases:
        st, body = call("GET", path)
        code = (body or {}).get("error", {}).get("code")
        check(f"{want_code} -> HTTP {want_status}", st == want_status and code == want_code,
              (st, body))

    st, body = call("GET", "/api/v1/ice" + q({**W1, "date": "2099-01-01"}))
    check("未发布日期 -> 404 NO_PUBLISHED_DAY",
          st == 404 and body["error"]["code"] == "NO_PUBLISHED_DAY", (st, body))
    st, body = call("GET", "/api/v1/ice" + q({**W1, "receipt": "rcpt_does_not_exist"}))
    check("未知回执 -> 404 UNKNOWN_RECEIPT",
          st == 404 and body["error"]["code"] == "UNKNOWN_RECEIPT", (st, body))

    print("\n[5] 坏文件/冲突文件拒绝发布，旧版继续服务")
    st, day_before = call("GET", f"/api/v1/days/{D1}")
    head_before = day_before["current_version_id"]
    st, bad_resp = call("POST", "/api/v1/archives?" + q({"date": D1})[1:], BAD_CSV.encode())
    check("坏 CSV -> 400 CSV_INVALID 且带行错误明细",
          st == 400 and bad_resp["error"]["code"] == "CSV_INVALID"
          and len(bad_resp["error"]["details"]["errors"]) >= 2, (st, bad_resp))
    st, conflict_resp = call("POST", "/api/v1/archives?" + q({"date": D1})[1:], CONFLICT_CSV.encode())
    check("360 同格冲突取值 -> 400 CSV_INVALID",
          st == 400 and conflict_resp["error"]["code"] == "CSV_INVALID", (st, conflict_resp))
    st, day_after = call("GET", f"/api/v1/days/{D1}")
    check("失败后日指针仍停在旧版本", day_after["current_version_id"] == head_before,
          (head_before, day_after["current_version_id"]))
    st, snap_old = call("GET", "/api/v1/ice" + q(W1))
    check("旧版数据仍可完整取到", cells_to_map(snap_old["cells"]) == EXPECTED_SNAPSHOT_V1
          and snap_old["version_id"] == d1_v1_version_id, (st, snap_old.get("version_id")))

    print("\n[6] 同日换版 D1 v2（修正：改值/新增/缺测）")
    st, up2 = call("POST", "/api/v1/archives?" + q({"date": D1})[1:], D1_V2_CSV.encode())
    check("v2 上传 201 且版本号递增", st == 201 and up2["version"] == up1["version"] + 1,
          (st, up2))
    d1_v2_version_id = up2["version_id"]
    st, snap_v2 = call("GET", "/api/v1/ice" + q(W1))
    m_v2 = cells_to_map(snap_v2["cells"])
    check("无回执取数已切到 v2：(70,350)=9", m_v2.get((70, 350)) == 9, m_v2.get((70, 350)))
    check("v2 新增格 (70,352)=8 可见", m_v2.get((70, 352)) == 8)
    check("v2 改为缺测的 (72,355) 不再返回", (72, 355) not in m_v2)

    print("\n[7] 带 R1 请求同日同窗口：基准必须钉在当时实领的 v1")
    st, delta1 = call("GET", "/api/v1/ice" + q({**W1, "receipt": r1}))
    check("delta 200 mode=delta", st == 200 and delta1.get("mode") == "delta", (st, delta1))
    check("目标是当前 v2", delta1.get("version_id") == d1_v2_version_id, delta1.get("version_id"))
    check("基准回执记录的是 v1", delta1.get("base", {}).get("version_id") == d1_v1_version_id,
          delta1.get("base"))
    expected_changes_1 = [
        {"op": "add", "lat": 70, "lon": 352, "concentration": 8},
        {"op": "update", "lat": 70, "lon": 350, "concentration": 9},
        {"op": "remove", "lat": 72, "lon": 355},
    ]
    check("增量记录恰好为 1 新增 / 1 改值 / 1 移除（顺序 add->update->remove）",
          delta1.get("changes") == expected_changes_1, delta1.get("changes"))
    check("summary 计数正确",
          delta1.get("summary") == {"added": 1, "updated": 1, "removed": 1,
                                    "change_count": 3, "result_count": 11},
          delta1.get("summary"))
    r2 = delta1.get("receipt")
    check("返回新回执 rcpt_...", isinstance(r2, str) and r2.startswith("rcpt_") and r2 != r1)

    print("\n[8] 旧回执可重复使用，且基准始终是 v1")
    st, delta1b = call("GET", "/api/v1/ice" + q({**W1, "receipt": r1}))
    check("重复使用 R1 得到相同增量", st == 200 and delta1b.get("changes") == expected_changes_1,
          (st, delta1b))
    check("重复请求签发新回执", delta1b.get("receipt") and delta1b["receipt"] != r1)

    print("\n[9] 上传 D2（新日期、新窗口数据）")
    st, up_d2 = call("POST", "/api/v1/archives?" + q({"date": D2})[1:], D2_CSV.encode())
    check("D2 上传 201 且版本号递增（重复运行时为新版本）",
          st == 201 and up_d2.get("version", 0) >= 1, (st, up_d2))
    d2_version_id = up_d2["version_id"]

    print("\n[10] 带 R2 换日期 + 移窗口 W2：完整 add/update/remove")
    st, delta2 = call("GET", "/api/v1/ice" + q({**W2, "receipt": r2}))
    check("delta2 200", st == 200 and delta2.get("mode") == "delta", (st, delta2))
    check("目标只来自 D2 当前档", delta2.get("date") == D2 and delta2.get("version_id") == d2_version_id,
          (delta2.get("date"), delta2.get("version_id")))
    check("基准仍是 R2 钉住的 D1 v2 / W1",
          delta2.get("base", {}).get("date") == D1
          and delta2.get("base", {}).get("version_id") == d1_v2_version_id
          and delta2["base"]["window"]["west"] == 350
          and delta2["base"]["window"]["span"] == 20,
          delta2.get("base"))
    by_op: dict[str, dict[tuple[int, int], int | None]] = {"add": {}, "update": {}, "remove": {}}
    for ch in delta2.get("changes", []):
        key = (ch["lat"], ch["lon"])
        if ch["op"] == "remove":
            by_op["remove"][key] = None
        else:
            by_op[ch["op"]][key] = ch["concentration"]
    check("新增集合与取值精确匹配（11）", by_op["add"] == EXPECTED_D2_ADDS,
          {"got": by_op["add"], "want": EXPECTED_D2_ADDS})
    check("改值集合与新值精确匹配（4）", by_op["update"] == EXPECTED_D2_UPDATES,
          {"got": by_op["update"], "want": EXPECTED_D2_UPDATES})
    check("移除集合精确匹配（5）", set(by_op["remove"]) == EXPECTED_D2_REMOVES,
          {"got": set(by_op["remove"]), "want": EXPECTED_D2_REMOVES})
    check("summary 11/4/5/17",
          delta2.get("summary") == {"added": 11, "updated": 4, "removed": 5,
                                    "change_count": 20, "result_count": 17},
          delta2.get("summary"))
    r3 = delta2.get("receipt")

    print("\n[11] 模拟船端应用增量，验证缓存最终等于目标结果")
    cache = dict(EXPECTED_SNAPSHOT_V1)  # 首次响应写入的旧缓存
    apply_changes(cache, delta1["changes"])  # 应用 R1->R2 增量
    check("应用第一段增量后缓存 == R2 代表结果", cache == EXPECTED_CACHE_AFTER_R2,
          {"got": cache, "want": EXPECTED_CACHE_AFTER_R2})
    apply_changes(cache, delta2["changes"])  # 应用 R2->R3 增量
    check("应用第二段增量后缓存 == D2/W2 完整结果", cache == EXPECTED_CACHE_AFTER_R3,
          {"got": cache, "want": EXPECTED_CACHE_AFTER_R3})

    print("\n[12] 用最新回执重复请求同一目标：空增量 + 新回执")
    st, delta3 = call("GET", "/api/v1/ice" + q({**W2, "receipt": r3}))
    check("重复目标 delta 为空", st == 200 and delta3["changes"] == []
          and delta3["summary"]["added"] == 0 and delta3["summary"]["updated"] == 0
          and delta3["summary"]["removed"] == 0 and delta3["summary"]["result_count"] == 17,
          delta3.get("summary"))
    check("仍签发新回执", delta3.get("receipt"))

    print("\n[13] 日档列表 / 版本历史 / 回执查询")
    st, days = call("GET", "/api/v1/days")
    day_dates = {d["date"]: d for d in days.get("days", [])}
    check("days 包含 D1/D2", D1 in day_dates and D2 in day_dates, list(day_dates))
    check("D1 当前版本指向 v2", day_dates[D1]["current_version_id"] == d1_v2_version_id,
          day_dates[D1])
    st, detail = call("GET", f"/api/v1/days/{D1}")
    check("D1 版本历史首条是最新 v2",
          detail["current_version_id"] == d1_v2_version_id
          and detail["versions"][0]["id"] == d1_v2_version_id
          and detail["versions"][0]["version_no"] == up2["version"],
          detail.get("versions"))
    st, rcpt_info = call("GET", f"/api/v1/receipts/{r2}")
    check("回执查询返回钉住的 v2 与 W1 窗口",
          st == 200 and rcpt_info["version_id"] == d1_v2_version_id
          and rcpt_info["window"]["west"] == 350 and rcpt_info["window"]["span"] == 20
          and rcpt_info["result_count"] == 11, rcpt_info)

    print("\n[14] 中文表头 + span=360 全经度圈 + 0/缺测")
    st, zh_up = call("POST", "/api/v1/archives?" + q({"date": D3})[1:], ZH_CSV.encode("utf-8"))
    check("中文表头 CSV 上传 201", st == 201, (st, zh_up))
    st, zh_snap = call("GET", "/api/v1/ice" + q(
        {"date": D3, "lat_min": -90, "lat_max": 90, "west": 0, "span": 360}))
    zh_map = cells_to_map(zh_snap.get("cells", []))
    check("全圈窗口返回 2 个实测格（缺测行排除，0 保留）",
          st == 200 and zh_map == {(60, 120): 5, (70, 0): 0}, zh_map)

    print("\n" + "=" * 60)
    if FAILURES:
        print(f"自测失败：{PASS} 项通过，{len(FAILURES)} 项失败")
        for f in FAILURES:
            print(" -", f)
        return 1
    print(f"全部断言通过：{PASS} 项检查成功，0 失败")
    print(f"BASE_URL={BASE_URL}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
