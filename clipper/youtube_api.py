"""YouTube Data API transport for the desktop publishing queue."""

import base64
import hashlib
import json
import re
import secrets
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlencode, urlsplit

import requests


TOKEN_URL = "https://oauth2.googleapis.com/token"
API_URL = "https://www.googleapis.com/youtube/v3"
UPLOAD_URL = "https://www.googleapis.com/upload/youtube/v3/videos"
SCOPE = "https://www.googleapis.com/auth/youtube."
CHUNK_SIZE = 8 * 1024 * 1024


class YouTubeError(Exception):
    def __init__(self, message, *, retry=0, pause=False, limit=None):
        super().__init__(message)
        self.retry = retry
        self.pause = pause
        self.limit = limit


class SessionExpired(YouTubeError):
    pass


def request(method, url, **kwargs):
    try:
        return requests.request(method, url, allow_redirects=False, timeout=(10, 60), **kwargs)
    except requests.RequestException:
        raise YouTubeError("Could not reach YouTube.", retry=120) from None


def response_json(response):
    try:
        return response.json()
    except ValueError:
        return {}


def api_error(response):
    status = response.status_code
    error = response_json(response).get("error")
    details = error.get("errors", []) if isinstance(error, dict) else []
    reason = details[0].get("reason", "") if details else ""
    if not re.fullmatch(r"[A-Za-z0-9_]+", reason):
        reason = ""
    if reason == "uploadLimitExceeded":
        return YouTubeError("This channel reached YouTube's daily upload limit.", limit="channel")
    if reason in {"quotaExceeded", "dailyLimitExceeded"}:
        return YouTubeError("The Google Cloud project's YouTube API quota is exhausted.", limit="project")
    if status in (408, 429) or status >= 500 or reason in {"rateLimitExceeded", "userRateLimitExceeded"}:
        return YouTubeError("YouTube is temporarily unavailable or throttling requests.", retry=300)
    if status == 401:
        return YouTubeError("YouTube authorization expired. Reconnect your channel.", pause=True)
    if status == 403:
        return YouTubeError(f"YouTube denied the request ({reason or status}). Check API access and reconnect.", pause=True)
    return YouTubeError(f"YouTube rejected the request ({reason or status}).")


def token_request(client, **data):
    response = request("POST", TOKEN_URL, data={
        "client_id": client["client_id"], "client_secret": client["client_secret"], **data,
    })
    payload = response_json(response)
    if "access_token" not in payload:
        if response.status_code in (408, 429) or response.status_code >= 500:
            raise api_error(response)
        raise YouTubeError("Google could not authorize this connection. Reconnect with a Desktop app OAuth client.", pause=True)
    return payload


def authorize(secrets_file, open_browser, cancelled):
    try:
        client = json.loads(secrets_file.read_text("utf-8-sig"))["installed"]
        client = {key: client[key] for key in ("client_id", "client_secret")}
        if not all(isinstance(value, str) and value for value in client.values()):
            raise ValueError
    except (OSError, ValueError, KeyError, TypeError):
        raise YouTubeError("Choose the downloaded OAuth client JSON for a Google Desktop app.") from None

    state = secrets.token_urlsafe(32)
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    callback = {}

    class Callback(BaseHTTPRequestHandler):
        def setup(self):
            super().setup()
            self.connection.settimeout(5)

        def do_GET(self):
            params = parse_qs(urlsplit(self.path).query)
            returned_state = params.get("state", [])
            valid = (urlsplit(self.path).path == "/oauth2/callback"
                     and len(returned_state) == 1 and returned_state[0].isascii()
                     and secrets.compare_digest(returned_state[0], state)
                     and (("error" in params and "code" not in params)
                          or ("error" not in params and len(params.get("code", [])) == 1)))
            if valid:
                callback.update(params)
            self.send_response(200 if valid else 400)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.end_headers()
            self.wfile.write(b"Return to Clipping Studio to check the YouTube connection." if valid else b"Invalid callback.")

        def log_message(self, *args):
            pass

    with HTTPServer(("127.0.0.1", 0), Callback) as listener:
        listener.timeout = 1
        redirect = f"http://127.0.0.1:{listener.server_port}/oauth2/callback"
        params = {
            "client_id": client["client_id"], "redirect_uri": redirect, "response_type": "code",
            "scope": f"{SCOPE}upload {SCOPE}readonly", "access_type": "offline", "prompt": "consent",
            "state": state, "code_challenge": challenge, "code_challenge_method": "S256",
        }
        open_browser("https://accounts.google.com/o/oauth2/v2/auth?" + urlencode(params))
        deadline = time.monotonic() + 180
        while not callback and not cancelled.is_set() and time.monotonic() < deadline:
            listener.handle_request()

    if cancelled.is_set() or "code" not in callback:
        raise YouTubeError("YouTube sign-in was cancelled, declined, or timed out.")
    tokens = token_request(client, code=callback["code"][0], code_verifier=verifier,
                           grant_type="authorization_code", redirect_uri=redirect)
    if not tokens.get("refresh_token"):
        raise YouTubeError("Google did not grant offline access. Reconnect and allow access.")
    response = request("GET", API_URL + "/channels", params={"part": "snippet", "mine": "true"},
                       headers={"Authorization": f"Bearer {tokens['access_token']}"})
    if response.status_code != 200:
        raise api_error(response)
    channels = response_json(response).get("items", [])
    if len(channels) != 1:
        raise YouTubeError("Choose a Google account with a single active YouTube channel when signing in.")
    channel = channels[0]
    return {**client, "refresh_token": tokens["refresh_token"], "channel_id": channel["id"],
            "channel_title": channel["snippet"]["title"]}


def begin_upload(token, metadata, size):
    response = request("POST", UPLOAD_URL, params={"uploadType": "resumable", "part": "snippet,status"},
                       json=metadata, headers={"Authorization": f"Bearer {token}",
                                               "X-Upload-Content-Type": "video/mp4", "X-Upload-Content-Length": str(size)})
    if response.status_code not in (200, 201):
        raise api_error(response)
    location = response.headers.get("Location", "")
    if not valid_session(location):
        raise YouTubeError("YouTube did not return a valid resumable upload session.", retry=300)
    return location


def valid_session(location):
    url = urlsplit(location)
    return url.scheme == "https" and url.netloc in {"www.googleapis.com", "youtube.googleapis.com"} and url.path.startswith("/upload/youtube/")


def send_video(token, session, file, size, mark_final, interrupted):
    if not valid_session(session):
        raise YouTubeError("The stored YouTube upload session is invalid.")
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "video/mp4"}
    response = request("PUT", session, headers={**headers, "Content-Range": f"bytes */{size}"}, data=b"")
    offset = -1
    while response.status_code == 308:
        if interrupted():
            return None
        acknowledged = response.headers.get("Range")
        received = re.fullmatch(r"bytes=0-(\d+)", acknowledged or "")
        next_offset = int(received[1]) + 1 if received else 0
        if (acknowledged and not received) or not offset < next_offset < size:
            raise YouTubeError("YouTube did not advance the upload. The queue will resume it.", retry=120)
        offset = next_offset
        file.seek(offset)
        count = min(CHUNK_SIZE, size - offset)
        data = file.read(count)
        if len(data) != count:
            raise YouTubeError("The clip changed during upload. Check the source file before continuing.")
        end = offset + len(data)
        if end == size:
            mark_final()
        response = request("PUT", session, headers={**headers, "Content-Range": f"bytes {offset}-{end - 1}/{size}"}, data=data)
    if response.status_code in (404, 410):
        raise SessionExpired("The YouTube upload session expired.")
    if response.status_code not in (200, 201):
        raise api_error(response)
    video = response_json(response)
    if not re.fullmatch(r"[A-Za-z0-9_-]{11}", video.get("id", "")):
        raise YouTubeError("YouTube returned no video ID. The queue will check the same upload session again.", retry=300)
    return video
