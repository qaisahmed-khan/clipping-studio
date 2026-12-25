from __future__ import annotations

import hashlib
import json
import math
import os
import random
import re
import textwrap
import threading
import time
import wave
from pathlib import Path

import numpy as np

from .core import BUNDLE, DATA, OUTPUT, ROOT, Config, atomic_json, binary, probe, run, safe_name
from .editing import SkipHighlight, activity_timeline, edit_plan, impact_output_times, retime_words, timeline_inputs


def music_bed(path):
    """Create an original instrumental loop, rather than downloading commercial music."""
    if path.exists():
        return path
    sr, bpm, bars = 32000, 100, 16
    beat = 60 / bpm
    duration = bars * 4 * beat
    out = np.zeros(int(duration * sr), np.float32)
    rng = random.Random(7331)
    chords = [(45, 48, 52), (41, 45, 48), (48, 52, 55), (43, 47, 50)]
    def add(sound, at):
        pos = int(at * sr)
        n = min(len(sound), len(out) - pos)
        if n > 0:
            out[pos:pos+n] += sound[:n]
    for bar in range(bars):
        chord = chords[(bar // 2) % 4]
        for n in range(8):
            t = np.arange(int(.38 * sr)) / sr
            note = chord[n % 3] + 12
            f = 440 * 2 ** ((note - 69) / 12)
            add((np.sin(2*np.pi*f*t) + .25*np.sin(4*np.pi*f*t)) * np.exp(-t*11) * np.minimum(t/.008, 1) * .12,
                (bar*4 + n*.5)*beat)
        for b in range(4):
            t = np.arange(int(.25 * sr))/sr
            add(np.sin(2*np.pi*(48*t + 65*.025*(1-np.exp(-t/.025)))) * np.exp(-t*20) * .25, (bar*4+b)*beat)
            h = np.array([rng.gauss(0, 1) for _ in range(int(.045*sr))], dtype=np.float32)
            h = np.diff(h, prepend=0) * np.exp(-np.arange(len(h))/sr*100) * .025
            add(h, (bar*4+b+.5)*beat)
        t = np.arange(int(3.7*beat*sr))/sr
        bass = 440*2**((chord[0]-12-69)/12)
        add(np.sin(2*np.pi*bass*t)*.13*np.minimum(t/.03, 1)*np.minimum((len(t)/sr-t)/.1, 1), bar*4*beat)
    out /= max(1, float(np.max(np.abs(out)))*1.1)
    stereo = np.stack([out, out*.98], axis=1)
    with wave.open(str(path), "wb") as f:
        f.setnchannels(2)
        f.setsampwidth(2)
        f.setframerate(sr)
        f.writeframes((stereo*32767).astype("<i2").tobytes())
    return path


def graphics(path, game, channel, platform, title, cta="LIKE  •  SHARE  •  FOLLOW  •  SUBSCRIBE"):
    from PySide6.QtCore import QRect, Qt
    from PySide6.QtGui import QColor, QFont, QFontMetrics, QGuiApplication, QImage, QPainter

    # CLI renders also need a font database, so keep the application alive here.
    application = QGuiApplication.instance() or QGuiApplication([])
    image = QImage(1080, 1920, QImage.Format.Format_ARGB32_Premultiplied)
    image.fill(Qt.GlobalColor.transparent)
    painter = QPainter(image)
    try:
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        for rect, radius, background, foreground, text, size in (
            (QRect(70, 215, 940, 84), 38, QColor(190,246,110,248), QColor(15,24,12), cta, 33),
            (QRect(95, 1530, 890, 75), 20, QColor(10,14,20,210), QColor(225,230,235),
             f"{channel}  ·  {platform.upper()}", 28),
        ):
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(background)
            painter.drawRoundedRect(rect, radius, radius)
            font = QFont("Arial")
            font.setBold(True)
            font.setPixelSize(size)
            while size > 20 and QFontMetrics(font).horizontalAdvance(text) > rect.width()-76:
                size -= 1
                font.setPixelSize(size)
            painter.setFont(font)
            painter.setPen(foreground)
            text = QFontMetrics(font).elidedText(text, Qt.TextElideMode.ElideRight, rect.width()-76)
            painter.drawText(rect, Qt.AlignmentFlag.AlignCenter, text)
    finally:
        painter.end()
    if not image.save(str(path)):
        raise OSError("Could not save the clip overlay.")


def ass_escape(text):
    return text.replace("\\", "＼").replace("{", "(").replace("}", ")").replace("\n", " ").replace("\r", " ")


def timestamp(value, ass=False):
    units = int(round(max(0, value) * (100 if ass else 1000)))
    unit = 100 if ass else 1000
    seconds, frac = divmod(units, unit)
    minutes, sec = divmod(seconds, 60)
    hour, minute = divmod(minutes, 60)
    return f"{hour}:{minute:02}:{sec:02}.{frac:02}" if ass else f"{hour:02}:{minute:02}:{sec:02},{frac:03}"


def caption_files(words, ass_path, srt_path, *, split_screen=False):
    header = """[Script Info]
ScriptType: v4.00+
PlayResX: 1080
PlayResY: 1920
WrapStyle: 0
[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Main,Arial,82,&H00FFFFFF,&H0069FFB4,&H00101010,&H95000000,-1,0,0,0,100,100,0,0,1,5,3,2,65,65,480,1
Style: Hook,Arial,68,&H00FFFFFF,&H00FFFFFF,&H00101010,&H95000000,-1,0,0,0,100,100,0,0,1,4,2,5,90,90,0,1
[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    active_color = "&H0000FFFF&" if split_screen else "&H0069FFB4&"
    if split_screen:
        header = header.replace("Style: Main,Arial,82,&H00FFFFFF,&H0069FFB4,&H00101010,&H95000000,-1,0,0,0,100,100,0,0,1,5,3,2,65,65,480,1",
                                "Style: Main,Arial,64,&H00FFFFFF,&H0000FFFF,&H00000000,&H00000000,-1,0,0,0,100,100,0,0,1,5,0,5,55,55,0,1")
    events, srt, group = [], [], []
    groups = []
    for w in words:
        if group and (len(group) >= 3 or w["start"] - group[-1]["end"] > .65 or
                      len(" ".join(x["word"] for x in group)) + len(w["word"]) > 24):
            groups.append(group)
            group = []
        group.append(w)
        if w["word"].strip().endswith((".", "!", "?")):
            groups.append(group)
            group = []
    if group:
        groups.append(group)
    for i, group in enumerate(groups):
        start = group[0]["start"]
        end = max(start+.12, group[-1]["end"])
        if split_screen:
            band = r"{\an7\pos(62,908)\bord0\shad0\1c&H000000&\1a&HB3&\p1}m 0 0 l 956 0 l 956 104 l 0 104"
            events.append(f"Dialogue: 0,{timestamp(start,True)},{timestamp(end,True)},Main,,0,0,0,,{band}")
        for index,w in enumerate(group):
            a=w["start"]
            b=group[index+1]["start"] if index+1<len(group) else max(a+.12,w["end"])
            if b <= a:
                continue
            normal = r"{\1c&H00FFFFFF&\fscx100\fscy100}"
            active = "{\\1c" + active_color + (r"\fscx112\fscy112\t(0,115,\fscx100\fscy100)}" if split_screen else "}")
            if not split_screen:
                normal = r"{\1c&H00FFFFFF&}"
            tokens = [(active if j == index else normal) + ass_escape(x["word"].strip()) for j, x in enumerate(group)]
            pop = r"{\pos(540,960)}" if split_screen else r"{\fscx108\fscy108\t(0,100,\fscx100\fscy100)}"
            events.append(f"Dialogue: {int(split_screen)},{timestamp(a,True)},{timestamp(b,True)},Main,,0,0,0,,"+pop+" ".join(tokens))
        srt.append(f"{i+1}\n{timestamp(start)} --> {timestamp(end)}\n" + " ".join(w["word"].strip() for w in group) + "\n")
    ass_path.write_text(header + "\n".join(events), "utf-8")
    srt_path.write_text("\n".join(srt), "utf-8")


def edit_graphics(ass_path,title,plan):
    total=plan["duration"]
    lines=[]
    hook=ass_escape("\\N".join(textwrap.wrap(title,29)[:2])).replace("＼N","\\N")
    lines.append(f"Dialogue: 2,0:00:00.00,{timestamp(min(2.3,total),True)},Hook,,0,0,0,,{{\\pos(540,423)\\fad(80,160)}}{hook}")
    cold=plan["pieces"][0]
    if cold["kind"]=="cold_open":
        end=cold["end"]-cold["start"]
        lines.append(f"Dialogue: 2,{timestamp(end,True)},{timestamp(end+1.2,True)},Hook,,0,0,0,,{{\\pos(540,423)\\fs34\\1c&H0069FFB4&\\fad(50,150)}}MOMENTS EARLIER")
    lines.append(f"Dialogue: 1,0:00:00.00,{timestamp(total,True)},Hook,,0,0,0,,{{\\an7\\pos(70,1740)\\p1\\bord0\\shad0\\1c&H0069FFB4&\\fscx0\\t(0,{int(total*1000)},\\fscx100)}}m 0 0 l 940 0 l 940 5 l 0 5")
    lines.append(f"Dialogue: 2,{timestamp(max(0,total-2),True)},{timestamp(total,True)},Hook,,0,0,0,,{{\\pos(540,423)\\fs46\\fad(100,100)}}FOLLOW FOR THE NEXT MOMENT")
    with ass_path.open("a",encoding="utf-8") as f:
        f.write("\n"+"\n".join(lines)+"\n")


def edit_sounds(path,plan):
    sr=32000
    samples=np.zeros(int((plan["duration"]+.2)*sr),dtype=np.float32)
    rng=random.Random(22)
    for piece in plan["pieces"]:
        when=piece["output_start"]
        n=int(.16*sr)
        t=np.arange(n)/sr
        noise=np.array([rng.uniform(-1,1) for _ in range(n)],dtype=np.float32)
        sound=np.diff(noise,prepend=0)*np.sin(np.pi*np.arange(n)/n)**2*.028
        a=int(when*sr)
        size=min(n,len(samples)-a)
        samples[a:a+size]+=sound[:size]
    with wave.open(str(path),"wb") as f:
        f.setnchannels(1);f.setsampwidth(2);f.setframerate(sr)
        f.writeframes((samples*32767).astype("<i2").tobytes())


def headline(words, game):
    """Choose a complete spoken phrase rather than a dangling first-N-words title."""
    groups, group = [], []
    for w in words:
        if group and (w["start"]-group[-1]["end"] > .8 or len(group) >= 14):
            groups.append(group)
            group = []
        group.append(w)
        if w["word"].endswith((".", "!", "?")):
            groups.append(group)
            group = []
    if group:
        groups.append(group)
    scored = []
    for group in groups:
        text = " ".join(w["word"] for w in group).strip()
        if len(group) < 4 or len(text) > 100:
            continue
        score = min(len(group), 9) + (5 if text.endswith("?") else 1)
        score += 3 if 18 <= group[0]["start"] <= 32 else 0
        score -= 12 if re.search(r"\b(fuck\w*|shit\w*|bitch\w*)\b", text, re.I) else 0
        scored.append((score, text))
    text = max(scored, key=lambda x:x[0])[1] if scored else f"{game} · Live highlight"
    return text if len(text) <= 76 else text[:73].rsplit(" ",1)[0] + "…"


class Editor:
    def __init__(self, cfg: Config, state):
        self.cfg, self.state = cfg, state
        self.model = None
        self.lock = threading.Lock()

    def prepare(self):
        with self.lock:
            if self.model is None:
                from faster_whisper import WhisperModel
                os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")
                self.state.event(f"Loading local {self.cfg.whisper_model} speech model (no API calls).")
                bundled=BUNDLE/"bundled_models"/self.cfg.whisper_model
                model_name=str(bundled) if (bundled/"model.bin").is_file() else self.cfg.whisper_model
                self.model = WhisperModel(model_name, device=self.cfg.whisper_device,
                                         compute_type=self.cfg.whisper_compute_type, cpu_threads=self.cfg.render_threads,
                                         download_root=str(DATA / "models"))
        return self.model

    def transcribe(self, path):
        model = self.prepare()
        segments, info = model.transcribe(str(path), beam_size=3, word_timestamps=True,
                                          vad_filter=True, condition_on_previous_text=False)
        words = []
        for s in segments:
            if s.no_speech_prob > .8:
                continue
            for w in s.words or []:
                if w.word.strip():
                    words.append({"word": w.word.strip(), "start": round(w.start, 3), "end": round(w.end, 3)})
        return words, info.language

    def render(self, job, output_root=None):
        if job.get("split_screen"):
            from .split_edit import render_split
            return render_split(self, job, output_root)
        work = Path(job["work"])
        source = work / "source.mp4"
        media = probe(source)
        video = next(x for x in media["streams"] if x["codec_type"] == "video")
        duration = float(media["format"]["duration"])
        if video["height"] < self.cfg.minimum_source_height and not (job.get("test_fixture") or job.get("allow_upscale")):
            raise RuntimeError("Source dropped below native 1080p; clip rejected")
        if not any(x["codec_type"] == "audio" for x in media["streams"]):
            raise RuntimeError("No source audio; refusing an incomplete ready-to-post clip")
        self.state.event(f"Transcribing selected {duration:.0f}s highlight locally.")
        words, language = self.transcribe(source)
        if len(words)<3 and job.get("source_kind")!="youtube_video" and job.get("detector",{}).get("reason") not in ("manual save","integration test"):
            raise SkipHighlight("Too little intelligible reaction or dialogue; no filler clip was exported")
        # Titles are extracted from actual speech, never invented by an external model.
        title = headline(words, job["game"])
        if not words and job.get("source_kind")=="youtube_video": title=job["candidate"]["title"][:76]
        activity=activity_timeline(source)
        plan=edit_plan(words,duration,job,activity)
        source_duration=duration
        duration=plan["duration"]
        words=retime_words(words,plan)
        if len(words)<6 and not job.get("test_fixture"):
            selected=[r for r in activity if any(p["start"]<=r["start"]<p["end"] for p in plan["pieces"])]
            if selected and sum(r["db"]>-35 or r["motion"]>.05 for r in selected)<4:
                raise SkipHighlight("Candidate was mostly quiet/static after trimming; no filler clip was exported")
        graphics(work / "overlay.png", job["game"], job["candidate"]["channel"], job["candidate"]["platform"], title,self.cfg.cta_text)
        caption_files(words, work / "captions.ass", work / "captions.srt")
        edit_graphics(work / "captions.ass",title,plan)
        edit_sounds(work / "edit_sounds.wav",plan)
        atomic_json(work / "edit_plan.json",plan)
        music_files = sorted(p for p in (ROOT / "assets/music").glob("*") if p.suffix.lower() in (".wav", ".mp3", ".flac", ".m4a"))
        music = music_files[0] if music_files else music_bed(DATA / "original_music.wav")
        stamp = time.strftime("%Y-%m-%d_%H-%M-%S")
        name = f"{stamp}_{safe_name(job['game'], 25)}_{safe_name(job['candidate']['channel'], 25)}_{job['id'][-6:]}"
        destination = (Path(output_root) if output_root else OUTPUT) / name
        destination.mkdir(parents=True, exist_ok=False)
        result = destination / "clip.mp4"
        input_args,graph=timeline_inputs(source,plan,self.cfg.render_threads)
        overlay_index=len(plan["pieces"])
        sound_index=overlay_index+1
        music_index=overlay_index+2
        fit_scale=min(1080/video["width"],880/video["height"])
        fg_width=max(2,round(video["width"]*fit_scale/2)*2)
        fg_height=max(2,round(video["height"]*fit_scale/2)*2)
        zoom="1.0+0.045*between(mod(on,240),120,239)+0.055*between(on,0,60)"
        for impact in impact_output_times(plan):
            zoom+=f"+0.035*between(on,{int(impact*30)},{int((impact+.8)*30)})"
        graph += "[editedv]split=2[b][f];[b]scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,boxblur=18:1,eq=brightness=-0.19:saturation=0.7[bg];"
        graph += f"[f]scale={fg_width}:{fg_height},zoompan=z='{zoom}':x='iw/2-iw/zoom/2':y='ih/2-ih/zoom/2':d=1:s={fg_width}x{fg_height}:fps=30[fg];"
        graph += "[bg][fg]overlay=(W-w)/2:(H-h)/2-55[panel];"
        graph += f"[panel][{overlay_index}:v]overlay=0:0,subtitles=captions.ass,setsar=1,format=yuv420p,fade=t=in:st=0:d=0.1,"
        graph += f"fade=t=out:st={max(0,duration-.25):.3f}:d=0.25[v];"
        graph += "[editeda]aresample=async=1:first_pts=0,loudnorm=I=-16:TP=-1.5:LRA=11,asplit=2[voice][control];"
        args = [binary("ffmpeg"), "-hide_banner", "-loglevel", "error", "-y"]+input_args
        args += ["-loop", "1", "-i", "overlay.png", "-i", "edit_sounds.wav"]
        graph += f"[{sound_index}:a]volume=0.7[sfx];"
        if self.cfg.add_music:
            args += ["-stream_loop", "-1", "-i", str(music.resolve())]
            graph += f"[{music_index}:a]volume={self.cfg.music_volume},afade=t=in:d=0.4,afade=t=out:st={max(0,duration-.8):.3f}:d=0.8[bed];"
            graph += "[bed][control]sidechaincompress=threshold=0.04:ratio=7:attack=15:release=350[ducked];[voice][ducked][sfx]amix=inputs=3:duration=first:normalize=0,alimiter=limit=0.95[a]"
        else:
            graph += "[control]anullsink;[voice][sfx]amix=inputs=2:duration=first:normalize=0,alimiter=limit=0.95[a]"
        args += ["-filter_complex_threads", str(self.cfg.render_threads), "-filter_complex", graph,
                 "-map", "[v]", "-map", "[a]", "-t", f"{duration:.3f}", "-r", "30", "-c:v", "libx264", "-preset", "veryfast",
                 "-crf", "19", "-threads", str(self.cfg.render_threads), "-c:a", "aac", "-b:a", "192k", "-ar", "48000",
                 "-movflags", "+faststart", "-map_metadata", "-1", str(result.resolve())]
        self.state.event(f"Editing {source_duration:.0f}s into {duration:.0f}s: payoff preview, {len(plan['pieces'])} cuts, reaction zooms, pop captions and CTA.")
        try:
            run(args, timeout=900, cwd=work)
            output_media = probe(result)
            v = next(x for x in output_media["streams"] if x["codec_type"] == "video")
            if (v["width"], v["height"]) != (1080, 1920):
                raise RuntimeError("Output resolution verification failed")
            if abs(float(output_media["format"]["duration"]) - duration) > 1:
                raise RuntimeError("Rendered clip duration verification failed")
        except Exception:
            result.unlink(missing_ok=True)
            destination.rmdir()
            raise
        review = len(words) < 3
        metadata = {**{k:v for k,v in job.items() if k != "work"}, "title": title, "transcript": words,
                    "language": language, "duration": round(duration, 2), "resolution": "1080x1920", "native_source_height": video["height"],
                    "status": "needs_review" if review else "ready", "review_reason": "Little or no intelligible speech; check this clip" if review else "",
                    "file": str(result), "folder": str(destination), "created": time.time(), "music": music.name,
                    "paid_api_calls": 0,"render_version":2,"edit_plan":plan,"cta":self.cfg.cta_text,
                    "upscaled":bool(job.get("allow_upscale") and min(video["width"],video["height"])<1080)}
        atomic_json(destination / "metadata.json", metadata)
        atomic_json(destination / "edit_plan.json",plan)
        (destination / "captions.srt").write_text((work / "captions.srt").read_text("utf-8"), "utf-8")
        post = f"{title}\n\nGame: {job['game']}\nSource: {job['candidate']['channel']} — {job['candidate']['url']}\n\n#{re.sub(r'[^A-Za-z0-9]', '', job['game'])} #Gaming #Highlights\n"
        (destination / "post.txt").write_text(post, "utf-8")
        run([binary("ffmpeg"), "-hide_banner", "-loglevel", "error", "-y", "-ss", str(min(duration/2, 8)),
             "-i", result, "-frames:v", "1", "-q:v", "2", destination / "cover.jpg"], timeout=45)
        return metadata
