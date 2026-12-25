import threading
from dataclasses import replace

from clipper.core import Candidate,Config,State
from clipper.discovery import eligible_creator,rank_creator,select_creators
from clipper.editing import edit_plan,retime_words,timeline_inputs
from clipper.engine import Engine


def creator(name,platform="twitch",followers=1000000,viewers=2000):
    c=Candidate(platform,f"https://{platform}.tv/{name}",name,"GTA V","GTA V",viewers,"en",followers=followers,verified=True)
    rank_creator(c,Config())
    return c


def test_fame_filter_excludes_small_channels_and_kick():
    assert eligible_creator(creator("large"),Config())
    assert not eligible_creator(creator("small",followers=1000),Config())
    assert not eligible_creator(creator("large","kick"),Config())


def test_fame_ranking_is_not_just_live_viewers():
    large=creator("large",followers=4000000,viewers=500)
    small=creator("small",followers=1000,viewers=10000)
    assert large.score>small.score


def test_selection_represents_both_platforms_and_distinct_creators():
    candidates=[creator("one"),creator("two"),creator("three"),creator("youtube_creator","youtube")]
    picked=select_creators(candidates,3)
    assert len(picked)==3
    assert {c.platform for c in picked}=={"twitch","youtube"}


def test_edit_plan_has_payoff_preview_and_retimes_captions():
    words=[{"word":"hello","start":15.,"end":16.}, {"word":"look!","start":26.,"end":27.}]
    activity=[{"start":i/2,"end":i/2+.5,"db":-50,"motion":.01} for i in range(80)]
    plan=edit_plan(words,40,{"start":0,"detector":{"moment":26}},activity)
    assert plan["pieces"][0]["kind"]=="cold_open"
    assert plan["removed_quiet_seconds"]>1
    assert plan["duration"]<40
    result=retime_words(words,plan)
    assert result and all(0<=w["start"]<w["end"]<=plan["duration"]+.001 for w in result)
    assert result[0]["word"]=="look!"
    args,graph=timeline_inputs("example.mp4",plan,4)
    assert args.count("-i")==len(plan["pieces"])
    assert "concat=n=" in graph


def test_streams_start_concurrently(monkeypatch):
    engine=Engine.__new__(Engine)
    engine.cfg=Config(max_concurrent_streams=3)
    engine.state=State()
    engine.monitors={}
    engine.failed_sources={}
    engine.stop_event=threading.Event()
    engine.monitor_lock=threading.RLock()
    barrier=threading.Barrier(3)
    started=[]
    def monitor(c,game,force):
        started.append(c.channel)
        engine._source_update(c,phase="watching")
        barrier.wait(timeout=3)
        engine.stop_event.set()
    monkeypatch.setattr(engine,"_monitor_one",monitor)
    monkeypatch.setattr("clipper.engine.discover",lambda *a:[creator("one"),creator("two"),creator("three","youtube")])
    thread=threading.Thread(target=engine._run,args=("GTA V",))
    thread.start();thread.join(timeout=6)
    assert not thread.is_alive()
    assert len(started)==3
    assert not barrier.broken


def test_quiet_static_lead_in_is_trimmed():
    activity=[{"start":i/2,"end":i/2+.5,"db":-60 if i<52 else -20,"motion":.001 if i<52 else .12} for i in range(80)]
    words=[{"word":"reaction!","start":27.,"end":28.}]
    plan=edit_plan(words,40,{"start":0,"detector":{"moment":26}},activity)
    story=next(p for p in plan["pieces"] if p["kind"]=="story")
    assert story["start"]>=25


def test_specific_links_bypass_discovery_and_fame_filter(monkeypatch):
    engine=Engine.__new__(Engine)
    engine.cfg=Config(max_concurrent_streams=1,minimum_followers=99999999)
    engine.state=State();engine.monitors={};engine.failed_sources={}
    engine.stop_event=threading.Event();engine.monitor_lock=threading.RLock()
    seen=[]
    def monitor(candidate,game,force):
        seen.append(candidate)
        engine.stop_event.set()
    def unexpected_discovery(*args):
        raise AssertionError('Manual links must not run automatic discovery')
    monkeypatch.setattr(engine,'_monitor_one',monitor)
    monkeypatch.setattr('clipper.engine.discover',unexpected_discovery)
    engine._run('Live',['https://twitch.tv/example_creator'])
    assert len(seen)==1 and seen[0].manual
    assert seen[0].url=='https://www.twitch.tv/example_creator'
