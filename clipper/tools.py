from __future__ import annotations

import argparse
import json
import sys
import time
import uuid
from dataclasses import asdict
from pathlib import Path

from .core import DATA, ROOT, Candidate, Config, State, atomic_json, binary, probe, run, setup


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=["prepare", "doctor", "discover", "smoke", "live-test"])
    parser.add_argument("--game", default="GTA V")
    args = parser.parse_args()
    setup()
    cfg, state = Config.load(), State()
    if args.command == "prepare":
        from .editor import Editor, music_bed
        Editor(cfg, state).prepare()
        music_bed(DATA / "original_music.wav")
        print("Local caption model and original music are ready.")
    elif args.command == "doctor":
        from .editor import Editor
        from .media import analyze_segment
        print("FFmpeg:", binary("ffmpeg"))
        print("FFprobe:", binary("ffprobe"))
        print("Output:", ROOT / "output clips")
        Editor(cfg, state).prepare()
        print("Speech model: ready, CPU int8; paid API calls: 0")
    elif args.command == "discover":
        from .discovery import discover
        found = discover(args.game, cfg, state)
        atomic_json(DATA / "last_discovery.json", [c.public() for c in found])
        print(json.dumps({"candidates": [c.public() for c in found], "events": state.snapshot()["events"]}, ensure_ascii=True, indent=2))
    elif args.command == "smoke":
        from .editor import Editor
        folder = DATA / "smoke" / uuid.uuid4().hex
        folder.mkdir(parents=True)
        audio = next(ROOT.glob("*.MP4"), None)
        if not audio:
            raise RuntimeError("Smoke test needs the original supplied video for speech audio")
        run([binary("ffmpeg"), "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i", "testsrc2=size=1920x1080:rate=30",
             "-i", audio, "-t", "15", "-map", "0:v", "-map", "1:a", "-c:v", "libx264", "-preset", "ultrafast", "-crf", "28",
             "-threads", "4", "-c:a", "aac", folder / "source.mp4"], timeout=120)
        job = {"id": uuid.uuid4().hex, "work": str(folder), "game": "GTA V", "candidate": Candidate("local-test", "local fixture", "Renderer test", "", "GTA V").public(),
               "test_fixture": True, "created": time.time(), "detector": {"reason": "integration test"}}
        result = Editor(cfg, state).render(job, output_root=DATA / "smoke-output")
        atomic_json(DATA / "smoke_result.json", result)
        print(json.dumps({"file": result["file"], "status": result["status"], "resolution": result["resolution"], "words": len(result["transcript"])}, ensure_ascii=True))
    elif args.command == "live-test":
        from .discovery import discover
        from .editor import Editor
        from .media import Recorder, analyze_segment, cut_window, resolve
        candidates = discover(args.game, cfg, state)
        for candidate in candidates[:12]:
            recorder = None
            try:
                print("Checking", candidate.channel, candidate.platform, flush=True)
                source = resolve(candidate, cfg.minimum_source_height)
                print("Resolved native", source.height, "p", flush=True)
                folder = DATA / "sessions" / uuid.uuid4().hex
                recorder = Recorder(source, folder, cfg)
                deadline = time.monotonic()+95
                while time.monotonic() < deadline:
                    segments = recorder.segments()
                    if segments and segments[-1].end - segments[0].start >= cfg.clip_seconds+6:
                        break
                    if recorder.process.poll() is not None:
                        raise RuntimeError((folder / "capture.log").read_text("utf-8")[-1000:])
                    time.sleep(2)
                segments = recorder.segments()
                if not segments or segments[-1].end-segments[0].start < cfg.clip_seconds:
                    raise RuntimeError("Not enough video arrived in the live test")
                features = analyze_segment(segments[0].path)
                print("Decoded", features, flush=True)
                job_id = uuid.uuid4().hex
                work = DATA / "jobs" / job_id
                work.mkdir()
                start = max(segments[0].start, segments[-1].end-cfg.clip_seconds)
                cut_window(segments, start, start+cfg.clip_seconds, work / "source.mp4")
                job = {"id":job_id,"work":str(work),"game":args.game,"candidate":candidate.public(),"created":time.time(),
                       "detector":{"reason":"first live integration test — manually sampled"},"state":"integration_test"}
                atomic_json(work / "job.json",job)
                recorder.stop()
                recorder = None
                result = Editor(cfg,state).render(job)
                job["state"]="done"
                atomic_json(work / "job.json",job)
                atomic_json(DATA / "live_test_result.json",result)
                print(json.dumps({"file":result["file"],"words":len(result["transcript"]),"resolution":result["resolution"]},ensure_ascii=True))
                return
            except Exception as exc:
                print("Unavailable:", str(exc)[-1200:], flush=True)
            finally:
                if recorder:
                    recorder.stop()
        raise RuntimeError("Live test could not access a native 1080p broadcast")


if __name__ == "__main__":
    main()
