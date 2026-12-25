import json

import pytest

from clipper import clip_library as library
from clipper.youtube_publish import PublishingQueue


def export(output, name, created, **fields):
    folder = output / name
    folder.mkdir(parents=True)
    (folder / "clip.mp4").write_bytes(name.encode())
    (folder / "cover.jpg").write_bytes(b"placeholder")
    (folder / "post.txt").write_text("Title\n\nSource", "utf-8")
    metadata = {"created": created, "status": "ready", "resolution": "1080x1920", "title": name,
                "candidate": {"channel": "Source"}, **fields}
    (folder / "metadata.json").write_text(json.dumps(metadata), "utf-8")


def test_retention_starts_at_limit_and_protects_queued_exports(tmp_path, monkeypatch):
    output = tmp_path / "exports"
    data = tmp_path / "data"
    trash = tmp_path / "trash"
    trash.mkdir()
    monkeypatch.setattr(library, "LIBRARY_LIMIT", 5)
    monkeypatch.setattr(library, "CLEANUP_BATCH_SIZE", 2)
    monkeypatch.setattr(library, "move_to_trash", lambda folder: folder.rename(trash / folder.name))
    for created, name in enumerate(("first", "second", "third", "fourth")):
        export(output, name, created, folder=str(trash))
    events = []
    assert [clip["title"] for clip in library.load_clip_library(output, data, events.append)] == ["fourth", "third", "second", "first"]
    assert list(trash.iterdir()) == []

    queue = PublishingQueue(data, output)
    queue.set_connection({"channel_id": "channel", "channel_title": "Channel"})
    queue.approve("channel", [("first", "First", "", "public", False)])
    export(output, "fifth", 4)
    clips = library.load_clip_library(output, data, events.append)
    assert [clip["title"] for clip in clips] == ["fifth", "fourth", "first"]
    assert {folder.name for folder in trash.iterdir()} == {"second", "third"}
    assert queue.report()["jobs"][0]["state"] == "queued"
    assert any("2 older clips" in event for event in events)


def test_partial_batch_resumes_below_threshold(tmp_path, monkeypatch):
    output = tmp_path / "exports"
    data = tmp_path / "data"
    trash = tmp_path / "trash"
    trash.mkdir()
    monkeypatch.setattr(library, "LIBRARY_LIMIT", 4)
    monkeypatch.setattr(library, "CLEANUP_BATCH_SIZE", 2)
    for created in range(4):
        export(output, f"clip-{created}", created)
    locked = True

    def trash_export(folder):
        if locked and folder.name == "clip-1":
            raise OSError("Clip is in use")
        folder.rename(trash / folder.name)

    monkeypatch.setattr(library, "move_to_trash", trash_export)
    events = []
    assert len(library.load_clip_library(output, data, lambda *args: events.append(args))) == 3
    assert json.loads((data / "clip-retention.json").read_text("utf-8")) == ["clip-1"]
    assert any("deferred" in event[0] for event in events)

    locked = False
    assert len(library.load_clip_library(output, data, lambda *args: events.append(args))) == 2
    assert {folder.name for folder in trash.iterdir()} == {"clip-0", "clip-1"}
    assert not (data / "clip-retention.json").exists()


def test_discard_removes_unstarted_queue_entry_and_recycles_clip_and_source(tmp_path, monkeypatch):
    output = tmp_path / "exports"
    data = tmp_path / "data"
    trash = tmp_path / "trash"
    trash.mkdir()
    folder = output / "discarded"
    export(output, "discarded", 1, id="job1")
    export(output, "kept", 2)
    work = data / "jobs" / "job1"
    work.mkdir(parents=True)
    (work / "source.mp4").write_bytes(b"original source")
    (work / "job.json").write_text(json.dumps({"state":"done", "output":str(folder)}), "utf-8")
    queue = PublishingQueue(data, output)
    queue.set_connection({"channel_id":"channel", "channel_title":"Channel"})
    queue.approve("channel", [(name, name, "", "public", False) for name in ("discarded", "kept")])
    monkeypatch.setattr(library, "move_to_trash", lambda path: path.rename(trash / path.name))

    library.discard_clip(queue, folder)

    assert not folder.exists() and (trash / folder.name / "clip.mp4").is_file()
    assert not (work / "source.mp4").exists() and (trash / "source.mp4").is_file()
    assert (work / "job.json").is_file()
    assert [job["folder"] for job in queue.report()["jobs"]] == ["kept"]
    assert [clip["title"] for clip in library.load_clip_library(output, data, lambda *_: None)] == ["kept"]


@pytest.mark.parametrize("state", ["active", "session", "scheduled", "locked"])
def test_discard_keeps_file_and_queue_when_the_clip_cannot_be_moved(tmp_path, monkeypatch, state):
    output = tmp_path / "exports"
    folder = output / "clip"
    export(output, folder.name, 1)
    queue = PublishingQueue(tmp_path / "data", output)
    queue.set_connection({"channel_id":"channel", "channel_title":"Channel"})
    queue.approve("channel", [(folder.name, "Clip", "", "public", False)])
    job_id = queue.report()["jobs"][0]["id"]
    if state == "active":
        queue.active = job_id
    elif state == "session":
        queue.update_job(job_id, session="upload-session")
    elif state == "scheduled":
        queue.update_job(job_id, state="scheduled", video_id="youtube-id")

    def recycle(path):
        assert state == "locked"
        raise OSError("File is in use")

    monkeypatch.setattr(library, "move_to_trash", recycle)
    with pytest.raises(OSError if state == "locked" else ValueError):
        library.discard_clip(queue, folder)
    assert (folder / "clip.mp4").is_file()
    assert queue.report()["jobs"][0]["id"] == job_id
