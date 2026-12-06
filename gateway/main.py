import os
import sqlite3
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import quote
from uuid import UUID, uuid4

from fastapi import FastAPI, File, Form, HTTPException, Response, UploadFile
from fastapi import Path as PathParam
from pydantic import BaseModel

from .services import ANALYZE, STORE, ArtifactReceipt, BuildReport, call_service, decode

MAX_FILE_SIZE = 10 * 1024 * 1024
ASSIGNMENT_PATTERN = r"^\w[\w.-]*$"
data_dir = Path(os.environ.get("DATA_DIR", "data/gateway"))
database = data_dir / "submissions.sqlite3"

SubmissionStatus = Literal["receiving", "stored", "store_error", "analysis_error", "ready"]


class Submission(BaseModel):
    submission_id: UUID
    student: str
    assignment_id: str
    filename: str
    submitted_at: datetime
    status: SubmissionStatus


class SubmissionWithReport(BaseModel):
    submission: Submission
    report: BuildReport | None


class AssignmentReports(BaseModel):
    assignment_id: str
    total: int
    passed: int
    failed: int
    without_report: int
    submissions: list[SubmissionWithReport]


@contextmanager
def connect() -> Iterator[sqlite3.Connection]:
    with closing(sqlite3.connect(database)) as connection, connection:
        connection.row_factory = sqlite3.Row
        yield connection


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    data_dir.mkdir(parents=True, exist_ok=True)
    with connect() as connection:
        connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS submissions (
                submission_id TEXT PRIMARY KEY,
                student TEXT NOT NULL,
                assignment_id TEXT NOT NULL,
                filename TEXT NOT NULL,
                submitted_at TEXT NOT NULL,
                status TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS submissions_by_assignment
                ON submissions (assignment_id, submitted_at);
            """
        )
    yield


app = FastAPI(title="ВышBuild", version="1.0", lifespan=lifespan)


def save_submission(submission: Submission) -> None:
    with connect() as connection:
        connection.execute(
            """
            INSERT INTO submissions
                (submission_id, student, assignment_id, filename, submitted_at, status)
            VALUES (:submission_id, :student, :assignment_id, :filename, :submitted_at, :status)
            """,
            submission.model_dump(mode="json"),
        )


def set_status(submission: Submission, status: SubmissionStatus) -> None:
    with connect() as connection:
        connection.execute(
            "UPDATE submissions SET status = ? WHERE submission_id = ?",
            (status, str(submission.submission_id)),
        )
    submission.status = status


def get_submission(submission_id: UUID) -> Submission:
    with connect() as connection:
        row = connection.execute(
            "SELECT * FROM submissions WHERE submission_id = ?", (str(submission_id),)
        ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="Сдача не найдена.")
    return Submission.model_validate(dict(row))


def missing_report(submission: Submission) -> HTTPException:
    return HTTPException(
        status_code=409,
        detail={
            "message": "Для сдачи пока нет отчёта. Если произошёл сбой, можно отправить файл заново.",
            "submission_id": str(submission.submission_id),
            "status": submission.status,
        },
    )


def upload_failure(submission: Submission, exc: HTTPException) -> HTTPException:
    return HTTPException(
        status_code=exc.status_code,
        detail={
            "message": exc.detail,
            "submission_id": str(submission.submission_id),
            "status": submission.status,
        },
    )


@app.get("/health", tags=["Состояние"])
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.post(
    "/submissions",
    status_code=201,
    tags=["Сдачи"],
    summary="Загрузить файл и сразу получить отчёт",
    responses={
        413: {"description": "Размер файла превышает 10 МиБ"},
        502: {"description": "Ошибка ответа внутреннего сервиса"},
        503: {"description": "Внутренний сервис недоступен"},
        504: {"description": "Внутренний сервис не ответил вовремя"},
    },
)
def submit(
    student: Annotated[str, Form(min_length=1, max_length=120, description="Студент")],
    assignment_id: Annotated[
        str, Form(max_length=80, pattern=ASSIGNMENT_PATTERN, description="Код задания, например ДЗ-3")
    ],
    file: Annotated[UploadFile, File(description="Файл с исходниками, до 10 МиБ")],
) -> SubmissionWithReport:
    student = student.strip()
    if not student:
        raise HTTPException(status_code=422, detail="Укажи имя студента.")

    content = file.file.read(MAX_FILE_SIZE + 1)
    if len(content) > MAX_FILE_SIZE:
        raise HTTPException(status_code=413, detail="Максимальный размер файла — 10 МиБ.")
    filename = (file.filename or "").replace("\\", "/").rsplit("/", 1)[-1].strip()
    submission = Submission(
        submission_id=uuid4(),
        student=student,
        assignment_id=assignment_id,
        filename=filename[:255] or "submission.bin",
        submitted_at=datetime.now(timezone.utc),
        status="receiving",
    )
    save_submission(submission)

    try:
        stored = decode(
            STORE,
            ArtifactReceipt,
            call_service(STORE, f"/artifacts/{submission.submission_id}", method="PUT", content=content),
        )
        if stored.artifact_id != submission.submission_id or stored.size_bytes != len(content):
            raise HTTPException(status_code=502, detail="Store вернул неверные данные артефакта.")
    except HTTPException as exc:
        set_status(submission, "store_error")
        raise upload_failure(submission, exc) from exc

    set_status(submission, "stored")
    try:
        report = decode(
            ANALYZE,
            BuildReport,
            call_service(
                ANALYZE,
                "/reports",
                method="POST",
                payload={
                    "submission_id": str(submission.submission_id),
                    "assignment_id": submission.assignment_id,
                    "size_bytes": stored.size_bytes,
                },
            ),
        )
        if (
            report.submission_id != submission.submission_id
            or report.assignment_id != assignment_id
            or report.size_bytes != stored.size_bytes
        ):
            raise HTTPException(status_code=502, detail="Analyze вернул неверные данные отчёта.")
    except HTTPException as exc:
        set_status(submission, "analysis_error")
        raise upload_failure(submission, exc) from exc

    set_status(submission, "ready")
    return SubmissionWithReport(submission=submission, report=report)


@app.get(
    "/submissions/{submission_id}/report",
    tags=["Отчёты"],
    summary="Получить отчёт по одной сдаче",
    responses={
        404: {"description": "Сдача не найдена"},
        409: {"description": "Отчёта по сдаче пока нет"},
        503: {"description": "Analyze недоступен"},
    },
)
def submission_report(submission_id: UUID) -> SubmissionWithReport:
    submission = get_submission(submission_id)
    if submission.status in ("receiving", "store_error"):
        raise missing_report(submission)

    raw = call_service(ANALYZE, f"/reports/{submission_id}", allow_missing=True)
    if raw is None:
        raise missing_report(submission)

    report = decode(ANALYZE, BuildReport, raw)
    submission.status = "ready"
    return SubmissionWithReport(submission=submission, report=report)


@app.get(
    "/assignments/{assignment_id}/reports",
    tags=["Отчёты"],
    summary="Получить все сдачи и сводку по одному заданию",
    responses={503: {"description": "Analyze недоступен"}},
)
def assignment_reports(
    assignment_id: Annotated[str, PathParam(max_length=80, pattern=ASSIGNMENT_PATTERN)],
) -> AssignmentReports:
    with connect() as connection:
        rows = connection.execute(
            """
            SELECT * FROM submissions WHERE assignment_id = ?
            ORDER BY submitted_at, submission_id
            """,
            (assignment_id,),
        ).fetchall()

    submissions = [Submission.model_validate(dict(row)) for row in rows]
    reports = {}
    if submissions:
        raw = call_service(ANALYZE, f"/assignments/{quote(assignment_id, safe='')}/reports")
        reports = {report.submission_id: report for report in decode(ANALYZE, list[BuildReport], raw)}

    items = []
    passed = failed = 0
    for submission in submissions:
        report = reports.get(submission.submission_id)
        if report is not None:
            submission.status = "ready"
            if report.success:
                passed += 1
            else:
                failed += 1
        items.append(SubmissionWithReport(submission=submission, report=report))

    return AssignmentReports(
        assignment_id=assignment_id,
        total=len(items),
        passed=passed,
        failed=failed,
        without_report=len(items) - passed - failed,
        submissions=items,
    )


@app.get(
    "/submissions/{submission_id}/artifact",
    tags=["Сдачи"],
    summary="Скачать исходный файл сдачи",
    response_class=Response,
    responses={
        200: {"content": {"application/octet-stream": {}}},
        404: {"description": "Сдача или файл не найдены"},
        503: {"description": "Store недоступен"},
    },
)
def download_artifact(submission_id: UUID) -> Response:
    submission = get_submission(submission_id)
    content = call_service(STORE, f"/artifacts/{submission_id}", allow_missing=True)
    if content is None:
        raise HTTPException(status_code=404, detail="Файл сдачи не найден.")

    filename = quote(submission.filename, safe="")
    return Response(
        content,
        media_type="application/octet-stream",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{filename}"},
    )
