"""Persistent, paced publishing for approved Clipping Studio exports."""

import base64
import hashlib
import json
import math
import os
import re
import sqlite3
import subprocess
import threading
import time
from contextlib import contextmanager
from datetime import datetime, time as wall_time, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from . import youtube_api as api
from .core import BUNDLE, DATA, OUTPUT, ROOT, atomic_json, binary, probe, run


LEAD_TIME = 20 * 60
LOOKAHEAD = 24 * 60 * 60
CHANNEL_UPLOAD_WINDOW = 24 * 60 * 60
LIMIT_RECHECK = 6 * 60 * 60


def protect_token(data, *, encrypt):
    """Keep OAuth credentials tied to the current Windows user."""
    if os.name != "nt":
        raise OSError("Secure account storage requires Windows.")
    import ctypes
    from ctypes import wintypes

    class Blob(ctypes.Structure):
        _fields_ = [("size", wintypes.DWORD), ("data", ctypes.c_void_p)]

    buffer = ctypes.create_string_buffer(data)
    source = Blob(len(data), ctypes.addressof(buffer))
    destination = Blob()
    crypt = ctypes.windll.crypt32.CryptProtectData if encrypt else ctypes.windll.crypt32.CryptUnprotectData
    if not crypt(ctypes.byref(source), None, None, None, None, 1, ctypes.byref(destination)):
        raise ctypes.WinError()
    try:
        return ctypes.string_at(destination.data, destination.size)
    finally:
        ctypes.windll.kernel32.LocalFree(ctypes.c_void_p(destination.data))


def finished_clips(output):
    for metadata in sorted(output.glob("*/metadata.json"), reverse=True):
        folder = metadata.parent
        path = folder / "clip.mp4"
        if folder.is_symlink() or folder.is_junction() or any(
                not (folder / name).is_file() or (folder / name).is_symlink()
                for name in ("clip.mp4", "cover.jpg", "post.txt", "metadata.json")):
            continue
        try:
            clip = json.loads(metadata.read_text("utf-8"))
            if clip.get("status") != "ready" or clip.get("resolution") != "1080x1920":
                continue
            _, _, description = (folder / "post.txt").read_text("utf-8").partition("\n")
            yield {"folder": folder.name, "title": clip["title"], "path": path,
                   "description": re.sub(r"[<>]", "", description.strip()), "source": clip["candidate"]["channel"]}
        except (ValueError, OSError, KeyError, TypeError, AttributeError):
            continue


def approved_metadata(title, description, privacy, made_for_kids):
    if not title.strip() or len(title) > 100 or re.search(r"[<>]|\{\{|(?i:\b(?:untitled|todo)\b)", title):
        raise ValueError("Enter a title of 1–100 characters without placeholders or angle brackets.")
    if len(description.encode("utf-8")) > 5000 or re.search(r"[<>]", description):
        raise ValueError("Use a description of at most 5,000 bytes without angle brackets.")
    if privacy not in {"public", "unlisted", "private"} or not isinstance(made_for_kids, bool):
        raise ValueError("Choose YouTube visibility and whether the clip is made for kids.")
    return title, description, privacy, made_for_kids


def check_render(path):
    try:
        media = probe(path)
        video = next(stream for stream in media["streams"] if stream["codec_type"] == "video")
        audio = next(stream for stream in media["streams"] if stream["codec_type"] == "audio")
        if (video["width"], video["height"], video["codec_name"], audio["codec_name"]) != (1080, 1920, "h264", "aac"):
            raise ValueError
        if not 0 < float(media["format"]["duration"]) <= 180:
            raise ValueError
        bundled = next((p for p in (BUNDLE / "tools/ffmpeg.exe", ROOT / "app/resources/tools/ffmpeg.exe") if p.is_file()), None)
        run([bundled or binary("ffmpeg"), "-nostdin", "-v", "error", "-xerror", "-threads", "2",
             "-i", path, "-map", "0:v:0", "-map", "0:a:0", "-f", "null", "-"], timeout=120)
    except (RuntimeError, OSError, ValueError, KeyError, StopIteration, subprocess.TimeoutExpired):
        raise api.YouTubeError("This file failed the render check. Export the clip again before uploading.") from None


def next_slot(now, last_slot, minutes, privacy):
    interval = minutes * 60
    if privacy == "public":
        return math.ceil(max(now + LEAD_TIME, last_slot + interval))
    return max(now, last_slot + interval)


def project_quota_retry(now):
    """Google resets daily API quotas at midnight Pacific time."""
    try:
        pacific = ZoneInfo("America/Los_Angeles")
    except ZoneInfoNotFoundError:
        # The Windows portable runtime gets IANA time zone rules through Qt.
        try:
            from PySide6.QtCore import QDateTime, QTime, QTimeZone
        except ImportError:
            return now + LIMIT_RECHECK
        pacific = QTimeZone(b"America/Los_Angeles")
        if not pacific.isValid():
            return now + LIMIT_RECHECK
        day = QDateTime.fromSecsSinceEpoch(math.floor(now), pacific).date()
        return QDateTime(day.addDays(1), QTime(0, 1), pacific).toSecsSinceEpoch()
    tomorrow = datetime.fromtimestamp(now, pacific).date() + timedelta(days=1)
    return datetime.combine(tomorrow, wall_time(0, 1), pacific).timestamp()


class PublishingQueue:
    def __init__(self, directory=DATA, output=OUTPUT):
        directory.mkdir(parents=True, exist_ok=True)
        self.database = directory / "youtube-queue.sqlite3"
        self.token_file = directory / "youtube-token.json"
        self.output = output
        self.wakeup = threading.Event()
        self.stopped = threading.Event()
        self.guard = threading.Lock()
        self.active = None
        self.notice = ""
        with self.db() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS settings (
                    id INTEGER PRIMARY KEY CHECK (id=1), enabled INTEGER NOT NULL,
                    minutes INTEGER NOT NULL, notice TEXT NOT NULL DEFAULT ''
                );
                INSERT OR IGNORE INTO settings (id, enabled, minutes) VALUES (1, 0, 90);
                CREATE TABLE IF NOT EXISTS jobs (
                    id INTEGER PRIMARY KEY, channel TEXT NOT NULL, folder TEXT NOT NULL, digest TEXT NOT NULL,
                    title TEXT NOT NULL, description TEXT NOT NULL, privacy TEXT NOT NULL, kids INTEGER NOT NULL,
                    state TEXT NOT NULL DEFAULT 'queued', slot REAL NOT NULL DEFAULT 0,
                    session TEXT NOT NULL DEFAULT '', final_sent INTEGER NOT NULL DEFAULT 0,
                    retry_at REAL NOT NULL DEFAULT 0, detail TEXT NOT NULL DEFAULT '', video_id TEXT, uploaded_at REAL,
                    UNIQUE (channel, digest), UNIQUE (channel, folder)
                );
            """)
            db.execute("BEGIN IMMEDIATE")
            if "uploaded_at" not in {column[1] for column in db.execute("PRAGMA table_info(jobs)")}:
                db.execute("ALTER TABLE jobs ADD COLUMN uploaded_at REAL")

    @contextmanager
    def db(self):
        db = sqlite3.connect(self.database, timeout=10)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    def connection(self):
        try:
            encoded = json.loads(self.token_file.read_text("utf-8"))["protected"]
            return json.loads(protect_token(base64.b64decode(encoded, validate=True), encrypt=False))
        except (ValueError, OSError, KeyError):
            return None

    def set_connection(self, connection):
        # Pause first so switching channels cannot send any queued item to the new destination.
        with self.guard:
            if self.active is not None:
                raise ValueError("Wait for the current upload to stop before changing channels.")
            encrypted = protect_token(json.dumps(connection).encode(), encrypt=True)
            self.configure(enabled=False)
            atomic_json(self.token_file, {"protected": base64.b64encode(encrypted).decode()})
            if os.name != "nt":
                self.token_file.chmod(0o600)

    def disconnect(self):
        with self.guard:
            if self.active is not None:
                raise ValueError("Pause the queue and wait for the current upload to stop before disconnecting.")
            self.configure(enabled=False)
            self.token_file.unlink(missing_ok=True)

    def configure(self, *, enabled=None, minutes=None, notice=""):
        if minutes is not None and not 60 <= minutes <= 120:
            raise ValueError("Choose a posting interval between 60 and 120 minutes.")
        if enabled and not self.connection():
            raise ValueError("Connect your YouTube channel first.")
        with self.db() as db:
            db.execute("UPDATE settings SET enabled=COALESCE(?, enabled), minutes=COALESCE(?, minutes), notice=?",
                       (enabled, minutes, notice))
        self.notice = ""
        self.wakeup.set()

    def report(self):
        connection = self.connection() or {}
        with self.db() as db:
            settings = dict(db.execute("SELECT enabled, minutes, notice FROM settings").fetchone())
            jobs = [dict(row) for row in db.execute("""
                SELECT id, folder, title, privacy, state, slot, detail, video_id, session != '' AS started
                FROM jobs WHERE channel=? ORDER BY id DESC
            """, (connection.get("channel_id"),))]
        return {**settings, "jobs": jobs, "channel": connection.get("channel_title"), "active": self.active,
                "notice": settings["notice"] or self.notice}

    @contextmanager
    def protect_pending_exports(self):
        with self.db() as db:
            # Synchronize cleanup with approvals, including approvals from another process.
            db.execute("BEGIN IMMEDIATE")
            yield {row[0].casefold() for row in db.execute("SELECT folder FROM jobs WHERE state='queued' OR session != ''")}

    @contextmanager
    def discard_before_upload(self, folder):
        with self.guard, self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            jobs = db.execute("SELECT * FROM jobs WHERE folder=? COLLATE NOCASE", (folder,)).fetchall()
            if any(job["id"] == self.active or job["session"] or job["final_sent"] or job["video_id"]
                   or job["state"] not in ("queued", "blocked") for job in jobs):
                raise ValueError("This clip has already started uploading to YouTube.")
            db.execute("DELETE FROM jobs WHERE folder=? COLLATE NOCASE", (folder,))
            yield
        self.wakeup.set()

    def approve(self, channel, edits):
        connection = self.connection() or {}
        if connection.get("channel_id") != channel or not channel:
            raise ValueError("The YouTube channel changed. Review the clips again before queuing.")
        available = {clip["folder"]: clip for clip in finished_clips(self.output)}
        rows = []
        for folder, title, description, privacy, kids in edits:
            if folder not in available:
                raise ValueError("A selected clip is no longer a finished export. Refresh the list.")
            approved_metadata(title, description, privacy, kids)
            path = available[folder]["path"]
            with path.open("rb") as file:
                digest = hashlib.file_digest(file, "sha256").hexdigest()
            rows.append((channel, folder, digest, title, description, privacy, kids))
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            if any(not available[folder]["path"].is_file() for _, folder, *_ in rows):
                raise ValueError("A selected clip was removed while you were reviewing it. Refresh the list.")
            db.executemany("""
                INSERT OR IGNORE INTO jobs (channel, folder, digest, title, description, privacy, kids)
                VALUES (?, ?, ?, ?, ?, ?, ?)
            """, rows)
            added = db.total_changes
        self.wakeup.set()
        return added

    def remove(self, job_id):
        with self.guard, self.db() as db:
            if self.active == job_id:
                return False
            return bool(db.execute("DELETE FROM jobs WHERE id=? AND state IN ('queued','blocked') AND session=''",
                                   (job_id,)).rowcount)

    def update_job(self, job_id, **values):
        columns = ("state", "retry_at", "detail", "session", "slot", "final_sent", "video_id", "uploaded_at")
        keys = [column for column in columns if column in values]
        with self.db() as db:
            db.execute(f"UPDATE jobs SET {', '.join(key + '=?' for key in keys)} WHERE id=?",
                       [values[key] for key in keys] + [job_id])

    def start(self):
        threading.Thread(target=self.loop, name="youtube-publisher", daemon=True).start()

    def shutdown(self):
        self.stopped.set()
        self.wakeup.set()

    def loop(self):
        while not self.stopped.is_set():
            self.wakeup.clear()
            try:
                wait = self.tick()
            except (OSError, sqlite3.Error):
                self.notice = "The YouTube queue could not access its local files. Retrying in one minute."
                wait = 60
            self.wakeup.wait(wait)

    def claim(self, now):
        with self.guard, self.db() as db:
            settings = db.execute("SELECT * FROM settings").fetchone()
            connection = self.connection()
            if not settings["enabled"] or not connection:
                return None, None, None
            channel = connection["channel_id"]
            job = db.execute("SELECT * FROM jobs WHERE channel=? AND state='queued' ORDER BY id LIMIT 1", (channel,)).fetchone()
            if job is None:
                return None, None, None
            last = db.execute("SELECT MAX(slot) FROM jobs WHERE channel=? AND video_id IS NOT NULL", (channel,)).fetchone()[0] or 0
            slot = job["slot"] or next_slot(now, last, settings["minutes"], job["privacy"])
            if now < job["retry_at"]:
                self.notice = f"{job['detail']} Next attempt {datetime.fromtimestamp(job['retry_at']):%b %d, %H:%M}."
                return None, None, None
            lead = LOOKAHEAD if job["privacy"] == "public" else 0
            if slot > now + lead:
                self.notice = f"Next {job['privacy']} slot {datetime.fromtimestamp(slot):%b %d, %H:%M}."
                return None, None, None
            self.active = job["id"]
            self.notice = ""
            return connection, job, slot

    def tick(self):
        connection, job, slot = self.claim(time.time())
        if job is None:
            return 30
        try:
            self.upload(connection, job, slot)
        except api.SessionExpired:
            if self.final_chunk_sent(job["id"]):
                self.update_job(job["id"], state="blocked", detail="Upload outcome unknown. Check YouTube Studio for this title before taking action.")
                self.configure(enabled=False, notice="An upload session expired after sending the video. Check YouTube Studio before resuming.")
            else:
                self.update_job(job["id"], session="", slot=0, retry_at=time.time() + 30, detail="YouTube upload session expired.")
        except api.YouTubeError as exc:
            if exc.pause:
                self.configure(enabled=False, notice=str(exc))
            elif exc.limit:
                now = time.time()
                retry_at = (self.channel_limit_retry(job["channel"], now)
                            if exc.limit == "channel" else project_quota_retry(now))
                self.update_job(job["id"], retry_at=retry_at, detail=str(exc))
            elif exc.retry:
                self.update_job(job["id"], retry_at=time.time() + exc.retry, detail=str(exc))
            else:
                self.update_job(job["id"], state="blocked", detail=str(exc))
        except (OSError, ValueError):
            self.update_job(job["id"], state="blocked", detail="The approved clip file could not be read.")
        finally:
            with self.guard:
                self.active = None
        return 0

    def channel_limit_retry(self, channel, now):
        with self.db() as db:
            oldest = db.execute("""
                SELECT MIN(uploaded_at) FROM jobs WHERE channel=? AND uploaded_at>?
            """, (channel, now - CHANNEL_UPLOAD_WINDOW)).fetchone()[0]
        if oldest is None:
            return now + LIMIT_RECHECK
        return max(now + 15 * 60, oldest + CHANNEL_UPLOAD_WINDOW + 60)

    def final_chunk_sent(self, job_id):
        with self.db() as db:
            return db.execute("SELECT final_sent FROM jobs WHERE id=?", (job_id,)).fetchone()[0]

    def interrupted(self):
        with self.db() as db:
            return self.stopped.is_set() or not db.execute("SELECT enabled FROM settings").fetchone()[0]

    def upload(self, connection, job, slot):
        job_id = job["id"]
        root = self.output.resolve()
        folder = root / job["folder"]
        path = folder / "clip.mp4"
        if folder.parent != root or folder.resolve() != folder or path.resolve() != path or path.is_symlink():
            raise api.YouTubeError("Select an export inside the local clip library.")
        with path.open("rb") as file:
            if hashlib.file_digest(file, "sha256").hexdigest() != job["digest"]:
                raise api.YouTubeError("The approved clip changed on disk. Remove it and review the new export.")
            size = os.fstat(file.fileno()).st_size
            session = job["session"]
            if not session:
                check_render(path)
            if self.interrupted():
                return
            token = api.token_request(connection, grant_type="refresh_token", refresh_token=connection["refresh_token"])["access_token"]
            publish_at = (datetime.fromtimestamp(slot, timezone.utc).isoformat(timespec="seconds")
                          if job["privacy"] == "public" else None)
            if not session:
                status = {"privacyStatus": "private" if publish_at else job["privacy"], "selfDeclaredMadeForKids": bool(job["kids"])}
                if publish_at:
                    status["publishAt"] = publish_at
                snippet = {"title": job["title"], "description": job["description"], "categoryId": "20"}
                session = api.begin_upload(token, {"snippet": snippet, "status": status}, size)
                self.update_job(job_id, session=session, slot=slot)
            video = api.send_video(token, session, file, size, lambda: self.update_job(job_id, final_sent=1), self.interrupted)
        if not video:
            return
        uploaded_at = time.time()
        status = video.get("status", {})
        effective = status.get("privacyStatus", "unknown")
        scheduled_at = None
        if publish_at and effective == "private" and status.get("publishAt"):
            try:
                scheduled_at = datetime.fromisoformat(status["publishAt"].replace("Z", "+00:00")).timestamp()
            except ValueError:
                pass
        if scheduled_at:
            state, detail, slot = "scheduled", "Public release scheduled by YouTube", scheduled_at
        elif effective == job["privacy"]:
            state, detail, slot = "uploaded", f"Uploaded as {effective}", uploaded_at
        else:
            state, detail, slot = "check", f"YouTube returned {effective} visibility without the requested release.", uploaded_at
        self.update_job(job_id, state=state, video_id=video["id"], slot=slot, uploaded_at=uploaded_at,
                        session="", retry_at=0, detail=detail)
        if state == "check":
            self.configure(enabled=False, notice="YouTube did not honor the requested visibility. Check the video in YouTube Studio and your API project's audit status.")
