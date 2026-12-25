import io
import json
from datetime import datetime, timezone

from clipper import youtube_api as api, youtube_publish as publish


NOW = 1_800_000_000
SESSION = "https://www.googleapis.com/upload/youtube/v3/videos?upload_id=test"
VIDEO_ID = "testvideo11"


def export(folder, content, status="ready"):
    folder.mkdir(parents=True)
    (folder / "clip.mp4").write_bytes(content)
    (folder / "cover.jpg").write_bytes(b"cover")
    (folder / "post.txt").write_text("Title\n\nSource credit", encoding="utf-8")
    (folder / "metadata.json").write_text(json.dumps({
        "status": status, "resolution": "1080x1920", "candidate": {"channel": "Test source"}, "title": "Title",
    }), encoding="utf-8")


def setup_queue(tmp_path, monkeypatch):
    monkeypatch.setattr(publish.time, "time", lambda: NOW)
    monkeypatch.setattr(publish, "check_render", lambda path: None)
    monkeypatch.setattr(api, "token_request", lambda *a, **k: {"access_token": "fake-access"})
    queue = publish.PublishingQueue(tmp_path / "data", tmp_path / "output")
    queue.set_connection({"channel_id": "channel", "channel_title": "Test", "refresh_token": "fake-refresh"})
    return queue


def edit(folder):
    return folder, "Title", "Source credit", "public", False


def test_public_schedule_persists_and_deduplicates(tmp_path, monkeypatch):
    queue = setup_queue(tmp_path, monkeypatch)
    export(queue.output / "one", b"first")
    export(queue.output / "two", b"second")
    export(queue.output / "copy", b"first")
    export(queue.output / "review", b"review", status="needs_review")
    assert {clip["folder"] for clip in publish.finished_clips(queue.output)} == {"one", "two", "copy"}
    assert queue.approve("channel", [edit("one"), edit("two"), edit("copy")]) == 2

    uploads = []

    def begin(token, metadata, size):
        uploads.append(metadata["status"])
        return SESSION

    monkeypatch.setattr(api, "begin_upload", begin)
    monkeypatch.setattr(api, "send_video", lambda *a: {"id": VIDEO_ID, "status": uploads[-1]})
    queue.tick()
    assert uploads == []
    queue.configure(enabled=True)
    queue.tick()
    restarted = publish.PublishingQueue(queue.database.parent, queue.output)
    restarted.tick()
    public_slots = [datetime.fromisoformat(upload["publishAt"]).timestamp() for upload in uploads]
    assert public_slots == [NOW + 1200, NOW + 1200 + 90 * 60]
    assert {job["state"] for job in restarted.report()["jobs"]} == {"scheduled"}
    assert restarted.approve("channel", [edit("copy")]) == 0


def test_expired_session_after_final_chunk_does_not_reupload(tmp_path, monkeypatch):
    queue = setup_queue(tmp_path, monkeypatch)
    export(queue.output / "one", b"clip")
    assert queue.approve("channel", [edit("one")]) == 1
    queue.configure(enabled=True)
    begins = []

    def begin(*args):
        begins.append(SESSION)
        return SESSION

    def lose_response(token, session, file, size, mark_final, interrupted):
        mark_final()
        raise api.YouTubeError("Connection interrupted", retry=120)

    def expire(*args):
        raise api.SessionExpired("expired")

    monkeypatch.setattr(api, "begin_upload", begin)
    monkeypatch.setattr(api, "send_video", lose_response)
    queue.tick()
    monkeypatch.setattr(api, "send_video", expire)
    monkeypatch.setattr(publish.time, "time", lambda: NOW + 121)
    queue = publish.PublishingQueue(queue.database.parent, queue.output)
    queue.tick()
    assert begins == [SESSION]
    assert queue.report()["jobs"][0]["state"] == "blocked"
    assert not queue.report()["enabled"]


def test_private_only_response_pauses_public_queue(tmp_path, monkeypatch):
    queue = setup_queue(tmp_path, monkeypatch)
    export(queue.output / "one", b"clip")
    queue.approve("channel", [edit("one")])
    queue.configure(enabled=True)
    monkeypatch.setattr(api, "begin_upload", lambda *a: SESSION)
    monkeypatch.setattr(api, "send_video", lambda *a: {"id": VIDEO_ID, "status": {"privacyStatus": "private"}})
    queue.tick()
    report = queue.report()
    assert not report["enabled"]
    assert report["jobs"][0]["video_id"] == VIDEO_ID
    assert report["jobs"][0]["state"] == "check"


def test_channel_limit_uses_upload_time_and_keeps_queued_clips(tmp_path, monkeypatch):
    queue = setup_queue(tmp_path, monkeypatch)
    export(queue.output / "one", b"first clip")
    export(queue.output / "two", b"second clip")
    queue.approve("channel", [edit("one"), edit("two")])
    queue.configure(enabled=True)
    uploads = []

    def begin(token, metadata, size):
        uploads.append(metadata["status"])
        if len(uploads) > 1:
            raise api.api_error(LimitResponse(400, "uploadLimitExceeded"))
        return SESSION

    monkeypatch.setattr(api, "begin_upload", begin)
    monkeypatch.setattr(api, "send_video", lambda *a: {"id": VIDEO_ID, "status": uploads[0]})
    queue.tick()
    monkeypatch.setattr(publish.time, "time", lambda: NOW + 2 * 3600)
    queue.tick()

    with queue.db() as db:
        accepted, waiting = db.execute("SELECT * FROM jobs ORDER BY id").fetchall()
    assert accepted["state"] == "scheduled" and accepted["slot"] == NOW + publish.LEAD_TIME
    assert accepted["uploaded_at"] == NOW
    assert waiting["state"] == "queued" and waiting["retry_at"] == NOW + 24 * 3600 + 60
    assert "channel" in waiting["detail"] and "upload limit" in waiting["detail"]
    restarted = publish.PublishingQueue(queue.database.parent, queue.output)
    restarted.tick()
    assert len(uploads) == 2
    assert restarted.report()["enabled"]


def test_existing_queue_migrates_and_can_back_off_without_upload_timestamps(tmp_path, monkeypatch):
    queue = setup_queue(tmp_path, monkeypatch)
    export(queue.output / "one", b"first clip")
    queue.approve("channel", [edit("one")])
    with queue.db() as db:
        db.execute("ALTER TABLE jobs DROP COLUMN uploaded_at")
        db.execute("UPDATE jobs SET state='scheduled', video_id=?, slot=?", (VIDEO_ID, NOW + publish.LEAD_TIME))
    queue = publish.PublishingQueue(queue.database.parent, queue.output)
    assert queue.report()["jobs"][0]["video_id"] == VIDEO_ID
    assert queue.channel_limit_retry("channel", NOW) == NOW + 6 * 3600


class LimitResponse:
    def __init__(self, status_code, reason):
        self.status_code = status_code
        self.reason = reason

    def json(self):
        return {"error": {"errors": [{"reason": self.reason}]}}


def test_project_quota_waits_for_pacific_midnight_across_dst(tmp_path, monkeypatch):
    queue = setup_queue(tmp_path, monkeypatch)
    export(queue.output / "one", b"clip")
    queue.approve("channel", [edit("one")])
    queue.configure(enabled=True)
    now = datetime.fromisoformat("2027-03-14T08:02:00+00:00").timestamp()
    monkeypatch.setattr(publish.time, "time", lambda: now)

    def at_quota(*args):
        raise api.api_error(LimitResponse(403, "quotaExceeded"))

    monkeypatch.setattr(api, "begin_upload", at_quota)
    queue.tick()
    with queue.db() as db:
        retry_at, detail = db.execute("SELECT retry_at, detail FROM jobs").fetchone()
    assert retry_at == datetime.fromisoformat("2027-03-15T07:01:00+00:00").timestamp()
    assert "Google Cloud" in detail and "quota" in detail


def test_resume_uses_acknowledged_offset(monkeypatch):
    class Response:
        def __init__(self, status, headers):
            self.status_code = status
            self.headers = headers

        def json(self):
            return {"id": VIDEO_ID}

    events = []

    def request(method, url, headers, data):
        events.append((headers["Content-Range"], data))
        return Response(308, {"Range": "bytes=0-3"}) if len(events) == 1 else Response(201, {})

    monkeypatch.setattr(api, "request", request)
    result = api.send_video("token", SESSION, io.BytesIO(b"12345678"), 8, lambda: events.append("final"), lambda: False)
    assert events == [("bytes */8", b""), "final", ("bytes 4-7/8", b"5678")]
    assert result["id"] == VIDEO_ID
