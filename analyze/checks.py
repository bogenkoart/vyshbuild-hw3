from typing import Literal, TypedDict


class CheckResult(TypedDict):
    status: Literal["passed", "failed"]
    success: bool
    size_bytes: int
    message: str


def check_artifact_size(size_bytes: int) -> CheckResult:
    if size_bytes < 0:
        raise ValueError("File size cannot be negative")

    if size_bytes == 0:
        return {
            "status": "failed",
            "success": False,
            "size_bytes": 0,
            "message": "Файл пустой.",
        }

    return {
        "status": "passed",
        "success": True,
        "size_bytes": size_bytes,
        "message": "Файл не пустой.",
    }
