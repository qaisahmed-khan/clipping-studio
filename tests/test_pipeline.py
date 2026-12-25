from pathlib import Path

import pytest

from clipper.core import Config, safe_name
from clipper.detection import Detector
from clipper.discovery import normalize, relevant
from clipper.editor import ass_escape, caption_files, headline, timestamp
from clipper.media import Segment, cut_window


def features(db=-28, motion=.06):
    return {"rms_db": db, "motion": motion, "peak": .8, "height":1080, "width":1920}


def test_chat_spike_and_cooldown():
    detector = Detector(Config())
    for t in range(6, 42, 6):
        assert detector.measure(t, features(), 2) is None
    item = detector.measure(42, features(), 22)
    assert item and item["reason"] == "chat reaction"
    assert detector.measure(48, features(), 30) is None


def test_audio_motion_spike_without_chat():
    detector = Detector(Config())
    for t in range(6, 42, 6):
        detector.measure(t, features(), 0)
    assert detector.measure(42, features(-10, .24), 0)


def test_chat_spike_is_not_rejected_by_unrelated_generic_score():
    detector = Detector(Config())
    for t in range(6, 42, 6):
        assert detector.measure(t, features(), 20) is None
    item = detector.measure(42, features(), 60)
    assert item and item["reason"] == "chat reaction"
    assert item["score"] < detector.cfg.minimum_highlight_score


def test_chat_reaction_can_trigger_on_a_stationary_camera():
    detector=Detector(Config())
    for t in range(6,42,6):
        detector.measure(t,features(motion=.002),20)
    assert detector.measure(42,features(motion=.002),60)


def test_audio_motion_trigger_does_not_also_require_extreme_generic_score():
    detector = Detector(Config())
    for t in range(6, 42, 6):
        detector.measure(t, features(), 0)
    item = detector.measure(42, features(-18, .10), 0)
    assert item and item["score"] < detector.cfg.minimum_highlight_score


def test_best_meaningful_reaction_is_selected_within_two_minutes():
    detector = Detector(Config())
    chosen = []
    for t in range(6, 126, 6):
        item = detector.measure(t, features(-22, .08) if t==60 else features(), 0)
        if item:
            chosen.append(item)
    assert len(chosen)==1
    assert chosen[0]["moment"]==60
    assert chosen[0]["reason"]=="best recent reaction"


def test_silence_does_not_create_periodic_filler():
    detector = Detector(Config())
    for t in range(6, 420, 6):
        assert detector.measure(t, features(-70, .001), 0) is None


def test_ordinary_footage_never_becomes_periodic_filler():
    detector = Detector(Config())
    items = [detector.measure(t, features(), 0) for t in range(6, 186, 6)]
    assert all(i is None for i in items)


def test_game_aliases_and_word_boundaries():
    assert normalize("GTA V")[0] == "Grand Theft Auto V"
    assert relevant("GTA 5 roleplay LIVE", "GTA V")
    assert relevant("Grand Theft Auto V (GTA)", "GTA V")
    assert not relevant("GTA VI trailer only", "GTA V")
    assert not relevant("vlog about unrelated things", "GTA V")
    assert normalize("GTA VI")[0] == "Grand Theft Auto VI"
    assert relevant("Grand Theft Auto VI", "GTA VI")
    assert relevant("GTA 6 LIVE", "Grand Theft Auto VI")
    assert not relevant("Grand Theft Auto V", "GTA VI")


def test_caption_output_is_timed_and_injection_safe(tmp_path):
    words = [{"word": "hello{\\pos(0,0)}", "start":.1, "end":.4}, {"word":"world!","start":.5,"end":.8}]
    caption_files(words, tmp_path / "sub.ass", tmp_path / "sub.srt")
    ass = (tmp_path / "sub.ass").read_text("utf-8")
    srt = (tmp_path / "sub.srt").read_text("utf-8")
    assert "PlayResX: 1080" in ass and "\\pos(0,0)" not in ass
    assert "00:00:00,100 --> 00:00:00,800" in srt
    assert timestamp(59.999, True) == "0:01:00.00"


def test_cut_rejects_recording_gaps(tmp_path):
    segments = [Segment(tmp_path / "a.ts",0,6),Segment(tmp_path / "b.ts",12,18)]
    with pytest.raises(RuntimeError,match="gap"):
        cut_window(segments,0,18,tmp_path / "out.mp4")


def test_cut_rejects_incomplete_future_window(tmp_path):
    with pytest.raises(RuntimeError, match="not fully recorded"):
        cut_window([Segment(tmp_path / "a.ts",0,6)],0,20,tmp_path / "out.mp4")


def test_headline_prefers_complete_spoken_question():
    words = [{"word":w,"start":24+i*.2,"end":24.2+i*.2} for i,w in enumerate("You guys want to see a bug?".split())]
    assert headline(words, "GTA V") == "You guys want to see a bug?"
    assert headline([], "GTA V") == "GTA V · Live highlight"
