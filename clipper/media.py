from __future__ import annotations

import csv
import json
import re
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from .core import DATA, NO_WINDOW, Candidate, Config, binary, probe, run


@dataclass
class Source:
    video_url: str
    audio_url: str = ""
    height: int = 0
    headers: dict = None
    channel: str = ""
    title: str = ""
    game: str = ""
    stream_url: str = ""
    stream_name: str = ""


def resolve_in_process(candidate, minimum):
    if candidate.platform not in ("twitch", "youtube"):
        raise RuntimeError("Only YouTube and Twitch sources are enabled")
    if candidate.platform == "twitch":
        from streamlink import Streamlink
        session = Streamlink()
        session.set_option("http-timeout", 15)
        session.set_option("stream-timeout", 20)
        streams = session.streams(candidate.url)
        choices = []
        for name, stream in streams.items():
            match = re.match(r"(\d+)p(\d*)", name)
            if match and int(match[1]) >= minimum:
                choices.append((int(match[1]), int(match[2] or 30), stream, name))
        if not choices:
            raise RuntimeError(f"No native {minimum}p stream available ({', '.join(streams)})")
        height, fps, stream, name = min(choices, key=lambda x: (x[0], -x[1]))
        source=Source(stream.to_url(), height=height, headers={"User-Agent": "Mozilla/5.0"},
                      stream_url=candidate.url, stream_name=name)
        if candidate.manual:
            try:
                import requests
                from .discovery import PUBLIC_TWITCH_CLIENT
                login=candidate.url.rstrip('/').rsplit('/',1)[-1]
                query='query($login:String!){user(login:$login){displayName stream{title game{name}}}}'
                r=requests.post('https://gql.twitch.tv/gql',json={'query':query,'variables':{'login':login}},headers={'Client-ID':PUBLIC_TWITCH_CLIENT},timeout=10)
                user=r.json().get('data',{}).get('user') or {}
                item=user.get('stream') or {}
                source.channel=user.get('displayName') or login
                source.title=item.get('title','')
                source.game=(item.get('game') or {}).get('name','')
            except Exception:
                pass
        return source
    from yt_dlp import YoutubeDL
    from .discovery import QuietLogger
    with YoutubeDL({"quiet": True, "logger": QuietLogger(), "socket_timeout": 15, "retries": 1,
                    "format": f"best[height>={minimum}][protocol^=m3u8]/bestvideo[height>={minimum}]+bestaudio/best[height>={minimum}]"}) as ydl:
        info = ydl.extract_info(candidate.url, download=False)
    if not info or info.get("live_status") != "is_live":
        raise RuntimeError("The selected YouTube broadcast is no longer live")
    formats = info.get("requested_formats") or [info]
    video = next((f for f in formats if f.get("vcodec", "none") != "none"), None)
    audio = next((f for f in formats if f.get("vcodec") == "none" and f.get("acodec") != "none"), None)
    if not video or (video.get("height") or 0) < minimum:
        raise RuntimeError(f"No native {minimum}p video is accessible")
    return Source(video["url"], audio["url"] if audio else "", video["height"], video.get("http_headers", {}),
                  channel=info.get('channel') or info.get('uploader') or '',title=info.get('title') or '',game=info.get('game') or '')


def resolve(candidate, minimum):
    if getattr(sys,"frozen",False) or Path(sys.executable).name.lower()=="pythonw.exe":
        import uuid
        folder=DATA/"resolver"
        folder.mkdir(parents=True,exist_ok=True)
        key=uuid.uuid4().hex
        request,result=folder/f"{key}.request.json",folder/f"{key}.result.json"
        request.write_text(json.dumps({"candidate":candidate.public(),"minimum":minimum}),encoding="utf-8")
        try:
            command=[sys.executable] if getattr(sys,"frozen",False) else [sys.executable,str(Path(__file__).resolve().parent.parent/"desktop_entry.py")]
            run(command+["--resolve-stream",request,result],timeout=65)
            payload=json.loads(result.read_text("utf-8"))
            if payload.get("error"):
                raise RuntimeError(payload["error"])
            return Source(**payload["source"])
        finally:
            request.unlink(missing_ok=True)
            result.unlink(missing_ok=True)
    result = run([sys.executable, "-m", "clipper.media", json.dumps(candidate.public()), str(minimum)], timeout=65)
    return Source(**json.loads(result.stdout.strip().splitlines()[-1]))


@dataclass
class Segment:
    path: Path
    start: float
    end: float


class Recorder:
    def __init__(self, source: Source, folder: Path, cfg: Config, realtime=False):
        self.folder = folder
        self.folder.mkdir(parents=True, exist_ok=True)
        self.index = folder / "segments.csv"
        self.process = None
        self.log_handle = None
        self.transport = None
        self.transport_log = None
        self.log_handle = (folder / "capture.log").open("w", encoding="utf-8")
        args = [binary("ffmpeg"), "-hide_banner", "-loglevel", "warning", "-nostats", "-y"]
        urls = [source.video_url] + ([source.audio_url] if source.audio_url else [])
        if source.stream_url and not getattr(sys, "frozen", False):
            # Keep Streamlink's segment retries, parallel downloads and live-edge
            # buffer. Passing only its playlist URL to FFmpeg lost those features
            # and caused two-second holes in Twitch recordings.
            python = Path(sys.executable)
            if python.name.lower() == "pythonw.exe":
                python = python.with_name("python.exe")
            self.transport_log = (folder / "transport.log").open("w", encoding="utf-8")
            command = [str(python), "-m", "streamlink", "--stdout", "--loglevel", "warning",
                       "--hls-live-edge", "6", "--stream-segment-threads", "3",
                       "--stream-segment-attempts", "4", "--ringbuffer-size", "16M",
                       "--stream-timeout", "30", source.stream_url, source.stream_name]
            self.transport = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                              stderr=self.transport_log, creationflags=NO_WINDOW)
            urls = ["pipe:0"]
        for url in urls:
            if str(url).startswith("http"):
                args += ["-rw_timeout", "20000000", "-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "5"]
                if source.headers:
                    args += ["-headers", "".join(f"{k}: {v}\r\n" for k, v in source.headers.items() if "\n" not in k + v)]
            if realtime:
                args += ["-re"]
            args += ["-i", url]
        args += ["-map", "0:v:0", "-map", "1:a:0" if source.audio_url else "0:a:0?",
                 "-c:v", "copy", "-c:a", "aac", "-b:a", "160k", "-threads", "2",
                 "-avoid_negative_ts", "make_zero", "-f", "segment", "-segment_time", str(cfg.segment_seconds),
                 "-segment_format", "mpegts", "-segment_list", str(self.index), "-segment_list_type", "csv",
                 "-reset_timestamps", "1", str(folder / "part_%07d.ts")]
        try:
            self.process = subprocess.Popen(args, stdin=self.transport.stdout if self.transport else subprocess.PIPE,
                                            stdout=subprocess.DEVNULL, stderr=self.log_handle, creationflags=NO_WINDOW)
        except Exception:
            self.stop()
            raise
        finally:
            if self.transport and self.transport.stdout:
                self.transport.stdout.close()
        self.created = time.monotonic()

    def segments(self):
        if not self.index.exists():
            return []
        result = []
        for row in csv.reader(self.index.read_text("utf-8", errors="replace").splitlines()):
            if len(row) != 3:
                continue
            try:
                path = Path(row[0])
                if not path.is_absolute():
                    path = self.folder / path
                if path.is_file():
                    result.append(Segment(path, float(row[1]), float(row[2])))
            except ValueError:
                continue
        return result

    def stop(self):
        if self.transport and self.transport.poll() is None:
            self.transport.terminate()
            try:
                self.transport.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.transport.kill()
                self.transport.wait(timeout=5)
        if self.process and self.process.poll() is None:
            try:
                if self.transport:
                    self.process.wait(timeout=8)  # EOF flushes the final media segment.
                else:
                    self.process.communicate(b"q\n", timeout=8)
            except (subprocess.TimeoutExpired, OSError):
                self.process.kill()
                self.process.wait(timeout=10)
        if self.log_handle:
            self.log_handle.close()
        if self.transport_log:
            self.transport_log.close()


def analyze_segment(path):
    """Cheap CPU measurements; no transcription and no network/model calls."""
    import av
    energy, peak, motion, previous, next_video = [], [], [], None, 0.0
    width = height = 0
    with av.open(str(path)) as container:
        for stream in container.streams:
            if stream.type == "video":
                # Detection needs a few pictures, not every 1080p/60 frame.
                # Keep each monitor's decoder small so six streams can keep up.
                stream.codec_context.skip_frame = "NONKEY"
                stream.codec_context.thread_count = 1
            elif stream.type == "audio":
                stream.codec_context.thread_count = 1
        for packet in container.demux():
            if packet.stream.type not in ("video", "audio"):
                continue
            for frame in packet.decode():
                if isinstance(frame, av.AudioFrame):
                    arr = frame.to_ndarray()
                    scale = np.iinfo(arr.dtype).max if np.issubdtype(arr.dtype, np.integer) else 1
                    samples = arr.astype(np.float32) / scale
                    energy.append(float(np.mean(samples * samples)))
                    peak.append(float(np.max(np.abs(samples))))
                elif isinstance(frame, av.VideoFrame):
                    width, height = frame.width, frame.height
                    ts = frame.time or 0
                    if ts >= next_video:
                        image = frame.reformat(width=64, height=36, format="gray").to_ndarray().astype(np.float32)
                        if previous is not None:
                            motion.append(float(np.mean(np.abs(image - previous))) / 255)
                        previous = image
                        next_video = ts + 1
    rms = float(np.sqrt(np.mean(energy))) if energy else 0
    return {"rms_db": round(float(20 * np.log10(max(rms, 1e-7))), 2), "peak": max(peak, default=0),
            "motion": round(float(np.mean(motion)), 4) if motion else 0, "width": width, "height": height}


class WindowNotReady(RuntimeError):
    """A valid recording window still needs its final segment."""


def cut_window(segments, start, end, destination):
    selected = [s for s in segments if s.end > start and s.start < end]
    if not selected:
        raise RuntimeError("The selected highlight is outside the recording buffer")
    if selected[-1].end < end - .5:
        raise WindowNotReady("The requested clip is not fully recorded yet")
    if selected[0].start > start + .5:
        raise RuntimeError("The requested clip is not fully recorded yet")
    for a, b in zip(selected, selected[1:]):
        if b.start - a.end > .5:
            raise RuntimeError("Recording gap inside highlight; refusing an incomplete clip")
    concat = destination.parent / "segments.txt"
    concat.write_text("".join("file '" + s.path.resolve().as_posix().replace("'", "'\\''") + "'\n" for s in selected), "utf-8")
    run([binary("ffmpeg"), "-hide_banner", "-loglevel", "error", "-y", "-f", "concat", "-safe", "0", "-i", concat,
         "-ss", f"{max(0, start - selected[0].start):.3f}", "-t", f"{end - start:.3f}",
         "-map", "0:v:0", "-map", "0:a:0?", "-c", "copy", "-avoid_negative_ts", "make_zero", destination], timeout=90)
    return destination


if __name__ == "__main__":
    try:
        from dataclasses import asdict
        value = resolve_in_process(Candidate(**json.loads(sys.argv[1])), int(sys.argv[2]))
        print(json.dumps(asdict(value)))
    except Exception as exc:
        print(str(exc), file=sys.stderr)
        sys.exit(1)
