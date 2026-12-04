"""SQLite 连接与 schema。

数据库路径由环境变量 ``CUTTING_DB`` 决定：容器内默认 ``/data/cutting.db``
（Compose 命名卷挂在 /data，Dockerfile 也设了该环境变量）；非 root 直接运行时
回退到当前工作目录的 ``data/cutting.db``。本地自测可用临时路径覆盖。
裁单、卷头位置、疵段、缺片、交回回报全部落库，进程/容器重启后状态可继续使用。
"""

from __future__ import annotations

import os
import sqlite3
from collections.abc import Iterator
from pathlib import Path

DEFAULT_DB_PATH = "/data/cutting.db"
LOCAL_FALLBACK_DB_PATH = os.path.join("data", "cutting.db")


def _default_db_path() -> str:
    """容器内（root 且 /data 可用）用 /data/cutting.db；

    非容器/非 root 直接运行时回退到当前工作目录下的 data/cutting.db，
    避免对根目录 /data 无写权限导致启动失败。
    """
    try:
        if os.geteuid() == 0 or (os.path.exists("/data") and os.access("/data", os.W_OK)):
            return DEFAULT_DB_PATH
    except AttributeError:  # pragma: no cover - 非 POSIX
        pass
    return LOCAL_FALLBACK_DB_PATH


def db_path() -> str:
    return os.environ.get("CUTTING_DB") or _default_db_path()

SCHEMA = """
PRAGMA journal_mode=WAL;

CREATE TABLE IF NOT EXISTS roll (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    code         TEXT NOT NULL UNIQUE,
    length_mm    INTEGER NOT NULL CHECK (length_mm > 0),
    period_mm    INTEGER NOT NULL CHECK (period_mm > 0),
    head_mm      INTEGER NOT NULL DEFAULT 0 CHECK (head_mm >= 0 AND head_mm <= length_mm),
    created_at   TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
);

CREATE TABLE IF NOT EXISTS defect (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    roll_id     INTEGER NOT NULL REFERENCES roll(id) ON DELETE CASCADE,
    start_mm    INTEGER NOT NULL CHECK (start_mm >= 0),
    end_mm      INTEGER NOT NULL CHECK (end_mm > start_mm),
    note        TEXT,
    created_at  TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
);
CREATE INDEX IF NOT EXISTS idx_defect_roll ON defect(roll_id);
-- 交回报按实裁跨度查疵：(roll_id, start_mm) 范围扫描，避免无关疵段全表加载。
-- IF NOT EXISTS 对升级前的既有数据卷同样安全，容器重启时自动补建。
CREATE INDEX IF NOT EXISTS idx_defect_roll_span ON defect(roll_id, start_mm);

CREATE TABLE IF NOT EXISTS patch (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    roll_id           INTEGER NOT NULL REFERENCES roll(id) ON DELETE CASCADE,
    code              TEXT NOT NULL,
    input_seq         INTEGER NOT NULL,
    length_mm         INTEGER NOT NULL CHECK (length_mm > 0),
    phase_mm          INTEGER NOT NULL CHECK (phase_mm >= 0),
    status            TEXT NOT NULL DEFAULT 'pending'
                      CHECK (status IN ('pending', 'done')),
    done_line_id      INTEGER,
    done_at           TEXT,
    created_at        TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
    UNIQUE (roll_id, code)
);
CREATE INDEX IF NOT EXISTS idx_patch_roll_status ON patch(roll_id, status);

CREATE TABLE IF NOT EXISTS cutting_order (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    order_no       TEXT NOT NULL UNIQUE,
    roll_id        INTEGER NOT NULL REFERENCES roll(id) ON DELETE CASCADE,
    status         TEXT NOT NULL DEFAULT 'open'
                   CHECK (status IN ('open', 'returned')),
    plan_head_mm   INTEGER NOT NULL,
    created_at     TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
    returned_at    TEXT,
    last_report_id INTEGER
);
CREATE INDEX IF NOT EXISTS idx_order_roll_status ON cutting_order(roll_id, status);

CREATE TABLE IF NOT EXISTS order_line (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id         INTEGER NOT NULL REFERENCES cutting_order(id) ON DELETE CASCADE,
    seq              INTEGER NOT NULL,           -- 依序裁切序号（按裁切位置升序）
    patch_id         INTEGER NOT NULL REFERENCES patch(id),
    patch_code       TEXT NOT NULL,
    length_mm        INTEGER NOT NULL,
    phase_mm         INTEGER NOT NULL,
    cut_start_mm     INTEGER NOT NULL,
    cut_end_mm       INTEGER NOT NULL,
    reported         INTEGER NOT NULL DEFAULT 0,
    cut_status       TEXT NOT NULL DEFAULT 'planned'
                     CHECK (cut_status IN ('planned', 'cut_ok', 'spoiled')),
    spoil_defect_id  INTEGER REFERENCES defect(id),
    UNIQUE (order_id, seq),
    UNIQUE (order_id, patch_id)
);
CREATE INDEX IF NOT EXISTS idx_line_order ON order_line(order_id);
CREATE INDEX IF NOT EXISTS idx_line_patch ON order_line(patch_id);

CREATE TABLE IF NOT EXISTS cut_report (
    id                    INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id              INTEGER NOT NULL UNIQUE REFERENCES cutting_order(id) ON DELETE CASCADE,
    idempotency_key       TEXT UNIQUE,
    cut_count             INTEGER NOT NULL CHECK (cut_count >= 0),
    payload_fingerprint   TEXT NOT NULL,
    response_json         TEXT NOT NULL,
    note                  TEXT,
    created_at            TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
);

CREATE TABLE IF NOT EXISTS event (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    roll_id     INTEGER NOT NULL REFERENCES roll(id) ON DELETE CASCADE,
    kind        TEXT NOT NULL,
    detail_json TEXT NOT NULL DEFAULT '{}',
    created_at  TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
);
CREATE INDEX IF NOT EXISTS idx_event_roll ON event(roll_id, id);
"""


def connect(path: str | os.PathLike[str] | None = None) -> sqlite3.Connection:
    conn = sqlite3.connect(
        str(path) if path is not None else db_path(),
        timeout=30,
        check_same_thread=False,
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 30000")
    return conn


def init_db(path: str | os.PathLike[str] | None = None) -> None:
    target = Path(path) if path is not None else Path(db_path())
    if target.parent and str(target.parent) != ".":
        target.parent.mkdir(parents=True, exist_ok=True)
    conn = connect(target)
    try:
        conn.executescript(SCHEMA)
        conn.commit()
    finally:
        conn.close()


def get_conn() -> Iterator[sqlite3.Connection]:
    """FastAPI 依赖：请求结束统一提交，异常回滚。"""
    conn = connect()
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
