"""Transcryber — a local audio transcription web app with user accounts."""

import hashlib
import logging
import secrets
from pathlib import Path

from fastapi import Depends, FastAPI, File, HTTPException, Query, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from starlette.middleware.sessions import SessionMiddleware

from . import config, jobs, ollama, storage, subtitles, telegram, users
from .auth import authenticate, current_user, require_admin
from .db import init_db
from .transcribe import get_model_info

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
)
logger = logging.getLogger("transcryber")

BASE_DIR = Path(__file__).resolve().parent

SECRET_KEY = config.SECRET_KEY
if not SECRET_KEY:
    SECRET_KEY = secrets.token_hex(32)
    logger.warning(
        "secret_key not set in config — generated a temporary one; all logins "
        "reset on restart. Set secret_key in config.yaml to keep sessions valid."
    )

app = FastAPI(title="Transcryber")
app.add_middleware(SessionMiddleware, secret_key=SECRET_KEY, same_site="lax")


@app.on_event("startup")
def _startup():
    init_db()
    users.import_config_users(config.USERS)
    users.ensure_admin(config.ADMIN)
    ollama.start_ensure_model()
    telegram.start()


# ---- Auth routes -------------------------------------------------------
@app.post("/api/login")
async def login(request: Request):
    body = await request.json()
    user = authenticate(body.get("username", ""), body.get("password", ""))
    if not user:
        raise HTTPException(status_code=401, detail="Invalid username or password")
    request.session["user_id"] = user["id"]
    logger.info("User '%s' logged in.", user["username"])
    return {"username": user["username"]}


@app.post("/api/logout")
async def logout(request: Request):
    request.session.clear()
    return {"ok": True}


@app.get("/api/me")
def me(user: dict = Depends(current_user)):
    return {"username": user["username"], "is_admin": user["is_admin"]}


@app.exception_handler(users.UserError)
def _user_error(_request: Request, exc: users.UserError):
    return JSONResponse(status_code=exc.status, content={"detail": str(exc)})


class PasswordChange(BaseModel):
    old_password: str
    new_password: str


@app.post("/api/me/password")
def change_password(body: PasswordChange, user: dict = Depends(current_user)):
    users.change_own_password(user["id"], body.old_password, body.new_password)
    return {"ok": True}


# ---- User manager (admins only) ----------------------------------------
class NewUser(BaseModel):
    username: str
    password: str
    telegram_id: str | int | None = None
    is_admin: bool = False


class UserChange(BaseModel):
    # Only the fields that are sent are changed.
    telegram_id: str | int | None = None
    password: str | None = None
    is_admin: bool | None = None


@app.get("/api/users")
def list_users(_admin: dict = Depends(require_admin)):
    return users.list_users()


@app.post("/api/users", status_code=201)
def create_user(body: NewUser, _admin: dict = Depends(require_admin)):
    return users.create_user(body.username, body.password, body.telegram_id, body.is_admin)


@app.patch("/api/users/{user_id}")
def update_user(user_id: int, body: UserChange, admin: dict = Depends(require_admin)):
    changes = body.model_dump(exclude_unset=True)
    return users.update_user(user_id, admin["id"], **changes)


@app.delete("/api/users/{user_id}")
def delete_user(user_id: int, admin: dict = Depends(require_admin)):
    return {"deleted": users.delete_user(user_id, admin["id"])}


# ---- Transcription routes (all owner-scoped) ---------------------------
@app.post("/api/transcribe")
async def create_transcription(
    file: UploadFile = File(...), user: dict = Depends(current_user)
):
    if not file.filename:
        raise HTTPException(status_code=400, detail="No file provided")

    job_id, audio_path = jobs.new_upload_path(Path(file.filename).suffix)

    with open(audio_path, "wb") as f:
        while chunk := await file.read(1024 * 1024):
            f.write(chunk)

    jobs.submit(job_id, audio_path, file.filename, user["id"])

    return {"job_id": job_id, "status": "queued"}


@app.get("/api/jobs/{job_id}")
def job_status(job_id: str, user: dict = Depends(current_user)):
    job = jobs.get(job_id)
    if not job or job.get("user_id") != user["id"]:
        raise HTTPException(status_code=404, detail="Job not found")
    hidden = {"user_id", "user_error"}
    result = {"job_id": job_id, **{k: v for k, v in job.items() if k not in hidden}}
    if job["status"] == "queued":
        result["ahead"] = jobs.ahead(job_id)
    return result


@app.get("/api/transcripts")
def list_transcripts(user: dict = Depends(current_user)):
    return storage.list_transcripts(user["id"])


@app.get("/api/transcripts/{tid}")
def get_transcript(tid: str, user: dict = Depends(current_user)):
    rec = storage.load_transcript(user["id"], tid)
    if not rec:
        raise HTTPException(status_code=404, detail="Transcript not found")
    rec["paragraphs"], rec["paragraph_method"] = jobs.transcript_paragraphs(user["id"], rec)
    return rec


@app.delete("/api/transcripts/{tid}")
def delete_transcript(tid: str, user: dict = Depends(current_user)):
    if not storage.delete_transcript(user["id"], tid):
        raise HTTPException(status_code=404, detail="Transcript not found")
    return {"deleted": tid}


# Subtitle formats: (builder, file extension, media type).
SUBTITLE_FORMATS = {
    "srt": (subtitles.to_srt, "srt", "application/x-subrip; charset=utf-8"),
    "vtt": (subtitles.to_vtt, "vtt", "text/vtt"),
}


@app.get("/api/transcripts/{tid}/download")
def download_transcript(
    tid: str,
    format: str = Query("paragraphs", pattern="^(paragraphs|block|srt|vtt)$"),
    user: dict = Depends(current_user),
):
    """Download as text (`paragraphs` or `block`) or subtitles (`srt` or `vtt`).

    For text from an image, `block` keeps the lines as they are in the image.
    """
    rec = storage.load_transcript(user["id"], tid)
    if not rec:
        raise HTTPException(status_code=404, detail="Transcript not found")
    stem = Path(rec.get("original_name") or tid).stem
    ext, media_type = "txt", "text/plain"
    if format in SUBTITLE_FORMATS:
        if rec.get("kind") == "image":
            raise HTTPException(status_code=400, detail="Text from an image has no subtitles")
        build, ext, media_type = SUBTITLE_FORMATS[format]
        text = build(rec["segments"])
    elif format == "paragraphs":
        text = "\n\n".join(jobs.transcript_paragraphs(user["id"], rec)[0])
    else:
        text = rec["text"] or ""
    return PlainTextResponse(
        text,
        media_type=media_type,
        headers={"Content-Disposition": f'attachment; filename="{stem}.{ext}"'},
    )


@app.get("/api/status")
def status(user: dict = Depends(current_user)):
    return get_model_info()


app.mount("/static", StaticFiles(directory=BASE_DIR / "static"), name="static")


def _static_version(name: str) -> str:
    """Short hash of a static file, so its URL changes when the file does."""
    data = (BASE_DIR / "static" / name).read_bytes()
    return hashlib.sha256(data).hexdigest()[:12]


@app.get("/", response_class=HTMLResponse)
def index():
    # Browsers may cache style.css and app.js; a version in the URL makes
    # them fetch the new file after an update. The page itself is not cached.
    html = (BASE_DIR / "static" / "index.html").read_text(encoding="utf-8")
    for name in ("style.css", "app.js"):
        html = html.replace(f"/static/{name}", f"/static/{name}?v={_static_version(name)}")
    return HTMLResponse(html, headers={"Cache-Control": "no-cache"})
