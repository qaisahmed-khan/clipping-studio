import queue
from types import SimpleNamespace

import pytest

from clipper.core import Candidate, Config, State
from clipper.engine import Engine
from clipper.media import Segment, WindowNotReady


@pytest.fixture
def engine(tmp_path, monkeypatch):
    import clipper.engine as module
    monkeypatch.setattr(module, "DATA", tmp_path)
    result=Engine.__new__(Engine)
    result.cfg=Config()
    result.state=State()
    result.jobs=queue.Queue(maxsize=1)
    return result


def recording(tmp_path, start=2, end=62):
    return SimpleNamespace(folder=tmp_path, segments=lambda:[Segment(tmp_path/"part.ts",start,end)])


def reaction(moment=28):
    return {"moment":moment,"score":5,"reason":"chat reaction"}


def creator():
    return Candidate("twitch","https://twitch.tv/example","Example","Live","GTA VI")


def test_clip_starts_at_actual_first_timestamp(engine, tmp_path, monkeypatch):
    calls=[]
    monkeypatch.setattr("clipper.engine.cut_window",lambda s,a,b,p:calls.append((a,b)))
    assert engine._queue(recording(tmp_path),reaction(26),creator(),"GTA VI")
    assert calls==[(2,42)]
    assert engine.jobs.get_nowait()["start"]==2


def test_pending_reaction_survives_full_edit_queue(engine, tmp_path, monkeypatch):
    engine.jobs.put("busy")
    pending=[reaction()]
    engine._drain_pending(recording(tmp_path),pending,creator(),"GTA VI")
    assert len(pending)==1
    engine.jobs.get_nowait()
    monkeypatch.setattr("clipper.engine.cut_window",lambda *a:None)
    engine._drain_pending(recording(tmp_path),pending,creator(),"GTA VI")
    assert not pending
    assert engine.jobs.qsize()==1


def test_pending_reaction_retries_when_final_segment_is_not_ready(engine, tmp_path, monkeypatch):
    def not_ready(*args):
        raise WindowNotReady("not fully recorded yet")
    monkeypatch.setattr("clipper.engine.cut_window",not_ready)
    pending=[reaction()]
    engine._drain_pending(recording(tmp_path),pending,creator(),"GTA VI")
    assert len(pending)==1
    assert not list((tmp_path/"jobs").iterdir())
    monkeypatch.setattr("clipper.engine.cut_window",lambda *a:None)
    engine._drain_pending(recording(tmp_path),pending,creator(),"GTA VI")
    assert not pending


def test_stop_preserves_selected_reaction_before_full_postroll(engine, tmp_path, monkeypatch):
    calls=[]
    monkeypatch.setattr("clipper.engine.cut_window",lambda s,a,b,p:calls.append((a,b)))
    pending=[reaction(28)]
    engine._drain_pending(recording(tmp_path,end=34),pending,creator(),"GTA VI")
    assert pending and not calls
    engine._drain_pending(recording(tmp_path,end=34),pending,creator(),"GTA VI",final=True)
    assert not pending and calls==[(2,34)]
