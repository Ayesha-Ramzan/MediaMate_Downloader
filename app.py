import os
import sys
import uuid
import asyncio
import subprocess
import json
import platform
import shutil
import re
import logging
import mimetypes
import socket
import ipaddress
import urllib.request
import zipfile
from html.parser import HTMLParser
from pathlib import Path
from typing import Optional, List
from datetime import datetime, timezone
from urllib.parse import urljoin, urlparse

import yt_dlp

# Vercel has no system ffmpeg: expose the bundled binary as "ffmpeg" on PATH
if os.environ.get("VERCEL"):
    import imageio_ffmpeg
    os.makedirs("/tmp/bin", exist_ok=True)
    if not os.path.exists("/tmp/bin/ffmpeg"):
        os.symlink(imageio_ffmpeg.get_ffmpeg_exe(), "/tmp/bin/ffmpeg")
    os.environ["PATH"] += os.pathsep + "/tmp/bin"
from fastapi import FastAPI, HTTPException, BackgroundTasks, UploadFile, File, Form, Request
from fastapi.responses import StreamingResponse, FileResponse
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, field_validator

# ─────────────────────────────────────────────
#  LOGGING
# ─────────────────────────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
logger = logging.getLogger("mediamate")

APP_VERSION = "3.0.0"

# ─────────────────────────────────────────────
#  APP SETUP
# ─────────────────────────────────────────────
app = FastAPI(title="MediaMate Downloader API", version=APP_VERSION)


# ── CORS ──────────────────────────────────────
# The API has no cookie/session auth, so it is safe (and far less
# error-prone) to accept any origin by default. Previously only localhost
# was allowed unless ALLOWED_ORIGINS was set exactly right, which made the
# deployed frontend (Vercel) silently fail every request with a CORS error.
# Set ALLOWED_ORIGINS="https://a.com,https://b.com" to lock it down.
def get_allowed_origins() -> List[str]:
    raw = os.environ.get("ALLOWED_ORIGINS", "").strip()
    if not raw or raw == "*":
        return ["*"]
    # strip trailing slashes: "https://x.vercel.app/" never matches the
    # browser's Origin header ("https://x.vercel.app")
    return [o.strip().rstrip("/") for o in raw.split(",") if o.strip()]


ALLOWED_ORIGINS = get_allowed_origins()
logger.info(f"CORS allowed origins: {ALLOWED_ORIGINS}")

app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_credentials="*" not in ALLOWED_ORIGINS,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["Content-Disposition", "Content-Length"],
)

# ─────────────────────────────────────────────
#  DIRECTORIES
#  Every job gets its own sub-folder, so files from different jobs never
#  collide and a finished job can be zipped / cleaned up as one unit.
# ─────────────────────────────────────────────
BASE_DIR      = Path(os.environ.get("BASE_DIR", "/tmp/mediamate"))
DOWNLOADS_DIR = BASE_DIR / "Downloads"
UPLOADS_DIR   = BASE_DIR / "Uploads"

for d in [DOWNLOADS_DIR, UPLOADS_DIR]:
    d.mkdir(parents=True, exist_ok=True)

logger.info(f"Storage base directory: {BASE_DIR}")

if not shutil.which("ffmpeg"):
    logger.warning("ffmpeg was NOT found on PATH — merging video+audio, audio "
                   "extraction and format conversion will fail. Install ffmpeg.")


def job_dir(job_id: str) -> Path:
    d = DOWNLOADS_DIR / job_id
    d.mkdir(parents=True, exist_ok=True)
    return d


# ─────────────────────────────────────────────
#  COOKIES (optional — needed for age-restricted / bot-checked / private
#  content, and often for YouTube when running from a datacenter IP)
#   • Render secret file:  /etc/secrets/cookies.txt
#   • or env var COOKIES_TXT containing the Netscape cookies.txt text
#  yt-dlp rewrites the cookie file while running, so we keep a writable copy.
# ─────────────────────────────────────────────
COOKIES_PATH = BASE_DIR / "cookies.txt"
_render_secret_cookies = Path("/etc/secrets/cookies.txt")


def setup_cookies():
    try:
        if _render_secret_cookies.exists():
            shutil.copyfile(_render_secret_cookies, COOKIES_PATH)
        elif os.environ.get("COOKIES_TXT", "").strip():
            COOKIES_PATH.write_text(os.environ["COOKIES_TXT"], encoding="utf-8")
    except Exception as e:
        logger.warning(f"Could not set up cookies: {e}")


setup_cookies()

try:
    _ver = subprocess.run(["yt-dlp", "--version"], capture_output=True,
                          text=True, timeout=10).stdout.strip()
    logger.info(f"yt-dlp version at startup: {_ver or yt_dlp.version.__version__}")
except Exception:
    logger.info(f"yt-dlp (module) version: {yt_dlp.version.__version__}")

# ─────────────────────────────────────────────
#  JS RUNTIME for YouTube
#  Current YouTube needs a JavaScript runtime (deno / node / bun) for yt-dlp
#  to solve its signature challenges. Without one, many videos only expose
#  low-quality or no formats at all ("Requested format is not available").
# ─────────────────────────────────────────────
def detect_js_runtimes() -> dict:
    found = {}
    for name in ("deno", "node", "bun", "quickjs"):
        path = shutil.which(name)
        if path:
            found[name] = {"path": path}
    return found


JS_RUNTIMES = detect_js_runtimes()
_age = None
try:
    _y, _m, _d = (int(x) for x in yt_dlp.version.__version__.split(".")[:3])
    _age = (datetime.now(timezone.utc).date() - datetime(_y, _m, _d).date()).days
except Exception:
    pass
if _age is not None and _age > 45:
    logger.warning(f"yt-dlp {yt_dlp.version.__version__} is {_age} days old. Downloads "
                   f"(especially YouTube) may fail — run: pip install -U \"yt-dlp[default]\"")
if JS_RUNTIMES:
    logger.info(f"JS runtimes available to yt-dlp: {list(JS_RUNTIMES)}")
else:
    logger.warning("No JS runtime (deno/node/bun) found — YouTube downloads may "
                   "be limited. Install deno or node >= 20.")

# ─────────────────────────────────────────────
#  IN-MEMORY JOB STORE
# ─────────────────────────────────────────────
jobs: dict = {}

JOB_TTL_SECONDS = 2 * 60 * 60   # drop finished jobs (and their files) after 2 hours
MAX_JOBS        = 200

TERMINAL_STATUSES = {"done", "error", "cancelled"}


def _remove_job_files(job_id: str) -> None:
    shutil.rmtree(DOWNLOADS_DIR / job_id, ignore_errors=True)
    for p in UPLOADS_DIR.glob(f"{job_id}_*"):
        p.unlink(missing_ok=True)


def cleanup_old_jobs() -> None:
    """Evict stale terminal jobs together with their files on disk."""
    now = datetime.now(timezone.utc)
    stale_ids = []

    for jid, job in jobs.items():
        if job.get("status") not in TERMINAL_STATUSES:
            continue
        try:
            created = datetime.fromisoformat(job.get("created_at", ""))
        except ValueError:
            continue
        if (now - created).total_seconds() > JOB_TTL_SECONDS:
            stale_ids.append(jid)

    for jid in stale_ids:
        jobs.pop(jid, None)
        _remove_job_files(jid)

    if len(jobs) > MAX_JOBS:
        overflow = len(jobs) - MAX_JOBS
        oldest_terminal = sorted(
            (j for j in jobs.values() if j.get("status") in TERMINAL_STATUSES),
            key=lambda j: j.get("created_at", ""),
        )
        for j in oldest_terminal[:overflow]:
            jobs.pop(j["id"], None)
            _remove_job_files(j["id"])


def sweep_orphan_dirs() -> None:
    """On startup, delete leftovers from a previous run (jobs are in memory
    only, so any old job folder is unreachable)."""
    cutoff = datetime.now().timestamp() - JOB_TTL_SECONDS
    for d in list(DOWNLOADS_DIR.iterdir()) + list(UPLOADS_DIR.iterdir()):
        try:
            if d.stat().st_mtime < cutoff:
                shutil.rmtree(d, ignore_errors=True) if d.is_dir() else d.unlink(missing_ok=True)
        except OSError:
            pass


sweep_orphan_dirs()

# ─────────────────────────────────────────────
#  SUPPORTED SOURCES (informational only — yt-dlp supports ~1800 sites and
#  picks the extractor from the URL automatically)
# ─────────────────────────────────────────────
SUPPORTED_SOURCES = [
    "youtube", "tiktok", "instagram", "twitter", "facebook", "vimeo", "linkedin",
    "reddit", "soundcloud", "dailymotion", "twitch", "pinterest", "bilibili",
    "and 1800+ more sites supported by yt-dlp",
]

ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


def clean_text(s: str) -> str:
    return ANSI_RE.sub("", s or "")


LOGIN_REQUIRED_HINTS = [
    "login required", "requires login", "log in", "sign in", "private video",
    "private profile", "authentication", "cookies", "this post is not available",
    "not available on this app", "members-only", "age-restricted",
]


def is_login_required_error(error_message: str) -> bool:
    msg = (error_message or "").lower()
    return any(hint in msg for hint in LOGIN_REQUIRED_HINTS)


def friendly_extractor_error(url: str, error_message: str) -> str:
    """Turn a raw yt-dlp error into something a normal user can act on."""
    raw = clean_text(error_message).strip()
    if raw.startswith("ERROR: "):
        raw = raw[7:]
    low = raw.lower()

    if "not a bot" in low or "confirm you" in low:
        return ("YouTube is asking this server to prove it's not a bot (this "
                "happens a lot on cloud/datacenter IPs). Add a cookies.txt "
                "(see README → 'YouTube cookies') or run the app on your own "
                "computer.")
    if is_login_required_error(low):
        if "linkedin" in url.lower():
            return ("This LinkedIn video is private or requires login and "
                    "can't be downloaded.")
        return ("This video is private, age-restricted or needs a login. "
                "Add a cookies.txt (see README) to download it.")
    if "unsupported url" in low:
        return ("This link isn't a downloadable video/audio page. For "
                "pictures use the Images tab.")
    if "http error 403" in low or "forbidden" in low:
        return ("The site refused the download (HTTP 403). Update yt-dlp "
                "(Settings → Update yt-dlp) and try again.")
    if "ffmpeg" in low and ("not found" in low or "not installed" in low):
        return "FFmpeg is not installed on the server, so this file can't be processed."
    return f"Could not process this URL: {raw[:300]}"


def is_youtube_url(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return host.endswith("youtube.com") or host.endswith("youtu.be") \
        or host.endswith("youtube-nocookie.com")


# ─────────────────────────────────────────────
#  YOUTUBE CLIENT FALLBACK CHAIN
#
#  ROOT CAUSE of "nothing downloads": the old code FORCED `android_vr` as
#  the first player client. YouTube now serves 403-protected stream URLs
#  to that client, so every single download died with "HTTP Error 403:
#  Forbidden" even though plain `yt-dlp <url>` worked fine.
#
#  Now: first try yt-dlp's own default client selection (which is kept
#  up-to-date by the yt-dlp maintainers), and only if that fails with a
#  client-specific problem do we try other clients, one by one.
# ─────────────────────────────────────────────
YOUTUBE_CLIENT_FALLBACK_CHAIN = [
    None,                       # yt-dlp's default (best, always tried first)
    ["tv"],
    ["mweb"],
    ["web_embedded"],
    ["web_safari"],
    ["ios"],
    ["android_vr"],
]

# Errors that can be client-specific, so trying another client may help.
# (Real "private video" / "video unavailable" errors are NOT here — retrying
#  can't fix those, so they fail fast.)
CLIENT_RETRY_HINTS = [
    "requested format is not available",
    "no video formats found",
    "only images are available",
    "http error 403",
    "forbidden",
    "unable to download video data",
    "unable to extract",
    "not a bot",
    "confirm your age",
    "po token",
    "signature",
    "nsig",
    "player response",
    "needs to be reloaded",      # transient YouTube hiccup
    "http error 5",              # 500/502/503 from the site
    "timed out",
]


def should_try_next_client(error_message: str) -> bool:
    msg = clean_text(error_message).lower()
    return any(h in msg for h in CLIENT_RETRY_HINTS)


def base_ydl_opts() -> dict:
    """Options shared by every yt-dlp call."""
    opts = {
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "socket_timeout": 30,
        # lets yt-dlp fetch its small YouTube JS-solver script if the
        # `yt-dlp-ejs` pip package isn't installed
        "remote_components": {"ejs:github"},
    }
    if JS_RUNTIMES:
        opts["js_runtimes"] = JS_RUNTIMES
    if COOKIES_PATH.exists():
        opts["cookiefile"] = str(COOKIES_PATH)
    return opts


def extract_info_robust(url: str, opts: dict, download: bool = False):
    """
    Extract (and optionally download) a URL.
    Non-YouTube URLs: single attempt.
    YouTube: walk the client fallback chain on client-specific failures.
    """
    if not is_youtube_url(url):
        with yt_dlp.YoutubeDL(opts) as ydl:
            return ydl.extract_info(url, download=download)

    last_error: Optional[Exception] = None
    # Two passes: YouTube sometimes fails every client once for a moment
    # ("page needs to be reloaded") and works on a second try.
    for clients in YOUTUBE_CLIENT_FALLBACK_CHAIN + [None]:
        attempt = dict(opts)
        if clients is not None:
            attempt["extractor_args"] = {"youtube": {"player_client": clients}}
        else:
            attempt.pop("extractor_args", None)

        try:
            with yt_dlp.YoutubeDL(attempt) as ydl:
                return ydl.extract_info(url, download=download)
        except yt_dlp.utils.DownloadError as e:
            last_error = e
            if should_try_next_client(str(e)):
                logger.warning(f"YouTube client {clients or 'default'} failed "
                               f"for {url}: {clean_text(str(e))[:160]} — trying next")
                continue
            raise

    raise last_error


# ─────────────────────────────────────────────
#  URL SAFETY / NORMALISATION
# ─────────────────────────────────────────────
def normalize_url(url: str) -> str:
    url = (url or "").strip()
    if url and not re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", url):
        url = "https://" + url.lstrip("/")
    return url


def assert_public_http_url(url: str) -> None:
    """Block server-side fetches of localhost / private networks (SSRF)."""
    p = urlparse(url)
    if p.scheme not in ("http", "https") or not p.hostname:
        raise HTTPException(400, "Please enter a full link starting with http:// or https://")
    if os.environ.get("ALLOW_PRIVATE_URLS") == "1":
        return
    try:
        infos = socket.getaddrinfo(p.hostname, None)
    except socket.gaierror:
        raise HTTPException(400, f"Could not find the website '{p.hostname}'. Check the link.")
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if (ip.is_private or ip.is_loopback or ip.is_link_local
                or ip.is_reserved or ip.is_multicast or ip.is_unspecified):
            raise HTTPException(400, "That address points to a private network and can't be fetched.")


BROWSER_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/130.0 Safari/537.36")


# ─────────────────────────────────────────────
#  PYDANTIC MODELS
# ─────────────────────────────────────────────
class DownloadRequest(BaseModel):
    urls: List[str]
    tab: str = "video"
    format: str = "mp4"
    quality: str = "best"
    subtitle_lang: str = "none"
    embed_subs: bool = False
    enhance: bool = False
    keep_original: bool = True
    audio_quality: str = "192"

    @field_validator("urls")
    @classmethod
    def _clean_urls(cls, v):
        return [normalize_url(u) for u in v if (u or "").strip()]


class PlaylistInfoRequest(BaseModel):
    url: str


class PlaylistDownloadRequest(BaseModel):
    urls: List[str]
    playlist_name: str = ""
    format: str = "mp4"
    quality: str = "best"
    subtitle_lang: str = "none"
    skip_downloaded: bool = False

    @field_validator("urls")
    @classmethod
    def _clean_urls(cls, v):
        return [normalize_url(u) for u in v if (u or "").strip()]


class ExtractImagesRequest(BaseModel):
    url: str


class ImageDownloadRequest(BaseModel):
    urls: List[str]
    format: str = "jpg"
    rename_prefix: str = "image"
    as_zip: bool = True
    referer: str = ""


class VideoInfoRequest(BaseModel):
    url: str


# ─────────────────────────────────────────────
#  JOB HELPERS
# ─────────────────────────────────────────────
def create_job(type_: str = "video") -> str:
    cleanup_old_jobs()
    job_id = uuid.uuid4().hex[:12]
    jobs[job_id] = {
        "id": job_id,
        "type": type_,
        "status": "waiting",
        "progress": 0,
        "filename": "",
        "filepath": "",
        "speed": "",
        "eta": "",
        "filesize": "",
        "error": "",
        "message": "Starting...",
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    return job_id


def update_job(job_id: str, **kwargs):
    job = jobs.get(job_id)
    if not job:
        return
    # once cancelled, a late worker update must not resurrect the job
    if job.get("status") == "cancelled":
        kwargs.pop("status", None)
    job.update(kwargs)


def safe_name(label: str, default: str = "download") -> str:
    label = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', "_", label or "").strip(" .")
    return label[:80] or default


# Files that are leftovers of an unfinished/intermediate step — never
# handed to the user.
_TEMP_SUFFIXES = {".part", ".ytdl", ".temp", ".tmp"}


def collect_outputs(d: Path) -> List[Path]:
    return sorted(
        p for p in d.iterdir()
        if p.is_file()
        and p.suffix.lower() not in _TEMP_SUFFIXES
        and not re.search(r"\.f\d+\.\w+$", p.name)      # unmerged yt-dlp stream
    )


def finalize_job(job_id: str, d: Path, zip_label: str = "download",
                 force_zip: bool = False) -> None:
    """
    Mark the job done and point it at the single deliverable: the file
    itself if there is exactly one, otherwise a ZIP of everything produced
    (multiple URLs, playlists, subtitles next to a video, image batches).
    """
    files = collect_outputs(d)
    if not files:
        raise RuntimeError(
            "The download finished but no file was produced. This link may "
            "not contain downloadable media."
        )

    if len(files) == 1 and not force_zip:
        target = files[0]
    else:
        update_job(job_id, status="processing", progress=97, message="Creating ZIP...")
        # one video + its subtitle file(s): name the ZIP after the video
        media_exts = VIDEO_EXTS | {".mp3", ".m4a", ".flac", ".wav", ".ogg", ".opus", ".aac"}
        main = next((f for f in files if f.suffix.lower() in media_exts), files[0])
        if all(f.name.startswith(main.stem) for f in files):
            zip_label = main.stem
        target = d / f"{safe_name(zip_label)}.zip"
        with zipfile.ZipFile(target, "w", compression=zipfile.ZIP_STORED) as zf:
            for f in files:
                zf.write(f, f.name)

    detail = yt_dlp.utils.format_bytes(target.stat().st_size)
    probe_src = next((f for f in files if f.suffix.lower() in VIDEO_EXTS), None) if len(files) else None
    if probe_src and shutil.which("ffprobe"):
        try:
            r = subprocess.run(
                ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                 "stream=width,height", "-of", "csv=p=0:s=x", str(probe_src)],
                capture_output=True, text=True, timeout=20)
            if r.stdout.strip():
                detail = f"{r.stdout.strip()} · {detail}"
        except Exception:
            pass
    update_job(job_id, status="done", progress=100, message="Done",
               filename=target.name, filepath=str(target), speed="", eta="",
               filesize=detail)


# ─────────────────────────────────────────────
#  YT-DLP PROGRESS HOOK
# ─────────────────────────────────────────────
def make_progress_hook(job_id: str):
    def hook(d):
        # Honour the Cancel button: raising here aborts yt-dlp mid-download.
        if jobs.get(job_id, {}).get("status") == "cancelled":
            raise yt_dlp.utils.DownloadCancelled()

        if d["status"] == "downloading":
            total      = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
            downloaded = d.get("downloaded_bytes") or 0
            pct        = round(downloaded / total * 100, 1) if total else \
                jobs.get(job_id, {}).get("progress", 0)
            speed = d.get("speed")
            eta   = d.get("eta")
            update_job(job_id,
                status="downloading",
                progress=min(pct, 94),
                speed=f"{yt_dlp.utils.format_bytes(speed)}/s" if speed else "",
                eta=yt_dlp.utils.formatSeconds(eta) if eta is not None else "",
                filesize=yt_dlp.utils.format_bytes(total) if total else "",
                filename=Path(d.get("filename", "")).name,
                message="Downloading...",
            )
        elif d["status"] == "finished":
            update_job(job_id,
                status="processing",
                progress=95,
                filename=Path(d.get("filename", "")).name,
                message="Processing...",
                speed="",
                eta="",
            )
    return hook


# ─────────────────────────────────────────────
#  BUILD YDL OPTIONS
# ─────────────────────────────────────────────
AUDIO_FORMATS = {"mp3", "aac", "flac", "wav", "ogg", "m4a", "opus"}
# our UI name -> yt-dlp FFmpegExtractAudio codec name
_AUDIO_CODEC = {"ogg": "vorbis"}
QUALITY_HEIGHT = {"4k": 2160, "1080p": 1080, "720p": 720, "480p": 480, "360p": 360}


def build_ydl_opts(job_id: str, out_dir: Path, req) -> dict:
    fmt     = (getattr(req, "format", "mp4") or "mp4").lower()
    quality = getattr(req, "quality", "best")
    tab     = getattr(req, "tab", "video")
    height  = QUALITY_HEIGHT.get(quality, 0)        # 0 = no limit

    opts = base_ydl_opts()
    opts.update({
        "outtmpl":          str(out_dir / "%(title).150B.%(ext)s"),
        "progress_hooks":   [make_progress_hook(job_id)],
        "noplaylist":       True,
        "windowsfilenames": True,          # no characters that break zip/Windows
        "retries":          5,
        "fragment_retries": 5,
        "concurrent_fragment_downloads": 4,
    })

    if tab == "audio" or fmt in AUDIO_FORMATS:
        codec = _AUDIO_CODEC.get(fmt, fmt if fmt in AUDIO_FORMATS else "mp3")
        opts["format"] = "ba/b"
        opts["postprocessors"] = [
            {"key": "FFmpegExtractAudio",
             "preferredcodec": codec,
             "preferredquality": str(getattr(req, "audio_quality", "192"))},
            {"key": "FFmpegMetadata"},
        ]
        return opts

    # ── Video ──
    # Pick by SORTING instead of filtering so a format is ALWAYS found:
    #   res[:H]  -> best resolution, capped at the requested height
    #   codec    -> at equal resolution prefer the codec the container
    #               plays everywhere (h264/aac for mp4, vp9/opus for webm)
    sort = [f"res:{height}" if height else "res"]
    if fmt == "webm":
        sort += ["vcodec:vp9", "acodec:opus"]
    else:
        sort += ["vcodec:h264", "acodec:aac"]
    opts["format"]      = "bv*+ba/b"
    opts["format_sort"] = sort
    # yt-dlp can only merge straight into these; others are converted after.
    opts["merge_output_format"] = fmt if fmt in ("mp4", "mkv", "webm") else "mkv"
    opts["postprocessors"] = []

    sub_lang = getattr(req, "subtitle_lang", "none")
    if sub_lang and sub_lang != "none":
        opts["writesubtitles"]     = True
        opts["writeautomaticsub"]  = True      # fall back to auto-captions
        opts["subtitleslangs"]     = [sub_lang]
        opts["subtitlesformat"]    = "srt/best"
        if getattr(req, "embed_subs", False) and fmt in ("mp4", "mkv", "webm"):
            opts["postprocessors"].append({"key": "FFmpegEmbedSubtitle",
                                           "already_have_subtitle": False})
            opts["postprocessors"].append({"key": "FFmpegMetadata"})

    return opts


VIDEO_EXTS = {".mp4", ".mkv", ".webm", ".mov", ".avi", ".flv", ".m4v", ".ogv",
              ".3gp", ".ts", ".wmv", ".mpg", ".mpeg"}


def ensure_container(job_id: str, path: Path, fmt: str) -> Path:
    """Make sure a downloaded video really is in the container the user
    picked. Stream-copy first (instant); re-encode only if copy isn't
    possible. If nothing works we keep the original file rather than fail."""
    want = "." + fmt
    if path.suffix.lower() == want or path.suffix.lower() not in VIDEO_EXTS:
        return path

    target = path.with_suffix(want)
    update_job(job_id, status="processing", progress=96,
               message=f"Converting to {fmt.upper()}...")

    attempts = [
        ["ffmpeg", "-y", "-i", str(path), "-map", "0:v?", "-map", "0:a?",
         "-c", "copy", str(target)],
    ]
    if fmt in ("mp4", "mov", "avi", "flv"):
        attempts.append(
            ["ffmpeg", "-y", "-i", str(path), "-map", "0:v?", "-map", "0:a?",
             "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
             "-c:a", "aac", "-b:a", "192k", str(target)])
    for cmd in attempts:
        r = subprocess.run(cmd, capture_output=True, text=True)
        if r.returncode == 0 and target.exists() and target.stat().st_size > 0:
            path.unlink(missing_ok=True)
            return target
        target.unlink(missing_ok=True)
        logger.warning(f"ffmpeg convert to {fmt} failed for job {job_id}: {r.stderr[-200:]}")
    return path


# ─────────────────────────────────────────────
#  DOWNLOAD WORKER
# ─────────────────────────────────────────────
def download_worker(job_id: str, urls: List[str], out_dir: Path,
                    ydl_opts: dict, enhance: bool = False,
                    keep_original: bool = True, container: str = "",
                    zip_label: str = "download"):
    try:
        for i, url in enumerate(urls, 1):
            if jobs.get(job_id, {}).get("status") == "cancelled":
                return
            if len(urls) > 1:
                update_job(job_id, message=f"Downloading {i}/{len(urls)}...")
            extract_info_robust(url, ydl_opts, download=True)

        if jobs.get(job_id, {}).get("status") == "cancelled":
            return

        # ── make sure the container matches what the user asked for ──
        if container:
            for f in collect_outputs(out_dir):
                ensure_container(job_id, f, container)

        # ── optional FFmpeg enhancement ──
        if enhance:
            for fp in collect_outputs(out_dir):
                if fp.suffix.lower() not in VIDEO_EXTS or fp.stem.endswith("_enhanced"):
                    continue
                update_job(job_id, status="enhancing", progress=96,
                           message="Enhancing video quality...")
                enhanced = fp.parent / (fp.stem + "_enhanced" + fp.suffix)
                cmd = [
                    "ffmpeg", "-y", "-i", str(fp),
                    "-vf", "unsharp=5:5:1.0:5:5:0.0,scale=iw:ih:flags=lanczos",
                    "-c:v", "libx264", "-crf", "18", "-preset", "medium",
                    "-c:a", "copy", str(enhanced),
                ]
                r = subprocess.run(cmd, capture_output=True, text=True)
                if r.returncode == 0 and enhanced.exists():
                    if not keep_original:
                        fp.unlink(missing_ok=True)
                else:
                    enhanced.unlink(missing_ok=True)
                    logger.warning(f"enhance failed for job {job_id}: {r.stderr[-200:]}")

        finalize_job(job_id, out_dir, zip_label)

    except yt_dlp.utils.DownloadCancelled:
        update_job(job_id, status="cancelled", message="Cancelled")
    except yt_dlp.utils.DownloadError as e:
        raw = str(e)
        logger.warning(f"Download failed for job {job_id}: {clean_text(raw)}")
        update_job(job_id, status="error",
                   error=friendly_extractor_error(urls[0] if urls else "", raw))
    except Exception as e:
        logger.exception(f"Unexpected error in download_worker for job {job_id}")
        update_job(job_id, status="error", error=clean_text(str(e))[:300])


# ─────────────────────────────────────────────
#  ENHANCE WORKER (uploaded file)
# ─────────────────────────────────────────────
def _enhance_worker(job_id: str, input_path: str, out_path: str,
                    level: str, resolution: str, output_format: str,
                    keep_original: bool):
    try:
        probe = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0",
             "-show_entries", "format=duration",
             "-of", "default=noprint_wrappers=1:nokey=1", input_path],
            capture_output=True, text=True,
        )
        try:
            total_duration = float(probe.stdout.strip())
        except ValueError:
            total_duration = 0

        update_job(job_id, status="enhancing", progress=2,
                   message="Building filter chain...")

        sharpen_map = {
            "light":  "unsharp=3:3:0.5:3:3:0.0",
            "medium": "unsharp=5:5:1.0:5:5:0.0",
            "strong": "unsharp=7:7:1.5:7:7:0.0",
        }
        denoise_map = {
            "light":  "hqdn3d=1:1:3:3",
            "medium": "hqdn3d=2:2:5:5",
            "strong": "hqdn3d=4:4:8:8",
        }
        sharpen = sharpen_map.get(level, sharpen_map["medium"])
        denoise = denoise_map.get(level, denoise_map["medium"])

        scale_map = {
            "720p":  "scale=1280:720:flags=lanczos:force_original_aspect_ratio=decrease,"
                     "pad=1280:720:(ow-iw)/2:(oh-ih)/2",
            "1080p": "scale=1920:1080:flags=lanczos:force_original_aspect_ratio=decrease,"
                     "pad=1920:1080:(ow-iw)/2:(oh-ih)/2",
            "auto":  "scale='if(lt(iw,1280),iw*2,iw)':'if(lt(ih,720),ih*2,ih)':flags=lanczos",
        }
        filters = [denoise, sharpen]
        if resolution in scale_map:
            filters.append(scale_map[resolution])

        cmd = [
            "ffmpeg", "-y", "-i", input_path,
            "-vf", ",".join(filters),
            "-c:v", "libx264", "-crf", "17", "-preset", "slow", "-tune", "film",
            "-c:a", "aac", "-b:a", "192k",
            "-movflags", "+faststart",
            "-progress", "pipe:1", "-nostats",
            out_path,
        ]

        update_job(job_id, status="enhancing", progress=5,
                   message="FFmpeg processing started...")

        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, text=True, bufsize=1)

        for line in proc.stdout:
            line = line.strip()
            if line.startswith("out_time_ms="):
                try:
                    cur = int(line.split("=")[1]) / 1_000_000.0
                    if total_duration > 0:
                        pct = min(95, round(cur / total_duration * 95, 1))
                        update_job(job_id, status="enhancing", progress=pct,
                                   message=f"Enhancing... {pct:.0f}%",
                                   speed=f"{cur:.1f}s processed",
                                   eta=f"~{max(0, int(total_duration - cur))}s left")
                except (ValueError, IndexError):
                    pass

        proc.wait()

        if proc.returncode != 0:
            update_job(job_id, status="error", error="FFmpeg could not process this video.")
            return

        if not keep_original:
            Path(input_path).unlink(missing_ok=True)

        out_file = Path(out_path)
        update_job(job_id, status="done", progress=100,
                   message="Enhancement complete!",
                   filename=out_file.name, filepath=str(out_file),
                   speed="", eta="")

    except Exception as e:
        logger.exception(f"Unexpected error in _enhance_worker for job {job_id}")
        update_job(job_id, status="error", error=str(e)[:300])


# ═════════════════════════════════════════════
#  API ENDPOINTS
# ═════════════════════════════════════════════

# ── Health / Info ─────────────────────────────
def ytdlp_age_days() -> Optional[int]:
    """Days since this yt-dlp release (versions look like 2026.11.23).
    Sites change constantly, so an old yt-dlp is the #1 reason downloads break."""
    try:
        y, m, d = (int(x) for x in yt_dlp.version.__version__.split(".")[:3])
        return (datetime.now(timezone.utc).date() - datetime(y, m, d).date()).days
    except Exception:
        return None


@app.get("/api/info")
def get_info():
    return {
        "ytdlp_age_days":    ytdlp_age_days(),
        "version":           APP_VERSION,
        "ytdlp_version":     yt_dlp.version.__version__,
        "platform":          platform.system(),
        "base_dir":          str(BASE_DIR),
        "supported_sources": SUPPORTED_SOURCES,
        "ffmpeg":            bool(shutil.which("ffmpeg")),
        "js_runtime":        list(JS_RUNTIMES) or None,
        "cookies":           COOKIES_PATH.exists(),
        "status":            "ok",
    }


# ── Video metadata (preview before download) ──
@app.post("/api/video-info")
def video_info(req: VideoInfoRequest):
    """Metadata only (title, thumbnail, duration…) — never downloads media."""
    url = normalize_url(req.url)
    if not url:
        raise HTTPException(400, "URL is required")

    opts = base_ydl_opts()
    opts.update({
        "skip_download": True,
        "extract_flat":  "in_playlist",
        "socket_timeout": 20,
        "noplaylist":    True,
    })

    try:
        info = extract_info_robust(url, opts, download=False)
        if not info:
            raise HTTPException(400, "Could not extract any information from this URL.")

        # a playlist URL returns a playlist dict — describe it instead
        thumb = info.get("thumbnail") or ""
        if not thumb and info.get("thumbnails"):
            thumb = info["thumbnails"][-1].get("url", "")
        return {
            "id":         info.get("id", ""),
            "title":      info.get("title", ""),
            "thumbnail":  thumb,
            "duration":   info.get("duration", 0),
            "uploader":   info.get("uploader") or info.get("channel") or "",
            "view_count": info.get("view_count", 0),
            "extractor":  info.get("extractor_key") or info.get("extractor", "unknown"),
        }

    except yt_dlp.utils.DownloadError as e:
        logger.warning(f"video_info failed for {url}: {clean_text(str(e))}")
        raise HTTPException(400, friendly_extractor_error(url, str(e)))
    except HTTPException:
        raise
    except Exception as e:
        logger.exception(f"Unexpected error in video_info for {url}")
        raise HTTPException(400, f"Could not fetch video info: {str(e)[:300]}")


# ── Start download ────────────────────────────
VIDEO_FORMATS = {"mp4", "mkv", "webm", "mov", "avi", "flv"}


def validate_download_request(urls: List[str], fmt: str, quality: str) -> None:
    """Reject bad input up front with a clear message (instead of a slow,
    confusing failure inside yt-dlp)."""
    if not urls:
        raise HTTPException(400, "At least one URL is required")
    for u in urls:
        assert_public_http_url(u)
    if fmt.lower() not in VIDEO_FORMATS | AUDIO_FORMATS:
        raise HTTPException(400, f"Unsupported format '{fmt}'")
    if quality != "best" and quality not in QUALITY_HEIGHT:
        raise HTTPException(400, f"Unsupported quality '{quality}'")


@app.post("/api/download")
def start_download(req: DownloadRequest, background_tasks: BackgroundTasks):
    validate_download_request(req.urls, req.format, req.quality)

    job_id  = create_job(req.tab)
    out_dir = job_dir(job_id)
    update_job(job_id, message="Preparing download...", folder=str(out_dir))

    fmt   = req.format.lower()
    audio = req.tab == "audio" or fmt in AUDIO_FORMATS
    ydl_opts = build_ydl_opts(job_id, out_dir, req)

    background_tasks.add_task(
        download_worker, job_id, req.urls, out_dir, ydl_opts,
        req.enhance and not audio, req.keep_original,
        "" if audio else fmt, "videos" if not audio else "audio",
    )
    return {"job_id": job_id, "folder": str(out_dir)}


# ── Serve completed file to browser ──────────
def _resolve_job_file(job_id: str) -> Path:
    job = jobs.get(job_id)
    if not job:
        raise HTTPException(404, "Job not found (it may have expired — downloads are kept for 2 hours)")
    if job.get("status") != "done":
        raise HTTPException(400, "Download not finished yet")
    if not job.get("filepath"):
        raise HTTPException(404, "No file path recorded")

    path = Path(job["filepath"]).resolve()
    # never serve anything outside our storage directory
    if BASE_DIR.resolve() not in path.parents:
        raise HTTPException(403, "Forbidden")
    if not path.exists():
        raise HTTPException(404, "File not found on disk (the server may have restarted)")
    if not path.is_file():
        raise HTTPException(400, "Path is a directory, not a file")
    return path


@app.get("/api/download-file/{job_id}")
def download_file(job_id: str):
    file_path = _resolve_job_file(job_id)
    # NOTE: FileResponse(filename=...) already emits a correct RFC-5987
    # `filename*=utf-8''...` header. The old code overrode it with a raw
    # header, which crashed (HTTP 500) for any non-latin title such as
    # Urdu / Arabic / emoji.
    return FileResponse(path=str(file_path), filename=file_path.name,
                        media_type="application/octet-stream")


@app.get("/api/stream/{job_id}")
def stream_video(job_id: str):
    file_path = _resolve_job_file(job_id)
    mime, _ = mimetypes.guess_type(str(file_path))
    return FileResponse(path=str(file_path), media_type=mime or "video/mp4",
                        content_disposition_type="inline", filename=file_path.name)


# ── Convert (upload or URL) ───────────────────
@app.post("/api/convert")
async def convert_video(
    background_tasks: BackgroundTasks,
    file:          Optional[UploadFile] = File(None),
    url:           str  = Form(""),
    output_format: str  = Form("mp3"),
    quality:       str  = Form("192"),
    rename:        str  = Form(""),
):
    output_format = (output_format or "mp3").lower().lstrip(".")
    if output_format not in AUDIO_FORMATS:
        raise HTTPException(400, f"Unsupported output format '{output_format}'")

    url = normalize_url(url)
    if url and not (file and file.filename):
        assert_public_http_url(url)
    job_id  = create_job("convert")
    out_dir = job_dir(job_id)

    input_path: Optional[Path] = None
    if file and file.filename:
        input_path = UPLOADS_DIR / f"{job_id}_{Path(file.filename).name}"
        with open(input_path, "wb") as f:
            shutil.copyfileobj(file.file, f, 1024 * 1024)   # streamed, not held in RAM

    def convert_worker():
        try:
            if input_path and input_path.exists():
                stem     = safe_name(rename.strip() or input_path.stem.split("_", 1)[-1], "audio")
                out_file = out_dir / f"{stem}.{output_format}"

                update_job(job_id, status="processing", progress=30, message="Converting...")
                cmd = ["ffmpeg", "-y", "-i", str(input_path), "-vn"]
                if output_format in ("mp3", "aac", "m4a", "ogg", "opus"):
                    cmd += ["-b:a", f"{quality}k"]
                cmd.append(str(out_file))
                r = subprocess.run(cmd, capture_output=True, text=True)
                input_path.unlink(missing_ok=True)

                if r.returncode != 0:
                    logger.warning(f"ffmpeg convert failed for job {job_id}: {r.stderr[-300:]}")
                    update_job(job_id, status="error",
                               error="Could not convert this file. Is it a valid video/audio file?")
                    return
                finalize_job(job_id, out_dir)

            elif url:
                audio_req = DownloadRequest(urls=[url], format=output_format, quality="best",
                                            tab="audio", audio_quality=quality)
                opts = build_ydl_opts(job_id, out_dir, audio_req)
                extract_info_robust(url, opts, download=True)
                if rename.strip():
                    for f in collect_outputs(out_dir)[:1]:
                        f.rename(f.with_name(f"{safe_name(rename.strip())}{f.suffix}"))
                finalize_job(job_id, out_dir, "audio")

            else:
                update_job(job_id, status="error", error="No file or URL provided")

        except yt_dlp.utils.DownloadCancelled:
            update_job(job_id, status="cancelled", message="Cancelled")
        except yt_dlp.utils.DownloadError as e:
            logger.warning(f"Convert download failed for job {job_id}: {clean_text(str(e))}")
            update_job(job_id, status="error", error=friendly_extractor_error(url, str(e)))
        except Exception as e:
            logger.exception(f"Unexpected error in convert_worker for job {job_id}")
            update_job(job_id, status="error", error=clean_text(str(e))[:300])

    background_tasks.add_task(convert_worker)
    return {"job_id": job_id}


# ── Playlist info ─────────────────────────────
@app.post("/api/playlist-info")
def playlist_info(req: PlaylistInfoRequest):
    url = normalize_url(req.url)
    if not url:
        raise HTTPException(400, "URL is required")
    try:
        opts = base_ydl_opts()
        opts.update({"extract_flat": "in_playlist", "socket_timeout": 30,
                     "skip_download": True})

        info    = extract_info_robust(url, opts, download=False) or {}
        entries = info.get("entries") or []
        videos  = []
        for e in entries:
            if not e:
                continue
            vurl = e.get("webpage_url") or e.get("url") or ""
            if vurl and not vurl.startswith("http"):
                # flat YouTube entries sometimes carry only the video id
                if (e.get("ie_key") or "").lower() == "youtube" or "youtube" in url:
                    vurl = f"https://www.youtube.com/watch?v={e.get('id') or vurl}"
                else:
                    continue
            thumb = e.get("thumbnail") or ((e.get("thumbnails") or [{}])[-1].get("url", ""))
            videos.append({
                "title":     e.get("title") or "Untitled",
                "url":       vurl,
                "duration":  e.get("duration"),
                "thumbnail": thumb,
            })

        if not videos and info.get("webpage_url"):
            # a single video was pasted — treat it as a one-item list
            videos.append({"title": info.get("title", "Untitled"),
                           "url": info["webpage_url"],
                           "duration": info.get("duration"),
                           "thumbnail": info.get("thumbnail", "")})

        return {
            "title":    info.get("title", "Playlist"),
            "uploader": info.get("uploader") or info.get("channel") or "",
            "count":    len(videos),
            "videos":   videos,
        }
    except yt_dlp.utils.DownloadError as e:
        raise HTTPException(400, friendly_extractor_error(url, str(e)))
    except Exception as e:
        logger.exception(f"Unexpected error in playlist_info for {url}")
        raise HTTPException(400, str(e)[:300])


# ── Playlist download ─────────────────────────
@app.post("/api/playlist-download")
def playlist_download(req: PlaylistDownloadRequest,
                       background_tasks: BackgroundTasks):
    if not req.urls:
        raise HTTPException(400, "No videos selected")
    validate_download_request(req.urls, req.format, req.quality)

    job_id  = create_job("playlist")
    out_dir = job_dir(job_id)
    update_job(job_id, message="Preparing playlist download...")

    video_req = DownloadRequest(
        urls=req.urls, format=req.format, quality=req.quality, tab="video",
        subtitle_lang=req.subtitle_lang, embed_subs=False, audio_quality="192",
    )
    ydl_opts = build_ydl_opts(job_id, out_dir, video_req)
    audio = req.format.lower() in AUDIO_FORMATS

    background_tasks.add_task(
        download_worker, job_id, req.urls, out_dir, ydl_opts,
        False, True, "" if audio else req.format.lower(),
        req.playlist_name or "playlist",
    )
    return {"job_id": job_id}


# ── Extract image URLs from a webpage ────────
class _ImageParser(HTMLParser):
    def __init__(self, base_url: str):
        super().__init__(convert_charrefs=True)
        self.base   = base_url
        self.images: List[dict] = []
        self._seen  = set()

    def _add(self, src: str, alt: str = "", width: str = "", height: str = ""):
        src = (src or "").strip()
        if not src or src.startswith("data:"):
            return
        full = urljoin(self.base, src)            # relative / protocol-relative -> absolute
        if not full.startswith("http") or full in self._seen:
            return
        self._seen.add(full)
        self.images.append({"url": full, "alt": alt, "width": width, "height": height})

    @staticmethod
    def _best_from_srcset(srcset: str) -> str:
        best, best_w = "", -1.0
        for cand in re.split(r"\s*,\s+", (srcset or "").strip()):
            parts = cand.split()
            if not parts:
                continue
            w = 1.0
            if len(parts) > 1:
                m = re.match(r"([\d.]+)[wx]", parts[1])
                if m:
                    w = float(m.group(1))
            if w > best_w:
                best, best_w = parts[0], w
        return best

    def handle_starttag(self, tag, attrs):
        a = {k: (v or "") for k, v in attrs}
        if tag == "base" and a.get("href"):
            self.base = urljoin(self.base, a["href"])
        elif tag == "img":
            srcset = a.get("srcset") or a.get("data-srcset")
            src = (self._best_from_srcset(srcset) if srcset else "") or \
                a.get("src") or a.get("data-src") or a.get("data-lazy-src") or a.get("data-original")
            self._add(src, a.get("alt", ""), a.get("width", ""), a.get("height", ""))
        elif tag == "source" and (a.get("srcset") or a.get("data-srcset")):
            # <picture><source srcset=...> only — <video>/<audio> sources have `src`
            self._add(self._best_from_srcset(a.get("srcset") or a.get("data-srcset")))
        elif tag == "meta":
            key = (a.get("property") or a.get("name") or "").lower()
            if key in ("og:image", "og:image:url", "og:image:secure_url",
                       "twitter:image", "twitter:image:src"):
                self._add(a.get("content", ""), "Page preview image")
        elif tag == "link" and a.get("rel", "").lower() == "image_src":
            self._add(a.get("href", ""), "Page image")


@app.post("/api/extract-images")
def extract_images(req: ExtractImagesRequest):
    url = normalize_url(req.url)
    if not url:
        raise HTTPException(400, "URL is required")
    assert_public_http_url(url)

    images: List[dict] = []
    try:
        request = urllib.request.Request(url, headers={
            "User-Agent": BROWSER_UA,
            "Accept": "text/html,application/xhtml+xml,image/*,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
        })
        with urllib.request.urlopen(request, timeout=20) as r:
            ctype = (r.headers.get("Content-Type") or "").lower()
            final_url = r.geturl()
            if ctype.startswith("image/"):
                # the link itself is a picture
                images = [{"url": final_url, "alt": "", "width": "", "height": ""}]
            else:
                charset = r.headers.get_content_charset() or "utf-8"
                page = r.read(6 * 1024 * 1024).decode(charset, errors="ignore")
                parser = _ImageParser(final_url)
                parser.feed(page)
                images = parser.images
    except HTTPException:
        raise
    except Exception as e:
        logger.warning(f"extract_images page fetch failed for {url}: {e}")

    # Nothing in the HTML (e.g. Instagram/Twitter posts render with JS)?
    # Ask yt-dlp — it knows how to get the media of those sites.
    if not images:
        try:
            opts = base_ydl_opts()
            opts.update({"skip_download": True, "extract_flat": False, "socket_timeout": 20})
            info = extract_info_robust(url, opts, download=False) or {}
            for item in ([info] + list(info.get("entries") or [])):
                if not item:
                    continue
                cands = [item.get("thumbnail")] + [t.get("url") for t in (item.get("thumbnails") or [])[-1:]]
                if item.get("ext") in ("jpg", "jpeg", "png", "webp") and item.get("url"):
                    cands.insert(0, item["url"])
                for c in cands:
                    if c and c.startswith("http") and not any(i["url"] == c for i in images):
                        images.append({"url": c, "alt": item.get("title", ""), "width": "", "height": ""})
        except Exception as e:
            logger.info(f"extract_images yt-dlp fallback found nothing for {url}: {clean_text(str(e))[:120]}")

    if not images:
        raise HTTPException(
            400, "No images found on this page. Some sites load pictures with "
                 "JavaScript — try pasting the direct image link instead.")

    images = images[:200]
    return {"images": images, "count": len(images), "page": url}


# ── Download images ───────────────────────────
_IMG_EXT_BY_CT = {
    "image/jpeg": "jpg", "image/jpg": "jpg", "image/png": "png", "image/webp": "webp",
    "image/gif": "gif", "image/avif": "avif", "image/svg+xml": "svg", "image/bmp": "bmp",
    "image/tiff": "tiff", "image/heic": "heic",
}
_IMG_EXT_FROM_URL = {"jpg", "jpeg", "png", "webp", "gif", "avif", "svg", "bmp", "tiff", "heic"}
MAX_IMAGE_BYTES = 60 * 1024 * 1024


@app.post("/api/download-images")
def download_images_api(req: ImageDownloadRequest,
                         background_tasks: BackgroundTasks):
    if not req.urls:
        raise HTTPException(400, "No URLs provided")
    urls = [normalize_url(u) for u in req.urls if u.strip()]
    for u in urls:
        assert_public_http_url(u)

    job_id  = create_job("images")
    out_dir = job_dir(job_id)
    prefix  = safe_name(req.rename_prefix, "image")
    want    = (req.format or "jpg").lower().lstrip(".")
    want    = "jpg" if want == "jpeg" else want

    def image_worker():
        try:
            total, saved = len(urls), 0
            for i, url in enumerate(urls):
                if jobs.get(job_id, {}).get("status") == "cancelled":
                    return
                try:
                    referer = req.referer or f"{urlparse(url).scheme}://{urlparse(url).netloc}/"
                    r = urllib.request.Request(url, headers={
                        "User-Agent": BROWSER_UA, "Referer": referer,
                        "Accept": "image/avif,image/webp,image/*,*/*;q=0.8"})
                    with urllib.request.urlopen(r, timeout=30) as resp:
                        data  = resp.read(MAX_IMAGE_BYTES + 1)
                        ctype = (resp.headers.get("Content-Type") or "").split(";")[0].strip().lower()
                    if len(data) > MAX_IMAGE_BYTES:
                        raise ValueError("image larger than 60 MB")
                    if not data:
                        raise ValueError("empty response")

                    real_ext = _IMG_EXT_BY_CT.get(ctype)
                    if not real_ext:
                        guess = Path(urlparse(url).path).suffix.lower().lstrip(".")
                        real_ext = "jpg" if guess == "jpeg" else (guess if guess in _IMG_EXT_FROM_URL else "jpg")

                    base = f"{prefix}_{str(i + 1).zfill(3)}"
                    raw  = out_dir / f"{base}.{real_ext}"
                    raw.write_bytes(data)

                    # honour the format the user picked by really converting
                    # (previously PNG bytes were just renamed to .jpg)
                    if want not in ("original", "auto", real_ext) and want in ("jpg", "png", "webp", "gif", "bmp") \
                            and real_ext != "svg":
                        dest = out_dir / f"{base}.{want}"
                        c = subprocess.run(
                            ["ffmpeg", "-y", "-i", str(raw), "-frames:v", "1", str(dest)],
                            capture_output=True, text=True)
                        if c.returncode == 0 and dest.exists():
                            raw.unlink(missing_ok=True)
                        else:
                            dest.unlink(missing_ok=True)   # keep the original-format file
                    saved += 1
                except Exception as e:
                    logger.warning(f"Skipped image {url} in job {job_id}: {e}")

                update_job(job_id, status="downloading",
                           progress=round((i + 1) / total * 90, 1),
                           message=f"Downloading {i + 1}/{total}")

            if saved == 0:
                update_job(job_id, status="error",
                           error="None of the images could be downloaded (the site may block downloads).")
                return
            finalize_job(job_id, out_dir, f"{prefix}_images", force_zip=req.as_zip)

        except Exception as e:
            logger.exception(f"Unexpected error in image_worker for job {job_id}")
            update_job(job_id, status="error", error=str(e)[:300])

    background_tasks.add_task(image_worker)
    return {"job_id": job_id}


# ── SSE progress stream ───────────────────────
@app.get("/api/progress/{job_id}")
async def progress_stream(job_id: str):
    if job_id not in jobs:
        raise HTTPException(404, "Job not found")

    async def event_gen():
        last = None
        idle = 0
        while True:
            job = jobs.get(job_id)
            if job is None:
                yield f"data: {json.dumps({'id': job_id, 'status': 'error', 'progress': 0, 'error': 'Job expired'})}\n\n"
                break
            payload = json.dumps(job)
            if payload != last:
                yield f"data: {payload}\n\n"
                last, idle = payload, 0
            else:
                idle += 1
                if idle % 20 == 0:                  # ~10s keep-alive for proxies
                    yield ": keep-alive\n\n"
            if job.get("status") in TERMINAL_STATUSES:
                break
            await asyncio.sleep(0.5)

    return StreamingResponse(
        event_gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no",
                 "Connection": "keep-alive"},
    )


# ── Cancel job ───────────────────────────────
@app.post("/api/cancel/{job_id}")
def cancel_job(job_id: str):
    if job_id not in jobs:
        raise HTTPException(404, "Job not found")
    if jobs[job_id].get("status") not in TERMINAL_STATUSES:
        jobs[job_id]["status"] = "cancelled"
        jobs[job_id]["message"] = "Cancelled"
    return {"ok": True}


# ── Open folder (only meaningful when running on your own computer) ──
@app.get("/api/open-folder")
def open_folder(request: Request, path: str = ""):
    client = request.client.host if request.client else ""
    if client not in ("127.0.0.1", "::1", "localhost"):
        return {"ok": False, "detail": "Only available when running locally"}
    base   = BASE_DIR.resolve()
    target = Path(path).resolve() if path else base
    # only ever open things inside our own storage directory
    if not target.exists() or (target != base and base not in target.parents):
        target = base
    if target.is_file():
        target = target.parent
    try:
        if platform.system() == "Windows":
            os.startfile(str(target))
        elif platform.system() == "Darwin":
            subprocess.Popen(["open", str(target)])
        else:
            subprocess.Popen(["xdg-open", str(target)])
    except Exception as e:
        logger.warning(f"Could not open folder {target}: {e}")
    return {"ok": True}


# ── Update yt-dlp ─────────────────────────────
@app.post("/api/update-ytdlp")
def update_ytdlp():
    try:
        before = yt_dlp.version.__version__
        result = subprocess.run(
            [sys.executable, "-m", "pip", "install", "--upgrade", "yt-dlp[default]"],
            capture_output=True, text=True, timeout=180,
        )
        if result.returncode != 0:
            raise HTTPException(500, (result.stderr or "pip install failed")[-400:])
        return {
            "message": f"yt-dlp updated (was {before}). Restart the server for the new version to take effect.",
            "output":  result.stdout[-300:],
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(500, str(e))


# ── Video enhance (upload) ────────────────────
@app.post("/api/enhance")
async def enhance_video(
    background_tasks: BackgroundTasks,
    file:          UploadFile = File(...),
    level:         str = Form("medium"),
    resolution:    str = Form("auto"),
    output_format: str = Form("mp4"),
    keep_original: str = Form("1"),
):
    if not file.filename:
        raise HTTPException(400, "No file provided")

    job_id  = create_job("enhance")
    out_dir = job_dir(job_id)
    suffix  = Path(file.filename).suffix or ".mp4"
    input_path = UPLOADS_DIR / f"{job_id}_input{suffix}"
    with open(input_path, "wb") as f:
        shutil.copyfileobj(file.file, f, 1024 * 1024)

    output_format = re.sub(r"[^a-z0-9]", "", output_format.lower()) or "mp4"
    out_path = out_dir / f"{safe_name(Path(file.filename).stem, 'video')}_enhanced.{output_format}"

    update_job(job_id, message="Starting enhancement...",
               filename=out_path.name, filepath=str(out_path))

    background_tasks.add_task(
        _enhance_worker, job_id, str(input_path), str(out_path),
        level, resolution, output_format, keep_original == "1",
    )
    return {"job_id": job_id}


# ── List all jobs (debug) ─────────────────────
@app.get("/api/jobs")
def list_jobs():
    return {"jobs": list(jobs.values()), "count": len(jobs)}


# ── Delete job record ─────────────────────────
@app.delete("/api/jobs/{job_id}")
def delete_job(job_id: str):
    if job_id not in jobs:
        raise HTTPException(404, "Job not found")
    del jobs[job_id]
    _remove_job_files(job_id)
    return {"ok": True}


# ─────────────────────────────────────────────
#  SERVE THE FRONTEND TOO
#  If frontend/index.html sits next to this file, the backend serves it at
#  "/". Then `python app.py` + http://localhost:8000 is a complete app
#  (same origin → no CORS, no API URL to configure), and the same works for
#  a single-service deployment on Render.
# ─────────────────────────────────────────────
FRONTEND_INDEX = Path(__file__).parent / "frontend" / "index.html"

if FRONTEND_INDEX.exists():
    @app.get("/", include_in_schema=False)
    def serve_frontend():
        return FileResponse(str(FRONTEND_INDEX), media_type="text/html")


# ─────────────────────────────────────────────
#  ENTRYPOINT
# ─────────────────────────────────────────────
if __name__ == "__main__":
    import uvicorn
    port = int(os.environ.get("PORT", 8000))
    host = os.environ.get("HOST", "0.0.0.0")
    uvicorn.run("app:app", host=host, port=port, reload=False)
