import os
import sqlite3
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal
from uuid import UUID

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field

from .checks import check_artifact_size

data_dir = Path(os.environ.get("DATA_DIR", "data/analyze"))
database = data_dir / "reports.sqlite3"


class AnalysisRequest(BaseModel):
    submission_id: UUID
    assignment_id: str
    size_bytes: int = Field(ge=0)


class Report(AnalysisRequest):
    status: Literal["passed", "failed"]
    success: bool
    message: str
    checked_at: datetime


def connect() -> sqlite3.Connection:
    connection = sqlite3.connect(database)
    connection.row_factory = sqlite3.Row
    return connection


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    data_dir.mkdir(parents=True, exist_ok=True)
    with closing(connect()) as connection, connection:
        connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS reports (
                submission_id TEXT PRIMARY KEY,
                assignment_id TEXT NOT NULL,
                size_bytes INTEGER NOT NULL,
                status TEXT NOT NULL,
                success INTEGER NOT NULL,
                message TEXT NOT NULL,
                checked_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS reports_by_assignment
                ON reports (assignment_id, checked_at);
            """
        )
    yield


app = FastAPI(title="VyshBuild Analyze", lifespan=lifespan)


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.post("/reports", status_code=201)
def create_report(request: AnalysisRequest) -> Report:
    result = check_artifact_size(request.size_bytes)
    submission_id = str(request.submission_id)
    with closing(connect()) as connection, connection:
        connection.execute(
            """
            INSERT INTO reports
                (submission_id, assignment_id, size_bytes, status, success, message, checked_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(submission_id) DO NOTHING
            """,
            (
                submission_id,
                request.assignment_id,
                result["size_bytes"],
                result["status"],
                result["success"],
                result["message"],
                datetime.now(timezone.utc).isoformat(),
            ),
        )
        row = connection.execute(
            "SELECT * FROM reports WHERE submission_id = ?", (submission_id,)
        ).fetchone()
        if row["assignment_id"] != request.assignment_id or row["size_bytes"] != request.size_bytes:
            raise HTTPException(
                status_code=409, detail="Для этой сдачи уже сохранён отчёт с другими данными."
            )
    return Report.model_validate(dict(row))


@app.get("/reports/{submission_id}")
def get_report(submission_id: UUID) -> Report:
    with closing(connect()) as connection:
        row = connection.execute(
            "SELECT * FROM reports WHERE submission_id = ?", (str(submission_id),)
        ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="Отчёт не найден.")
    return Report.model_validate(dict(row))


@app.get("/assignments/{assignment_id}/reports")
def list_reports(assignment_id: str) -> list[Report]:
    with closing(connect()) as connection:
        rows = connection.execute(
            """
            SELECT * FROM reports
            WHERE assignment_id = ?
            ORDER BY checked_at, submission_id
            """,
            (assignment_id,),
        ).fetchall()
    return [Report.model_validate(dict(row)) for row in rows]
