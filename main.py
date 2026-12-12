import gc
import json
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
from typing import Any, List, Literal, Optional

from fastapi import BackgroundTasks, Depends, FastAPI, Header, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

# =========================
# Configuration (Env Overridable)
# =========================
MODELS_DIR = Path(os.getenv("MODELS_DIR", "/app/models"))
BGM_DIR = Path(os.getenv("BGM_DIR", "/app/bgm"))
LEGACY_BGM_PATH = Path(os.getenv("BGM_PATH", "/app/suspense_bgm.ogg"))
DEFAULT_BGM_TRACK = os.getenv("DEFAULT_BGM_TRACK", "suspense").strip().lower()
WORK_ROOT = Path(os.getenv("VOICE_WORK_ROOT", "/tmp/voice_worker_jobs"))

MAX_CONCURRENT_JOBS = max(1, int(os.getenv("MAX_CONCURRENT_JOBS", "1")))
JOB_TTL_SECONDS = int(os.getenv("JOB_TTL_SECONDS", "1800"))  # 30 minutes
SWEEP_INTERVAL_SECONDS = int(os.getenv("SWEEP_INTERVAL_SECONDS", "300"))  # 5 minutes
MAX_DIALOGUE_LINES = int(os.getenv("MAX_DIALOGUE_LINES", "50"))
MAX_LINE_CHARS = int(os.getenv("MAX_LINE_CHARS", "1500"))
PIPER_TIMEOUT_SECONDS = int(os.getenv("PIPER_TIMEOUT_SECONDS", "60"))
FFMPEG_TIMEOUT_SECONDS = int(os.getenv("FFMPEG_TIMEOUT_SECONDS", "120"))
API_KEY = os.getenv("API_KEY", "").strip()

SUPPORTED_BGM_EXTS = {".ogg", ".mp3", ".wav", ".m4a", ".flac", ".aac", ".opus"}

# Friendly voice aliases (auto-active only if target model exists in /app/models)
VOICE_ALIASES: dict[str, str] = {
    "hindi": "pratham",
    "hindi_male": "pratham",
    "hi_male": "pratham",
    "hindi_rohan": "rohan",
    "hindi_female": "priyamvada",
    "hi_female": "priyamvada",
    "marathi": "marathi",
    "mr_in": "marathi",
    "telugu": "maya",
    "telugu_female": "maya",
    "te_in": "maya",
    "malayalam": "meera",
    "malayalam_female": "meera",
    "ml_in": "meera",
    "en_male": "ryan",
    "en_female": "amy",
}

# Language name -> ISO family prefix (enables plug-and-play regional routing when any .onnx + .onnx.json are dropped in /app/models)
LANGUAGE_NAME_TO_FAMILY: dict[str, str] = {
    "english": "en",
    "hindi": "hi",
    "marathi": "mr",
    "telugu": "te",
    "malayalam": "ml",
    "tamil": "ta",
    "bengali": "bn",
    "gujarati": "gu",
    "kannada": "kn",
    "punjabi": "pa",
    "nepali": "ne",
    "urdu": "ur",
}

# Genre/mood keywords -> preferred BGM track names (checked in order against /app/bgm/)
BGM_GENRE_KEYWORDS: list[tuple[tuple[str, ...], tuple[str, ...]]] = [
    (("horror", "scary", "ghost", "haunted", "creepy", "thriller"), ("horror", "scary", "dark", "suspense")),
    (("romantic", "romance", "love", "heart"), ("romantic", "love", "soft", "emotional")),
    (("comedy", "funny", "sitcom", "humor", "humour", "joke"), ("comedy", "funny", "upbeat", "happy")),
    (("sci-fi", "scifi", "cyberpunk", "space", "future", "futuristic"), ("scifi", "sci_fi", "cyberpunk", "electronic", "suspense")),
    (("drama", "family", "emotional", "sad", "heartbreak"), ("drama", "emotional", "sad", "piano")),
    (("motivational", "motivation", "success", "inspire", "inspirational"), ("motivational", "inspirational", "epic", "upbeat")),
    (("adventure", "wild west", "western", "action", "mystery"), ("adventure", "western", "action", "epic", "suspense")),
]

catalog_lock = threading.Lock()
render_semaphore = threading.Semaphore(MAX_CONCURRENT_JOBS)
stop_sweeper = threading.Event()

MODELS: dict[str, str] = {}
MODEL_DETAILS: dict[str, dict[str, Any]] = {}
BGM_TRACKS: dict[str, str] = {}


# =========================
# Dynamic Discovery Helpers (Voices + BGM Tracks)
# =========================
def _read_model_metadata(onnx_file: Path) -> dict[str, Any]:
    meta: dict[str, Any] = {
        "language_code": "unknown",
        "language_family": "unknown",
        "language_name": "Unknown",
        "num_speakers": 1,
    }
    config_file = Path(f"{onnx_file}.json")
    if not config_file.exists():
        return meta

    try:
        raw = json.loads(config_file.read_text(encoding="utf-8"))
        lang = raw.get("language") or {}
        if isinstance(lang, dict):
            code = str(lang.get("code") or "").strip()
            family = str(lang.get("family") or (code.split("_")[0] if code else "")).strip().lower()
            name = str(lang.get("name_english") or lang.get("name_native") or "").strip()
            if code:
                meta["language_code"] = code
            if family:
                meta["language_family"] = family
            if name:
                meta["language_name"] = name

        # Fallback to espeak voice code when language block is minimal
        if meta["language_family"] == "unknown":
            espeak_voice = str((raw.get("espeak") or {}).get("voice") or "").strip().lower()
            if espeak_voice:
                meta["language_family"] = espeak_voice.split("-")[0].split("_")[0]

        num_speakers = raw.get("num_speakers")
        if isinstance(num_speakers, int) and num_speakers >= 1:
            meta["num_speakers"] = num_speakers
    except Exception:
        pass
    return meta


def discover_models() -> tuple[dict[str, str], dict[str, dict[str, Any]]]:
    models: dict[str, str] = {}
    details: dict[str, dict[str, Any]] = {}
    if MODELS_DIR.exists():
        for onnx_file in sorted(MODELS_DIR.glob("*.onnx")):
            # Require companion .onnx.json to prevent broken Piper runs
            if not Path(f"{onnx_file}.json").exists():
                print(f"⚠️ Skipping {onnx_file.name}: missing {onnx_file.name}.json")
                continue
            key = onnx_file.stem.lower()
            models[key] = str(onnx_file)
            details[key] = _read_model_metadata(onnx_file)
    return models, details


def discover_bgm_tracks() -> dict[str, str]:
    tracks: dict[str, str] = {}
    if BGM_DIR.exists():
        for audio_file in sorted(BGM_DIR.iterdir()):
            if audio_file.is_file() and audio_file.suffix.lower() in SUPPORTED_BGM_EXTS:
                key = audio_file.stem.lower()
                tracks[key] = str(audio_file)

    # Backward compatibility with legacy single BGM_PATH
    if LEGACY_BGM_PATH.exists() and LEGACY_BGM_PATH.is_file():
        legacy_key = LEGACY_BGM_PATH.stem.lower()
        if legacy_key == "suspense_bgm":
            tracks.setdefault("suspense", str(LEGACY_BGM_PATH))
        else:
            tracks.setdefault(legacy_key, str(LEGACY_BGM_PATH))

    return tracks


def refresh_catalogs() -> tuple[dict[str, str], dict[str, dict[str, Any]], dict[str, str]]:
    models, details = discover_models()
    bgm_tracks = discover_bgm_tracks()
    with catalog_lock:
        MODELS.clear()
        MODELS.update(models)
        MODEL_DETAILS.clear()
        MODEL_DETAILS.update(details)
        BGM_TRACKS.clear()
        BGM_TRACKS.update(bgm_tracks)
        return dict(MODELS), dict(MODEL_DETAILS), dict(BGM_TRACKS)


def get_catalogs_snapshot() -> tuple[dict[str, str], dict[str, dict[str, Any]], dict[str, str]]:
    with catalog_lock:
        return dict(MODELS), dict(MODEL_DETAILS), dict(BGM_TRACKS)


def resolve_voice_key(
    requested: str,
    fallback: str,
    models: dict[str, str],
    details: dict[str, dict[str, Any]],
) -> str:
    raw = requested.strip().lower()
    if not raw:
        return fallback

    # 1. Direct filename match or explicit alias
    mapped = VOICE_ALIASES.get(raw, raw)
    if mapped in models:
        return mapped

    # 2. Match by regional language name or ISO code (e.g. "marathi", "mr", "mr_in", "telugu", "te", "malayalam", "ml")
    target_family = LANGUAGE_NAME_TO_FAMILY.get(raw, raw.split("_")[0].split("-")[0])
    for voice_name, meta in details.items():
        if str(meta.get("language_code", "")).lower() == raw or str(meta.get("language_family", "")).lower() == target_family:
            return voice_name

    # 3. Partial name match (e.g. "pratham" inside "hi_in-pratham-medium")
    for voice_name in models:
        if raw in voice_name:
            return voice_name

    return fallback


def resolve_bgm_track(
    requested_track: Optional[str],
    bgm_tracks: dict[str, str],
) -> tuple[Optional[str], Optional[str]]:
    """Returns (track_name, file_path) or (None, None) if disabled/unavailable."""
    if not bgm_tracks:
        return None, None

    raw = (requested_track or "").strip().lower()
    if raw in {"none", "off", "false", "no"}:
        return None, None

    # 1. Exact stem match (e.g. "comedy", "horror", "romantic", "suspense")
    if raw and raw != "auto":
        if raw in bgm_tracks:
            return raw, bgm_tracks[raw]

        # 2. Direct substring match against available filenames in /app/bgm/
        for name, path in bgm_tracks.items():
            if name in raw or raw in name:
                return name, path

        # 3. Smart genre/mood keyword mapping (works directly with n8n Topic Selector genres)
        for triggers, candidates in BGM_GENRE_KEYWORDS:
            if any(trigger in raw for trigger in triggers):
                for candidate in candidates:
                    if candidate in bgm_tracks:
                        return candidate, bgm_tracks[candidate]
                    for name, path in bgm_tracks.items():
                        if candidate in name:
                            return name, path

    # 4. Graceful fallback to default track (or first available track)
    if DEFAULT_BGM_TRACK in bgm_tracks:
        return DEFAULT_BGM_TRACK, bgm_tracks[DEFAULT_BGM_TRACK]

    first_name = next(iter(bgm_tracks))
    return first_name, bgm_tracks[first_name]


# =========================
# Cleanup & Text Helpers
# =========================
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
    # Preserves all Indian Unicode scripts (Devanagari, Telugu, Malayalam, Tamil, Bengali, etc.)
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
    WORK_ROOT.mkdir(parents=True, exist_ok=True)
    for child in WORK_ROOT.iterdir():
        safe_remove_path(child)

    models, _, bgm_tracks = refresh_catalogs()
    print(f"✅ Loaded Piper voices ({len(models)}): {list(models.keys())}")
    print(f"🎵 Loaded BGM tracks ({len(bgm_tracks)}): {list(bgm_tracks.keys())}")

    sweeper_thread = threading.Thread(target=sweeper_loop, daemon=True)
    sweeper_thread.start()
    try:
        yield
    finally:
        stop_sweeper.set()


app = FastAPI(
    title="Universal Pan-India Multi-Voice (EN + HI + MR + TE + ML) & Multi-BGM Microservice",
    version="6.1.0",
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
# Request Schemas (Backward-Compatible + Pan-India Regional + Multi-Speaker + Multi-BGM)
# =========================
class DialogueLine(BaseModel):
    voice: str = Field(
        default="ryan",
        description="Voice name, alias, or language (e.g. 'ryan', 'amy', 'pratham', 'priyamvada', 'rohan', 'marathi', 'maya'/'telugu', 'meera'/'malayalam', or any .onnx in /app/models)",
    )
    text: str = Field(..., min_length=1, description="Text to speak (use native Unicode script for Indian voices)")
    speaker: Optional[int] = Field(
        default=None,
        ge=0,
        description="Optional speaker ID for multi-speaker Piper models (ignored on single-speaker voices)",
    )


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
    speaker: Optional[int] = Field(default=None, ge=0, description="Optional default speaker ID for single-text fallback")
    add_bgm: bool = Field(default=True, description="Whether to mix background music")
    bgm_track: Optional[str] = Field(
        default=None,
        description="BGM track name in /app/bgm/ (e.g. 'suspense', 'horror', 'comedy', 'romantic', 'none') or genre string",
    )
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
    models, details, bgm_tracks = get_catalogs_snapshot()
    return {
        "status": "ok",
        "service": "universal-voice-worker",
        "voices": list(models.keys()),
        "voice_details": details,
        "aliases": {k: v for k, v in VOICE_ALIASES.items() if v in models},
        "bgm_tracks": list(bgm_tracks.keys()),
        "default_bgm_track": DEFAULT_BGM_TRACK,
        "bgm_available": bool(bgm_tracks),
    }


@app.get("/health")
def health_check():
    models, _, bgm_tracks = get_catalogs_snapshot()
    return {
        "status": "ok",
        "message": "Universal Pan-India Multi-Voice & Multi-BGM Studio is Ready!",
        "voices": list(models.keys()),
        "bgm_tracks": list(bgm_tracks.keys()),
    }


@app.get("/voices")
def list_voices():
    models, details, bgm_tracks = refresh_catalogs()
    return {
        "models_dir": str(MODELS_DIR),
        "count": len(models),
        "voices": list(models.keys()),
        "details": details,
        "aliases": {k: v for k, v in VOICE_ALIASES.items() if v in models},
        "bgm_tracks": list(bgm_tracks.keys()),
    }


@app.get("/bgm")
def list_bgm():
    _, _, bgm_tracks = refresh_catalogs()
    return {
        "bgm_dir": str(BGM_DIR),
        "default_track": DEFAULT_BGM_TRACK,
        "tracks": list(bgm_tracks.keys()),
        "count": len(bgm_tracks),
    }


@app.post("/generate-audio", dependencies=[Depends(verify_optional_api_key)])
def generate_audio(request: TTSRequest, background_tasks: BackgroundTasks):
    models, details, bgm_tracks = get_catalogs_snapshot()

    # On-demand rescan if a newly added voice or BGM track isn't in cache yet
    requested_voices = {line.voice.strip().lower() for line in (request.dialogues or [])}
    if request.voice:
        requested_voices.add(request.voice.strip().lower())
    missing_voice = any(v not in models and VOICE_ALIASES.get(v, v) not in models for v in requested_voices if v)
    req_bgm = (request.bgm_track or "").strip().lower()
    missing_bgm = bool(req_bgm and req_bgm not in {"none", "off", "false", "no", "auto"} and req_bgm not in bgm_tracks)

    if not models or missing_voice or missing_bgm:
        models, details, bgm_tracks = refresh_catalogs()

    if not models:
        raise HTTPException(status_code=500, detail="No Piper ONNX voice models found in MODELS_DIR.")

    # Support both multi-line dialogues (n8n) and single-text universal requests
    lines: list[DialogueLine] = []
    if request.dialogues:
        lines = request.dialogues
    elif request.text and request.text.strip():
        lines = [DialogueLine(voice=request.voice, text=request.text.strip(), speaker=request.speaker)]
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

    default_model = "ryan" if "ryan" in models else next(iter(models))
    fallback_voice = resolve_voice_key(request.voice, default_model, models, details)
    selected_bgm_name: Optional[str] = None
    selected_bgm_path: Optional[str] = None

    if request.add_bgm:
        selected_bgm_name, selected_bgm_path = resolve_bgm_track(request.bgm_track, bgm_tracks)

    piper_env = {
        **os.environ,
        "OMP_NUM_THREADS": "1",
        "OPENBLAS_NUM_THREADS": "1",
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
    }

    used_voices: list[str] = []

    try:
        with render_semaphore:
            print(
                f"🚀 [{session_id[:8]}] Script: {len(lines)} lines | "
                f"BGM: {selected_bgm_name or 'off'} ({request.bgm_volume_db} dB)"
            )

            normalized_files: list[Path] = []

            # 1. Generate each dialogue line sequentially & normalize immediately
            for idx, line in enumerate(lines):
                clean_text = sanitize_spoken_text(line.text)
                if not clean_text:
                    continue

                voice_key = resolve_voice_key(line.voice, fallback_voice, models, details)
                if voice_key not in used_voices:
                    used_voices.append(voice_key)

                model_path = models[voice_key]
                voice_meta = details.get(voice_key, {})
                num_speakers = int(voice_meta.get("num_speakers", 1) or 1)

                raw_wav = job_dir / f"raw_{idx:04d}.wav"
                norm_wav = job_dir / f"norm_{idx:04d}.wav"

                cmd = ["piper", "--model", model_path, "--output_file", str(raw_wav)]
                if line.speaker is not None and num_speakers > 1:
                    safe_speaker = min(line.speaker, num_speakers - 1)
                    cmd.extend(["--speaker", str(safe_speaker)])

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

            # 2. Stream-copy concat all normalized dialogue segments (low CPU & RAM)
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

            # 3. Mix looped custom BGM via streaming FFmpeg (normalizes any BGM format to 44.1kHz stereo)
            ext = request.output_format
            final_output = job_dir / f"movie_mix_{session_id[:8]}.{ext}"

            if selected_bgm_path and os.path.exists(selected_bgm_path):
                print(f"🎵 [{session_id[:8]}] Streaming BGM mix: {selected_bgm_name} ({request.bgm_volume_db} dB)...")
                filter_complex = (
                    f"[1:a]aresample=44100,aformat=channel_layouts=stereo,volume={request.bgm_volume_db}dB[bgm];"
                    f"[0:a][bgm]amix=inputs=2:duration=first:dropout_transition=0:normalize=0[out]"
                )
                mix_cmd = [
                    "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                    "-i", str(merged_voice),
                    "-stream_loop", "-1", "-i", selected_bgm_path,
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

        background_tasks.add_task(safe_remove_path, job_dir)
        gc.collect()

        media_type = "audio/mpeg" if ext == "mp3" else "audio/wav"
        response_headers = {
            "X-BGM-Track": selected_bgm_name or "none",
            "X-Voices-Used": ",".join(used_voices),
        }
        return FileResponse(
            path=str(final_output),
            media_type=media_type,
            filename=final_output.name,
            headers=response_headers,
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
