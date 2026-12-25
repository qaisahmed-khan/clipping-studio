import threading

import pytest

from clipper.core import Config
from clipper.editing import edit_plan,retime_words
from clipper.links import parse_video_link
from clipper.video import choose_video_highlights,validate_video_info,video_window


@pytest.mark.parametrize('url',[
    'https://www.youtube.com/watch?v=jNQXAC9IVRw&list=example&t=10',
    'https://youtu.be/jNQXAC9IVRw?si=test',
    'youtube.com/shorts/jNQXAC9IVRw',
    'https://www.youtube.com/live/jNQXAC9IVRw'])
def test_normalizes_video_and_shorts_links(url):
    assert parse_video_link(url)=='https://www.youtube.com/watch?v=jNQXAC9IVRw'


@pytest.mark.parametrize('url',['https://youtube.com/playlist?list=123','https://youtube.com/@channel/live',
    'https://twitch.tv/channel','http://127.0.0.1/video','https://youtube.com.evil.test/watch?v=jNQXAC9IVRw',
    'https://user:pass@youtube.com/watch?v=jNQXAC9IVRw'])
def test_video_mode_rejects_non_video_destinations(url):
    with pytest.raises(ValueError): parse_video_link(url)


def test_live_url_cannot_become_an_endless_video_download():
    with pytest.raises(ValueError,match='completed broadcast'):
        validate_video_info({'is_live':True,'duration':999})
    with pytest.raises(ValueError,match='finite'):
        validate_video_info({'duration':None})
    validate_video_info({'duration':19,'live_status':'not_live'})
    validate_video_info({'duration':100,'live_status':'was_live'})


def row(t,db=-30,motion=.04):
    return {'moment':t,'rms_db':db,'motion':motion,'peak':.9,'width':1920,'height':1080}


def test_video_highlights_are_bounded_and_do_not_overlap():
    rows=[row(t,-12 if t in (105,303,501) else -30,.3 if t in (105,303,501) else .03) for t in range(3,600,6)]
    result=choose_video_highlights(rows,600,Config())
    assert result and any(r['moment']==105 for r in result)
    assert len(result)<=4
    windows=sorted(r['window'] for r in result)
    assert all(0<=a<b<=600 for a,b in windows)
    assert all(a[1]<=b[0] for a,b in zip(windows,windows[1:]))


def test_silent_static_video_does_not_generate_filler():
    assert choose_video_highlights([row(3,-80,0),row(9,-80,0)],12,Config())==[]


def test_short_video_uses_its_actual_duration():
    assert video_window(2,3.5,Config())==(0,3.5)
    words=[{'word':'hello','start':.1,'end':1}]
    plan=edit_plan(words,3.5,{'detector':{}},[])
    assert plan['duration']==3.5
    assert plan['pieces'][0]['end']==3.5
    assert retime_words(words,plan)==words
