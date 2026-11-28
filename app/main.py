"""FastAPI routes for the check-in (检录) service.

OpenAPI documentation is served at ``/docs``.  All write/read operations below
are individually usable from that page; bulk entry accepts up to 8192
contestants in a single request.
"""

from __future__ import annotations

import os
import sqlite3
from contextlib import asynccontextmanager
from typing import Annotated, Iterator, Literal

from fastapi import Depends, FastAPI, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, field_validator

from . import core, db

Answer = Literal["A", "B", "C", "D"]


def get_conn(request: Request) -> Iterator[sqlite3.Connection]:
    """One SQLite connection per request."""
    conn = db.connect(request.app.state.db_path)
    try:
        yield conn
    finally:
        conn.close()


Conn = Annotated[sqlite3.Connection, Depends(get_conn)]


# ---------------------------------------------------------------------------
# Request / response models
# ---------------------------------------------------------------------------


class ContestantIn(BaseModel):
    regno: int = Field(..., ge=core.REGNO_MIN, le=core.REGNO_MAX)
    answer1: Answer
    answer2: Answer
    answer3: Answer
    rest_score: int = Field(..., ge=0, le=core.REST_MAX)

    @field_validator("rest_score", mode="before")
    @classmethod
    def _integral_score(cls, value: object) -> object:
        # JSON may deliver 12.0; accept it only if it is integral.
        if isinstance(value, float):
            if not value.is_integer():
                raise ValueError("rest_score must be an integer")
            return int(value)
        return value


class BulkIn(BaseModel):
    contestants: list[ContestantIn] = Field(..., min_length=1, max_length=core.REGNO_MAX)


class BulkOut(BaseModel):
    inserted: int
    updated: int
    unchanged: int
    total_in_batch: int


class SettingsIn(BaseModel):
    answer1: Answer | None = None
    answer2: Answer | None = None
    answer3: Answer | None = None
    seats: int | None = Field(None, ge=0, le=core.MAX_SEATS)

    def is_empty(self) -> bool:
        return (
            self.answer1 is None
            and self.answer2 is None
            and self.answer3 is None
            and self.seats is None
        )


class SettingsOut(BaseModel):
    answer1: Answer
    answer2: Answer
    answer3: Answer
    seats: int
    checked_in_count: int
    remaining_seats: int


class EligibilityOut(BaseModel):
    regno: int
    checked_in: bool
    qualified: bool
    rank: int | None
    total: int
    question_score: int
    rest_score: int
    seats: int
    checked_in_count: int
    remaining_seats: int
    seat_no: int | None
    rank_at_checkin: int | None
    total_at_checkin: int | None
    checked_in_at: str | None
    standard_answers: tuple[str, str, str]
    counters_read: int
    reason: str


class CheckinOut(BaseModel):
    regno: int
    already_checked_in: bool
    seat_no: int
    rank_at_checkin: int
    total_at_checkin: int
    checked_in_at: str
    seats: int
    checked_in_count: int
    remaining_seats: int
    counters_read: int


class HealthOut(BaseModel):
    status: str
    seats: int
    checked_in_count: int
    remaining_seats: int


# ---------------------------------------------------------------------------
# App factory
# ---------------------------------------------------------------------------


def create_app(db_path: str | None = None) -> FastAPI:
    resolved = db.resolve_db_path(db_path)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        db.init_db(resolved)
        conn = db.connect(resolved)
        try:
            app.state.reconcile = core.reconcile_state(conn)
        finally:
            conn.close()
        yield

    app = FastAPI(
        title="考试复赛检录服务",
        description=(
            "初赛答案勘误后，为复赛选手办理资格查询与检录。"
            "批量录入最多 8192 人；勘误只改一行设置，不改读写任何选手或检录记录。"
        ),
        version="1.0.0",
        lifespan=lifespan,
    )

    app.state.db_path = resolved

    @app.exception_handler(core.ServiceError)
    async def service_error_handler(_request: Request, exc: core.ServiceError):
        return JSONResponse(status_code=exc.status_code, content={"detail": exc.message})

    # -- settings ---------------------------------------------------------

    @app.get(
        "/settings",
        response_model=SettingsOut,
        tags=["赛务设置"],
        summary="读取赛务设置",
    )
    def read_settings(conn: Conn) -> SettingsOut:
        s = core.read_settings(conn)  # type: ignore[arg-type]
        return SettingsOut(
            answer1=s.answer1,
            answer2=s.answer2,
            answer3=s.answer3,
            seats=s.seats,
            checked_in_count=s.checked_in_count,
            remaining_seats=s.remaining_seats,
        )

    @app.put(
        "/settings",
        response_model=SettingsOut,
        tags=["赛务设置"],
        summary="勘误标准答案 / 调整席位数",
        description=(
            "只需提供要改的字段。勘误仅更新一行设置，不读取也不写入任何选手"
            "或检录记录；已检录者的席位不受影响。"
        ),
    )
    def update_settings(payload: SettingsIn, conn: Conn) -> SettingsOut:
        if payload.is_empty():
            raise core.ServiceError(422, "no settings supplied")
        s = core.correct_settings(
            conn,  # type: ignore[arg-type]
            payload.answer1,
            payload.answer2,
            payload.answer3,
            payload.seats,
        )
        return SettingsOut(
            answer1=s.answer1,
            answer2=s.answer2,
            answer3=s.answer3,
            seats=s.seats,
            checked_in_count=s.checked_in_count,
            remaining_seats=s.remaining_seats,
        )

    # -- bulk entry -------------------------------------------------------

    @app.post(
        "/contestants/bulk",
        response_model=BulkOut,
        tags=["成绩录入"],
        summary="一次录入最多 8192 名选手成绩",
        description=(
            "单次请求最多 8192 条；整批原子提交，任一条冲突则整批不生效。"
            "重复提交完全相同的数据视为幂等重试。已检录者的成绩不可被覆盖。"
        ),
    )
    def bulk_entry(
        payload: BulkIn,
        conn: Conn,
        replace_existing: Annotated[
            bool,
            Query(description="覆盖未检录者的已有成绩（已检录者永远不可覆盖）"),
        ] = False,
    ) -> BulkOut:
        records = [
            core.ContestantInput(
                regno=c.regno,
                answer1=c.answer1,
                answer2=c.answer2,
                answer3=c.answer3,
                rest_score=c.rest_score,
            )
            for c in payload.contestants
        ]
        result = core.ingest_contestants(conn, records, replace_existing)  # type: ignore[arg-type]
        return BulkOut(
            inserted=result.inserted,
            updated=result.updated,
            unchanged=result.unchanged,
            total_in_batch=result.total_in_batch,
        )

    # -- eligibility / check-in -------------------------------------------

    @app.get(
        "/contestants/{regno}/eligibility",
        response_model=EligibilityOut,
        tags=["资格与检录"],
        summary="按报名号查询复赛资格",
        description=(
            "依据最新标准答案计算总分，在未检录者中按总分降序、报名号升序排名；"
            "排名在剩余席位数以内即有资格。只读赛务设置、本人记录和人数汇总，"
            "返回本次实际读取的计数项数（counters_read）。"
        ),
    )
    def get_eligibility(regno: int, conn: Conn) -> EligibilityOut:
        result = core.check_eligibility(conn, regno)  # type: ignore[arg-type]
        return EligibilityOut(**result.__dict__)

    @app.post(
        "/contestants/{regno}/checkin",
        response_model=CheckinOut,
        tags=["资格与检录"],
        summary="按报名号办理检录",
        description=(
            "以入账瞬间的资格为准占用一个剩余席位。已检录者重试返回原席位，"
            "不会多占席。未达资格返回 409，原有数据与占席记录保持不变。"
        ),
    )
    def do_checkin(regno: int, conn: Conn) -> CheckinOut:
        result = core.check_in(conn, regno)  # type: ignore[arg-type]
        return CheckinOut(**result.__dict__)

    # -- ops --------------------------------------------------------------

    @app.get(
        "/health", response_model=HealthOut, tags=["运维"], summary="健康检查"
    )
    def health(conn: Conn) -> HealthOut:
        s = core.read_settings(conn)  # type: ignore[arg-type]
        return HealthOut(
            status="ok",
            seats=s.seats,
            checked_in_count=s.checked_in_count,
            remaining_seats=s.remaining_seats,
        )

    return app


app = create_app(os.environ.get("DB_PATH"))
