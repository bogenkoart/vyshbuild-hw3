import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Annotated
from uuid import UUID

from fastapi import Body, FastAPI, HTTPException, Response
from fastapi.responses import FileResponse

data_dir = Path(os.environ.get("DATA_DIR", "data/store"))


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    data_dir.mkdir(parents=True, exist_ok=True)
    yield


app = FastAPI(title="VyshBuild Store", lifespan=lifespan)


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.put("/artifacts/{artifact_id}", status_code=201)
def store_artifact(
    artifact_id: UUID,
    content: Annotated[bytes, Body(media_type="application/octet-stream")] = b"",
) -> dict[str, UUID | int]:
    # The temporary file lives on the same volume so rename is atomic.
    with NamedTemporaryFile(dir=data_dir, delete=False) as temporary:
        temporary_path = Path(temporary.name)
        try:
            temporary.write(content)
            temporary.close()
            temporary_path.replace(data_dir / str(artifact_id))
        finally:
            temporary_path.unlink(missing_ok=True)

    return {"artifact_id": artifact_id, "size_bytes": len(content)}


@app.get("/artifacts/{artifact_id}", response_class=FileResponse)
def read_artifact(artifact_id: UUID) -> Response:
    path = data_dir / str(artifact_id)
    if not path.is_file():
        raise HTTPException(status_code=404, detail="Артефакт не найден.")
    return FileResponse(path, media_type="application/octet-stream")
