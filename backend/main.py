import asyncio
import hmac
import os
import re
import shutil
import tempfile
from pathlib import Path

from fastapi import FastAPI, Header, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from pydantic import BaseModel
from starlette.background import BackgroundTask

API_SECRET = os.environ.get("API_SECRET", "")
# Comma-separated, e.g. "https://my-player.vercel.app". "*" allows any origin.
ORIGINS = [o.strip().rstrip("/") for o in os.environ.get("ALLOWED_ORIGINS", "*").split(",") if o.strip()]
TIMEOUT = int(os.environ.get("DOWNLOAD_TIMEOUT", "240"))
TRACK_RE = re.compile(r"^https://open\.spotify\.com/(intl-[a-z-]+/)?track/[A-Za-z0-9]{22}(\?.*)?$")

app = FastAPI()
app.add_middleware(
    CORSMiddleware,
    allow_origins=ORIGINS,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["Content-Type", "x-api-secret"],
    expose_headers=["Content-Disposition"],
)

# Free Render instances have 512 MB RAM: one download at a time.
lock = asyncio.Semaphore(1)


class DownloadRequest(BaseModel):
    url: str


@app.get("/health")
async def health():
    return {"ok": True}


@app.post("/download")
async def download(body: DownloadRequest, x_api_secret: str = Header(default="")):
    if not API_SECRET:
        raise HTTPException(500, "API_SECRET is not configured on the server.")
    if not hmac.compare_digest(x_api_secret.encode(), API_SECRET.encode()):
        raise HTTPException(401, "Invalid API secret.")

    url = body.url.strip()
    if not TRACK_RE.match(url):
        raise HTTPException(400, "Send a Spotify track URL (open.spotify.com/track/...).")

    async with lock:
        tmp = tempfile.mkdtemp(prefix="spotdl_")
        try:
            cmd = [
                "spotdl", "download", url,
                "--format", "mp3",
                "--bitrate", "192k",
                "--output", f"{tmp}/{{artists}} - {{title}}.{{output-ext}}",
            ]
            # Optional: your own Spotify app credentials avoid shared rate limits.
            if os.environ.get("SPOTIFY_CLIENT_ID") and os.environ.get("SPOTIFY_CLIENT_SECRET"):
                cmd += ["--client-id", os.environ["SPOTIFY_CLIENT_ID"],
                        "--client-secret", os.environ["SPOTIFY_CLIENT_SECRET"]]
            # Optional: YouTube cookies file (Render secret file) if YouTube blocks the server.
            if os.environ.get("COOKIE_FILE"):
                cmd += ["--cookie-file", os.environ["COOKIE_FILE"]]

            proc = await asyncio.create_subprocess_exec(
                *cmd, cwd=tmp,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
            )
            try:
                out, _ = await asyncio.wait_for(proc.communicate(), TIMEOUT)
            except asyncio.TimeoutError:
                proc.kill()
                await proc.wait()
                raise HTTPException(504, "Download timed out.")

            files = sorted(Path(tmp).glob("*.mp3"))
            if proc.returncode != 0 or not files:
                tail = out.decode(errors="ignore")[-300:].strip()
                raise HTTPException(502, f"spotdl failed: {tail}")
        except BaseException:
            shutil.rmtree(tmp, ignore_errors=True)
            raise

    mp3 = files[0]
    # spotdl already embeds title/artist/album/cover as ID3 tags in the file.
    return FileResponse(
        mp3,
        media_type="audio/mpeg",
        filename=mp3.name,
        background=BackgroundTask(shutil.rmtree, tmp, ignore_errors=True),
    )
