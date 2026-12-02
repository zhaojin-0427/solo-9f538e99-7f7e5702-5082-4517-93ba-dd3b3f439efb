"""SQLite 持久化层（标准库 sqlite3，每请求一个连接）。

数据库路径由环境变量 DATABASE_PATH 决定，默认 ./pantilt.db；
容器内挂载到 /data/pantilt.db 并用命名卷持久化（卷名 pantilt-data 不变）。

并发模型：所有写操作（建账、追加、更正）都在 ``write_transaction()`` 里完成——
进入时立即 ``BEGIN IMMEDIATE`` 抢到 SQLite 写锁，事务内"读当前台账 → 按入账后的
整串复核 → 写入 → 读回本次入账的行"，正常退出才提交。这样：

* 同一笔记录被两人接连更正时，后一个请求一定在前一个提交后才读到台账，
  每个成功回包反映的都是"本次请求实际入账时"的台账，不会串到另一次更正的结果；
* 回包所需的整本台账在提交前就从同一事务的连接里读好，提交后不再另开连接重读，
  因此"提交后 SQLite 一时读不了"不会把已生效的更正报成 500；
* 等写锁超过 ``DB_LOCK_TIMEOUT``（秒，默认 5）或提交时锁冲突，统一抛
  :class:`LedgerLockError`，由路由转成可重试的 503；该次事务回滚，不会半入账。
"""
from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from typing import Iterator, Optional

SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    lower_limit        INTEGER NOT NULL,
    upper_limit        INTEGER NOT NULL,
    handover_heading   INTEGER NOT NULL,
    created_at         TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

CREATE TABLE IF NOT EXISTS records (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id    INTEGER NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    seq           INTEGER NOT NULL,
    heading       INTEGER NOT NULL,
    delta_min     INTEGER NOT NULL,
    delta_max     INTEGER NOT NULL,
    created_at    TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    updated_at    TEXT,
    UNIQUE (session_id, seq)
);
"""

DEFAULT_LOCK_TIMEOUT_SECONDS = 5.0


class LedgerLockError(RuntimeError):
    """等待 SQLite 写锁超时（或提交时锁冲突），本次修改未能入账。

    stage 为 ``"acquire"``（BEGIN IMMEDIATE 等锁）或 ``"commit"``（提交升级锁时）。
    调用方应返回 503 并提示客户端稍后重试；事务已回滚，台账保持原样。
    """

    def __init__(self, stage: str, original: BaseException) -> None:
        self.stage = stage
        self.original = original
        super().__init__(f"SQLite write lock timeout at {stage}: {original}")


def db_path() -> str:
    return os.environ.get("DATABASE_PATH", "pantilt.db")


def lock_timeout_seconds() -> float:
    """等锁时长（秒），由 DB_LOCK_TIMEOUT 控制；非法值回退默认 5 秒，0 表示不等。"""
    raw = os.environ.get("DB_LOCK_TIMEOUT", str(DEFAULT_LOCK_TIMEOUT_SECONDS))
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return DEFAULT_LOCK_TIMEOUT_SECONDS
    return max(0.0, value)


def is_lock_error(exc: BaseException) -> bool:
    """判断 sqlite3 异常是否为锁占用/忙（SQLITE_BUSY / SQLITE_LOCKED）。"""
    if not isinstance(exc, sqlite3.DatabaseError):
        return False
    message = str(exc).lower()
    return (
        "database is locked" in message
        or "database table is locked" in message
        or "busy" in message
    )


def connect() -> sqlite3.Connection:
    path = db_path()
    if path != ":memory:":
        parent = os.path.dirname(os.path.abspath(path))
        os.makedirs(parent, exist_ok=True)
    timeout = lock_timeout_seconds()
    # timeout 同时设置 sqlite3 的 busy timeout；下面再显式 PRAGMA 一次，
    # 保证 BEGIN/COMMIT 各阶段的等锁时长都受 DB_LOCK_TIMEOUT 约束。
    conn = sqlite3.connect(path, timeout=timeout)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute(f"PRAGMA busy_timeout = {int(timeout * 1000)}")
    return conn


def init_db() -> None:
    with connect() as conn:
        conn.executescript(SCHEMA)


@contextmanager
def write_transaction() -> Iterator[sqlite3.Connection]:
    """串行化写事务上下文。

    进入即 ``BEGIN IMMEDIATE`` 拿写锁；yield 连接供路由在同一事务内完成
    读台账/复核/写入/读回；正常退出提交，任何异常回滚并关闭连接。
    锁等待超时或提交锁冲突转成 :class:`LedgerLockError`。
    """
    conn = connect()
    try:
        try:
            conn.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError as exc:
            conn.close()
            if is_lock_error(exc):
                raise LedgerLockError("acquire", exc) from exc
            raise

        try:
            yield conn
        except BaseException:
            try:
                conn.rollback()
            except sqlite3.Error:
                pass
            conn.close()
            raise

        try:
            conn.commit()
        except sqlite3.OperationalError as exc:
            try:
                conn.rollback()
            except sqlite3.Error:
                pass
            conn.close()
            if is_lock_error(exc):
                raise LedgerLockError("commit", exc) from exc
            raise
        conn.close()
    except LedgerLockError:
        raise
    except Exception:
        # 兜底：任何意外都确保连接关闭（未提交事务随连接关闭而回滚）。
        try:
            conn.close()
        except sqlite3.Error:
            pass
        raise


# ---- 只读查询（GET / 列表等短连接使用） ----

def get_session(session_id: int) -> Optional[sqlite3.Row]:
    with connect() as conn:
        return conn.execute(
            "SELECT * FROM sessions WHERE id = ?", (session_id,)
        ).fetchone()


def list_sessions() -> list[sqlite3.Row]:
    with connect() as conn:
        return conn.execute(
            """
            SELECT s.*, COUNT(r.id) AS record_count
            FROM sessions s
            LEFT JOIN records r ON r.session_id = s.id
            GROUP BY s.id
            ORDER BY s.id
            """
        ).fetchall()


def list_records(session_id: int) -> list[sqlite3.Row]:
    with connect() as conn:
        return conn.execute(
            "SELECT * FROM records WHERE session_id = ? ORDER BY seq",
            (session_id,),
        ).fetchall()


# ---- 事务内查询/写入（调用方持有 write_transaction 的连接） ----

def fetch_session(conn: sqlite3.Connection, session_id: int) -> Optional[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM sessions WHERE id = ?", (session_id,)
    ).fetchone()


def fetch_record(
    conn: sqlite3.Connection, session_id: int, seq: int
) -> Optional[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM records WHERE session_id = ? AND seq = ?",
        (session_id, seq),
    ).fetchone()


def fetch_records(conn: sqlite3.Connection, session_id: int) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM records WHERE session_id = ? ORDER BY seq",
        (session_id,),
    ).fetchall()


def create_session_conn(
    conn: sqlite3.Connection,
    lower_limit: int,
    upper_limit: int,
    handover_heading: int,
) -> int:
    cur = conn.execute(
        "INSERT INTO sessions (lower_limit, upper_limit, handover_heading) "
        "VALUES (?, ?, ?)",
        (lower_limit, upper_limit, handover_heading),
    )
    return int(cur.lastrowid)


def insert_record_conn(
    conn: sqlite3.Connection,
    session_id: int,
    seq: int,
    heading: int,
    delta_min: int,
    delta_max: int,
) -> None:
    conn.execute(
        "INSERT INTO records (session_id, seq, heading, delta_min, delta_max) "
        "VALUES (?, ?, ?, ?, ?)",
        (session_id, seq, heading, delta_min, delta_max),
    )


def update_record_conn(
    conn: sqlite3.Connection,
    session_id: int,
    seq: int,
    heading: int,
    delta_min: int,
    delta_max: int,
) -> bool:
    """更正一笔旧记录（同一事务内），返回是否真的更新到行。"""
    cur = conn.execute(
        "UPDATE records SET heading = ?, delta_min = ?, delta_max = ?, "
        "updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now') "
        "WHERE session_id = ? AND seq = ?",
        (heading, delta_min, delta_max, session_id, seq),
    )
    return cur.rowcount > 0
