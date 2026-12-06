import json
import os
from datetime import datetime
from http.client import HTTPException as HTTPClientError
from typing import Literal, TypeVar
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
from uuid import UUID

from fastapi import HTTPException
from pydantic import BaseModel, Field, TypeAdapter, ValidationError

STORE = "Store"
ANALYZE = "Analyze"
SERVICE_URLS = {
    STORE: os.environ.get("STORE_URL", "http://store:8000"),
    ANALYZE: os.environ.get("ANALYZE_URL", "http://analyze:8000"),
}
SERVICE_TIMEOUT_SECONDS = 3
T = TypeVar("T")


class ArtifactReceipt(BaseModel):
    artifact_id: UUID
    size_bytes: int = Field(ge=0)


class BuildReport(BaseModel):
    submission_id: UUID
    assignment_id: str
    size_bytes: int = Field(ge=0)
    status: Literal["passed", "failed"]
    success: bool
    message: str
    checked_at: datetime


def call_service(
    service: str,
    path: str,
    *,
    method: str = "GET",
    content: bytes | None = None,
    payload: dict[str, str | int] | None = None,
    allow_missing: bool = False,
) -> bytes | None:
    headers = {"Accept": "application/json"}
    if payload is not None:
        content = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    elif content is not None:
        headers["Content-Type"] = "application/octet-stream"

    request = Request(SERVICE_URLS[service].rstrip("/") + path, data=content, method=method, headers=headers)
    try:
        with urlopen(request, timeout=SERVICE_TIMEOUT_SECONDS) as response:
            return response.read()
    except HTTPError as exc:
        exc.close()
        if exc.code == 404 and allow_missing:
            return None
        raise HTTPException(status_code=502, detail=f"{service} вернул HTTP {exc.code}.") from exc
    except (OSError, HTTPClientError) as exc:
        reason = exc.reason if isinstance(exc, URLError) else exc
        if isinstance(reason, TimeoutError):
            raise HTTPException(status_code=504, detail=f"{service} не ответил за 3 секунды.") from exc
        raise HTTPException(status_code=503, detail=f"{service} недоступен.") from exc


def decode(service: str, model: type[T], raw: bytes | None) -> T:
    if raw is not None:
        try:
            return TypeAdapter(model).validate_json(raw)
        except ValidationError as exc:
            raise HTTPException(status_code=502, detail=f"{service} вернул некорректный ответ.") from exc
    raise HTTPException(status_code=502, detail=f"{service} вернул пустой ответ.")
