import os
import re
import sqlite3
import hashlib
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Optional

from fastapi import FastAPI, UploadFile, File, Form, Request, HTTPException
from fastapi.responses import RedirectResponse, FileResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from PIL import Image

# ---------- Paths (anchored to this file, not your current working directory) ----------
BASE_DIR = Path(__file__).resolve().parent

TEMPLATES_DIR = BASE_DIR / "templates"
STATIC_DIR = BASE_DIR / "static"

# Default storage to ./data (works on Windows without Docker)
MEDIA_ROOT = Path(os.environ.get("MEDIA_ROOT", str(BASE_DIR / "data"))).resolve()
UPLOADS_DIR = MEDIA_ROOT / "uploads"
THUMBS_DIR = MEDIA_ROOT / "thumbs"
DB_PATH = MEDIA_ROOT / "media.db"

MAX_BYTES = int(os.environ.get("MAX_BYTES", str(3 * 1024 * 1024 * 1024)))  # per file


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def secure_filename(name: str) -> str:
    name = (name or "").strip().replace("\x00", "")
    name = re.sub(r"[^\w.\- ]+", "_", name, flags=re.UNICODE)
    name = re.sub(r"\s+", "_", name)
    return name[:180] if name else "file"


def init_storage() -> None:
    MEDIA_ROOT.mkdir(parents=True, exist_ok=True)
    UPLOADS_DIR.mkdir(parents=True, exist_ok=True)
    THUMBS_DIR.mkdir(parents=True, exist_ok=True)

    with sqlite3.connect(DB_PATH, timeout=30) as con:
        con.execute(
            """
            CREATE TABLE IF NOT EXISTS media (
              id TEXT PRIMARY KEY,
              original_name TEXT NOT NULL,
              stored_path TEXT NOT NULL,
              content_type TEXT,
              size_bytes INTEGER NOT NULL,
              sha256 TEXT NOT NULL,
              created_at TEXT NOT NULL
            )
            """
        )
        con.execute("CREATE INDEX IF NOT EXISTS idx_media_created_at ON media(created_at)")
        con.commit()


def db_rows(limit: int = 60) -> List[dict]:
    with sqlite3.connect(DB_PATH, timeout=30) as con:
        con.row_factory = sqlite3.Row
        rows = con.execute(
            "SELECT * FROM media ORDER BY created_at DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [dict(r) for r in rows]


def db_get(media_id: str) -> Optional[dict]:
    with sqlite3.connect(DB_PATH, timeout=30) as con:
        con.row_factory = sqlite3.Row
        row = con.execute("SELECT * FROM media WHERE id = ?", (media_id,)).fetchone()
        return dict(row) if row else None


def db_insert(row: dict) -> None:
    with sqlite3.connect(DB_PATH, timeout=30) as con:
        con.execute(
            """
            INSERT INTO media (id, original_name, stored_path, content_type, size_bytes, sha256, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                row["id"],
                row["original_name"],
                row["stored_path"],
                row.get("content_type"),
                row["size_bytes"],
                row["sha256"],
                row["created_at"],
            ),
        )
        con.commit()


def is_image(content_type: Optional[str], filename: str) -> bool:
    if content_type and content_type.startswith("image/"):
        return True
    ext = Path(filename).suffix.lower()
    return ext in {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".gif", ".tiff", ".heic"}


def is_video(content_type: Optional[str], filename: str) -> bool:
    if content_type and content_type.startswith("video/"):
        return True
    ext = Path(filename).suffix.lower()
    return ext in {".mp4", ".mov", ".m4v", ".webm", ".mkv"}


def try_make_thumb(media_id: str, src_path: Path) -> None:
    thumb_path = THUMBS_DIR / f"{media_id}.jpg"
    if thumb_path.exists():
        return

    try:
        with Image.open(src_path) as im:
            im = im.convert("RGB")
            im.thumbnail((512, 512))
            im.save(thumb_path, format="JPEG", quality=85, optimize=True)
    except Exception:
        return


@asynccontextmanager
async def lifespan(app: FastAPI):
    # runs on startup
    init_storage()
    yield
    # shutdown: nothing needed


# ---------- Create ONE app ----------
app = FastAPI(title="Media Vault", lifespan=lifespan)

# Templates + static (mounted on the same app instance)
templates = Jinja2Templates(directory=str(TEMPLATES_DIR))
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


@app.get("/", response_class=HTMLResponse)
def index(request: Request):
    items = db_rows(limit=80)
    for it in items:
        it["is_image"] = is_image(it.get("content_type"), it["original_name"])
        it["is_video"] = is_video(it.get("content_type"), it["original_name"])
    return templates.TemplateResponse("index.html", {"request": request, "items": items})


@app.post("/upload")
async def upload(files: List[UploadFile] = File(...), note: str = Form(default="")):
    if not files:
        raise HTTPException(status_code=400, detail="No files uploaded.")

    today = datetime.now().strftime("%Y/%m/%d")
    day_dir = UPLOADS_DIR / today
    day_dir.mkdir(parents=True, exist_ok=True)

    for up in files:
        media_id = uuid.uuid4().hex
        original = up.filename or "file"
        safe = secure_filename(original)
        stored = day_dir / f"{media_id}_{safe}"

        sha = hashlib.sha256()
        size = 0

        try:
            with stored.open("wb") as out:
                while True:
                    chunk = await up.read(1024 * 1024)  # 1MB
                    if not chunk:
                        break
                    size += len(chunk)
                    if size > MAX_BYTES:
                        out.close()
                        stored.unlink(missing_ok=True)
                        raise HTTPException(
                            status_code=413,
                            detail=f"File too large: {original} (max {MAX_BYTES} bytes)",
                        )
                    sha.update(chunk)
                    out.write(chunk)
        finally:
            await up.close()

        row = {
            "id": media_id,
            "original_name": original,
            "stored_path": str(stored.relative_to(MEDIA_ROOT)),
            "content_type": up.content_type,
            "size_bytes": size,
            "sha256": sha.hexdigest(),
            "created_at": utc_now_iso(),
        }
        db_insert(row)

        if is_image(up.content_type, original):
            try_make_thumb(media_id, stored)

    return RedirectResponse(url="/", status_code=303)


@app.get("/m/{media_id}")
def get_media(media_id: str):
    row = db_get(media_id)
    if not row:
        raise HTTPException(status_code=404, detail="Not found")

    path = MEDIA_ROOT / row["stored_path"]
    if not path.exists():
        raise HTTPException(status_code=404, detail="File missing on disk")

    return FileResponse(
        path,
        media_type=row.get("content_type") or "application/octet-stream",
        filename=row["original_name"],
    )


@app.get("/t/{media_id}")
def get_thumb(media_id: str):
    thumb = THUMBS_DIR / f"{media_id}.jpg"
    if not thumb.exists():
        raise HTTPException(status_code=404, detail="No thumbnail")
    return FileResponse(thumb, media_type="image/jpeg")
