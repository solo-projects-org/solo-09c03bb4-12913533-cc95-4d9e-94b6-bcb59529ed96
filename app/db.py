"""SQLite 持久层：已发布日档版本、日当前指针、格点值、取数回执、移交包。

设计要点
--------
- archives 是不可变版本表：同一 UTC 日每次成功上传生成 version_no 递增的一行；
- day_heads 只保存“当前发布版本”指针，发布在同一事务内切换；
  解析失败/事务回滚都不会动 day_heads，因此失败继续供旧版；
- cells 按 (version_id, lat, lon) 主键聚簇，lon 一律存归一化后的 [0,360)，
  concentration 为 NULL 表示该格在 CSV 中显式缺测（不进入“实测格”结果）；
- receipts 钉住船端当时实领的那份版本与窗口，即使该日之后换版，
  旧回执做增量时的基准仍是回执里的 version_id。
- 移交（handover）只导入回执与“当时实领格”快照，**不发布旧站日档**：
  移交回执 origin='handover'、version_id 为 NULL（不引用本站 archives），
  其实领格整包存入 receipt_cells，增量基准从该表重算；
  新站后续用原回执续取时签发的新回执仍是 origin='local'，正常钉住新站日档。
"""
from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

DEFAULT_DB_PATH = str(Path("data") / "ice.db")

SCHEMA = """
CREATE TABLE IF NOT EXISTS archives (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    date             TEXT NOT NULL CHECK (date GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'),
    version_no       INTEGER NOT NULL CHECK (version_no >= 1),
    created_at       TEXT NOT NULL,
    source_filename  TEXT,
    content_sha256   TEXT NOT NULL,
    raw_row_count    INTEGER NOT NULL DEFAULT 0,
    cell_count       INTEGER NOT NULL DEFAULT 0,
    measured_count   INTEGER NOT NULL DEFAULT 0,
    missing_count    INTEGER NOT NULL DEFAULT 0,
    UNIQUE (date, version_no)
);

CREATE TABLE IF NOT EXISTS day_heads (
    date                 TEXT PRIMARY KEY
                         CHECK (date GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'),
    current_version_id    INTEGER NOT NULL REFERENCES archives(id)
);

CREATE TABLE IF NOT EXISTS cells (
    version_id      INTEGER NOT NULL REFERENCES archives(id) ON DELETE CASCADE,
    lat             INTEGER NOT NULL CHECK (lat BETWEEN -90 AND 90),
    lon             INTEGER NOT NULL CHECK (lon BETWEEN 0 AND 359),
    concentration   INTEGER,
    PRIMARY KEY (version_id, lat, lon)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS receipts (
    receipt           TEXT PRIMARY KEY,
    version_id        INTEGER REFERENCES archives(id),
    version_no        INTEGER,
    date              TEXT NOT NULL,
    lat_min           INTEGER NOT NULL,
    lat_max           INTEGER NOT NULL,
    west              INTEGER NOT NULL,
    span              INTEGER NOT NULL CHECK (span BETWEEN 1 AND 360),
    west_norm         INTEGER NOT NULL CHECK (west_norm BETWEEN 0 AND 359),
    result_count      INTEGER NOT NULL,
    snapshot_sha256   TEXT NOT NULL,
    created_at        TEXT NOT NULL,
    base_receipt      TEXT,
    origin            TEXT NOT NULL DEFAULT 'local' CHECK (origin IN ('local', 'handover')),
    source_station    TEXT,
    package_id        TEXT
);

-- 移交回执携带的“上次实领格”完整快照（与 receipts 一对一，按格点聚簇）。
-- 本地回执不写本表：其基准仍从 receipts.version_id 指向的不可变 archives/cells 重算。
CREATE TABLE IF NOT EXISTS receipt_cells (
    receipt         TEXT NOT NULL REFERENCES receipts(receipt) ON DELETE CASCADE,
    lat             INTEGER NOT NULL CHECK (lat BETWEEN -90 AND 90),
    lon             INTEGER NOT NULL CHECK (lon BETWEEN 0 AND 359),
    concentration   INTEGER NOT NULL,
    PRIMARY KEY (receipt, lat, lon)
) WITHOUT ROWID;

-- 每次成功的移交整包导入追加一条审计记录（失败回滚，不留记录）。
CREATE TABLE IF NOT EXISTS handover_imports (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    package_id       TEXT,
    package_format   TEXT,
    source_station   TEXT,
    receipt_count    INTEGER NOT NULL DEFAULT 0,
    imported_count   INTEGER NOT NULL DEFAULT 0,
    reused_count     INTEGER NOT NULL DEFAULT 0,
    payload_sha256   TEXT,
    imported_at      TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_archives_date ON archives(date, version_no DESC);
CREATE INDEX IF NOT EXISTS idx_receipts_version ON receipts(version_id);
CREATE INDEX IF NOT EXISTS idx_receipts_origin ON receipts(origin);
CREATE INDEX IF NOT EXISTS idx_handover_imports_at ON handover_imports(imported_at);
"""


def db_path() -> str:
    return os.environ.get("DB_PATH", DEFAULT_DB_PATH)


def connect(path: str | None = None) -> sqlite3.Connection:
    conn = sqlite3.connect(path or db_path(), timeout=30.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 30000")
    conn.execute("PRAGMA journal_mode = WAL")
    return conn


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}


def _migrate_legacy_receipts(conn: sqlite3.Connection) -> None:
    """把 1.0 版 receipts（version_id NOT NULL、无移交列）重建为新结构并回填。

    做法：先把旧表改名 receipts_legacy（此时尚无表引用 receipts），
    再执行 SCHEMA 建出新 receipts / receipt_cells，最后搬数据并删旧表。
    整个过程在 init_db 的同一连接内完成；任何失败都会让启动报错，不会静默丢数据。
    """
    if "receipts" not in _table_names(conn):
        return
    cols = _table_columns(conn, "receipts")
    if "origin" in cols:
        return  # 已是新结构

    conn.execute("DROP INDEX IF EXISTS idx_receipts_version")
    conn.execute("ALTER TABLE receipts RENAME TO receipts_legacy")
    conn.commit()

    conn.executescript(SCHEMA)

    conn.execute(
        """
        INSERT INTO receipts
            (receipt, version_id, version_no, date, lat_min, lat_max, west, span,
             west_norm, result_count, snapshot_sha256, created_at, base_receipt,
             origin, source_station, package_id)
        SELECT
            r.receipt, r.version_id,
            (SELECT a.version_no FROM archives a WHERE a.id = r.version_id),
            r.date, r.lat_min, r.lat_max, r.west, r.span, r.west_norm,
            r.result_count, r.snapshot_sha256, r.created_at, r.base_receipt,
            'local', NULL, NULL
        FROM receipts_legacy r
        """
    )
    conn.execute("DROP TABLE receipts_legacy")
    conn.commit()


def _table_names(conn: sqlite3.Connection) -> set[str]:
    return {
        r["name"]
        for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        )
    }


def init_db(path: str | None = None) -> str:
    path = path or db_path()
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = connect(path)
    try:
        # 旧库先做结构迁移（需要在 SCHEMA 建 receipt_cells 之前改名旧 receipts）。
        _migrate_legacy_receipts(conn)
        conn.executescript(SCHEMA)
        conn.commit()
    finally:
        conn.close()
    return path


@contextmanager
def session(path: str | None = None) -> Iterator[sqlite3.Connection]:
    """请求级连接：正常退出提交，异常回滚并关闭。"""
    conn = connect(path)
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
