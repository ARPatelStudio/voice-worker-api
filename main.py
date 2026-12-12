import gc
import os
import re
import secrets
import shutil
import subprocess
import threading
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import List, Literal, Optional

from fastapi import BackgroundTasks, Depends, FastAPI, Header, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

# =========================
# Configuration (Env Overridable)
# =========================
MODELS_DIR = Path(os.getenv("MODELS_DIR", "/app/models"))
BGM_PATH = Path(os.getenv("BGM_PATH", "/app/suspense_bgm.ogg"))
WORK_ROOT = Path(os.getenv("VOICE_WORK_ROOT", "/tmp/voice_worker_jobs"))

MAX_CONCURRENT_JOBS = max(1, int(os.getenv("MAX_CONCURRENT_JOBS", "1")))
JOB_TTL_SECONDS = int(os.getenv("JOB_TTL_SECONDS", "1800"))  # 30 minutes
SWEEP_INTERVAL_SECONDS = int(os.getenv("SWEEP_INTERVAL_SECONDS", "300"))  # 5 minutes
MAX_DIALOGUE_LINES = int(os.getenv("MAX_DIALOGUE_LINES", "50"))
MAX_LINE_CHARS = int(os.getenv("MAX_LINE_CHARS", "1500"))
PIPER_TIMEOUT_SECONDS = int(os.getenv("PIPER_TIMEOUT_SECONDS", "60"))
FFMPEG_TIMEOUT_SECONDS = int(os.getenv("FFMPEG_TIMEOUT_SECONDS", "120"))
API_KEY = os.getenv("API_KEY", "").strip()

# Friendly aliases for Hindi & English voices
VOICE_ALIASES: dict[str, str] = {
    "hindi": "pratham",
    "hindi_male": "pratham",
    "hi_male": "pratham",
    "hindi_female": "priyamvada",
    "hi_female": "priyamvada",
    "en_male": "ryan",
    "en_female": "amy",
}

render_semaphore = threading.Semaphore(MAX_CONCURRENT_JOBS)
stop_sweeper = threading.Event()


# =========================
# Dynamic Voice Discovery & Cleanup Helpers
# =========================
def discover_models() -> dict[str, str]:
    models: dict[str, str] = {}
    if MODELS_DIR.exists():
        for onnx_file in sorted(MODELS_DIR.glob("*.onnx")):
            models[onnx_file.stem.lower()] = str(onnx_file)
    return models


MODELS: dict[str, str] = discover_models()


def resolve_voice_key(requested: str, fallback: str) -> str:
    raw = requested.strip().lower()
    mapped = VOICE_ALIASES.get(raw, raw)
    if mapped in MODELS:
        return mapped
    return fallback


def safe_remove_path(path: str | Path) -> None:
    try:
        target = Path(path)
        if target.is_dir():
            shutil.rmtree(target, ignore_errors=True)
        elif target.exists():
            target.unlink(missing_ok=True)
    except Exception:
        pass


def sanitize_spoken_text(raw_text: str) -> str:
    # Preserves Unicode scripts (including Hindi Devanagari) while removing ASCII control bytes
    cleaned = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", " ", raw_text)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned[:MAX_LINE_CHARS]


def sweep_stale_workspaces() -> None:
    if not WORK_ROOT.exists():
        return
    now = time.time()
    for child in WORK_ROOT.iterdir():
        try:
            age = now - child.stat().st_mtime
            if age > JOB_TTL_SECONDS:
                safe_remove_path(child)
        except Exception:
            pass


def sweeper_loop() -> None:
    while not stop_sweeper.wait(SWEEP_INTERVAL_SECONDS):
        try:
            sweep_stale_workspaces()
        except Exception as exc:
            print(f"⚠️ Cleanup sweeper warning: {exc}")


@asynccontextmanager
async def lifespan(_: FastAPI):
    global MODELS
    WORK_ROOT.mkdir(parents=True, exist_ok=True)
    for child in WORK_ROOT.iterdir():
        safe_remove_path(child)

    MODELS = discover_models()
    print(f"✅ Loaded Piper voices: {list(MODELS.keys())}")

    sweeper_thread = threading.Thread(target=sweeper_loop, daemon=True)
    sweeper_thread.start()
    try:
        yield
    finally:
        stop_sweeper.set()


app = FastAPI(
    title="Universal Multi-Voice (EN + HI) TTS & BGM Microservice",
    version="5.1.0",
    lifespan=lifespan,
)


# =========================
# Optional API Key Security
# =========================
def verify_optional_api_key(
    x_api_key: Optional[str] = Header(default=None),
    authorization: Optional[str] = Header(default=None),
) -> None:
    if not API_KEY:
        return

    candidate = (x_api_key or "").strip()
    if not candidate and authorization and authorization.lower().startswith("bearer "):
        candidate = authorization[7:].strip()

    if not candidate or not secrets.compare_digest(candidate, API_KEY):
        raise HTTPException(status_code=401, detail="Invalid or missing API key.")


# =========================
# Request Schemas (Backward-Compatible + Universal)
# =========================
class DialogueLine(BaseModel):
    voice: str = Field(
        default="ryan",
        description="Voice name: EN ('ryan', 'amy', 'lessac', 'alan') or HI ('pratham', 'priyamvada', 'hindi_male', 'hindi_female')",
    )
    text: str = Field(..., min_length=1, description="Text to speak (use Devanagari script for Hindi voices)")


class TTSRequest(BaseModel):
    dialogues: Optional[List[DialogueLine]] = Field(
        default=None,
        description="List of multi-voice dialogues (primary n8n format)",
    )
    text: Optional[str] = Field(
        default=None,
        description="Optional single-string fallback if dialogues list is omitted",
    )
    voice: str = Field(default="ryan", description="Default voice fallback")
    add_bgm: bool = Field(default=True, description="Whether to mix background music")
    bgm_volume_db: float = Field(default=-14.0, ge=-40.0, le=0.0, description="BGM volume adjustment in dB")
    pause_ms: int = Field(default=300, ge=0, le=3000, description="Silence pause between lines in milliseconds")
    output_format: Literal["wav", "mp3"] = Field(default="wav", description="Output audio format: wav or mp3")


# =========================
# Streaming FFmpeg Helpers (Low-RAM)
# =========================
def run_ffmpeg(cmd: list[str], stage: str) -> None:
    res = subprocess.run(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=FFMPEG_TIMEOUT_SECONDS,
    )
    if res.returncode != 0:
        err = res.stderr.decode("utf-8", errors="ignore")[-600:]
        raise RuntimeError(f"FFmpeg {stage} failed: {err}")


def normalize_segment(raw_wav: Path, norm_wav: Path, pause_ms: int) -> None:
    cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-i", str(raw_wav)]
    if pause_ms > 0:
        pause_sec = round(pause_ms / 1000.0, 3)
        cmd.extend(["-af", f"apad=pad_dur={pause_sec}"])
    cmd.extend(["-ar", "44100", "-ac", "2", "-c:a", "pcm_s16le", str(norm_wav)])
    run_ffmpeg(cmd, "normalize")


# =========================
# Routes
# =========================
@app.get("/")
def root():
    return {
        "status": "ok",
        "service": "universal-voice-worker",
        "voices": list(MODELS.keys()),
        "aliases": {k: v for k, v in VOICE_ALIASES.items() if v in MODELS},
        "bgm_available": BGM_PATH.exists(),
    }


@app.get("/health")
def health_check():
    return {
        "status": "ok",
        "message": "Multi-Voice (EN + HI) & BGM Studio is Ready!",
        "voices": list(MODELS.keys()),
    }


@app.get("/voices")
def list_voices():
    return {
        "voices": list(MODELS.keys()),
        "aliases": {k: v for k, v in VOICE_ALIASES.items() if v in MODELS},
        "bgm_available": BGM_PATH.exists(),
    }


@app.post("/generate-audio", dependencies=[Depends(verify_optional_api_key)])
def generate_audio(request: TTSRequest, background_tasks: BackgroundTasks):
    if not MODELS:
        raise HTTPException(status_code=500, detail="No Piper ONNX voice models found in MODELS_DIR.")

    # Support both multi-line dialogues (n8n) and single-text universal requests
    lines: list[DialogueLine] = []
    if request.dialogues:
        lines = request.dialogues
    elif request.text and request.text.strip():
        lines = [DialogueLine(voice=request.voice, text=request.text.strip())]
    else:
        raise HTTPException(status_code=400, detail="Provide either 'dialogues' list or 'text'.")

    if len(lines) > MAX_DIALOGUE_LINES:
        raise HTTPException(
            status_code=400,
            detail=f"Too many dialogue lines (max allowed: {MAX_DIALOGUE_LINES}).",
        )

    session_id = uuid.uuid4().hex
    job_dir = WORK_ROOT / f"job_{session_id}"
    job_dir.mkdir(parents=True, exist_ok=True)

    default_model = next(iter(MODELS))
    fallback_voice = resolve_voice_key(request.voice, default_model)
    piper_env = {
        **os.environ,
        "OMP_NUM_THREADS": "1",
        "OPENBLAS_NUM_THREADS": "1",
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
    }

    try:
        with render_semaphore:
            print(f"🚀 [{session_id[:8]}] Processing script: {len(lines)} lines (BGM={request.add_bgm})")

            normalized_files: list[Path] = []

            # 1. Generate each dialogue line sequentially & normalize immediately
            for idx, line in enumerate(lines):
                clean_text = sanitize_spoken_text(line.text)
                if not clean_text:
                    continue

                voice_key = resolve_voice_key(line.voice, fallback_voice)
                model_path = MODELS[voice_key]
                raw_wav = job_dir / f"raw_{idx:04d}.wav"
                norm_wav = job_dir / f"norm_{idx:04d}.wav"

                cmd = ["piper", "--model", model_path, "--output_file", str(raw_wav)]
                proc = subprocess.run(
                    cmd,
                    input=clean_text.encode("utf-8"),
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    timeout=PIPER_TIMEOUT_SECONDS,
                    env=piper_env,
                )

                if proc.returncode != 0 or not raw_wav.exists() or raw_wav.stat().st_size == 0:
                    err = proc.stderr.decode("utf-8", errors="ignore")[-400:]
                    raise RuntimeError(f"Piper failed for voice '{voice_key}' on line {idx + 1}: {err}")

                normalize_segment(raw_wav, norm_wav, request.pause_ms)
                safe_remove_path(raw_wav)  # Free disk immediately
                normalized_files.append(norm_wav)

            if not normalized_files:
                raise HTTPException(status_code=400, detail="No valid non-empty dialogue text to synthesize.")

            # 2. Stream-copy concat all normalized dialogue segments (very low CPU & RAM)
            merged_voice = job_dir / "merged_voice.wav"
            if len(normalized_files) == 1:
                shutil.move(str(normalized_files[0]), str(merged_voice))
            else:
                concat_list = job_dir / "concat.txt"
                with open(concat_list, "w", encoding="utf-8") as fh:
                    for seg in normalized_files:
                        fh.write(f"file '{seg.as_posix()}'\n")

                run_ffmpeg(
                    [
                        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                        "-f", "concat", "-safe", "0", "-i", str(concat_list),
                        "-c", "copy", str(merged_voice),
                    ],
                    "concat",
                )
                safe_remove_path(concat_list)
                for seg in normalized_files:
                    safe_remove_path(seg)

            # 3. Mix looped BGM via streaming FFmpeg (or finalize output format directly)
            ext = request.output_format
            final_output = job_dir / f"movie_mix_{session_id[:8]}.{ext}"
            use_bgm = bool(request.add_bgm and BGM_PATH.exists())

            if use_bgm:
                print(f"🎵 [{session_id[:8]}] Streaming BGM mix ({request.bgm_volume_db} dB)...")
                filter_complex = (
                    f"[1:a]volume={request.bgm_volume_db}dB[bgm];"
                    f"[0:a][bgm]amix=inputs=2:duration=first:dropout_transition=0:normalize=0[out]"
                )
                mix_cmd = [
                    "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                    "-i", str(merged_voice),
                    "-stream_loop", "-1", "-i", str(BGM_PATH),
                    "-filter_complex", filter_complex,
                    "-map", "[out]",
                    "-ar", "44100", "-ac", "2",
                ]
                if ext == "mp3":
                    mix_cmd.extend(["-c:a", "libmp3lame", "-b:a", "128k", str(final_output)])
                else:
                    mix_cmd.extend(["-c:a", "pcm_s16le", str(final_output)])

                run_ffmpeg(mix_cmd, "bgm_mix")
                safe_remove_path(merged_voice)
            else:
                if ext == "mp3":
                    run_ffmpeg(
                        [
                            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                            "-i", str(merged_voice),
                            "-c:a", "libmp3lame", "-b:a", "128k", str(final_output),
                        ],
                        "mp3_encode",
                    )
                    safe_remove_path(merged_voice)
                else:
                    shutil.move(str(merged_voice), str(final_output))

        if not final_output.exists() or final_output.stat().st_size == 0:
            raise RuntimeError("Final audio output file was empty.")

        # Delete entire job folder cleanly after FileResponse finishes streaming
        background_tasks.add_task(safe_remove_path, job_dir)
        gc.collect()

        media_type = "audio/mpeg" if ext == "mp3" else "audio/wav"
        return FileResponse(
            path=str(final_output),
            media_type=media_type,
            filename=final_output.name,
        )

    except HTTPException:
        safe_remove_path(job_dir)
        raise
    except subprocess.TimeoutExpired:
        safe_remove_path(job_dir)
        raise HTTPException(status_code=504, detail="Audio synthesis timed out. Try fewer lines.")
    except Exception as exc:
        safe_remove_path(job_dir)
        raise HTTPException(status_code=500, detail=f"Audio generation failed: {exc}")
