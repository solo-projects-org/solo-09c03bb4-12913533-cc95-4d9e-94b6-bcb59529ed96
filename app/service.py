"""业务服务：发布日档、按窗口取实测格、签发/读取回执、组装快照与增量响应。"""
from __future__ import annotations

import secrets
from datetime import datetime, timezone
from typing import Any

import sqlite3

from . import core


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def new_receipt_token() -> str:
    return "rcpt_" + secrets.token_urlsafe(24)


# ---------------------------------------------------------------------------
# 发布
# ---------------------------------------------------------------------------

def publish_archive(
    conn: sqlite3.Connection,
    date: str,
    filename: str | None,
    parsed: core.ParsedCsv,
) -> sqlite3.Row:
    """在一个事务内插入新版本、全部格点并切换日指针。

    调用方必须已完成 CSV 解析与校验（解析失败不会走到这里）。
    """
    now = utc_now_iso()
    row = conn.execute(
        "SELECT COALESCE(MAX(version_no), 0) + 1 AS next_no FROM archives WHERE date = ?",
        (date,),
    ).fetchone()
    version_no = int(row["next_no"])

    cur = conn.execute(
        """
        INSERT INTO archives
            (date, version_no, created_at, source_filename, content_sha256,
             raw_row_count, cell_count, measured_count, missing_count)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            date,
            version_no,
            now,
            filename,
            parsed.content_sha256,
            parsed.raw_row_count,
            len(parsed.cells),
            parsed.measured_count,
            parsed.missing_count,
        ),
    )
    version_id = int(cur.lastrowid)

    conn.executemany(
        """
        INSERT INTO cells (version_id, lat, lon, concentration)
        VALUES (?, ?, ?, ?)
        """,
        [
            (version_id, lat, lon, concentration)
            for (lat, lon), concentration in parsed.cells.items()
        ],
    )

    conn.execute(
        """
        INSERT INTO day_heads (date, current_version_id) VALUES (?, ?)
        ON CONFLICT(date) DO UPDATE SET current_version_id = excluded.current_version_id
        """,
        (date, version_id),
    )
    return get_archive(conn, version_id)


def get_archive(conn: sqlite3.Connection, version_id: int) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM archives WHERE id = ?", (version_id,)).fetchone()


def current_archive(conn: sqlite3.Connection, date: str) -> sqlite3.Row | None:
    return conn.execute(
        """
        SELECT a.* FROM day_heads h
        JOIN archives a ON a.id = h.current_version_id
        WHERE h.date = ?
        """,
        (date,),
    ).fetchone()


def list_days(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT h.date AS date,
               a.id AS current_version_id,
               a.version_no AS current_version,
               a.created_at AS published_at,
               a.source_filename AS source_filename,
               a.cell_count AS cell_count,
               a.measured_count AS measured_count,
               a.missing_count AS missing_count,
               a.raw_row_count AS raw_row_count,
               (SELECT COUNT(*) FROM archives x WHERE x.date = h.date) AS version_count
        FROM day_heads h
        JOIN archives a ON a.id = h.current_version_id
        ORDER BY h.date DESC
        """
    ).fetchall()
    return [dict(r) for r in rows]


def list_versions(conn: sqlite3.Connection, date: str) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT id, date, version_no, created_at, source_filename,
               content_sha256, raw_row_count, cell_count, measured_count, missing_count
        FROM archives WHERE date = ?
        ORDER BY version_no DESC
        """,
        (date,),
    ).fetchall()
    return [dict(r) for r in rows]


# ---------------------------------------------------------------------------
# 取数与回执
# ---------------------------------------------------------------------------

def served_map(
    conn: sqlite3.Connection,
    version_id: int,
    window: core.Window,
) -> dict[tuple[int, int], int]:
    """读取某版本在窗口内的实测格（浓度非空；0 是有效实测值）。"""
    placeholders = ",".join("?" for _ in window.longitudes)
    sql = f"""
        SELECT lat, lon, concentration
        FROM cells
        WHERE version_id = ?
          AND concentration IS NOT NULL
          AND lat BETWEEN ? AND ?
          AND lon IN ({placeholders})
    """
    params: list[Any] = [
        version_id,
        window.lat_min,
        window.lat_max,
        *window.longitudes,
    ]
    result: dict[tuple[int, int], int] = {}
    for r in conn.execute(sql, params):
        result[(int(r["lat"]), int(r["lon"]))] = int(r["concentration"])
    return result


def create_receipt(
    conn: sqlite3.Connection,
    archive: sqlite3.Row,
    window: core.Window,
    cells: dict[tuple[int, int], int],
    base_receipt: str | None = None,
) -> str:
    token = new_receipt_token()
    conn.execute(
        """
        INSERT INTO receipts
            (receipt, version_id, date, lat_min, lat_max, west, span, west_norm,
             result_count, snapshot_sha256, created_at, base_receipt)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            token,
            archive["id"],
            archive["date"],
            window.lat_min,
            window.lat_max,
            window.west,
            window.span,
            window.west_norm,
            len(cells),
            core.snapshot_sha256(cells),
            utc_now_iso(),
            base_receipt,
        ),
    )
    return token


def get_receipt(conn: sqlite3.Connection, token: str) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM receipts WHERE receipt = ?", (token,)).fetchone()


# ---------------------------------------------------------------------------
# 响应组装
# ---------------------------------------------------------------------------

def cell_records(cells: dict[tuple[int, int], int]) -> list[dict[str, Any]]:
    return [
        {"lat": lat, "lon": lon, "concentration": concentration}
        for (lat, lon), concentration in sorted(cells.items())
    ]


def _archive_brief(archive: sqlite3.Row) -> dict[str, Any]:
    return {
        "date": archive["date"],
        "version": archive["version_no"],
        "version_id": archive["id"],
    }


def build_snapshot(
    archive: sqlite3.Row,
    window: core.Window,
    cells: dict[tuple[int, int], int],
    receipt: str,
) -> dict[str, Any]:
    return {
        "mode": "snapshot",
        **_archive_brief(archive),
        "window": window.to_dict(),
        "count": len(cells),
        "cells": cell_records(cells),
        "receipt": receipt,
    }


def build_delta(
    target_archive: sqlite3.Row,
    target_window: core.Window,
    new_cells: dict[tuple[int, int], int],
    old_receipt_row: sqlite3.Row,
    old_cells: dict[tuple[int, int], int],
    old_receipt_token: str,
    new_receipt: str,
) -> dict[str, Any]:
    added_keys, updated_keys, removed_keys = core.diff_maps(old_cells, new_cells)

    changes: list[dict[str, Any]] = []
    for key in added_keys:
        changes.append(core.add_record(key, new_cells[key]))
    for key in updated_keys:
        changes.append(core.update_record(key, new_cells[key]))
    for key in removed_keys:
        changes.append(core.remove_record(key))

    old_window = core.window_from_receipt(old_receipt_row)
    return {
        "mode": "delta",
        **_archive_brief(target_archive),
        "window": target_window.to_dict(),
        "base_receipt": old_receipt_token,
        "base": {
            "receipt": old_receipt_token,
            "date": old_receipt_row["date"],
            "version_id": old_receipt_row["version_id"],
            "window": old_window.to_dict(),
        },
        "changes": changes,
        "summary": {
            "added": len(added_keys),
            "updated": len(updated_keys),
            "removed": len(removed_keys),
            "change_count": len(changes),
            "result_count": len(new_cells),
        },
        "receipt": new_receipt,
    }
