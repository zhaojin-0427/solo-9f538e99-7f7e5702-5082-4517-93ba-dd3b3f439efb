"""并发更正与 SQLite 锁超时的回归测试。

覆盖本次修复的三个关键点：
1. 多人交错更正同一笔读数：每个成功回包都必须等于"该请求本次入账"的台账，
   且回包内整本记录/候选累计角/顺逆余量自洽（旧实现会串到后一次更正的结果）。
2. 等锁超时（入账前抢不到写锁 / 提交时锁冲突）返回 503、error=
   database_lock_timeout、retryable=true，并明确提示可重试；事务回滚、台账不变，
   锁释放后重试可以成功。
3. 更正提交后即使"另开连接重读台账"失败，成功回包仍由事务内读回的入账台账生成
   （旧实现此时会把已生效更正报成 500）。
"""
from __future__ import annotations

import sqlite3
import threading

import pytest
from fastapi.testclient import TestClient

from app import db, solver
from app.main import app

# 五个彼此可区分、且在既定两笔链条上全部自洽的 seq=1 更正值
# （它们推出的当前可能角恰好相同，但回包里的记录三元组各不相同）。
GOOD_CORRECTIONS = [
    {"heading": 170, "delta_min": 90, "delta_max": 130},
    {"heading": 160, "delta_min": 100, "delta_max": 130},
    {"heading": 165, "delta_min": 95, "delta_max": 125},
    {"heading": 175, "delta_min": 85, "delta_max": 135},
    {"heading": 180, "delta_min": 80, "delta_max": 140},
]

SEED_RECORDS = [
    {"heading": 160, "delta_min": 100, "delta_max": 130},
    {"heading": 60, "delta_min": -120, "delta_max": -100},
]


def _seed_chain(client: TestClient) -> int:
    r = client.post(
        "/api/sessions",
        json={"lower_limit": -900, "upper_limit": 900, "handover_heading": 45},
    )
    assert r.status_code == 201, r.text
    sid = r.json()["session_id"]
    for payload in SEED_RECORDS:
        r = client.post(f"/api/sessions/{sid}/records", json=payload)
        assert r.status_code == 201, r.text
    return sid


def _assert_state_self_consistent(body: dict) -> None:
    records = [
        solver.Record(r["heading"], r["delta_min"], r["delta_max"])
        for r in body["records"]
    ]
    ev = solver.evaluate(
        body["lower_limit"], body["upper_limit"], body["handover_heading"], records
    )
    assert ev.first_conflict_seq is None
    assert ev.current == body["possible_cumulative_angles"]
    cw, ccw = solver.safe_margins(
        ev.current, body["lower_limit"], body["upper_limit"]
    )
    assert (cw, ccw) == (body["max_clockwise"], body["max_counterclockwise"])


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "concurrency.db"))
    monkeypatch.setenv("DB_LOCK_TIMEOUT", "10")
    with TestClient(app) as c:
        yield c


@pytest.fixture()
def lock_client(tmp_path, monkeypatch):
    """短等锁超时（0.4s）的客户端，并已播好两笔链条。"""
    db_file = tmp_path / "lock_contention.db"
    monkeypatch.setenv("DATABASE_PATH", str(db_file))
    monkeypatch.setenv("DB_LOCK_TIMEOUT", "0.4")
    with TestClient(app) as c:
        sid = _seed_chain(c)
        yield c, db_file, sid


def test_interleaved_same_seq_corrections_each_reply_is_own_booking(client):
    sid = _seed_chain(client)
    results: dict[int, tuple[dict, int, dict | str]] = {}
    barrier = threading.Barrier(4)

    def worker(idx: int) -> None:
        payload = GOOD_CORRECTIONS[idx % len(GOOD_CORRECTIONS)]
        barrier.wait()  # 四个线程同时发出，最大化交错
        r = client.put(f"/api/sessions/{sid}/records/1", json=payload)
        body = r.json() if r.status_code == 200 else r.text
        results[idx] = (payload, r.status_code, body)

    for _round in range(30):
        results.clear()
        threads = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert len(results) == 4

        for idx, (payload, code, body) in results.items():
            assert code == 200, f"worker {idx} failed: {body}"
            rec0 = body["records"][0]
            # 回包第 1 笔必须是本请求发出的更正值，而不是别人后入账的结果
            assert (rec0["heading"], rec0["delta_min"], rec0["delta_max"]) == (
                payload["heading"],
                payload["delta_min"],
                payload["delta_max"],
            ), f"回包串号: sent={payload} got={rec0}"
            # 每次成功回包都带本次入账的整本台账、候选累计角与顺逆余量且自洽
            assert len(body["records"]) == 2
            _assert_state_self_consistent(body)

    final = client.get(f"/api/sessions/{sid}").json()
    assert [r["seq"] for r in final["records"]] == [1, 2]
    assert final["records"][0]["heading"] in {p["heading"] for p in GOOD_CORRECTIONS}
    _assert_state_self_consistent(final)


def test_concurrent_identical_appends_all_book_with_unique_seqs(client):
    sid = _seed_chain(client)
    # 种子两笔之后所有可能累计角的方位都是 60；零转角、方位 60 的追加对该串恒自洽，
    # 10 个并发追加内容完全相同，互不构成冲突。
    payload = {"heading": 60, "delta_min": 0, "delta_max": 0}
    results: list[tuple[int, dict]] = []
    barrier = threading.Barrier(10)
    lock = threading.Lock()

    def worker() -> None:
        barrier.wait()
        r = client.post(f"/api/sessions/{sid}/records", json=payload)
        with lock:
            results.append((r.status_code, r.json() if r.status_code == 201 else r.text))

    threads = [threading.Thread(target=worker) for _ in range(10)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert len(results) == 10
    for code, body in results:
        assert code == 201, body
        seqs = [r["seq"] for r in body["records"]]
        # 每个回包都是它自己入账那一刻的台账：seq 连续且末笔序号等于笔数
        assert seqs == list(range(1, len(seqs) + 1))
        assert body["records"][-1]["heading"] == 60
        _assert_state_self_consistent(body)

    got = client.get(f"/api/sessions/{sid}").json()
    assert [r["seq"] for r in got["records"]] == [1, 2, *range(3, 13)]
    assert len(got["records"]) == 12
    assert all(r["heading"] == 60 for r in got["records"][2:])


def test_lock_timeout_before_booking_returns_retryable_503_and_keeps_old(lock_client):
    client, db_file, sid = lock_client
    holder = sqlite3.connect(str(db_file), timeout=0)
    try:
        # 另一个连接持有写锁（RESERVED）不释放：API 在 BEGIN IMMEDIATE 处等锁超时
        holder.execute("BEGIN IMMEDIATE")

        r = client.put(
            f"/api/sessions/{sid}/records/1",
            json={"heading": 170, "delta_min": 90, "delta_max": 130},
        )
        assert r.status_code == 503, r.text
        detail = r.json()["detail"]
        assert detail["error"] == "database_lock_timeout"
        assert detail["retryable"] is True
        assert detail["stage"] == "acquire"
        assert "重试" in detail["message"]

        # 未能入账：第 1 笔仍是原值
        got = client.get(f"/api/sessions/{sid}").json()
        r1 = got["records"][0]
        assert (r1["heading"], r1["delta_min"], r1["delta_max"]) == (160, 100, 130)
    finally:
        holder.rollback()
        holder.close()

    # 锁释放后同一更正重试成功（503 确实可重试）
    r = client.put(
        f"/api/sessions/{sid}/records/1",
        json={"heading": 170, "delta_min": 90, "delta_max": 130},
    )
    assert r.status_code == 200, r.text
    assert r.json()["records"][0]["heading"] == 170


def test_lock_timeout_at_commit_returns_retryable_503_and_rolls_back(lock_client):
    client, db_file, sid = lock_client
    holder = sqlite3.connect(str(db_file), timeout=5)
    try:
        # 持有者开一个读事务并保持 SHARED 锁：API 能拿到 RESERVED 并写完，
        # 但提交升级 EXCLUSIVE 时被挡住，busy 超时后提交失败、事务回滚。
        holder.execute("BEGIN")
        holder.execute("SELECT id FROM sessions").fetchall()

        r = client.put(
            f"/api/sessions/{sid}/records/1",
            json={"heading": 170, "delta_min": 90, "delta_max": 130},
        )
        assert r.status_code == 503, r.text
        detail = r.json()["detail"]
        assert detail["error"] == "database_lock_timeout"
        assert detail["retryable"] is True
        assert detail["stage"] == "commit"
        assert "重试" in detail["message"]

        got = client.get(f"/api/sessions/{sid}").json()
        r1 = got["records"][0]
        assert (r1["heading"], r1["delta_min"], r1["delta_max"]) == (160, 100, 130), (
            "提交超时后更正必须回滚，台账保持原样"
        )
    finally:
        holder.rollback()
        holder.close()

    # 读锁释放后重试成功
    r = client.put(
        f"/api/sessions/{sid}/records/1",
        json={"heading": 170, "delta_min": 90, "delta_max": 130},
    )
    assert r.status_code == 200, r.text
    assert r.json()["records"][0]["heading"] == 170


def test_correction_reply_not_built_from_post_commit_reread(tmp_path, monkeypatch):
    """模拟"提交后 SQLite 一时读不了"：把独立的台账重读函数改成抛锁错误。

    修复后的更正回包在写事务内读回台账，不再调用提交后的另连接重读，
    因此更正仍返回 200 且回包就是本次更正值（旧实现此处为 500 且更正已生效）。
    """
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "postread.db"))
    with TestClient(app) as client:
        sid = _seed_chain(client)
        with monkeypatch.context() as mp:
            def _raise_locked(_session_id: int):
                raise sqlite3.OperationalError("database is locked")

            mp.setattr(db, "list_records", _raise_locked)
            r = client.put(
                f"/api/sessions/{sid}/records/1",
                json={"heading": 170, "delta_min": 90, "delta_max": 130},
            )
        assert r.status_code == 200, r.text
        body = r.json()
        r1 = body["records"][0]
        assert (r1["heading"], r1["delta_min"], r1["delta_max"]) == (170, 90, 130)
        _assert_state_self_consistent(body)

    # 补丁撤销后台账可正常查账，更正确已持久化
    with TestClient(app) as client2:
        got = client2.get(f"/api/sessions/{sid}").json()
        assert got["records"][0]["heading"] == 170
        assert got["records"][0]["delta_min"] == 90
