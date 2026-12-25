from unittest.mock import MagicMock

from clipper.core import Config
from clipper.media import Recorder, Source


def test_twitch_uses_buffered_downloader_and_flushes_without_sending_text_into_media(tmp_path, monkeypatch):
    transport, ffmpeg = MagicMock(), MagicMock()
    transport.poll.return_value=None
    ffmpeg.poll.return_value=None
    calls=[]
    def popen(command, **kwargs):
        calls.append((command, kwargs))
        return transport if len(calls)==1 else ffmpeg
    monkeypatch.setattr("clipper.media.subprocess.Popen",popen)
    monkeypatch.setattr("clipper.media.binary",lambda name:name)
    source=Source("https://example.test/1080.m3u8",height=1080,
                  stream_url="https://twitch.tv/example",stream_name="1080p60")
    recorder=Recorder(source,tmp_path,Config())
    assert len(calls)==2
    assert calls[0][0][-2:]==[source.stream_url,"1080p60"]
    assert "--stream-segment-threads" in calls[0][0]
    assert "--hls-live-edge" in calls[0][0]
    assert "pipe:0" in calls[1][0]
    assert source.video_url not in calls[1][0]
    assert calls[1][1]["stdin"] is transport.stdout
    recorder.stop()
    transport.terminate.assert_called_once()
    ffmpeg.wait.assert_called_once()
    ffmpeg.communicate.assert_not_called()


def test_youtube_and_local_sources_keep_direct_capture(tmp_path,monkeypatch):
    ffmpeg=MagicMock();ffmpeg.poll.return_value=None
    commands=[]
    def popen(command,**kwargs):
        commands.append(command)
        return ffmpeg
    monkeypatch.setattr("clipper.media.subprocess.Popen",popen)
    monkeypatch.setattr("clipper.media.binary",lambda name:name)
    recorder=Recorder(Source("https://example.test/youtube.m3u8",height=1080),tmp_path,Config())
    assert len(commands)==1 and "https://example.test/youtube.m3u8" in commands[0]
    recorder.stop()
    ffmpeg.communicate.assert_called_once_with(b"q\n",timeout=8)
