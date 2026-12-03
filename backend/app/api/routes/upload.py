"""File upload — authenticated; files are stored under incoming/<user_id>/."""
import re
import uuid
from pathlib import Path

from fastapi import APIRouter, Depends, File, HTTPException, UploadFile

from app.api.deps import current_user_id
from app.config import settings
from app.models.schemas import UploadResponse
from app.models.state import FileType
from app.parsers.csv_parser import detect_file_type
from app.services.workspace_service import workspace_service

router = APIRouter()

ALLOWED_EXTENSIONS = {
    ".csv", ".xlsx", ".xls", ".xlsm",
    ".pdf",
    ".png", ".jpg", ".jpeg", ".tiff", ".tif", ".webp", ".bmp",
    ".docx",
    ".txt",
}
_CHUNK = 1024 * 1024


def _safe_filename(name: str) -> str:
    base = Path(name).name  # drop any client-supplied directories
    base = re.sub(r"[^\w.\- ]+", "_", base).strip(" .") or "file"
    return base[:120]


@router.post("/", response_model=UploadResponse)
async def upload_file(file: UploadFile = File(...), user_id: str = Depends(current_user_id)):
    if not file.filename:
        raise HTTPException(400, "No filename provided")

    ext = Path(file.filename).suffix.lower()
    if ext not in ALLOWED_EXTENSIONS:
        raise HTTPException(
            400, f"Unsupported file type: {ext}. Allowed: {', '.join(sorted(ALLOWED_EXTENSIONS))}")

    # Read in chunks so an oversized upload is rejected without buffering it all.
    content = bytearray()
    while chunk := await file.read(_CHUNK):
        content.extend(chunk)
        if len(content) > settings.max_file_size_bytes:
            raise HTTPException(413, f"File too large. Max size: {settings.max_file_size_mb}MB")
    if not content:
        raise HTTPException(400, "The file is empty")

    file_id = str(uuid.uuid4())
    original = _safe_filename(file.filename)
    dest = workspace_service.user_dir("incoming", user_id) / f"{file_id}_{original}"
    dest.write_bytes(bytes(content))

    try:
        file_type = FileType(detect_file_type(dest))
    except ValueError:
        file_type = FileType.UNKNOWN

    return UploadResponse(
        session_id=file_id,
        file_name=original,
        file_type=file_type,
        file_path=str(dest),  # sent back with the chat message; validated server-side
        message="File uploaded. Now tell me what to do with it.",
    )
