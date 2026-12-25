"""Finite Twitch clip discovery and media retrieval."""

import base64
import json
import math
import os
import re
import shutil
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit

import numpy as np
import requests

from .core import DATA, atomic_json, binary, run
from .discovery import normalize
from .video import VideoCancelled

OAUTH = "https://id.twitch.tv/oauth2"
DOWNLOAD_SCOPES = frozenset({"editor:manage:clips", "channel:manage:clips"})
DEVICE_SCOPES = " ".join(sorted(DOWNLOAD_SCOPES))
HUNT_SAVE_TARGET = 10
HUNT_REFRESH_SECONDS = 10 * 60
SEARCH_WINDOW = timedelta(minutes=30)
SEARCH_PAGES_PER_WINDOW = 3
MAX_CLIP_BYTES = 500 * 1024**2


class TwitchError(RuntimeError):
    def __init__(self, message, status=None, reason=None):
        super().__init__(message)
        self.status = status
        self.reason = reason


def load_twitch_access():
    from .youtube_publish import protect_token

    try:
        document = json.loads((DATA / "twitch-clips-access.json").read_text("utf-8"))
        return json.loads(protect_token(base64.b64decode(document["protected"], validate=True), encrypt=False))
    except (OSError, ValueError, KeyError):
        return {}


def save_twitch_access(client, credential, *, app_secret=False, refresh_token=None):
    from .youtube_publish import protect_token

    client, credential = client.strip(), credential.strip()
    if not client or not credential:
        raise ValueError("Enter a Twitch Client ID and a Client Secret or Access Token.")
    settings = {"client_id": client, ("client_secret" if app_secret else "access_token"): credential}
    if refresh_token:
        settings["refresh_token"] = refresh_token
    protected = protect_token(json.dumps(settings).encode("utf-8"), encrypt=True)
    path = DATA / "twitch-clips-access.json"
    atomic_json(path, {"protected": base64.b64encode(protected).decode("ascii")})
    if os.name != "nt":
        path.chmod(0o600)


def check_stop(stop):
    if stop.is_set():
        raise VideoCancelled("Clip hunt stopped. Clips queued for editing will finish.")


def request_json(url, headers=None, params=None, *, data=None):
    try:
        if data is None:
            response = requests.get(url, headers=headers, params=params, timeout=(8, 25), allow_redirects=False)
        else:
            response = requests.post(url, data=data, timeout=(8, 25), allow_redirects=False)
        if response.status_code != 200:
            reason = None
            if url == f"{OAUTH}/token" and response.status_code == 400:
                try:
                    message = response.json().get("message")
                    if message in ("authorization_pending", "slow_down", "access_denied", "expired_token", "invalid device code"):
                        reason = message
                except (AttributeError, ValueError):
                    pass
            raise TwitchError(f"Twitch returned HTTP {response.status_code}.", response.status_code, reason)
        return response.json()
    except (requests.RequestException, ValueError):
        raise TwitchError("Could not read the Twitch API response.") from None


def validate_twitch_token(client, token):
    identity = request_json(f"{OAUTH}/validate", {"Authorization": f"OAuth {token}"})
    if identity.get("client_id") != client:
        raise TwitchError("The Twitch access token belongs to a different Client ID.")
    return identity


def start_twitch_link(client):
    grant = request_json(f"{OAUTH}/device", data={"client_id": client, "scopes": DEVICE_SCOPES})
    url = urlsplit(grant.get("verification_uri", ""))
    if url.scheme != "https" or url.netloc != "www.twitch.tv" or url.path != "/activate":
        raise TwitchError("Twitch did not provide a valid device activation page.")
    return grant


def finish_twitch_link(client, grant, stop):
    interval = max(1, int(grant["interval"]))
    deadline = time.monotonic() + int(grant["expires_in"])
    data = {"client_id": client, "scopes": DEVICE_SCOPES, "device_code": grant["device_code"],
            "grant_type": "urn:ietf:params:oauth:grant-type:device_code"}
    while time.monotonic() < deadline:
        if stop.wait(min(interval, max(0, deadline - time.monotonic()))):
            return None
        if time.monotonic() >= deadline:
            break
        try:
            tokens = request_json(f"{OAUTH}/token", data=data)
        except TwitchError as exc:
            if exc.reason == "authorization_pending":
                continue
            if exc.reason == "slow_down" or exc.status == 429:
                interval += 5
                continue
            if exc.reason == "access_denied":
                raise TwitchError("Twitch sign-in was declined.") from None
            if exc.reason in ("expired_token", "invalid device code"):
                break
            raise
        token = tokens["access_token"]
        identity = validate_twitch_token(client, token)
        if stop.is_set():
            return None
        save_twitch_access(client, token, refresh_token=tokens["refresh_token"])
        return identity
    raise TwitchError("The Twitch sign-in code expired. Open Twitch API setup to get a new code.")


def clip_time(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def rank_clips(clips, now, *, include_backups=False):
    start = now - timedelta(hours=24)
    ranked = []
    for clip in {item["id"]: item for item in clips}.values():
        created = clip_time(clip["created_at"])
        if start <= created <= now:
            views = clip["view_count"]
            speed = views / max(2, (now - created).total_seconds() / 3600)
            ranked.append({**clip, "views_per_hour": round(speed, 3)})
    ranked.sort(key=lambda clip: (-clip["views_per_hour"], -clip["view_count"], clip["id"]))
    cutoff = math.ceil(len(ranked) * .10)
    for index, clip in enumerate(ranked):
        clip["viral"] = index < cutoff and clip["view_count"] >= 100
    priority = [clip for clip in ranked if clip["viral"]]
    if include_backups:
        priority.extend(clip for clip in ranked if not clip["viral"])
    return priority, len(ranked)


class TwitchClips:
    def __init__(self, stop):
        self.stop = stop
        self.limited_windows = 0
        self.next_download_request = 0
        saved = load_twitch_access()
        env_client = os.getenv("TWITCH_CLIPS_CLIENT_ID") or os.getenv("TWITCH_CLIENT_ID")
        env_token = os.getenv("TWITCH_CLIPS_ACCESS_TOKEN")
        env_secret = os.getenv("TWITCH_CLIPS_CLIENT_SECRET") or os.getenv("TWITCH_CLIENT_SECRET")
        refresh_token = None
        if env_client and (env_token or env_secret):
            client, token, secret = env_client, env_token, env_secret
        else:
            client, token, secret = saved.get("client_id"), saved.get("access_token"), saved.get("client_secret")
            refresh_token = saved.get("refresh_token")
        if not client or not (token or secret):
            raise TwitchError("Open Twitch API setup to connect your Twitch account.")
        if not token:
            token = request_json(f"{OAUTH}/token", data={"client_id": client, "client_secret": secret,
                                  "grant_type": "client_credentials"})["access_token"]
        token = token.strip().removeprefix("oauth:")
        try:
            identity = validate_twitch_token(client, token)
        except TwitchError as exc:
            if exc.status != 401:
                raise
            if not refresh_token:
                raise TwitchError("Your Twitch session expired. Reconnect in Twitch API setup.", 401) from None
            try:
                tokens = request_json(f"{OAUTH}/token", data={"client_id": client, "refresh_token": refresh_token,
                                      "grant_type": "refresh_token"})
            except TwitchError as refresh_error:
                if refresh_error.status in (400, 401):
                    raise TwitchError("Your Twitch session expired. Reconnect in Twitch API setup.", 401) from None
                raise
            token = tokens["access_token"]
            identity = validate_twitch_token(client, token)
            save_twitch_access(client, token, refresh_token=tokens["refresh_token"])
        scopes = set(identity.get("scopes") or [])
        self.login = identity.get("login")
        self.editor = identity.get("user_id") if scopes.intersection(DOWNLOAD_SCOPES) else None
        self.headers = {"Client-Id": client, "Authorization": f"Bearer {token}"}

    @property
    def can_download(self):
        return bool(self.editor)

    def get(self, endpoint, params):
        check_stop(self.stop)
        return request_json(f"https://api.twitch.tv/helix/{endpoint}", self.headers, params)

    def search(self, game, *, include_backups=False, on_progress=None):
        canonical, _ = normalize(game)
        categories = self.get("games", {"name": canonical})["data"]
        if not categories and game.casefold() != canonical.casefold():
            categories = self.get("games", {"name": game})["data"]
        if not categories:
            raise TwitchError(f"No Twitch category matched {game!r}. Enter its Twitch category name.")
        category = categories[0]
        now = datetime.now(timezone.utc)
        start = (now - timedelta(hours=24)).replace(second=0, microsecond=0)
        end = now.replace(second=0, microsecond=0) + timedelta(minutes=1)
        self.limited_windows = 0
        windows = []
        window_start = start
        while window_start < end:
            window_end = min(end, window_start + SEARCH_WINDOW)
            windows.append((window_start, window_end))
            window_start = window_end
        collected = []
        # Twitch orders the pages by views. Limit crowded periods independently
        # so a release spike cannot crowd out the rest of the day.
        with ThreadPoolExecutor(max_workers=4) as workers:
            results = workers.map(lambda window: self.window(category["id"], *window), windows)
            for index, (clips, limited) in enumerate(results, start=1):
                collected.extend(clips)
                self.limited_windows += limited
                if on_progress:
                    on_progress(index / len(windows))
        winners, count = rank_clips(collected, now, include_backups=include_backups)
        return category["name"], winners, count

    def window(self, game_id, start, end):
        params = {"game_id": game_id, "started_at": start.strftime("%Y-%m-%dT%H:%M:%SZ"),
                  "ended_at": end.strftime("%Y-%m-%dT%H:%M:%SZ"), "first": 100}
        clips, cursors = [], set()
        for _ in range(SEARCH_PAGES_PER_WINDOW):
            result = self.get("clips", params)
            clips.extend(result["data"])
            cursor = result.get("pagination", {}).get("cursor")
            if not cursor:
                return clips, False
            if cursor in cursors:
                return clips, True
            cursors.add(cursor)
            params["after"] = cursor
        return clips, True

    def download(self, clip, path, min_free_gb):
        if not self.can_download:
            raise TwitchError("A broadcaster or editor token is required for automatic downloads.")
        try:
            delay = max(0, self.next_download_request - time.monotonic())
            if delay:
                self.stop.wait(delay)
            check_stop(self.stop)
            self.next_download_request = time.monotonic() + .65
            response = self.get("clips/downloads", {"broadcaster_id": clip["broadcaster_id"],
                                                    "editor_id": self.editor, "clip_id": clip["id"]})
        except TwitchError as exc:
            if exc.status == 403:
                raise TwitchError("Twitch only provides API downloads to this broadcaster or its editors.", 403) from None
            raise
        url = next((item.get("landscape_download_url") for item in response["data"] if item["clip_id"] == clip["id"]), None)
        parsed = urlsplit(url or "")
        if parsed.scheme != "https" or not (parsed.hostname or "").endswith((".twitchcdn.net", ".twitch.tv")):
            raise TwitchError("An authorized landscape download is unavailable for this clip.")
        try:
            with requests.get(url, stream=True, timeout=(8, 25), allow_redirects=False) as media:
                if media.status_code != 200:
                    raise TwitchError("Twitch's media download failed.")
                with path.open("xb") as output:
                    for chunk in media.iter_content(1024 * 1024):
                        check_stop(self.stop)
                        if output.tell() + len(chunk) > MAX_CLIP_BYTES or shutil.disk_usage(path.parent).free - len(chunk) < min_free_gb * 1024**3:
                            raise TwitchError("The download reached the file-size limit or the free-space reserve.")
                        output.write(chunk)
        except requests.RequestException:
            raise TwitchError("The Twitch media connection was interrupted.") from None


def download_public_clip(clip, path, min_free_gb, stop):
    from yt_dlp import YoutubeDL
    from yt_dlp.extractor.twitch import TwitchClipsIE
    from yt_dlp.utils import DownloadError

    from .discovery import QuietLogger

    slug = clip["id"]
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,200}", slug):
        raise TwitchError("Twitch returned an invalid clip ID.")
    usable_bytes = shutil.disk_usage(path.parent).free - min_free_gb * 1024**3
    if usable_bytes <= 0:
        raise TwitchError("The disk reserve was reached.")
    size_limit = min(MAX_CLIP_BYTES, int(usable_bytes))

    def check_progress(status):
        check_stop(stop)
        if status.get("downloaded_bytes", 0) > size_limit or shutil.disk_usage(path.parent).free < min_free_gb * 1024**3:
            raise TwitchError("The download reached the file-size limit or disk reserve.")

    check_stop(stop)
    with tempfile.TemporaryDirectory(dir=path.parent) as workspace:
        media = Path(workspace) / "source.mp4"
        options = {"quiet": True, "logger": QuietLogger(), "format": "best[ext=mp4]",
                   "noplaylist": True, "socket_timeout": 12, "retries": 1, "extractor_retries": 1,
                   "max_filesize": size_limit, "outtmpl": str(media), "cachedir": False,
                   "progress_hooks": [check_progress]}
        try:
            with YoutubeDL(options, auto_init=False) as downloader:
                downloader.add_info_extractor(TwitchClipsIE())
                downloader.extract_info(f"https://clips.twitch.tv/{slug}", download=True, ie_key="TwitchClips")
        except DownloadError as exc:
            if "HTTP Error 429" in str(exc):
                raise TwitchError("Twitch is limiting public clip requests. Try another run later.", 429) from None
            raise TwitchError("yt-dlp could not download this public Twitch clip.") from None
        check_stop(stop)
        if not media.is_file() or not 0 < media.stat().st_size <= size_limit:
            raise TwitchError("yt-dlp did not produce an MP4 within the download limit.")
        media.replace(path)


def history(jobs, read_job):
    for file in jobs.glob("*/job.json"):
        try:
            job = read_job(file)
            if job.get("source_kind") == "twitch_clip" and job.get("twitch_clip"):
                yield {**job["twitch_clip"], "rejected": job.get("state") == "skipped"}
        except (OSError, ValueError):
            continue


def fingerprints(path):
    raw = run([binary("ffmpeg"), "-v", "error", "-i", path, "-an", "-vf", "fps=2,scale=9:8,format=gray",
               "-threads", "1", "-f", "rawvideo", "pipe:1"], timeout=60, text=False).stdout
    frames = np.frombuffer(raw, dtype=np.uint8).reshape(-1, 8, 9)
    return [int.from_bytes(bits.tobytes()) for bits in np.packbits((frames[:, :, 1:] > frames[:, :, :-1]).reshape(-1, 64), axis=1)]


def same_moment(left, right):
    if left["id"] == right["id"]:
        return True
    if right.get("rejected"):
        return False
    a, b = left.get("vod_offset"), right.get("vod_offset")
    if left.get("video_id") and left["video_id"] == right.get("video_id") and a is not None and b is not None:
        overlap = min(a + left["duration"], b + right["duration"]) - max(a, b)
        if overlap >= min(left["duration"], right["duration"]) * .5:
            return True
    one, two = left.get("fingerprints", []), right.get("fingerprints", [])
    same_channel = left["broadcaster_id"] == right["broadcaster_id"]
    # Require longer, closer footage matches across channels, where similar
    # gameplay or menu layouts are less reliable indicators of a repeat.
    length, distance = (10, 6) if same_channel else (16, 3)
    if min(len(one), len(two)) < length:
        return False
    for index in range(len(one) - length + 1):
        frames = one[index:index + length]
        if len(set(frames)) >= (length + 1) // 2 and any(
            all((x ^ y).bit_count() <= distance for x, y in zip(frames, two[start:start + length]))
            for start in range(len(two) - length + 1)
        ):
            return True
    return False
