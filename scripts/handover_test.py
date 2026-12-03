#!/usr/bin/env python3
"""移交 + 跨站续取端到端自测（仅用 Python 标准库）。

需要两个运行中的实例（docker compose 拓扑或两个 uvicorn 进程 + 独立 DB_PATH）：

    OLD_BASE_URL=http://127.0.0.1:8081  旧岸站（持有原回执）
    NEW_BASE_URL=http://127.0.0.1:8082  新岸站（导入移交包、提供新日档）

用法：
    # Docker Compose：docker compose up --build -d 后
    python3 scripts/handover_test.py
    # 本机双进程（端口可任意）：
    OLD_BASE_URL=http://127.0.0.1:8091 NEW_BASE_URL=http://127.0.0.1:8092 \
        python3 scripts/handover_test.py

脚本使用每次运行唯一的 UTC 日期，可对持久化的两个库重复运行；
断言覆盖：打包字段与摘要、新站导入前不可用、整包导入、重复导入沿用、
格数/摘要/窗口/包结构校验失败、冲突整包回滚（含包内新回执不落库）、
移交不发布日档、原回执在新站续取的精确增量、两站版号相同场景、
新站签出回执继续使用、船端应用增量后与目标全量快照逐格相等。
"""
from __future__ import annotations

import copy
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, timedelta
from typing import Any

OLD_BASE = os.environ.get("OLD_BASE_URL", "http://127.0.0.1:8081").rstrip("/")
NEW_BASE = os.environ.get("NEW_BASE_URL", "http://127.0.0.1:8082").rstrip("/")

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


def call(base: str, method: str, path: str, obj: Any = None,
         raw: bytes | None = None, content_type: str | None = None) -> tuple[int, Any]:
    url = base + path
    data = None
    headers = {}
    if raw is not None:
        data = raw
        headers["Content-Type"] = content_type or "application/json; charset=utf-8"
    elif obj is not None:
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            text = resp.read().decode("utf-8")
            status = resp.status
    except urllib.error.HTTPError as exc:
        text = exc.read().decode("utf-8", errors="replace")
        status = exc.code
    try:
        return status, json.loads(text) if text else None
    except json.JSONDecodeError:
        return status, {"_raw": text}


def q(params: dict[str, Any]) -> str:
    return "?" + urllib.parse.urlencode({k: str(v) for k, v in params.items() if v is not None})


def wait_health(base: str, label: str, timeout_s: float = 30.0) -> None:
    deadline = time.time() + timeout_s
    last = None
    while time.time() < deadline:
        try:
            st, body = call(base, "GET", "/healthz")
            if st == 200 and body.get("status") == "ok":
                print(f"{label} 就绪: {base} (version={body.get('version')})")
                return
            last = (st, body)
        except Exception as exc:  # noqa: BLE001
            last = repr(exc)
        time.sleep(0.5)
    print(f"{label} 未就绪: {last}")
    sys.exit(2)


def sha_cells(cells: dict[tuple[int, int], int]) -> str:
    """与 app.core.snapshot_sha256 相同的规范化哈希（测试侧独立实现作为预言机）。"""
    import hashlib
    payload = json.dumps(
        sorted((lat, lon, conc) for (lat, lon), conc in cells.items()),
        sort_keys=True, separators=(",", ":"), ensure_ascii=False,
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def cells_map(cells: list[dict[str, Any]]) -> dict[tuple[int, int], int]:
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


# 每次运行取唯一日期，保证两个库上该日都是“第一次发布 = 版号 1”。
_ns = time.time_ns()
_m = 1 + (_ns % 12)
_d = 1 + (_ns % 28)
D1 = date(2099, _m, _d).isoformat()
D2 = (date(2099, _m, _d) + timedelta(days=1)).isoformat()
D3 = (date(2099, _m, _d) + timedelta(days=2)).isoformat()
STATION = "handover-test-old"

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

W1 = {"date": D1, "lat_min": 70, "lat_max": 75, "west": 350, "span": 20}
W2 = {"date": D2, "lat_min": 71, "lat_max": 76, "west": 352, "span": 30}
WP = {"lat_min": 60, "lat_max": 61, "west": 100, "span": 2}

EXPECTED_SNAPSHOT_V1 = {
    (70, 350): 3, (70, 351): 4, (70, 9): 4, (71, 350): 22,
    (72, 355): 11, (72, 0): 11, (73, 356): 30, (74, 352): 0,
    (74, 353): 0, (75, 358): 6, (75, 359): 7,
}
EXPECTED_CACHE_AFTER_R2 = {
    (70, 350): 9, (70, 351): 4, (70, 352): 8, (70, 9): 4,
    (71, 350): 22, (72, 0): 11, (73, 356): 30, (74, 352): 0,
    (74, 353): 0, (75, 358): 6, (75, 359): 7,
}
EXPECTED_CACHE_AFTER_R3 = {
    (72, 0): 13, (73, 356): 30, (74, 352): 3, (74, 353): 2,
    (75, 358): 6, (75, 359): 9, (76, 355): 5, (76, 0): 7,
    (76, 21): 10, (71, 355): 15, (71, 20): 16, (72, 20): 18,
    (73, 21): 19, (74, 21): 20, (75, 21): 21, (72, 355): 14,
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
EXPECTED_CHANGES_1 = [
    {"op": "add", "lat": 70, "lon": 352, "concentration": 8},
    {"op": "update", "lat": 70, "lon": 350, "concentration": 9},
    {"op": "remove", "lat": 72, "lon": 355},
]


def make_item(token: str, date: str, version: int, wp: dict[str, int],
              cells_map: dict[tuple[int, int], int]) -> dict[str, Any]:
    """构造一个自洽的移交条目（格数/摘要按真实算法计算）。"""
    return {
        "receipt": token,
        "date": date,
        "version": version,
        "window": {
            "lat_min": wp["lat_min"], "lat_max": wp["lat_max"],
            "west": wp["west"], "span": wp["span"],
        },
        "result_count": len(cells_map),
        "snapshot_sha256": sha_cells(cells_map),
        "cells": [
            {"lat": lat, "lon": lon, "concentration": conc}
            for (lat, lon), conc in sorted(cells_map.items())
        ],
    }


def main() -> int:
    print(f"本次运行日期: D1={D1} D2={D2} D3={D3}")
    wait_health(OLD_BASE, "旧站 OLD")
    wait_health(NEW_BASE, "新站 NEW")

    print("\n[1] 旧站准备：D1 v1 首取 R1 → 换 v2 增量 R2 → D2/W2 增量 R3")
    st, up1 = call(OLD_BASE, "POST", "/api/v1/archives?" + q({"date": D1})[1:],
                   raw=D1_V1_CSV.encode(), content_type="text/csv; charset=utf-8")
    check("OLD 上传 D1 v1 -> 201 且版号=1（唯一日期）",
          st == 201 and up1.get("version") == 1, (st, up1))
    old_d1_v1 = up1.get("version_id")

    st, snap1 = call(OLD_BASE, "GET", "/api/v1/ice" + q(W1))
    check("OLD 首次快照 200", st == 200 and snap1.get("mode") == "snapshot", (st, snap1))
    check("R1 窗口实测格逐格等于期望（11 格）",
          cells_map(snap1.get("cells", [])) == EXPECTED_SNAPSHOT_V1, snap1.get("cells"))
    r1 = snap1["receipt"]
    check("R1 格式 rcpt_...", r1.startswith("rcpt_"), r1)

    st, up2 = call(OLD_BASE, "POST", "/api/v1/archives?" + q({"date": D1})[1:],
                   raw=D1_V2_CSV.encode(), content_type="text/csv; charset=utf-8")
    check("OLD D1 换版 -> version=2", st == 201 and up2.get("version") == 2, (st, up2))
    old_d1_v2 = up2.get("version_id")

    st, d1delta = call(OLD_BASE, "GET", "/api/v1/ice" + q({**W1, "receipt": r1}))
    check("OLD R1->v2 增量恰好 1/1/1 + 新回执 R2",
          st == 200 and d1delta.get("changes") == EXPECTED_CHANGES_1
          and d1delta.get("summary") == {"added": 1, "updated": 1, "removed": 1,
                                         "change_count": 3, "result_count": 11},
          d1delta.get("changes"))
    r2 = d1delta["receipt"]

    st, upd2 = call(OLD_BASE, "POST", "/api/v1/archives?" + q({"date": D2})[1:],
                    raw=D2_CSV.encode(), content_type="text/csv; charset=utf-8")
    check("OLD 上传 D2 -> 201 且版号=1", st == 201 and upd2.get("version") == 1, (st, upd2))
    old_d2_v1 = upd2.get("version_id")

    st, d2delta = call(OLD_BASE, "GET", "/api/v1/ice" + q({**W2, "receipt": r2}))
    check("OLD R2->D2/W2 增量 summary 11/4/5/17",
          st == 200 and d2delta.get("summary") == {"added": 11, "updated": 4, "removed": 5,
                                                   "change_count": 20, "result_count": 17},
          d2delta.get("summary"))
    r3 = d2delta["receipt"]

    print("\n[2] 旧站按名单打包 POST /api/v1/handover/export")
    st, pkg = call(OLD_BASE, "POST", "/api/v1/handover/export",
                   {"receipts": [r1, r2, r3], "source_station": STATION})
    check("导出 200 且包格式正确",
          st == 200 and pkg.get("package_format") == "sea-ice-handover/1"
          and isinstance(pkg.get("package_id"), str) and pkg["package_id"].startswith("handoff_")
          and pkg.get("source_station") == STATION and pkg.get("receipt_count") == 3,
          (st, pkg))
    items = {it["receipt"]: it for it in pkg.get("receipts", [])}
    check("包内回执号就是原回执号集合", set(items) == {r1, r2, r3}, list(items))
    required = {"receipt", "date", "version", "window", "result_count",
                 "snapshot_sha256", "cells"}
    check("每条目含 回执号/日期/版号/窗口/实领格/格数/快照摘要",
          all(required <= set(it) for it in pkg.get("receipts", [])),
          [sorted(it) for it in pkg.get("receipts", [])])

    it1, it2, it3 = items[r1], items[r2], items[r3]
    check("R1 条目：D1/版号1/W1/格数11",
          (it1["date"], it1["version"], it1["result_count"]) == (D1, 1, 11)
          and it1["window"]["lat_min"] == 70 and it1["window"]["lat_max"] == 75
          and it1["window"]["west"] == 350 and it1["window"]["span"] == 20, it1)
    check("R1 实领格 == 首次快照期望且摘要可重算核对",
          cells_map(it1["cells"]) == EXPECTED_SNAPSHOT_V1
          and it1["snapshot_sha256"] == sha_cells(EXPECTED_SNAPSHOT_V1),
          {"cells": cells_map(it1["cells"]), "digest": it1["snapshot_sha256"]})
    check("R2 条目：版号2、实领格 == 应用第一段增量后的 11 格、摘要一致",
          it2["version"] == 2 and cells_map(it2["cells"]) == EXPECTED_CACHE_AFTER_R2
          and it2["snapshot_sha256"] == sha_cells(EXPECTED_CACHE_AFTER_R2), it2)
    check("R3 条目：D2/版号1/W2/17 格、实领格与摘要一致",
          it3["date"] == D2 and it3["version"] == 1 and it3["result_count"] == 17
          and it3["window"]["west"] == 352 and it3["window"]["span"] == 30
          and cells_map(it3["cells"]) == EXPECTED_CACHE_AFTER_R3
          and it3["snapshot_sha256"] == sha_cells(EXPECTED_CACHE_AFTER_R3), it3)

    st, missing = call(OLD_BASE, "POST", "/api/v1/handover/export",
                       {"receipts": ["rcpt_does_not_exist_xxxx"]})
    check("名单含未知回执 -> 404 UNKNOWN_RECEIPT 且列出 missing",
          st == 404 and missing["error"]["code"] == "UNKNOWN_RECEIPT"
          and "rcpt_does_not_exist_xxxx" in missing["error"]["details"]["missing"], (st, missing))
    st, empty = call(OLD_BASE, "POST", "/api/v1/handover/export", {"receipts": []})
    check("空名单 -> 400 HANDOVER_LIST_EMPTY",
          st == 400 and empty["error"]["code"] == "HANDOVER_LIST_EMPTY", (st, empty))
    st, badtok = call(OLD_BASE, "POST", "/api/v1/handover/export", {"receipts": ["nope"]})
    check("非法回执号 -> 400 HANDOVER_BAD_RECEIPT",
          st == 400 and badtok["error"]["code"] == "HANDOVER_BAD_RECEIPT", (st, badtok))

    print("\n[3] 新站导入前：原回执在新站不存在，且移交不产生日档")
    st, r1_before = call(NEW_BASE, "GET", f"/api/v1/receipts/{r1}")
    check("NEW 上 R1 导入前 -> 404 UNKNOWN_RECEIPT",
          st == 404 and r1_before["error"]["code"] == "UNKNOWN_RECEIPT", (st, r1_before))
    st, days_before = call(NEW_BASE, "GET", "/api/v1/days")
    before_dates = {d["date"] for d in days_before.get("days", [])}
    check("NEW 日档列表不含包内 D1/D2（移交不发布日档）",
          D1 not in before_dates and D2 not in before_dates, sorted(before_dates))
    st, day_d1_before = call(NEW_BASE, "GET", f"/api/v1/days/{D1}")
    check("NEW 上 D1 尚无日档 -> 404 DAY_NOT_FOUND",
          st == 404 and day_d1_before["error"]["code"] == "DAY_NOT_FOUND", (st, day_d1_before))

    print("\n[4] 新站整包导入")
    st, imp1 = call(NEW_BASE, "POST", "/api/v1/handover/import", pkg)
    check("导入 200：3 imported / 0 reused",
          st == 200 and imp1.get("ok") is True and imp1.get("receipt_count") == 3
          and imp1.get("imported") == 3 and imp1.get("reused") == 0, (st, imp1))
    check("逐条结果均为 imported",
          {r["receipt"]: r["status"] for r in imp1.get("results", [])}
          == {r1: "imported", r2: "imported", r3: "imported"}, imp1.get("results"))

    st, nr1 = call(NEW_BASE, "GET", f"/api/v1/receipts/{r1}")
    check("导入后 R1 可查：origin=handover、版号1、version_id=null、来源站/包号/摘要",
          st == 200 and nr1.get("origin") == "handover" and nr1.get("version") == 1
          and nr1.get("version_id") is None and nr1.get("source_station") == STATION
          and nr1.get("package_id") == pkg["package_id"]
          and nr1.get("snapshot_sha256") == it1["snapshot_sha256"]
          and nr1.get("result_count") == 11, (st, nr1))
    st, nr2 = call(NEW_BASE, "GET", f"/api/v1/receipts/{r2}")
    check("R2 元数据：handover / 版号2 / W1",
          st == 200 and nr2.get("origin") == "handover" and nr2.get("version") == 2
          and nr2["window"]["west"] == 350 and nr2["window"]["span"] == 20, (st, nr2))
    st, nr3 = call(NEW_BASE, "GET", f"/api/v1/receipts/{r3}")
    check("R3 元数据：handover / D2 / 版号1 / W2",
          st == 200 and nr3.get("origin") == "handover" and nr3.get("date") == D2
          and nr3.get("version") == 1 and nr3["window"]["span"] == 30, (st, nr3))
    st, days_after_import = call(NEW_BASE, "GET", "/api/v1/days")
    after_dates = {d["date"] for d in days_after_import.get("days", [])}
    check("导入后 NEW 仍无 D1/D2 日档（确实不发布日档）",
          D1 not in after_dates and D2 not in after_dates, sorted(after_dates))
    st, imps = call(NEW_BASE, "GET", "/api/v1/handover/imports")
    check("导入审计列表最新一条记录 3 imported",
          st == 200 and imps.get("imports") and imps["imports"][0]["package_id"] == pkg["package_id"]
          and imps["imports"][0]["imported_count"] == 3
          and imps["imports"][0]["reused_count"] == 0, imps)
    imports_event_count = len(imps.get("imports", []))

    print("\n[5] 同包再次导入：内容完全一致 → 全部沿用")
    st, imp2 = call(NEW_BASE, "POST", "/api/v1/handover/import", copy.deepcopy(pkg))
    check("重复导入 200：0 imported / 3 reused",
          st == 200 and imp2.get("imported") == 0 and imp2.get("reused") == 3
          and all(r["status"] == "reused" for r in imp2.get("results", [])), (st, imp2))
    st, nr1b = call(NEW_BASE, "GET", f"/api/v1/receipts/{r1}")
    check("沿用后 R1 摘要不变", nr1b.get("snapshot_sha256") == it1["snapshot_sha256"], nr1b)
    st, imps2 = call(NEW_BASE, "GET", "/api/v1/handover/imports")
    check("审计新增一条导入事件（重复导入也是一次成功导入）",
          len(imps2.get("imports", [])) == imports_event_count + 1,
          (imports_event_count, len(imps2.get("imports", []))))
    imports_event_count = len(imps2.get("imports", []))

    print("\n[6] 校验失败各场景：一律 4xx 且不写入")
    # 6a 篡改格值但不改摘要 -> 摘要核对失败
    bad = copy.deepcopy(pkg)
    bad["receipts"][0]["cells"][0]["concentration"] += 1
    st, rb = call(NEW_BASE, "POST", "/api/v1/handover/import", bad)
    check("篡改实领格 -> 400 HANDOVER_PACKAGE_INVALID（摘要核对）",
          st == 400 and rb["error"]["code"] == "HANDOVER_PACKAGE_INVALID"
          and rb["error"]["details"]["error_count"] >= 1, (st, rb.get("error")))

    # 6b 格数声明不符
    bad = copy.deepcopy(pkg)
    bad["receipts"][0]["result_count"] = 999
    st, rb = call(NEW_BASE, "POST", "/api/v1/handover/import", bad)
    check("格数不符 -> 400 HANDOVER_PACKAGE_INVALID",
          st == 400 and rb["error"]["code"] == "HANDOVER_PACKAGE_INVALID"
          and any("格数核对" in e.get("reason", "") for e in rb["error"]["details"]["errors"]),
          (st, rb.get("error")))

    # 6c 非法窗口
    bad = copy.deepcopy(pkg)
    bad["receipts"][0]["window"]["span"] = 0
    st, rb = call(NEW_BASE, "POST", "/api/v1/handover/import", bad)
    check("span=0 窗口 -> 400 HANDOVER_PACKAGE_INVALID",
          st == 400 and rb["error"]["code"] == "HANDOVER_PACKAGE_INVALID", (st, rb.get("error")))

    # 6d 格点落在窗口外（格数/摘要都自洽，仍须拒绝）
    bad_out = {
        "package_format": "sea-ice-handover/1",
        "package_id": "handoff_bad_outside",
        "source_station": STATION,
        "receipts": [make_item("rcpt_badout0001", D3, 1, WP, {(60, 100): 5, (90, 300): 1})],
    }
    st, rb = call(NEW_BASE, "POST", "/api/v1/handover/import", bad_out)
    check("实领格超出声明窗口 -> 400 HANDOVER_PACKAGE_INVALID",
          st == 400 and rb["error"]["code"] == "HANDOVER_PACKAGE_INVALID"
          and any("不在声明窗口" in e.get("reason", "") for e in rb["error"]["details"]["errors"]),
          (st, rb.get("error")))

    # 6e 空名单 / 非对象
    st, rb = call(NEW_BASE, "POST", "/api/v1/handover/import", {"receipts": []})
    check("空 receipts -> 400 HANDOVER_PACKAGE_INVALID",
          st == 400 and rb["error"]["code"] == "HANDOVER_PACKAGE_INVALID", (st, rb))
    st, rb = call(NEW_BASE, "POST", "/api/v1/handover/import", [1, 2, 3])
    check("JSON 数组顶层 -> 400 BAD_JSON",
          st == 400 and rb["error"]["code"] == "BAD_JSON", (st, rb))
    st, rb = call(NEW_BASE, "POST", "/api/v1/handover/import",
                  raw=b"{not valid json", content_type="application/json")
    check("非法 JSON 文本 -> 400 BAD_JSON",
          st == 400 and rb["error"]["code"] == "BAD_JSON", (st, rb))
    st, rb = call(NEW_BASE, "POST", "/api/v1/handover/import",
                  {"package_format": "sea-ice-handover/9", "receipts": [it1]})
    check("不支持的包格式 -> 400",
          st == 400 and rb["error"]["code"] == "HANDOVER_PACKAGE_INVALID", (st, rb))

    st, nr1c = call(NEW_BASE, "GET", f"/api/v1/receipts/{r1}")
    check("失败批次后 R1 仍为原内容", nr1c.get("snapshot_sha256") == it1["snapshot_sha256"], nr1c)
    st, probe_missing = call(NEW_BASE, "GET", "/api/v1/receipts/rcpt_badout0001")
    check("校验失败条目的回执未落库", st == 404, (st, probe_missing))
    st, imps3 = call(NEW_BASE, "GET", "/api/v1/handover/imports")
    check("失败导入不产生审计记录", len(imps3.get("imports", [])) == imports_event_count,
          (imports_event_count, len(imps3.get("imports", []))))

    print("\n[7] 冲突整包退回：R1 内容被改（摘要重算自洽）+ 包内夹带新回执探针")
    conflict = copy.deepcopy(pkg)
    conflict["package_id"] = "handoff_conflict_probe"
    r1_item = next(it for it in conflict["receipts"] if it["receipt"] == r1)
    for c in r1_item["cells"]:
        if (c["lat"], c["lon"]) == (70, 350):
            c["concentration"] = 7  # 与库内 R1 的 3 冲突
    r1_item["snapshot_sha256"] = sha_cells(cells_map(r1_item["cells"]))
    conflict["receipts"].append(
        make_item("rcpt_atomicprobe0001", D3, 1, WP, {(60, 100): 5})
    )
    st, cf = call(NEW_BASE, "POST", "/api/v1/handover/import", conflict)
    check("冲突包 -> 409 HANDOVER_CONFLICT",
          st == 409 and cf["error"]["code"] == "HANDOVER_CONFLICT"
          and cf["error"]["details"]["conflict_count"] >= 1
          and cf["error"]["details"]["conflicts"][0]["receipt"] == r1, (st, cf.get("error")))
    st, probe = call(NEW_BASE, "GET", "/api/v1/receipts/rcpt_atomicprobe0001")
    check("整包回滚：同包夹带的新回执探针也未写入（404）",
          st == 404 and probe["error"]["code"] == "UNKNOWN_RECEIPT", (st, probe))
    st, nr1d = call(NEW_BASE, "GET", f"/api/v1/receipts/{r1}")
    check("整包回滚：库内 R1 摘要保持原样",
          nr1d.get("snapshot_sha256") == it1["snapshot_sha256"], nr1d)
    st, imps4 = call(NEW_BASE, "GET", "/api/v1/handover/imports")
    check("冲突导入不产生审计记录", len(imps4.get("imports", [])) == imports_event_count,
          (imports_event_count, len(imps4.get("imports", []))))

    print("\n[8] 新站发布自己的当前日档作为续取目标（唯一日期 → 版号也都是 1）")
    st, nu1 = call(NEW_BASE, "POST", "/api/v1/archives?" + q({"date": D1})[1:],
                   raw=D1_V2_CSV.encode(), content_type="text/csv; charset=utf-8")
    check("NEW 发布 D1 当前档（内容为修正版）-> 201 版号=1（与 R1 原站版号相同）",
          st == 201 and nu1.get("version") == 1, (st, nu1))
    new_d1_id = nu1.get("version_id")
    st, nu2 = call(NEW_BASE, "POST", "/api/v1/archives?" + q({"date": D2})[1:],
                   raw=D2_CSV.encode(), content_type="text/csv; charset=utf-8")
    check("NEW 发布 D2 当前档 -> 201 版号=1", st == 201 and nu2.get("version") == 1, (st, nu2))
    new_d2_id = nu2.get("version_id")

    print("\n[9] 船端用原接口 + 原回执 R1 在新站续取（基准=包内实领格，目标=新站当前档）")
    st, c1 = call(NEW_BASE, "GET", "/api/v1/ice" + q({**W1, "receipt": r1}))
    check("R1 续取 200 mode=delta", st == 200 and c1.get("mode") == "delta", (st, c1))
    check("目标是 NEW 的 D1 当前档：version=1 / version_id=新站 id",
          c1.get("date") == D1 and c1.get("version") == 1 and c1.get("version_id") == new_d1_id,
          (c1.get("date"), c1.get("version"), c1.get("version_id"), new_d1_id))
    check("基准标注为移交回执且版号同为 1、version_id=null（版号相同不串档）",
          c1.get("base", {}).get("receipt") == r1
          and c1["base"].get("origin") == "handover"
          and c1["base"].get("version") == 1
          and c1["base"].get("version_id") is None
          and c1["base"].get("snapshot_sha256") == it1["snapshot_sha256"], c1.get("base"))
    check("跨站增量恰好 = 旧 v1 实领 → 新站 D1 v1(修正内容) 的 3 条",
          c1.get("changes") == EXPECTED_CHANGES_1, c1.get("changes"))
    check("summary 1/1/1/11",
          c1.get("summary") == {"added": 1, "updated": 1, "removed": 1,
                                 "change_count": 3, "result_count": 11}, c1.get("summary"))
    rn1 = c1.get("receipt")
    check("新站签发新回执 RN1（rcpt_ 且不同于 R1）",
          isinstance(rn1, str) and rn1.startswith("rcpt_") and rn1 != r1, rn1)

    cache = dict(EXPECTED_SNAPSHOT_V1)
    apply_changes(cache, c1["changes"])
    check("船端应用 C1 后缓存 == R2 代表结果", cache == EXPECTED_CACHE_AFTER_R2,
          {"got": cache, "want": EXPECTED_CACHE_AFTER_R2})
    st, t1 = call(NEW_BASE, "GET", "/api/v1/ice" + q(W1))
    check("应用增量后缓存与新站无回执全量快照逐格相等",
          cache == cells_map(t1.get("cells", [])),
          {"cache": cache, "snapshot": cells_map(t1.get("cells", []))})

    print("\n[10] 用新站签出的 RN1 换日 + 移窗口到 D2/W2 继续续取")
    st, c2 = call(NEW_BASE, "GET", "/api/v1/ice" + q({**W2, "receipt": rn1}))
    check("RN1 续取 200 delta", st == 200 and c2.get("mode") == "delta", (st, c2))
    check("目标是 NEW D2 当前档", c2.get("date") == D2 and c2.get("version_id") == new_d2_id,
          (c2.get("date"), c2.get("version_id")))
    check("RN1 基准是新站本地回执（origin=local，钉 NEW D1 档）",
          c2.get("base", {}).get("origin") == "local"
          and c2["base"].get("version_id") == new_d1_id and c2["base"].get("version") == 1,
          c2.get("base"))
    by_op: dict[str, dict[tuple[int, int], int | None]] = {"add": {}, "update": {}, "remove": {}}
    for ch in c2.get("changes", []):
        key = (ch["lat"], ch["lon"])
        if ch["op"] == "remove":
            by_op["remove"][key] = None
        else:
            by_op[ch["op"]][key] = ch["concentration"]
    check("新增集合精确（11）", by_op["add"] == EXPECTED_D2_ADDS, by_op["add"])
    check("改值集合精确（4）", by_op["update"] == EXPECTED_D2_UPDATES, by_op["update"])
    check("移除集合精确（5）", set(by_op["remove"]) == EXPECTED_D2_REMOVES, set(by_op["remove"]))
    check("summary 11/4/5/17",
          c2.get("summary") == {"added": 11, "updated": 4, "removed": 5,
                                "change_count": 20, "result_count": 17}, c2.get("summary"))
    rn2 = c2["receipt"]
    apply_changes(cache, c2["changes"])
    check("应用 C2 后缓存 == D2/W2 完整结果（17 格）", cache == EXPECTED_CACHE_AFTER_R3,
          {"got": cache, "want": EXPECTED_CACHE_AFTER_R3})
    st, t2 = call(NEW_BASE, "GET", "/api/v1/ice" + q(W2))
    check("缓存与新站 D2/W2 全量快照逐格相等",
          cache == cells_map(t2.get("cells", [])),
          {"cache": cache, "snapshot": cells_map(t2.get("cells", []))})

    print("\n[11] 最新回执重放空增量；原移交回执可重复使用；其他移交回执等价续取")
    st, c3 = call(NEW_BASE, "GET", "/api/v1/ice" + q({**W2, "receipt": rn2}))
    check("RN2 原样重放 -> 空增量 + 新回执 RN3",
          st == 200 and c3["changes"] == [] and c3["summary"]["result_count"] == 17
          and c3["summary"]["change_count"] == 0 and c3.get("receipt"), c3.get("summary"))
    rn3 = c3["receipt"]
    st, c4 = call(NEW_BASE, "GET", "/api/v1/ice" + q({**W1, "receipt": r1}))
    check("原移交回执 R1 再次请求仍得到相同 3 条增量（可重复使用）",
          st == 200 and c4.get("changes") == EXPECTED_CHANGES_1, c4.get("changes"))
    st, c5 = call(NEW_BASE, "GET", "/api/v1/ice" + q({**W1, "receipt": "rcpt_unknown_xyz"}))
    check("NEW 上未知回执 -> 404 UNKNOWN_RECEIPT",
          st == 404 and c5["error"]["code"] == "UNKNOWN_RECEIPT", (st, c5))
    st, rn3info = call(NEW_BASE, "GET", f"/api/v1/receipts/{rn3}")
    check("新站签发的 RN3 是本地回执并持久在库（origin=local，钉 NEW D2）",
          st == 200 and rn3info.get("origin") == "local"
          and rn3info.get("version_id") == new_d2_id, (st, rn3info))
    # R3 基准格与 NEW D2 当前档内容相同（同一组 CSV）→ 空增量，证明移交基准独立于版号/id
    st, c6 = call(NEW_BASE, "GET", "/api/v1/ice" + q({**W2, "receipt": r3}))
    check("移交回执 R3 对同内容新站 D2 续取 -> 空增量（基准=包内实领格）",
          st == 200 and c6.get("mode") == "delta" and c6.get("changes") == []
          and c6["summary"]["result_count"] == 17 and c6["base"]["origin"] == "handover",
          (st, c6.get("summary"), c6.get("base")))
    # R2 基准 = D1 修正版 W1，与 NEW D1 当前档内容相同 → 空增量
    st, c7 = call(NEW_BASE, "GET", "/api/v1/ice" + q({**W1, "receipt": r2}))
    check("移交回执 R2 对同内容新站 D1 续取 -> 空增量",
          st == 200 and c7.get("changes") == [] and c7["summary"]["result_count"] == 11
          and c7["base"]["origin"] == "handover", (st, c7.get("summary")))

    print("\n[12] 路径别名与导入审计收尾")
    st, alias_exp = call(OLD_BASE, "POST", "/api/handover/export", {"receipts": [r1]})
    check("别名 POST /api/handover/export 可用且只含 R1",
          st == 200 and alias_exp.get("receipt_count") == 1
          and alias_exp["receipts"][0]["receipt"] == r1, (st, alias_exp))
    st, alias_imp = call(NEW_BASE, "POST", "/api/handover/import", alias_exp)
    check("别名 POST /api/handover/import 重复导入 R1 -> reused",
          st == 200 and alias_imp.get("reused") == 1 and alias_imp.get("imported") == 0,
          (st, alias_imp))

    print("\n" + "=" * 64)
    if FAILURES:
        print(f"移交自测失败：{PASS} 项通过，{len(FAILURES)} 项失败")
        for f in FAILURES:
            print(" -", f)
        return 1
    print(f"全部断言通过：{PASS} 项检查成功，0 失败")
    print(f"OLD_BASE_URL={OLD_BASE}")
    print(f"NEW_BASE_URL={NEW_BASE}")
    print("提示：重启 NEW 实例（同一 DB_PATH/卷）后原回执与新签回执仍应可续取；"
          "可用 scripts/handover_demo.sh continue 复核。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
