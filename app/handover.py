"""岸站更换海冰供数服务时的回执移交（handover）。

业务背景
--------
岸站切换供数服务后，已经出海的船仍持有旧站签发的 ``rcpt_...`` 回执，
需要用**原接口 + 原回执**在新站继续取增量。移交约定：

1. 旧站按“给定回执名单”打包：每条回执携带
   原回执号、日期、版号、窗口、实领格（完整实测 map）、格数、快照摘要；
2. 新站逐件核对格数与快照摘要（并校验窗口/坐标自洽），**整包导入**；
3. 库中已存在同号回执且内容完全一致 → 沿用（reused）；
   任一回执冲突或校验失败 → 抛错，调用方事务回滚，整包一条都不写；
4. 移交**不发布旧站日档**：导入的回执 ``origin='handover'``、``version_id=NULL``，
   实领格存 ``receipt_cells``；船端续取时以这些实领格为增量基准，
   以新站当前日档为目标——即使两站日档版号相同也不会串档。

本模块只做领域/事务逻辑，HTTP 路由在 ``app/main.py``。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
from dataclasses import dataclass
from typing import Any

import sqlite3

from . import core, service

PACKAGE_FORMAT = "sea-ice-handover/1"
_TOKEN_RE = re.compile(r"^rcpt_[A-Za-z0-9_-]{8,}$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
MAX_DETAIL_ERRORS = 50


class HandoverError(core.ApiError):
    """移交相关业务错误（状态码/错误码由抛出点指定）。"""


def default_station() -> str:
    return os.environ.get("STATION_ID", "station-default")


def new_package_id() -> str:
    return "handoff_" + secrets.token_hex(16)


# ---------------------------------------------------------------------------
# 旧站：按回执名单打包
# ---------------------------------------------------------------------------

def _coerce_token(value: Any) -> str:
    if not isinstance(value, str):
        raise HandoverError(400, "HANDOVER_BAD_RECEIPT", f"回执号必须是字符串，收到: {value!r}")
    token = value.strip()
    if not _TOKEN_RE.match(token):
        raise HandoverError(400, "HANDOVER_BAD_RECEIPT", f"回执号格式非法: {token!r}")
    return token


def export_package(
    conn: sqlite3.Connection,
    receipt_tokens: list[Any],
    source_station: str | None = None,
) -> dict[str, Any]:
    """把给定回执名单打成自描述移交包。

    每个条目都从库内不可变数据重新读出“当时实领格”，并与回执记录的
    result_count / snapshot_sha256 交叉核对；名单中任一回执不存在则 404。
    """
    if not isinstance(receipt_tokens, list) or not receipt_tokens:
        raise HandoverError(
            400,
            "HANDOVER_LIST_EMPTY",
            "导出请求体的 receipts 必须是非空数组（给定回执名单）",
        )

    # 去重并保持名单顺序；重复名单只打包一次。
    tokens: list[str] = []
    seen: set[str] = set()
    for raw in receipt_tokens:
        token = _coerce_token(raw)
        if token not in seen:
            seen.add(token)
            tokens.append(token)

    items: list[dict[str, Any]] = []
    missing: list[str] = []
    for token in tokens:
        row = service.get_receipt(conn, token)
        if row is None:
            missing.append(token)
            continue

        window = core.window_from_receipt(row)
        cells = service.receipt_baseline_map(conn, row, window)
        digest = core.snapshot_sha256(cells)

        if len(cells) != int(row["result_count"]):
            raise HandoverError(
                500,
                "RECEIPT_COUNT_INTEGRITY",
                f"回执 {token} 实领格数与记录不符（重算 {len(cells)} / 记录 {row['result_count']}），"
                "拒绝打包损坏回执",
            )
        if digest != row["snapshot_sha256"]:
            raise HandoverError(
                500,
                "RECEIPT_SNAPSHOT_INTEGRITY",
                f"回执 {token} 快照摘要与实领格重算结果不一致，拒绝打包损坏回执",
                details={"stored": row["snapshot_sha256"], "recomputed": digest},
            )

        version_no = row["version_no"]
        if version_no is None and row["version_id"] is not None:
            archive = service.get_archive(conn, int(row["version_id"]))
            version_no = archive["version_no"] if archive is not None else None
        if version_no is None:
            # 理论上不会发生：本地/移交回执都应带版号（旧库迁移已回填）。
            raise HandoverError(
                500,
                "RECEIPT_VERSION_MISSING",
                f"回执 {token} 缺少所钉日档版号，无法打包",
            )

        items.append(
            {
                "receipt": token,
                "date": row["date"],
                "version": int(version_no),
                # version_id 是本站内部主键，仅作溯源；新站不据此关联日档。
                "version_id": row["version_id"],
                "window": window.to_dict(),
                "result_count": int(row["result_count"]),
                "snapshot_sha256": row["snapshot_sha256"],
                "cells": service.cell_records(cells),
                "created_at": row["created_at"],
                "base_receipt": row["base_receipt"],
                "origin": row["origin"],
                "source_station": row["source_station"],
            }
        )

    if missing:
        raise HandoverError(
            404,
            "UNKNOWN_RECEIPT",
            "回执名单中存在本站没有的回执，无法整包打包；请核对名单",
            details={"missing": missing},
        )

    return {
        "package_format": PACKAGE_FORMAT,
        "package_id": new_package_id(),
        "source_station": (source_station or default_station() or None),
        "exported_at": service.utc_now_iso(),
        "receipt_count": len(items),
        "receipts": items,
    }


# ---------------------------------------------------------------------------
# 新站：包结构与内容校验
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class IncomingItem:
    token: str
    date: str
    version: int
    window: core.Window
    result_count: int
    digest: str
    cells: dict[tuple[int, int], int]

    def content_fingerprint(self) -> dict[str, Any]:
        """用于包内去重/冲突比对的规范化内容（不含回执号与溯源字段）。"""
        return {
            "date": self.date,
            "version": self.version,
            "window": [
                self.window.lat_min,
                self.window.lat_max,
                self.window.west,
                self.window.span,
            ],
            "result_count": self.result_count,
            "snapshot_sha256": self.digest,
            "cells": sorted(
                (lat, lon, conc) for (lat, lon), conc in self.cells.items()
            ),
        }


def _json_int(value: Any, field: str, errors: list[dict[str, Any]], ctx: str) -> int | None:
    # JSON 里 1 与 1.0 不同：格点参数必须是整数，拒绝浮点/布尔/字符串。
    if isinstance(value, bool) or not isinstance(value, int):
        errors.append(
            {"field": f"{ctx}.{field}", "reason": f"{field} 必须是整数，收到 {value!r}"}
        )
        return None
    return value


def _parse_item(raw: Any, index: int, errors: list[dict[str, Any]]) -> IncomingItem | None:
    ctx = f"receipts[{index}]"
    if not isinstance(raw, dict):
        errors.append({"field": ctx, "reason": "回执条目必须是 JSON 对象"})
        return None

    token: str | None = None
    raw_token = raw.get("receipt")
    if isinstance(raw_token, str) and _TOKEN_RE.match(raw_token.strip()):
        token = raw_token.strip()
    else:
        errors.append(
            {"field": f"{ctx}.receipt", "reason": f"原回执号缺失或格式非法: {raw_token!r}"}
        )

    try:
        date = core.validate_utc_date(raw.get("date"))
    except core.ApiError as exc:
        date = None
        errors.append({"field": f"{ctx}.date", "reason": exc.message})

    version = _json_int(raw.get("version"), "version", errors, ctx)
    if version is not None and version < 1:
        errors.append({"field": f"{ctx}.version", "reason": f"版号必须 >= 1，收到 {version}"})

    result_count = _json_int(raw.get("result_count"), "result_count", errors, ctx)
    if result_count is not None and result_count < 0:
        errors.append(
            {"field": f"{ctx}.result_count", "reason": f"格数必须 >= 0，收到 {result_count}"}
        )

    digest = raw.get("snapshot_sha256")
    if not (isinstance(digest, str) and _SHA256_RE.match(digest)):
        errors.append(
            {
                "field": f"{ctx}.snapshot_sha256",
                "reason": f"快照摘要必须是 64 位小写十六进制 SHA-256，收到 {digest!r}",
            }
        )
        digest = None

    window: core.Window | None = None
    raw_window = raw.get("window")
    if not isinstance(raw_window, dict):
        errors.append({"field": f"{ctx}.window", "reason": "窗口必须是对象 {lat_min,lat_max,west,span}"})
    else:
        w_lat_min = _json_int(raw_window.get("lat_min"), "lat_min", errors, f"{ctx}.window")
        w_lat_max = _json_int(raw_window.get("lat_max"), "lat_max", errors, f"{ctx}.window")
        w_west = _json_int(raw_window.get("west"), "west", errors, f"{ctx}.window")
        w_span = _json_int(raw_window.get("span"), "span", errors, f"{ctx}.window")
        if None not in (w_lat_min, w_lat_max, w_west, w_span):
            try:
                window = core.build_window(w_lat_min, w_lat_max, w_west, w_span)  # type: ignore[arg-type]
            except core.ApiError as exc:
                errors.append({"field": f"{ctx}.window", "reason": exc.message})

    cells: dict[tuple[int, int], int] = {}
    raw_cells = raw.get("cells")
    if not isinstance(raw_cells, list):
        errors.append({"field": f"{ctx}.cells", "reason": "实领格 cells 必须是数组"})
    else:
        for j, cell in enumerate(raw_cells):
            cctx = f"{ctx}.cells[{j}]"
            if not isinstance(cell, dict):
                errors.append({"field": cctx, "reason": "格点必须是对象 {lat,lon,concentration}"})
                continue
            lat = _json_int(cell.get("lat"), "lat", errors, cctx)
            lon = _json_int(cell.get("lon"), "lon", errors, cctx)
            conc = _json_int(cell.get("concentration"), "concentration", errors, cctx)
            if lat is None or lon is None or conc is None:
                continue
            if not (core.LAT_LIMIT_MIN <= lat <= core.LAT_LIMIT_MAX):
                errors.append({"field": f"{cctx}.lat", "reason": f"纬度 {lat} 超出 [-90,90]"})
                continue
            lon_c = core.canon_lon(lon)
            key = (lat, lon_c)
            if key in cells and cells[key] != conc:
                errors.append(
                    {
                        "field": cctx,
                        "reason": f"包内同一格点 {key}（原始经度 {lon}）出现冲突取值 "
                        f"{cells[key]} 与 {conc}",
                    }
                )
            else:
                cells[key] = conc

    # 格数核对：声明格数必须等于去重归一化后的实领格数。
    if result_count is not None and result_count != len(cells):
        errors.append(
            {
                "field": f"{ctx}.result_count",
                "reason": f"格数核对失败：声明 result_count={result_count}，"
                f"cells 去重归一化后为 {len(cells)} 格",
            }
        )

    # 摘要核对：按与服务端完全相同的规范化 JSON 重算 SHA-256。
    if digest is not None:
        recomputed = core.snapshot_sha256(cells)
        if recomputed != digest:
            errors.append(
                {
                    "field": f"{ctx}.snapshot_sha256",
                    "reason": "快照摘要核对失败：按实领格重算的摘要与包内摘要不一致"
                    f"（包内 {digest[:12]}… / 重算 {recomputed[:12]}…），"
                    "格点内容可能被改动或打包算法不一致",
                }
            )

    # 窗口自洽：实领格必须全部落在声明窗口内（纬度闭区间 + 经度半开弧归一化集合）。
    if window is not None and cells:
        outside = [
            (lat, lon)
            for (lat, lon) in sorted(cells)
            if not (window.lat_min <= lat <= window.lat_max and lon in window.lon_set)
        ]
        if outside:
            errors.append(
                {
                    "field": f"{ctx}.cells",
                    "reason": f"{len(outside)} 个实领格不在声明窗口内，例如 {outside[:3]}",
                }
            )

    if token is None or date is None or version is None or window is None or digest is None:
        return None
    return IncomingItem(
        token=token,
        date=date,
        version=version,
        window=window,
        result_count=result_count if result_count is not None else len(cells),
        digest=digest,
        cells=cells,
    )


def validate_package(pkg: Any) -> list[IncomingItem]:
    """纯校验：结构 + 格数 + 摘要 + 窗口自洽 + 包内重复。失败聚合后抛 400。"""
    errors: list[dict[str, Any]] = []
    if not isinstance(pkg, dict):
        raise HandoverError(
            400,
            "HANDOVER_PACKAGE_INVALID",
            "移交包请求体必须是 JSON 对象",
        )

    fmt = pkg.get("package_format")
    if fmt is not None and fmt != PACKAGE_FORMAT:
        errors.append(
            {
                "field": "package_format",
                "reason": f"不支持的移交包格式 {fmt!r}，当前支持 {PACKAGE_FORMAT}",
            }
        )

    raw_items = pkg.get("receipts")
    if not isinstance(raw_items, list) or not raw_items:
        raise HandoverError(
            400,
            "HANDOVER_PACKAGE_INVALID",
            "移交包必须包含非空 receipts 数组（按回执名单打包）",
            details={"errors": [{"field": "receipts", "reason": "receipts 缺失或为空数组"}]},
        )

    items: list[IncomingItem] = []
    by_token: dict[str, IncomingItem] = {}
    for i, raw in enumerate(raw_items):
        item = _parse_item(raw, i, errors)
        if item is None:
            continue
        if item.token in by_token:
            prev = by_token[item.token]
            if prev.content_fingerprint() != item.content_fingerprint():
                errors.append(
                    {
                        "field": f"receipts[{i}].receipt",
                        "receipt": item.token,
                        "reason": "同一移交包内重复出现同一回执号但内容不一致",
                    }
                )
            # 完全相同的包内重复条目：去重，只导入一次。
            continue
        by_token[item.token] = item
        items.append(item)

    if errors:
        raise HandoverError(
            400,
            "HANDOVER_PACKAGE_INVALID",
            f"移交包校验失败，共 {len(errors)} 处问题，整包退回、未写入任何回执",
            details={"errors": errors[:MAX_DETAIL_ERRORS], "error_count": len(errors)},
        )
    return items


# ---------------------------------------------------------------------------
# 新站：与库内回执比对 + 整包原子导入
# ---------------------------------------------------------------------------

def _existing_content(conn: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
    window = core.window_from_receipt(row)
    cells = service.receipt_baseline_map(conn, row, window)
    version_no = row["version_no"]
    if version_no is None and row["version_id"] is not None:
        archive = service.get_archive(conn, int(row["version_id"]))
        version_no = archive["version_no"] if archive is not None else None
    return {
        "date": row["date"],
        "version": int(version_no) if version_no is not None else None,
        "window": [
            int(row["lat_min"]),
            int(row["lat_max"]),
            int(row["west"]),
            int(row["span"]),
        ],
        "result_count": int(row["result_count"]),
        "snapshot_sha256": row["snapshot_sha256"],
        "cells": sorted((lat, lon, conc) for (lat, lon), conc in cells.items()),
    }


def _diff_content(existing: dict[str, Any], incoming: dict[str, Any]) -> list[dict[str, Any]]:
    diffs: list[dict[str, Any]] = []
    for field in ("date", "version", "window", "result_count", "snapshot_sha256"):
        if existing.get(field) != incoming.get(field):
            diffs.append(
                {
                    "field": field,
                    "existing": existing.get(field),
                    "package": incoming.get(field),
                }
            )
    ex_cells = {
        (lat, lon): conc for lat, lon, conc in existing["cells"]
    }
    in_cells = {
        (lat, lon): conc for lat, lon, conc in incoming["cells"]
    }
    if ex_cells != in_cells:
        only_existing = sorted(set(ex_cells) - set(in_cells))
        only_package = sorted(set(in_cells) - set(ex_cells))
        changed = sorted(
            (k, ex_cells[k], in_cells[k])
            for k in set(ex_cells) & set(in_cells)
            if ex_cells[k] != in_cells[k]
        )
        diffs.append(
            {
                "field": "cells",
                "existing_count": len(ex_cells),
                "package_count": len(in_cells),
                "only_in_existing": only_existing[:20],
                "only_in_package": only_package[:20],
                "changed": changed[:20],
            }
        )
    return diffs


def _payload_sha256(pkg: dict[str, Any]) -> str:
    return hashlib.sha256(
        json.dumps(
            pkg, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        ).encode("utf-8")
    ).hexdigest()


def import_package(conn: sqlite3.Connection, pkg: Any) -> dict[str, Any]:
    """校验并整包导入。调用方必须用 db.session() 包裹；任何异常都会回滚整包。"""
    items = validate_package(pkg)

    package_id = pkg.get("package_id") if isinstance(pkg, dict) else None
    package_format = pkg.get("package_format") if isinstance(pkg, dict) else None
    source_station = pkg.get("source_station") if isinstance(pkg, dict) else None
    if not isinstance(source_station, str) or not source_station.strip():
        source_station = None

    # 第一阶段：逐条与库内同号回执比对，收集全部冲突（此阶段不写库）。
    results: list[dict[str, Any]] = []
    conflicts: list[dict[str, Any]] = []
    for item in items:
        row = service.get_receipt(conn, item.token)
        if row is None:
            results.append({"receipt": item.token, "status": "imported"})
            continue
        diffs = _diff_content(_existing_content(conn, row), item.content_fingerprint())
        if diffs:
            conflicts.append({"receipt": item.token, "differences": diffs})
            results.append({"receipt": item.token, "status": "conflict"})
        else:
            results.append({"receipt": item.token, "status": "reused"})

    if conflicts:
        raise HandoverError(
            409,
            "HANDOVER_CONFLICT",
            f"{len(conflicts)} 个回执与新站已有回执内容冲突；按约定整包退回，"
            "本次包内所有回执均未写入",
            details={"conflicts": conflicts[:MAX_DETAIL_ERRORS], "conflict_count": len(conflicts)},
        )

    # 第二阶段：全部通过后一次性写入（同事务；db.session 正常退出才提交）。
    now = service.utc_now_iso()
    imported = 0
    reused = 0
    for item in items:
        row = service.get_receipt(conn, item.token)
        if row is not None:
            # 内容完全一致：沿用库内回执，不覆盖、不重签。
            reused += 1
            continue
        conn.execute(
            """
            INSERT INTO receipts
                (receipt, version_id, version_no, date, lat_min, lat_max, west, span,
                 west_norm, result_count, snapshot_sha256, created_at, base_receipt,
                 origin, source_station, package_id)
            VALUES (?, NULL, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'handover', ?, ?)
            """,
            (
                item.token,
                item.version,
                item.date,
                item.window.lat_min,
                item.window.lat_max,
                item.window.west,
                item.window.span,
                item.window.west_norm,
                item.result_count,
                item.digest,
                now,
                None,
                source_station,
                package_id,
            ),
        )
        conn.executemany(
            """
            INSERT INTO receipt_cells (receipt, lat, lon, concentration)
            VALUES (?, ?, ?, ?)
            """,
            [
                (item.token, lat, lon, conc)
                for (lat, lon), conc in sorted(item.cells.items())
            ],
        )
        imported += 1

    conn.execute(
        """
        INSERT INTO handover_imports
            (package_id, package_format, source_station, receipt_count,
             imported_count, reused_count, payload_sha256, imported_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            package_id if isinstance(package_id, str) else None,
            package_format if isinstance(package_format, str) else PACKAGE_FORMAT,
            source_station,
            len(items),
            imported,
            reused,
            _payload_sha256(pkg if isinstance(pkg, dict) else {}),
            now,
        ),
    )

    return {
        "ok": True,
        "message": "移交包已核对格数与摘要并整包导入；冲突/校验失败时不会写入任何回执",
        "package_format": PACKAGE_FORMAT,
        "package_id": package_id,
        "source_station": source_station,
        "receipt_count": len(items),
        "imported": imported,
        "reused": reused,
        "imported_at": now,
        "results": results,
    }


def list_imports(conn: sqlite3.Connection, limit: int = 100) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT id, package_id, package_format, source_station, receipt_count,
               imported_count, reused_count, payload_sha256, imported_at
        FROM handover_imports
        ORDER BY id DESC
        LIMIT ?
        """,
        (limit,),
    ).fetchall()
    return [dict(r) for r in rows]
