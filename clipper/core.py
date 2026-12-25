from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from dataclasses import asdict, dataclass, fields
from pathlib import Path

def application_root():
    if os.environ.get("CLIPPING_HOME"):
        return Path(os.environ["CLIPPING_HOME"]).expanduser().resolve()
    if getattr(sys,"frozen",False):
        folder=Path(sys.executable).resolve().parent
        return folder.parent if folder.name.lower()=="app" and (folder.parent/"settings.json").exists() else folder
    return Path(__file__).resolve().parent.parent


ROOT = application_root()
BUNDLE = Path(os.environ.get("CLIPPING_RESOURCES") or getattr(sys,"_MEIPASS",ROOT))
DATA = ROOT / "data"
OUTPUT = ROOT / "output clips"
LOG = logging.getLogger("clipper")
NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0


@dataclass
class Config:
    game: str = "GTA V"
    platforms: tuple = ("twitch", "youtube")
    max_concurrent_streams: int = 3
    minimum_followers: int = 500000
    minimum_live_viewers: int = 8000
    famous_only: bool = True
    cta_text: str = "LIKE  •  SHARE  •  FOLLOW  •  SUBSCRIBE"
    minimum_highlight_score: float = 5.5
    render_version: int = 2
    preferred_language: str = "en"
    minimum_source_height: int = 1080
    clip_seconds: int = 40
    pre_roll_seconds: int = 26
    cooldown_seconds: int = 65
    best_moment_interval_seconds: int = 120
    minimum_best_moment_score: float = 1.25
    buffer_minutes: int = 12
    segment_seconds: int = 6
    chat_spike_multiplier: float = 2.5
    chat_minimum_messages: int = 5
    whisper_model: str = "small"
    whisper_device: str = "cpu"
    whisper_compute_type: str = "int8"
    render_threads: int = 4
    add_music: bool = True
    music_volume: float = .045
    max_pending_clips: int = 5
    max_buffer_gb: float = 6
    minimum_free_gb: float = 4
    rediscover_seconds: int = 120
    port: int = 8765

    @classmethod
    def load(cls):
        path = ROOT / "settings.json"
        if not path.exists() and (BUNDLE/"default_settings.json").exists():
            shutil.copyfile(BUNDLE/"default_settings.json",path)
        values = json.loads(path.read_text("utf-8")) if path.exists() else {}
        cfg = cls(**{k: v for k, v in values.items() if k in {f.name for f in fields(cls)}})
        if cfg.minimum_source_height < 1080:
            raise ValueError("minimum_source_height must be at least 1080")
        if not 15 <= cfg.clip_seconds <= 90 or not 0 < cfg.pre_roll_seconds < cfg.clip_seconds:
            raise ValueError("Clip must be 15–90 seconds with pre-roll shorter than the clip")
        if cfg.segment_seconds < 2 or cfg.buffer_minutes < 3:
            raise ValueError("Use segments >= 2 seconds and a buffer >= 3 minutes")
        if not 1 <= cfg.max_concurrent_streams <= 6:
            raise ValueError("Use 1–6 simultaneous streams")
        cfg.platforms = tuple(p for p in cfg.platforms if p in ("twitch", "youtube"))
        if not cfg.platforms:
            raise ValueError("Enable Twitch or YouTube")
        return cfg


def setup():
    for p in (DATA, OUTPUT, DATA / "models", DATA / "jobs", DATA / "sessions", ROOT / "assets/music"):
        p.mkdir(parents=True, exist_ok=True)
    if not LOG.handlers:
        LOG.setLevel(logging.INFO)
        from logging.handlers import RotatingFileHandler
        handler = RotatingFileHandler(DATA / "clipper.log", maxBytes=4_000_000, backupCount=3, encoding="utf-8")
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        LOG.addHandler(handler)


def binary(name):
    if getattr(sys,"frozen",False) and (BUNDLE/"tools"/f"{name}.exe").is_file():
        return str(BUNDLE/"tools"/f"{name}.exe")
    found = shutil.which(name)
    if found:
        return found
    for path in (ROOT / "tools" / f"{name}.exe",):
        if path.is_file():
            return str(path)
    raise RuntimeError(f"{name} was not found. Install FFmpeg and put its bin directory on PATH.")


def run(args, *, timeout=120, cwd=None, check=True, text=True):
    result = subprocess.run([str(x) for x in args], capture_output=True, text=text,
                            encoding="utf-8" if text else None, errors="replace" if text else None,
                            timeout=timeout, cwd=cwd, creationflags=NO_WINDOW)
    if check and result.returncode:
        error = result.stderr[-3500:] if result.stderr else str(result.returncode)
        raise RuntimeError(f"{Path(str(args[0])).name} failed: {error}")
    return result


def probe(path):
    result = run([binary("ffprobe"), "-v", "error", "-show_streams", "-show_format", "-of", "json", str(path)], timeout=35)
    return json.loads(result.stdout)


def safe_name(value, limit=70):
    return re.sub(r"[^\w .-]+", "", value, flags=re.UNICODE).strip(" .")[:limit] or "clip"


def atomic_json(path, data):
    path = Path(path)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


class State:
    def __init__(self):
        self.lock = threading.RLock()
        self.data = {"phase": "idle", "game": "GTA V", "source": None, "candidates": [],
                     "events": [], "clips": [], "metrics": {}, "queue": 0,
                     "paid_api_calls": 0, "running": False, "chat": "inactive", "sources": [],
                     "max_concurrent_streams": 3, "editor_version": 2, "input_mode":"live", "video_task":None}

    def update(self, **kwargs):
        with self.lock:
            self.data.update(kwargs)

    def event(self, message, level="info"):
        LOG.log(logging.WARNING if level == "warning" else logging.INFO, message)
        with self.lock:
            self.data["events"].insert(0, {"time": time.time(), "message": message, "level": level})
            del self.data["events"][100:]

    def snapshot(self):
        with self.lock:
            return json.loads(json.dumps(self.data))


@dataclass
class Candidate:
    platform: str
    url: str
    channel: str
    title: str
    game: str
    viewers: int = 0
    language: str = ""
    score: float = 0
    followers: int = 0
    verified: bool = False
    creator_id: str = ""
    audience_reason: str = ""
    manual: bool = False

    def public(self):
        return asdict(self)
