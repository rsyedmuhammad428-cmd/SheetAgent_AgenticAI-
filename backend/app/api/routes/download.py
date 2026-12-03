"""Download generated Excel files — authenticated, owner-only (excels/<user_id>/)."""
import re

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import FileResponse

from app.api.deps import current_user_id
from app.services.workspace_service import workspace_service
from app.utils.logger import get_logger

logger = get_logger(__name__)
router = APIRouter()

_SAFE_NAME = re.compile(r"^[\w\-. ]+\.xlsx$")


@router.get("/excel/{filename}")
async def download_excel(filename: str, user_id: str = Depends(current_user_id)):
    if not _SAFE_NAME.match(filename) or ".." in filename:
        raise HTTPException(400, "Invalid filename")

    user_dir = workspace_service.user_dir("excels", user_id)
    file_path = (user_dir / filename).resolve()
    if not workspace_service.is_inside(file_path, user_dir):
        raise HTTPException(403, "Access denied")
    if not file_path.is_file():
        raise HTTPException(404, "File not found")

    logger.info("file_download", filename=filename)
    return FileResponse(
        path=str(file_path),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        filename=filename,
    )


@router.get("/list")
async def list_downloads(user_id: str = Depends(current_user_id)):
    """The current user's Excel files, newest first."""
    user_dir = workspace_service.user_dir("excels", user_id)
    files = []
    for f in sorted(user_dir.glob("*.xlsx"), key=lambda x: x.stat().st_mtime, reverse=True):
        stat = f.stat()
        files.append({
            "filename": f.name,
            "size_kb": round(stat.st_size / 1024, 1),
            "modified": stat.st_mtime,
            "download_url": f"/api/download/excel/{f.name}",
        })
    return {"files": files}
