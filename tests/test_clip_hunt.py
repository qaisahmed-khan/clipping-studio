import json
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pytest

from clipper import clip_hunt, engine
from clipper.clip_hunt import TwitchClips, rank_clips, same_moment
from clipper.core import Config
from clipper.editing import SkipHighlight
from clipper.editor import caption_files
from clipper.split_edit import overlap, panel_rectangles
from clipper.youtube_publish import PublishingQueue


def test_ranking_uses_full_day_two_hour_floor_and_view_cutoff():
    now = datetime(2026, 11, 20, tzinfo=timezone.utc)

    def clip(key, views, age):
        return {"id": key, "view_count": views, "created_at": (now - timedelta(hours=age)).isoformat()}

    clips = [clip("older", 1100, 12), clip("fast", 220, .5), clip("small", 99, .001),
             clip("outside", 10000, 25), clip("future", 10000, -1)]
    clips.extend(clip(str(i), 45, 5) for i in range(7))
    winners, scanned = rank_clips(clips + [clips[1]], now)
    assert scanned == 10
    assert [(winner["id"], winner["views_per_hour"]) for winner in winners] == [("fast", 110)]
    assert not rank_clips([clips[2]], now)[0]


def test_twitch_window_paginates_until_the_last_page(monkeypatch):
    client = TwitchClips.__new__(TwitchClips)
    start = datetime(2026, 11, 20, tzinfo=timezone.utc)
    end = start + timedelta(minutes=30)
    visited = []

    def get(endpoint, params):
        assert endpoint == "clips"
        assert params["started_at"] == "2026-11-20T00:00:00Z"
        assert params["ended_at"] == "2026-11-20T00:30:00Z"
        visited.append(params.get("after"))
        if "after" in params:
            return {"data":["second"], "pagination":{}}
        return {"data":["first"], "pagination":{"cursor":"page-2"}}

    monkeypatch.setattr(client, "get", get)
    assert client.window("42", start, end) == (["first", "second"], False)
    assert visited == [None, "page-2"]


def test_twitch_keeps_top_results_when_a_window_has_too_many_pages(monkeypatch):
    client = TwitchClips.__new__(TwitchClips)
    start = datetime(2026, 11, 20, tzinfo=timezone.utc)
    end = start + timedelta(minutes=30)

    def get(endpoint, params):
        page = int(params.get("after", "0")) + 1
        return {"data":[f"clip {page}"], "pagination":{"cursor":str(page)}}

    monkeypatch.setattr(client, "get", get)
    assert client.window("42", start, end) == (["clip 1", "clip 2", "clip 3"], True)


def test_rejected_candidate_does_not_block_a_better_cut_of_same_moment():
    same = {"id": "source-a", "broadcaster_id": "streamer", "video_id": "vod", "vod_offset": 101, "duration": 21}
    next_clip = {**same, "id":"source-b", "vod_offset":110}
    assert same_moment(next_clip, same)
    assert not same_moment(next_clip, {**same, "rejected": True})
    assert same_moment(same, {**same, "rejected": True})


def test_split_panels_keep_camera_out_of_gameplay():
    frames = np.zeros((3, 360, 640, 3), dtype=np.uint8)
    frames[1, 100:260, 270:400] = 220
    camera, gameplay = panel_rectangles(frames, (63, 73, 30, 35))
    assert not overlap(camera, gameplay)
    assert camera[0] <= 63 <= camera[0] + camera[2]
    with pytest.raises(SkipHighlight):
        panel_rectangles(frames[:, :, :320], (160, 178, 90, 95))


def test_seam_captions_style_and_word_timing(tmp_path):
    ass, srt = tmp_path / "captions.ass", tmp_path / "captions.srt"
    caption_files([{"word":"Good", "start":.2, "end":.4}, {"word":"play!", "start":.4, "end":.65}], ass, srt, split_screen=True)
    text = ass.read_text("utf-8")
    assert r"\pos(540,960)" in text and r"\1a&HB3&" in text
    assert r"\1c&H0000FFFF&\fscx112" in text and r"\1c&H00FFFFFF&" in text
    assert "00:00:00,200 --> 00:00:00,650" in srt.read_text("utf-8")


def test_hunt_ranks_all_channels_and_queues_authorized_exports(tmp_path, monkeypatch):
    data, output = tmp_path / "data", tmp_path / "output"
    (data / "jobs").mkdir(parents=True)
    output.mkdir()
    monkeypatch.setattr(engine, "DATA", data)
    monkeypatch.setattr(engine, "OUTPUT", output)
    monkeypatch.setattr(engine, "setup", lambda: None)
    fixture = {"id":"clip1", "broadcaster_id":"broadcaster", "title":"A clutch", "url":"https://clips.twitch.tv/example",
               "broadcaster_name":"Streamer", "view_count":900, "views_per_hour":450, "duration":12, "viral":True}
    downloads = []

    class FakeTwitch:
        def __init__(self, stop):
            pass

        can_download = True
        limited_windows = 0

        def search(self, game, **options):
            return game, [fixture, {**fixture, "id":"clip2", "broadcaster_id":"another"}], 20

        def download(self, clip, path, reserve):
            downloads.append(clip["id"])
            if clip["broadcaster_id"] == "another":
                raise clip_hunt.TwitchError("Twitch refused download access", 403)
            path.write_bytes(b"sample")

    monkeypatch.setattr(clip_hunt, "TwitchClips", FakeTwitch)
    monkeypatch.setattr(clip_hunt, "fingerprints", lambda path: [])
    studio = engine.Engine(Config(), finite_only=True)
    publisher = PublishingQueue(data, output)
    publisher.set_connection({"channel_id":"test-youtube", "channel_title":"Test"})
    studio.publisher = publisher

    def render(job):
        assert job["split_screen"] and Path(job["work"], "source.mp4").is_file()
        folder = output / job["id"]
        folder.mkdir()
        for name in ("clip.mp4", "cover.jpg"):
            (folder / name).write_bytes(b"fixture")
        (folder / "post.txt").write_text("Game clutch\n\nSource credit", "utf-8")
        clip = {"folder":str(folder), "status":"ready", "resolution":"1080x1920", "title":"Game clutch",
                "candidate":job["candidate"]}
        (folder / "metadata.json").write_text(json.dumps(clip), "utf-8")
        return clip

    monkeypatch.setattr(studio.editor, "render", render)
    waiting = threading.Event()
    update_state = studio.state.update

    def observe_wait(**updates):
        update_state(**updates)
        if updates.get("phase") == "waiting for new Twitch clips":
            waiting.set()

    monkeypatch.setattr(studio.state, "update", observe_wait)
    studio.start_hunt("Game", {"channel":"test-youtube", "privacy":"public", "kids":False})
    assert waiting.wait(10)
    assert studio.state.snapshot()["running"]
    studio.stop()
    studio.thread.join(10)
    assert not studio.thread.is_alive()
    assert downloads == ["clip1", "clip2"]
    report = publisher.report()
    assert report["enabled"]
    assert [(row["title"], row["state"], row["privacy"]) for row in report["jobs"]] == [("Game clutch", "queued", "public")]
    assert studio.state.snapshot()["video_task"]["clips_saved"] == 1
    assert studio.state.snapshot()["video_task"]["phase"] == "hunt stopped"
    assert [clip["id"] for clip in studio.state.snapshot()["hunt_results"]] == ["clip1", "clip2"]

    monkeypatch.setattr(FakeTwitch, "can_download", False)
    publisher.configure(enabled=False)
    studio.start_hunt("Game", {"channel":"test-youtube", "privacy":"public", "kids":False})
    studio.thread.join(10)
    assert not studio.thread.is_alive()
    assert downloads == ["clip1", "clip2"]
    assert not publisher.report()["enabled"]
    assert studio.state.snapshot()["video_task"]["clips_found"] == 2
    assert studio.state.snapshot()["video_task"]["phase"] == "hunt needs download access"


@pytest.mark.parametrize("public_download", [True, False])
def test_hunt_saves_ten_new_clips_after_skipping_repeats(tmp_path, monkeypatch, public_download):
    data, output = tmp_path / "data", tmp_path / "output"
    (data / "jobs").mkdir(parents=True)
    output.mkdir()
    monkeypatch.setattr(engine, "DATA", data)
    monkeypatch.setattr(engine, "OUTPUT", output)
    monkeypatch.setattr(engine, "setup", lambda: None)
    clips = [{"id":str(i), "broadcaster_id":str(i), "broadcaster_name":f"Streamer {i}",
              "title":str(i), "url":f"https://clips.twitch.tv/example{i}", "view_count":200,
              "views_per_hour":100, "duration":25, "viral":i < 10}
             for i in range(40)]
    clips[2].update(video_id="same-vod", vod_offset=100)
    clips[3].update(video_id="same-vod", vod_offset=105)
    # Background-only history can outlive a clip removed from the library.
    old = data / "jobs" / "old"
    old.mkdir()
    (old / "job.json").write_text(json.dumps({"source_kind":"twitch_clip", "state":"done", "twitch_clip":clips[2]}), "utf-8")
    repeated_frames = [1 << index for index in range(16)]
    monkeypatch.setattr(clip_hunt, "fingerprints",
                        lambda path: repeated_frames if path.read_text() in ("4", "5") else [])
    monkeypatch.setattr(clip_hunt, "HUNT_REFRESH_SECONDS", .01)
    downloads = []
    rendered = []
    scans = []

    def download(clip, path):
        downloads.append(clip["id"])
        if clip["id"] == "0":
            if public_download:
                raise clip_hunt.TwitchError("Public clip no longer available")
            raise clip_hunt.TwitchError("Twitch refused download access", 403)
        path.write_text(clip["id"], "utf-8")

    class FakeTwitch:
        can_download = not public_download
        limited_windows = 0

        def __init__(self, stop):
            pass

        def search(self, game, *, include_backups, on_progress):
            assert include_backups
            if on_progress:
                on_progress(1)
            batch = clips if scans else clips[:6]
            scans.append(len(batch))
            return game, batch, len(batch)

        def download(self, clip, path, reserve):
            assert not public_download
            download(clip, path)

    monkeypatch.setattr(clip_hunt, "TwitchClips", FakeTwitch)
    monkeypatch.setattr(clip_hunt, "download_public_clip", lambda clip, path, reserve, stop: download(clip, path))
    studio = engine.Engine(Config(), finite_only=True)

    def render(job):
        clip_id = job["twitch_clip"]["id"]
        rendered.append(clip_id)
        if clip_id == "1":
            raise SkipHighlight("No stable facecam")
        return {"folder":str(output / job["id"]), "status":"ready"}

    monkeypatch.setattr(studio.editor, "render", render)
    studio.start_hunt("Game", public_download=public_download)
    studio.thread.join(18)
    assert not studio.thread.is_alive()
    report = studio.state.snapshot()["video_task"]
    assert report["phase"] == "hunt complete" and report["clips_saved"] == 10
    assert report["clips_duplicate"] == 3
    assert report["clips_blocked"] == int(not public_download) and report["clips_unsuitable"] == 1
    assert scans == [6, 40]
    assert downloads == ["0", "1", "4", "5", *map(str, range(6, 15))]
    assert rendered == ["1", "4", *map(str, range(6, 15))]


def test_twitch_app_credentials_allow_public_search_without_editor_scope(monkeypatch):
    for name in ("TWITCH_CLIPS_CLIENT_ID", "TWITCH_CLIENT_ID", "TWITCH_CLIPS_ACCESS_TOKEN", "TWITCH_CLIPS_CLIENT_SECRET", "TWITCH_CLIENT_SECRET"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(clip_hunt, "load_twitch_access", lambda: {"client_id":"client", "client_secret":"secret"})
    calls = []

    def request(url, headers=None, params=None, *, data=None):
        calls.append(url)
        if url.endswith("/token"):
            assert data["grant_type"] == "client_credentials"
            return {"access_token":"app-token"}
        if url.endswith("/validate"):
            return {"client_id":"client", "scopes":[]}
        assert headers["Authorization"] == "Bearer app-token"
        return {"data":[]}

    monkeypatch.setattr(clip_hunt, "request_json", request)
    api = TwitchClips(threading.Event())
    assert not api.can_download
    assert api.get("games", {"name":"Game"}) == {"data":[]}
    assert len(calls) == 3


def test_twitch_device_auth_polls_then_saves_refreshable_connection(monkeypatch):
    grants = []
    saved = []

    def request(url, headers=None, params=None, *, data=None):
        if url.endswith("/device"):
            assert data["client_id"] == "public-client"
            assert set(data["scopes"].split()) == clip_hunt.DOWNLOAD_SCOPES
            return {"verification_uri":"https://www.twitch.tv/activate", "device_code":"code",
                    "interval":5, "expires_in":60}
        if url.endswith("/validate"):
            assert headers["Authorization"] == "OAuth user-token"
            return {"client_id":"public-client", "login":"editor"}
        assert data["device_code"] == "code"
        assert data["grant_type"] == "urn:ietf:params:oauth:grant-type:device_code"
        grants.append(data)
        if len(grants) == 1:
            raise clip_hunt.TwitchError("Pending", 400, "authorization_pending")
        return {"access_token":"user-token", "refresh_token":"new-refresh"}

    stop = threading.Event()
    monkeypatch.setattr(stop, "wait", lambda seconds: False)
    monkeypatch.setattr(clip_hunt, "request_json", request)
    monkeypatch.setattr(clip_hunt, "save_twitch_access", lambda *args, **values: saved.append((args, values)))
    grant = clip_hunt.start_twitch_link("public-client")
    assert clip_hunt.finish_twitch_link("public-client", grant, stop)["login"] == "editor"
    assert len(grants) == 2
    assert saved == [(("public-client", "user-token"), {"refresh_token":"new-refresh"})]


def test_twitch_device_auth_rotates_expired_token(monkeypatch):
    monkeypatch.delenv("TWITCH_CLIPS_CLIENT_ID", raising=False)
    monkeypatch.delenv("TWITCH_CLIENT_ID", raising=False)
    monkeypatch.setattr(clip_hunt, "load_twitch_access",
                        lambda: {"client_id":"client", "access_token":"old", "refresh_token":"previous"})
    saved = []

    def request(url, headers=None, params=None, *, data=None):
        if url.endswith("/token"):
            assert data == {"client_id":"client", "refresh_token":"previous", "grant_type":"refresh_token"}
            return {"access_token":"current", "refresh_token":"rotated"}
        if headers["Authorization"] == "OAuth old":
            raise clip_hunt.TwitchError("Expired", 401)
        assert headers["Authorization"] == "OAuth current"
        return {"client_id":"client", "user_id":"123", "login":"editor", "scopes":["editor:manage:clips"]}

    monkeypatch.setattr(clip_hunt, "request_json", request)
    monkeypatch.setattr(clip_hunt, "save_twitch_access", lambda *args, **values: saved.append((args, values)))
    api = TwitchClips(threading.Event())
    assert api.can_download and api.login == "editor"
    assert saved == [(("client", "current"), {"refresh_token":"rotated"})]
