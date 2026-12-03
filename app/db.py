"""SQLite 持久层：已发布日档版本、日当前指针、格点值、取数回执。

设计要点
--------
- archives 是不可变版本表：同一 UTC 日每次成功上传生成 version_no 递增的一行；
- day_heads 只保存“当前发布版本”指针，发布在同一事务内切换；
  解析失败/事务回滚都不会动 day_heads，因此失败继续供旧版；
- cells 按 (version_id, lat, lon) 主键聚簇，lon 一律存归一化后的 [0,360)，
  concentration 为 NULL 表示该格在 CSV 中显式缺测（不进入“实测格”结果）；
- receipts 钉住船端当时实领的那份版本与窗口，即使该日之后换版，
  旧回执做增量时的基准仍是回执里的 version_id。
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
    version_id        INTEGER NOT NULL REFERENCES archives(id),
    date              TEXT NOT NULL,
    lat_min           INTEGER NOT NULL,
    lat_max           INTEGER NOT NULL,
    west              INTEGER NOT NULL,
    span              INTEGER NOT NULL CHECK (span BETWEEN 1 AND 360),
    west_norm         INTEGER NOT NULL CHECK (west_norm BETWEEN 0 AND 359),
    result_count      INTEGER NOT NULL,
    snapshot_sha256   TEXT NOT NULL,
    created_at        TEXT NOT NULL,
    base_receipt      TEXT
);

CREATE INDEX IF NOT EXISTS idx_archives_date ON archives(date, version_no DESC);
CREATE INDEX IF NOT EXISTS idx_receipts_version ON receipts(version_id);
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


def init_db(path: str | None = None) -> str:
    path = path or db_path()
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = connect(path)
    try:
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
