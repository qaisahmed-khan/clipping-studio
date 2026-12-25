"""Local edit decisions and caption retiming, applied only to selected highlights."""
from __future__ import annotations

import math
from pathlib import Path

import numpy as np

from .core import binary, run


class SkipHighlight(Exception):
    pass


def activity_timeline(source, step=.5):
    audio = run([binary("ffmpeg"), "-v", "error", "-i", source, "-vn", "-ac", "1", "-ar", "8000",
                 "-f", "f32le", "pipe:1"], timeout=60, text=False).stdout
    pixels = run([binary("ffmpeg"), "-v", "error", "-i", source, "-an", "-vf", "fps=2,scale=80:45,format=gray",
                  "-f", "rawvideo", "pipe:1"], timeout=60, text=False).stdout
    audio = np.frombuffer(audio, dtype="<f4")
    frame_size = 80*45
    frames = np.frombuffer(pixels[:len(pixels)//frame_size*frame_size], dtype="uint8").reshape(-1,frame_size)
    rows = []
    for i in range(len(frames)):
        samples = audio[int(i*step*8000):int((i+1)*step*8000)]
        db = float(20*np.log10(max(1e-7,float(np.sqrt(np.mean(samples*samples)))))) if len(samples) else -90
        motion = float(np.mean(np.abs(frames[i].astype(float)-frames[i-1]))) / 255 if i else 0
        rows.append({"start":i*step,"end":(i+1)*step,"db":db,"motion":motion})
    return rows


def _quiet(start, end, activity):
    rows = [r for r in activity if start <= r["start"] < end]
    return bool(rows) and all(r["db"] < -35 and r["motion"] < .035 for r in rows)


def edit_plan(words, duration, job, activity):
    if duration<12:
        return {"pieces":[{"start":0.,"end":duration,"kind":"story","output_start":0.}],
                "duration":duration,"original_duration":duration,"impact":duration/2,"removed_quiet_seconds":0,"style":"gaming_social_v2"}
    detector = job.get("detector", {})
    impact = max(2, min(duration-3, detector.get("moment", 0)-job.get("start", 0)))
    if not detector.get("moment") or detector.get("reason")=="manual save":
        if activity:
            impact = max(activity, key=lambda r:r["db"]+r["motion"]*100)["start"]
        else:
            impact = duration*.65
    # Preserve setup before the actual reaction, rather than a fixed 26-second lead-in.
    main_start = max(0, impact-11)
    main_end = min(duration, impact+10)
    near = [w["start"] for w in words if main_start-2 <= w["start"] <= main_start]
    if near:
        main_start = min(near)
    last = [w["end"] for w in words if main_end-1 <= w["end"] <= main_end+2]
    if last:
        main_end = min(duration,max(last)+.2)
    main_start, main_end = max(0,main_start), max(main_start+8,min(duration,main_end))
    # Remove quiet, static lead-in/out even when there are no words at the edges.
    def speech(a,b):
        return any(w["start"]<b and w["end"]>a for w in words)
    while main_end-main_start>8 and not speech(main_start,main_start+.5) and _quiet(main_start,main_start+.5,activity):
        main_start+=.5
    while main_end-main_start>8 and not speech(main_end-.5,main_end) and _quiet(main_end-.5,main_end,activity):
        main_end-=.5
    gaps = []
    for a,b in zip(words,words[1:]):
        lo,hi = max(main_start,a["end"]+.18), min(main_end,b["start"]-.18)
        if hi-lo > 1.2 and _quiet(lo,hi,activity):
            gaps.append((lo,hi))
    gaps = sorted(sorted(gaps,key=lambda g:g[1]-g[0],reverse=True)[:3])
    pieces, cursor = [], main_start
    for lo,hi in gaps:
        if lo-cursor >= .4:
            pieces.append({"start":cursor,"end":lo,"kind":"story"})
        cursor=hi
    if main_end-cursor >= .4:
        pieces.append({"start":cursor,"end":main_end,"kind":"story"})
    # A short preview of the actual payoff, followed by its chronological setup.
    teaser_start = max(main_start, impact-.7)
    previous = [w["start"] for w in words if teaser_start-.5 <= w["start"] <= teaser_start]
    if previous:
        teaser_start=min(previous)
    teaser_end=min(main_end,teaser_start+2.3)
    if main_end-main_start >= 12 and teaser_end-teaser_start >= 1.4 and impact-main_start >= 5:
        pieces.insert(0,{"start":teaser_start,"end":teaser_end,"kind":"cold_open"})
    offset=0
    for p in pieces:
        p["start"],p["end"] = round(p["start"],3),round(p["end"],3)
        p["output_start"]=round(offset,3)
        offset+=p["end"]-p["start"]
    return {"pieces":pieces,"duration":round(offset,3),"original_duration":duration,"impact":impact,
            "removed_quiet_seconds":round(sum(b-a for a,b in gaps),3),"style":"gaming_social_v2"}


def retime_words(words, plan):
    result=[]
    for piece in plan["pieces"]:
        for word in words:
            a,b=max(word["start"],piece["start"]), min(word["end"],piece["end"])
            if b-a > .035:
                result.append({**word,"start":round(a-piece["start"]+piece["output_start"],3),
                               "end":round(b-piece["start"]+piece["output_start"],3)})
    return result


def timeline_inputs(source, plan, threads):
    args, graph, labels = [], [], []
    for i,piece in enumerate(plan["pieces"]):
        args += ["-threads", str(max(1,threads//2)), "-ss", f"{piece['start']:.3f}",
                 "-t", f"{piece['end']-piece['start']:.3f}", "-i", str(Path(source).resolve())]
        graph += [f"[{i}:v]setpts=PTS-STARTPTS,fps=30,setsar=1[v{i}]",
                  f"[{i}:a]asetpts=PTS-STARTPTS,aresample=48000:async=1:first_pts=0[a{i}]"]
        labels += [f"[v{i}][a{i}]"]
    graph.append("".join(labels)+f"concat=n={len(labels)}:v=1:a=1[editedv][editeda]")
    return args,";".join(graph)+";"


def impact_output_times(plan):
    return [p["output_start"]+plan["impact"]-p["start"] for p in plan["pieces"]
            if p["start"] <= plan["impact"] < p["end"]]
