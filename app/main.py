"""云台交班核对 API。

操作流（均可在 /docs 的 Swagger UI 里走通）：
1. POST /api/sessions            录入累计角上下限 + 交班方位；
2. POST /api/sessions/{id}/records        逐次登记停下方位与转角估计范围；
3. PUT  /api/sessions/{id}/records/{seq} 更正旧记录（整串重新复核）；
4. GET  /api/sessions/{id}       查看当前可能累计角与顺/逆安全余量。

任何写入都在一个 ``BEGIN IMMEDIATE`` 的 SQLite 写事务内完成：先按"本次入账时
读到的整本台账 + 本次修改"构造入账后的整串并完整重放复核，无解则回滚并返回 409
指出最早对不上的那笔，本次修改不落库；通过才写入，并直接用同一事务里读回的
入账后台账组装成功回包（整本记录、候选累计角、顺/逆余量都属于本次入账）。
因此两人接连更正同一笔时，先入账的请求不会再拿到后一次更正的结果；提交后
SQLite 短暂不可读也不会把已生效的更正报成 500。等写锁超时未能入账时返回 503
并明确提示可重试。
"""
from __future__ import annotations

import sqlite3
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.openapi.docs import get_swagger_ui_html
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

from . import db, solver
from .schemas import RecordIn, RecordOut, SessionCreate, SessionState, SessionSummary

STATIC_DIR = Path(__file__).resolve().parent / "static"


@asynccontextmanager
async def lifespan(_: FastAPI):
    db.init_db()
    yield


app = FastAPI(
    title="有线云台交班核对 API",
    description=(
        "数显只给方位（累计角 mod 360 的非负余数）。录入累计角上下限与交班方位后，"
        "逐笔登记停下方位和本次转角估计范围（顺转为正、逆转为负，整数度）。"
        "服务端按整串记录推算当前所有可能累计角，并给出对所有可能都不越限的"
        "顺转/逆转最大余量。更正旧记录与追加新读数都在 SQLite 写事务内按"
        "“本次实际入账时的整串台账”重新复核，无解时返回 409 并指出最早对不上的那笔"
        "且本次修改不入账；并发更正各自回包对应各自的入账结果；等锁超时返回 503 "
        "并提示可重试。"
    ),
    version="1.1.0",
    lifespan=lifespan,
    # /docs 改为使用本地 vendored 的 Swagger UI 资源（见下方路由），
    # 这样 Docker 环境里浏览器无需访问 CDN 也能打开 /docs。
    docs_url=None,
    redoc_url=None,
)

app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


@app.get("/docs", include_in_schema=False)
def custom_docs() -> Any:
    return get_swagger_ui_html(
        openapi_url="/openapi.json",
        title="有线云台交班核对 API · Swagger UI",
        swagger_js_url="/static/swagger-ui/swagger-ui-bundle.js",
        swagger_css_url="/static/swagger-ui/swagger-ui.css",
        swagger_favicon_url="/static/swagger-ui/favicon-32x32.png",
    )


@app.get("/", include_in_schema=False)
def root() -> RedirectResponse:
    return RedirectResponse(url="/docs")


def _lock_retry_detail(stage: str) -> dict[str, Any]:
    stage_text = {
        "acquire": "入账前等待写锁",
        "commit": "提交入账",
        "read": "读取台账",
    }.get(stage, "访问台账")
    return {
        "error": "database_lock_timeout",
        "message": (
            f"台账正被其他更正或登记占用，SQLite 锁等待超时（{stage_text}阶段），"
            "本次操作未能完成，台账保持原样；请稍后重试。"
        ),
        "retryable": True,
        "stage": stage,
    }


@app.exception_handler(db.LedgerLockError)
async def _ledger_lock_handler(_: Request, exc: db.LedgerLockError) -> JSONResponse:
    return JSONResponse(status_code=503, content={"detail": _lock_retry_detail(exc.stage)})


@app.exception_handler(sqlite3.OperationalError)
async def _sqlite_operational_handler(
    _: Request, exc: sqlite3.OperationalError
) -> JSONResponse:
    # 只读路径（GET 等短连接）遇到锁占用时，同样给出可重试的明确提示，而不是裸 500。
    if db.is_lock_error(exc):
        return JSONResponse(
            status_code=503,
            content={"detail": _lock_retry_detail("read")},
        )
    return JSONResponse(
        status_code=500,
        content={"detail": {"error": "database_error", "message": str(exc)}},
    )


def _record_out(row: Any) -> RecordOut:
    return RecordOut(
        seq=row["seq"],
        heading=row["heading"],
        delta_min=row["delta_min"],
        delta_max=row["delta_max"],
        updated_at=row["updated_at"],
    )


def _build_state(session_row: Any, record_rows: list[Any]) -> SessionState:
    records = [
        solver.Record(r["heading"], r["delta_min"], r["delta_max"]) for r in record_rows
    ]
    ev = solver.evaluate(
        session_row["lower_limit"],
        session_row["upper_limit"],
        session_row["handover_heading"],
        records,
    )
    # 能落库的串都经过完整复核，这里不应出现冲突。
    if ev.first_conflict_seq is not None:
        raise HTTPException(
            status_code=500,
            detail={"error": "internal_inconsistency", "earliest_failing_seq": ev.first_conflict_seq},
        )
    possible = ev.current
    clockwise, counterclockwise = solver.safe_margins(
        possible, session_row["lower_limit"], session_row["upper_limit"]
    )
    return SessionState(
        session_id=session_row["id"],
        lower_limit=session_row["lower_limit"],
        upper_limit=session_row["upper_limit"],
        handover_heading=session_row["handover_heading"],
        records=[_record_out(r) for r in record_rows],
        possible_cumulative_angles=possible,
        possible_count=len(possible),
        max_clockwise=clockwise,
        max_counterclockwise=counterclockwise,
    )


def _get_session_or_404(session_id: int) -> Any:
    row = db.get_session(session_id)
    if row is None:
        raise HTTPException(status_code=404, detail=f"台账 {session_id} 不存在")
    return row


def _conflict(ev: solver.Evaluation, failing_seq: int, failing: RecordOut) -> HTTPException:
    return HTTPException(
        status_code=409,
        detail={
            "error": "no_solution",
            "message": (
                f"第 {failing_seq} 笔记录与此前整串记录矛盾，整串无解；"
                "本次修改未入账，台账保持原样。"
            ),
            "earliest_failing_seq": failing_seq,
            "failing_record": failing.model_dump(),
            "possible_cumulative_angles_before": ev.states[failing_seq - 1],
        },
    )


@app.post("/api/sessions", response_model=SessionState, status_code=201, tags=["台账"])
def create_session(payload: SessionCreate) -> SessionState:
    """录入累计角上下限和交班方位，建立一本核对台账。"""
    initial = solver.initial_possible(
        payload.lower_limit, payload.upper_limit, payload.handover_heading
    )
    if not initial:
        raise HTTPException(
            status_code=422,
            detail={
                "error": "handover_inconsistent",
                "message": (
                    f"交班方位 {payload.handover_heading} 在上下限 "
                    f"[{payload.lower_limit}, {payload.upper_limit}] 内没有任何同余累计角，"
                    "请核对上下限或交班方位。"
                ),
            },
        )
    # 建账也走写事务：插入与回包所用台账来自同一事务视图，提交后不再重读。
    with db.write_transaction() as conn:
        session_id = db.create_session_conn(
            conn, payload.lower_limit, payload.upper_limit, payload.handover_heading
        )
        session_row = db.fetch_session(conn, session_id)
        return _build_state(session_row, [])


@app.get("/api/sessions", response_model=list[SessionSummary], tags=["台账"])
def list_sessions() -> list[SessionSummary]:
    """列出所有台账。"""
    return [
        SessionSummary(
            session_id=r["id"],
            lower_limit=r["lower_limit"],
            upper_limit=r["upper_limit"],
            handover_heading=r["handover_heading"],
            record_count=r["record_count"],
        )
        for r in db.list_sessions()
    ]


@app.get("/api/sessions/{session_id}", response_model=SessionState, tags=["台账"])
def get_session(session_id: int) -> SessionState:
    """查看台账：整串记录、当前可能累计角、顺/逆最大余量。"""
    session_row = _get_session_or_404(session_id)
    return _build_state(session_row, db.list_records(session_id))


@app.post(
    "/api/sessions/{session_id}/records",
    response_model=SessionState,
    status_code=201,
    tags=["记录"],
    responses={
        404: {"description": "台账不存在"},
        409: {
            "description": "入账后整串无解：detail.earliest_failing_seq 指出最早对不上的笔，"
            "本次登记已回滚、不入账",
        },
        503: {
            "description": "等待 SQLite 写锁超时或提交时锁冲突：本次登记未能入账，"
            "detail.error=database_lock_timeout 且 detail.retryable=true，可稍后重试",
        },
    },
)
def append_record(session_id: int, payload: RecordIn) -> SessionState:
    """逐次登记一笔：停下方位 + 本次转角估计范围。

    在写事务内读取当前台账、把新读数接到整串末尾完整复核；若无解则回滚并返回
    409 和最早对不上的笔号，且本笔不写入。通过后插入并直接用事务内读回的
    入账后台账组装回包。
    """
    with db.write_transaction() as conn:
        session_row = db.fetch_session(conn, session_id)
        if session_row is None:
            raise HTTPException(status_code=404, detail=f"台账 {session_id} 不存在")

        existing = db.fetch_records(conn, session_id)
        next_seq = len(existing) + 1

        candidate_records = [
            solver.Record(r["heading"], r["delta_min"], r["delta_max"]) for r in existing
        ] + [solver.Record(payload.heading, payload.delta_min, payload.delta_max)]
        ev = solver.evaluate(
            session_row["lower_limit"],
            session_row["upper_limit"],
            session_row["handover_heading"],
            candidate_records,
        )
        if ev.first_conflict_seq is not None:
            failing = RecordOut(
                seq=ev.first_conflict_seq,
                heading=payload.heading,
                delta_min=payload.delta_min,
                delta_max=payload.delta_max,
            )
            raise _conflict(ev, ev.first_conflict_seq, failing)

        db.insert_record_conn(
            conn, session_id, next_seq, payload.heading, payload.delta_min, payload.delta_max
        )
        booked_rows = db.fetch_records(conn, session_id)
        # 回包对应本次入账后的整本台账；事务正常退出时提交。
        return _build_state(session_row, booked_rows)


@app.put(
    "/api/sessions/{session_id}/records/{seq}",
    response_model=SessionState,
    tags=["记录"],
    responses={
        404: {"description": "台账或第 seq 笔记录不存在"},
        409: {
            "description": "更正后整串无解：detail.earliest_failing_seq 指出最早对不上的笔"
            "（可能是被更正笔本身或其后的某笔），本次更正已回滚，原记录与其他已入账记录保留",
        },
        503: {
            "description": "等待 SQLite 写锁超时（入账前）或提交时锁冲突：本次更正未能入账，"
            "detail.error=database_lock_timeout、detail.stage=acquire|commit、"
            "detail.retryable=true，提示可重试",
        },
    },
)
def correct_record(session_id: int, seq: int, payload: RecordIn) -> SessionState:
    """更正第 seq 笔旧记录。

    在写事务内按"实际入账时的台账"读取整串，把第 seq 笔替换为本次更正值后
    从头复核（含该笔之后的所有读数）：任一笔记不上就回滚并返回 409，指出最早
    对不上的那笔，原记录保持不变。通过才更新，并在同一事务内读回入账后的整本
    台账组装成功回包——回包里的记录、候选累计角与顺/逆余量都属于本次更正；
    并发的另一次更正无论谁先回包，都不会串到本请求的结果。
    """
    with db.write_transaction() as conn:
        session_row = db.fetch_session(conn, session_id)
        if session_row is None:
            raise HTTPException(status_code=404, detail=f"台账 {session_id} 不存在")
        target = db.fetch_record(conn, session_id, seq)
        if target is None:
            raise HTTPException(status_code=404, detail=f"第 {seq} 笔记录不存在")

        rows = db.fetch_records(conn, session_id)
        candidate_records: list[solver.Record] = []
        for r in rows:
            if r["seq"] == seq:
                candidate_records.append(
                    solver.Record(payload.heading, payload.delta_min, payload.delta_max)
                )
            else:
                candidate_records.append(
                    solver.Record(r["heading"], r["delta_min"], r["delta_max"])
                )

        ev = solver.evaluate(
            session_row["lower_limit"],
            session_row["upper_limit"],
            session_row["handover_heading"],
            candidate_records,
        )
        if ev.first_conflict_seq is not None:
            failing_seq = ev.first_conflict_seq
            if failing_seq == seq:
                failing = RecordOut(
                    seq=seq,
                    heading=payload.heading,
                    delta_min=payload.delta_min,
                    delta_max=payload.delta_max,
                )
            else:
                fr = rows[failing_seq - 1]
                failing = _record_out(fr)
            # 抛出后 write_transaction 回滚；本次更正不写入，已入账的其他记录保留。
            raise _conflict(ev, failing_seq, failing)

        updated = db.update_record_conn(
            conn, session_id, seq, payload.heading, payload.delta_min, payload.delta_max
        )
        if not updated:  # 理论上前面已确认该行存在
            raise HTTPException(status_code=404, detail=f"第 {seq} 笔记录不存在")

        booked_rows = db.fetch_records(conn, session_id)
        # 关键：成功回包用的是本次事务写入后读回的台账，不做提交后的另连接重读。
        return _build_state(session_row, booked_rows)
