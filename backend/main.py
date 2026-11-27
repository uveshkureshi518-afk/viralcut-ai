import json
import logging
import os
import re
import shutil
import subprocess
import threading
import uuid
import zipfile
from pathlib import Path

import httpx
import yt_dlp
from dotenv import load_dotenv
from fastapi import FastAPI, File, Form, Header, HTTPException, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, ValidationError

load_dotenv()
DATA = Path(os.getenv("DATA_DIR", "jobs")).resolve()
DATA.mkdir(exist_ok=True)
MAX_MIN = int(os.getenv("MAX_VIDEO_MINUTES", "90"))
MAX_UPLOAD_MB = int(os.getenv("MAX_UPLOAD_MB", "1000"))
OUT_H = int(os.getenv("OUT_HEIGHT", "1920")) // 2 * 2  # 1920 = 1080x1920; lower it (e.g. 1280) on weak servers
OUT_W = OUT_H * 9 // 16 // 2 * 2
PRESET = os.getenv("RENDER_PRESET", "veryfast")
THREADS = os.getenv("FFMPEG_THREADS", "0")
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-2.5-flash")
WHISPER_MODEL = os.getenv("WHISPER_MODEL", "whisper-large-v3-turbo")
SLOT = threading.Semaphore(int(os.getenv("MAX_PARALLEL_JOBS", "1")))
CHUNK = 600  # seconds of audio per Whisper request (keeps files far below Groq's upload limit)
JOBS: dict[str, dict] = {}
log = logging.getLogger("viralcut")

app = FastAPI(title="ViralCut AI")
app.add_middleware(
    CORSMiddleware,
    allow_origins=os.getenv("CORS_ORIGINS", "http://localhost:5173").split(","),
    allow_methods=["*"],
    allow_headers=["*"],
)


class JobIn(BaseModel):
    url: str
    mode: str = Field("podcast", pattern="^(gaming|podcast)$")
    language: str = Field("auto", pattern="^(auto|hi|en|hinglish)$")
    clips: int = Field(6, ge=5, le=10)
    rights_confirmed: bool = False


class PipelineError(Exception):
    """Error whose message is safe to show to the user."""


def run(cmd: list[str], cwd: Path | None = None) -> None:
    p = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True)
    if p.returncode:
        log.error("%s failed: %s", cmd[0], p.stderr[-800:])
        raise PipelineError(f"{cmd[0]} failed while processing the video.")


def progress(job: dict, pct: int, stage: str) -> None:
    job.update(progress=pct, stage=stage)


def api_error(r: httpx.Response, name: str) -> None:
    if r.status_code == 429:
        raise PipelineError(f"{name} quota or rate limit reached. Wait a few minutes or use your own {name} key.")
    if r.status_code in (400, 401, 403):
        raise PipelineError(f"{name} rejected the request. Check that your {name} API key is valid.")
    if r.status_code >= 400:
        raise PipelineError(f"{name} returned an error ({r.status_code}). Try again later.")


def duration(path: Path) -> float:
    p = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)],
                       capture_output=True, text=True)
    try:
        return float(p.stdout.strip())
    except ValueError:
        raise PipelineError("This file is not a readable video.")


# ---------- pipeline steps ----------

def download(url: str, folder: Path) -> Path:
    opts = {
        "format": "bv*[height<=1080]+ba/b[height<=1080]/b",
        "merge_output_format": "mp4",
        "outtmpl": str(folder / "source.%(ext)s"),
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
    }
    try:
        with yt_dlp.YoutubeDL(opts) as y:
            info = y.extract_info(url, download=False)
            if info.get("is_live"):
                raise PipelineError("Live streams are not supported.")
            if (info.get("duration") or 0) > MAX_MIN * 60:
                raise PipelineError(f"Video is longer than {MAX_MIN} minutes.")
            y.process_ie_result(info, download=True)
    except yt_dlp.utils.DownloadError as e:
        log.error("yt-dlp: %s", e)
        raise PipelineError(
            "YouTube would not provide this video. It may be private, age/region restricted, "
            "or YouTube is blocking this server (bot check)."
        )
    src = folder / "source.mp4"
    if not src.exists():
        raise PipelineError("Download finished but no video file was produced.")
    return src


def transcribe(src: Path, folder: Path, lang: str, key: str) -> list[dict]:
    run(["ffmpeg", "-y", "-i", str(src), "-vn", "-ac", "1", "-ar", "16000", "-c:a", "libmp3lame", "-b:a", "32k",
         "-f", "segment", "-segment_time", str(CHUNK), "-reset_timestamps", "1", str(folder / "a%03d.mp3")])
    words: list[dict] = []
    for i, part in enumerate(sorted(folder.glob("a*.mp3"))):
        data = {"model": WHISPER_MODEL, "response_format": "verbose_json", "timestamp_granularities[]": "word"}
        if lang == "en":
            data["language"] = "en"
        elif lang in ("hi", "hinglish"):
            data["language"] = "hi"
        if lang == "hinglish":  # Roman-script prompt nudges Whisper to write Hindi in English letters
            data["prompt"] = "Yeh video bahut mast hai, chalo shuru karte hain. Aaj hum kuch naya try karenge."
        r = httpx.post(
            "https://api.groq.com/openai/v1/audio/transcriptions",
            headers={"Authorization": f"Bearer {key}"},
            data=data,
            files={"file": (part.name, part.read_bytes(), "audio/mpeg")},
            timeout=300,
        )
        api_error(r, "Groq")
        for w in r.json().get("words", []):
            words.append({"w": w["word"].strip(), "s": w["start"] + i * CHUNK, "e": w["end"] + i * CHUNK})
    if not words:
        raise PipelineError("No speech detected in this video.")
    return words


def find_moments(words: list[dict], n: int, key: str) -> list[dict]:
    lines, buf = [], []
    for w in words:
        buf.append(w)
        if len(buf) >= 12 or w["w"].endswith((".", "?", "!", "\u0964")):
            lines.append(f"[{buf[0]['s']:.1f}] " + " ".join(x["w"] for x in buf))
            buf = []
    if buf:
        lines.append(f"[{buf[0]['s']:.1f}] " + " ".join(x["w"] for x in buf))
    prompt = (
        f"You are a viral short-form video editor. From this timestamped transcript (seconds), pick the {n} best "
        "self-contained moments for YouTube Shorts: strong hook in the first seconds, clear payoff, funny, emotional "
        "or insightful. Each must be 20-60 seconds, non-overlapping, and start at the beginning of a sentence. "
        'Reply with a JSON array only: [{"start": number, "end": number, "title": "catchy title under 60 chars", '
        '"score": 0-100, "reason": "one short sentence"}]\n\n' + "\n".join(lines)
    )
    r = httpx.post(
        f"https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_MODEL}:generateContent",
        headers={"x-goog-api-key": key},
        json={"contents": [{"parts": [{"text": prompt}]}],
              "generationConfig": {"responseMimeType": "application/json", "temperature": 0.4}},
        timeout=180,
    )
    api_error(r, "Gemini")
    try:
        items = json.loads(r.json()["candidates"][0]["content"]["parts"][0]["text"])
    except (KeyError, IndexError, ValueError):
        raise PipelineError("Gemini returned an unreadable answer. Try again.")
    end_of_video = words[-1]["e"] + 1
    out, last = [], 0.0
    for m in sorted((m for m in items if isinstance(m, dict)), key=lambda m: float(m.get("start", 0))):
        try:
            s, e = float(m["start"]), min(float(m["end"]), end_of_video)
        except (KeyError, TypeError, ValueError):
            continue
        e = min(e, s + 90)
        if e - s < 10 or s < last:
            continue
        out.append({"start": s, "end": e, "title": str(m.get("title", "Clip"))[:80],
                    "score": int(m.get("score") or 0), "reason": str(m.get("reason", ""))[:200]})
        last = e
    return out[:n]


ASS_HEAD = """[Script Info]
ScriptType: v4.00+
PlayResX: 1080
PlayResY: 1920
WrapStyle: 2

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Cap,Noto Sans,84,&H00FFFFFF,&H00FFFFFF,&H00000000,&H80000000,-1,0,0,0,100,100,0,0,1,7,2,2,60,60,520,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""


def ass_time(t: float) -> str:
    t = max(t, 0.0)
    return f"{int(t // 3600)}:{int(t % 3600 // 60):02d}:{t % 60:05.2f}"


def make_ass(words: list[dict], start: float, end: float, path: Path) -> None:
    ws = [{"w": re.sub(r"[{}\\]", "", x["w"]).upper(), "s": x["s"] - start, "e": x["e"] - start}
          for x in words if start <= x["s"] < end]
    lines = []
    for i in range(0, len(ws), 3):  # 3 words per caption; the spoken word is highlighted and enlarged
        grp = ws[i:i + 3]
        for j, cur in enumerate(grp):
            stop = grp[j + 1]["s"] if j + 1 < len(grp) else cur["e"] + 0.1
            text = " ".join(
                ("{\\c&H00E5FF&\\fscx115\\fscy115}" + x["w"] + "{\\r}") if k == j else x["w"]
                for k, x in enumerate(grp)
            )
            lines.append(f"Dialogue: 0,{ass_time(cur['s'])},{ass_time(stop)},Cap,,0,0,0,,{text}")
    path.write_text(ASS_HEAD + "\n".join(lines), encoding="utf-8")


def render(src: Path, folder: Path, n: int, c: dict, words: list[dict], mode: str) -> None:
    ass = folder / f"c{n}.ass"
    make_ass(words, c["start"], c["end"], ass)
    out = f"clip_{n}.mp4"
    if mode == "gaming":  # whole gameplay frame stays visible over a blurred copy of itself
        vf = (f"[0:v]split[a][b];[a]scale={OUT_W}:{OUT_H}:force_original_aspect_ratio=increase,crop={OUT_W}:{OUT_H},boxblur=25:3[bg];"
              f"[b]scale={OUT_W}:-2[fg];[bg][fg]overlay=(W-w)/2:(H-h)/2[m];[m]ass={ass.name}[v]")
    else:  # podcast: fill the vertical frame
        vf = f"[0:v]scale={OUT_W}:{OUT_H}:force_original_aspect_ratio=increase,crop={OUT_W}:{OUT_H}[m];[m]ass={ass.name}[v]"
    run(["ffmpeg", "-y", "-ss", f"{c['start']:.2f}", "-i", str(src), "-t", f"{c['end'] - c['start']:.2f}",
         "-filter_complex", vf, "-map", "[v]", "-map", "0:a:0?",
         "-af", "highpass=f=80,loudnorm=I=-14:TP=-1.5:LRA=11",
         "-threads", THREADS, "-c:v", "libx264", "-preset", PRESET, "-crf", "21", "-pix_fmt", "yuv420p", "-r", "30",
         "-c:a", "aac", "-b:a", "160k", "-ar", "44100", "-movflags", "+faststart", out], cwd=folder)


def keepalive(stop: threading.Event) -> None:
    """Render sets RENDER_EXTERNAL_URL; pinging it while a job runs stops the free instance sleeping mid-job."""
    url = os.getenv("RENDER_EXTERNAL_URL")
    while url and not stop.wait(240):
        try:
            httpx.get(f"{url}/api/health", timeout=20)
        except httpx.HTTPError:
            pass


def pipeline(jid: str, body: JobIn, gemini_key: str, groq_key: str, uploaded: Path | None = None) -> None:
    job, folder = JOBS[jid], DATA / jid
    stop = threading.Event()
    threading.Thread(target=keepalive, args=(stop,), daemon=True).start()
    try:
        progress(job, 1, "Waiting for a free worker")
        with SLOT:
            job["status"] = "running"
            if uploaded:
                progress(job, 5, "Checking video")
                if duration(uploaded) > MAX_MIN * 60:
                    raise PipelineError(f"Video is longer than {MAX_MIN} minutes.")
                src = uploaded
            else:
                progress(job, 5, "Downloading video")
                src = download(body.url.strip(), folder)
            progress(job, 25, "Transcribing speech")
            words = transcribe(src, folder, body.language, groq_key)
            progress(job, 50, "Finding the best moments")
            moments = find_moments(words, body.clips, gemini_key)
            if not moments:
                raise PipelineError("The AI could not find usable moments in this video.")
            for i, m in enumerate(moments, 1):
                progress(job, 55 + int(40 * (i - 1) / len(moments)), f"Rendering clip {i} of {len(moments)}")
                render(src, folder, i, m, words, body.mode)
                job["clips"].append({"n": i, **m, "duration": round(m["end"] - m["start"], 1)})
            job.update(status="done", progress=100, stage="Done")
    except PipelineError as e:
        job.update(status="error", error=str(e))
    except httpx.HTTPError:
        job.update(status="error", error="Could not reach Gemini/Groq. Check the server's internet connection and try again.")
    except Exception:
        log.exception("job %s failed", jid)
        job.update(status="error", error="Unexpected server error. Check the server logs.")
    finally:
        stop.set()
        for pattern in ("source.*", "a*.mp3", "*.ass"):
            for f in folder.glob(pattern):
                f.unlink(missing_ok=True)


# ---------- API ----------

@app.get("/api/health")
def health():
    return {"ffmpeg": bool(shutil.which("ffmpeg")),
            "server_keys": bool(os.getenv("GEMINI_API_KEY") and os.getenv("GROQ_API_KEY"))}


def preflight(rights: bool, gemini_hdr: str | None, groq_hdr: str | None) -> tuple[str, str]:
    if not rights:
        raise HTTPException(400, "Confirm that you own this video or have permission to reuse it.")
    if not shutil.which("ffmpeg"):
        raise HTTPException(500, "FFmpeg is not installed on the server.")
    gemini = gemini_hdr or os.getenv("GEMINI_API_KEY")
    groq = groq_hdr or os.getenv("GROQ_API_KEY")
    if not gemini or not groq:
        raise HTTPException(400, "Add your Gemini and Groq API keys in the API keys panel.")
    return gemini, groq


@app.post("/api/jobs")
def create_job(body: JobIn, x_gemini_key: str | None = Header(None), x_groq_key: str | None = Header(None)):
    if not re.match(r"^https?://(www\.|m\.)?(youtube\.com|youtu\.be)/", body.url.strip()):
        raise HTTPException(400, "Enter a valid YouTube URL.")
    gemini, groq = preflight(body.rights_confirmed, x_gemini_key, x_groq_key)
    jid = uuid.uuid4().hex
    (DATA / jid).mkdir()
    JOBS[jid] = {"id": jid, "status": "queued", "progress": 0, "stage": "Queued", "clips": [], "error": None}
    threading.Thread(target=pipeline, args=(jid, body, gemini, groq), daemon=True).start()
    return {"id": jid}


@app.get("/api/jobs/{jid}")
def get_job(jid: str):
    if jid not in JOBS:
        raise HTTPException(404, "Job not found. The server may have restarted.")
    return JOBS[jid]


@app.get("/api/jobs/{jid}/clips/{n}")
def get_clip(jid: str, n: int, download: bool = False):
    p = DATA / jid / f"clip_{n}.mp4"
    if jid not in JOBS or not p.exists():
        raise HTTPException(404, "Clip not found.")
    return FileResponse(p, media_type="video/mp4", filename=f"viralcut_{n}.mp4" if download else None)


@app.get("/api/jobs/{jid}/zip")
def get_zip(jid: str):
    files = sorted((DATA / jid).glob("clip_*.mp4")) if jid in JOBS else []
    if not files:
        raise HTTPException(404, "No clips available yet.")
    z = DATA / jid / "viralcut_clips.zip"
    with zipfile.ZipFile(z, "w", zipfile.ZIP_STORED) as zf:
        for f in files:
            zf.write(f, f.name)
    return FileResponse(z, media_type="application/zip", filename="viralcut_clips.zip")


@app.post("/api/jobs/upload")
async def upload_job(
    file: UploadFile = File(...),
    mode: str = Form("podcast"),
    language: str = Form("auto"),
    clips: int = Form(6),
    rights_confirmed: bool = Form(False),
    x_gemini_key: str | None = Header(None),
    x_groq_key: str | None = Header(None),
):
    try:
        body = JobIn(url="upload", mode=mode, language=language, clips=clips, rights_confirmed=rights_confirmed)
    except ValidationError:
        raise HTTPException(400, "Invalid options.")
    gemini, groq = preflight(body.rights_confirmed, x_gemini_key, x_groq_key)
    jid = uuid.uuid4().hex
    folder = DATA / jid
    folder.mkdir()
    ext = re.sub(r"[^a-z0-9]", "", Path(file.filename or "").suffix.lower())[:5] or "mp4"
    dest = folder / f"source.{ext}"
    size, limit = 0, MAX_UPLOAD_MB << 20
    with dest.open("wb") as out:
        while chunk := await file.read(1 << 20):
            size += len(chunk)
            if size > limit:
                break
            out.write(chunk)
    if size > limit:
        shutil.rmtree(folder, ignore_errors=True)
        raise HTTPException(413, f"File is larger than {MAX_UPLOAD_MB} MB.")
    JOBS[jid] = {"id": jid, "status": "queued", "progress": 0, "stage": "Queued", "clips": [], "error": None}
    threading.Thread(target=pipeline, args=(jid, body, gemini, groq, dest), daemon=True).start()
    return {"id": jid}


STATIC = Path(__file__).parent / "static"
if STATIC.is_dir():  # built frontend (Docker image) is served from the same origin as the API
    app.mount("/", StaticFiles(directory=STATIC, html=True), name="web")
