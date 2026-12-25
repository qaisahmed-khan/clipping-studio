"""Local facecam detection and 9:16 edits for finite videos and Twitch clips."""

from functools import lru_cache
import math
from pathlib import Path
import re
import shutil
import time

import numpy as np

from .core import BUNDLE, OUTPUT, ROOT, atomic_json, binary, probe, run, safe_name
from .editing import SkipHighlight, activity_timeline, edit_plan, retime_words, timeline_inputs


@lru_cache(maxsize=1)
def face_model():
    import onnxruntime as ort

    name = "face_detection_yunet_2023mar.onnx"
    model = next((base / "assets" / name for base in (BUNDLE, ROOT) if (base / "assets" / name).is_file()), None)
    if not model:
        raise RuntimeError("The bundled facecam model is missing.")
    options = ort.SessionOptions()
    options.intra_op_num_threads = 2
    options.inter_op_num_threads = 1
    return ort.InferenceSession(str(model), sess_options=options, providers=["CPUExecutionProvider"])


def faces(image):
    model = face_model()
    height, width = image.shape[:2]
    model_input = model.get_inputs()[0]
    padded = np.zeros((*model_input.shape[2:], 3), dtype=np.uint8)
    padded[:height, :width] = image
    outputs = dict(zip((entry.name for entry in model.get_outputs()), model.run(None, {
        model_input.name: padded.transpose(2, 0, 1)[None].astype(np.float32),
    })))
    found = []
    for stride in (8, 16, 32):
        score = np.sqrt(np.clip(outputs[f"cls_{stride}"][0, :, 0], 0, 1) * np.clip(outputs[f"obj_{stride}"][0, :, 0], 0, 1))
        for i in np.flatnonzero(score >= .78):
            dx, dy, log_w, log_h = outputs[f"bbox_{stride}"][0, i]
            row, col = divmod(int(i), padded.shape[1] // stride)
            x, y = (col + dx) * stride, (row + dy) * stride
            w, h = math.exp(float(log_w)) * stride, math.exp(float(log_h)) * stride
            if 0 <= x < width and 0 <= y < height and min(w, h) >= 12:
                found.append((float(score[i]), np.array([x, y, w, h])))
    distinct = []
    for _, face in sorted(found, key=lambda item: -item[0]):
        if all(np.linalg.norm(face[:2] - prior[:2]) > .45 * min(face[2], prior[2]) for prior in distinct):
            distinct.append(face)
    return distinct


def webcam_track(frames):
    height, width = frames.shape[1:3]
    by_frame = [faces(frame) for frame in frames]
    tracks = []
    for candidates in by_frame:
        for face in candidates:
            x, y, w, h = face
            if w > width * .30 or h > height * .46 or (.32 < x / width < .68 and .25 < y / height < .75):
                continue
            matches = [min((other for other in group if np.linalg.norm(other[:2] - face[:2]) <= max(w * .9, 12)
                            and .52 <= other[2] / w <= 1.9), key=lambda other: np.linalg.norm(other[:2] - face[:2]), default=None)
                       for group in by_frame]
            matches = [other for other in matches if other is not None]
            if len(matches) >= max(3, math.ceil(len(frames) * .60)):
                tracks.append((len(matches), np.median(matches, axis=0)))
    tracks.sort(key=lambda item: -item[0])
    if not tracks:
        raise SkipHighlight("No stable peripheral facecam was detected.")
    count, cam = tracks[0]
    if any(votes >= count * .90 and np.linalg.norm(other[:2] - cam[:2]) > max(cam[2], other[2])
           for votes, other in tracks[1:]):
        raise SkipHighlight("Multiple facecams were detected and the streamer could not be identified reliably.")
    return cam


def rectangle(x, y, width, height, bounds_w, bounds_h):
    w = min(bounds_w, max(2, round(width))) // 2 * 2
    h = min(bounds_h, max(2, round(height))) // 2 * 2
    left = min(bounds_w - w, max(0, round(x - w / 2))) // 2 * 2
    top = min(bounds_h - h, max(0, round(y - h / 2))) // 2 * 2
    return left, top, w, h


def overlap(one, two):
    x, y, w, h = one
    a, b, c, d = two
    return max(0, min(x + w, a + c) - max(x, a)) * max(0, min(y + h, b + d) - max(y, b))


def panel_rectangles(frames, cam):
    height, width = frames.shape[1:3]
    x, y, w, h = cam
    estimated_pane = rectangle(x, y + .20 * h, 3.35 * w, 2.9 * h, width, height)
    panel_w = min(2.18 * w, 2.55 * h * 9 / 8)
    camera = rectangle(x, y + .16 * h, panel_w, panel_w * 8 / 9, width, height)
    game_w = min(width, height * 9 / 8)
    game_h = game_w * 8 / 9
    gray = frames.mean(axis=3, dtype=np.float32)
    motion = np.abs(np.diff(gray, axis=0)).mean(axis=0)
    px, py, pw, ph = estimated_pane
    motion[py:py+ph, px:px+pw] = 0
    total = float(motion.sum())
    candidates = []
    for scale in (1, .9, .8):
        for fx in (.50, .40, .60, .30, .70, .20, .80, .10, .90, 0, 1):
            for fy in (.50, .40, .60, .25, .75, 0, 1):
                rect = rectangle(fx * width, fy * height, game_w * scale, game_h * scale, width, height)
                if overlap(rect, estimated_pane):
                    continue
                a, b, c, d = rect
                share = float(motion[b:b+d, a:a+c].sum()) / max(1, total)
                center_loss = abs((a+c/2) / width - .5) + abs((b+d/2) / height - .5)
                candidates.append((share - center_loss * .65 - (1 - scale), share, rect))
    if not candidates:
        raise SkipHighlight("A gameplay crop could not be isolated from the webcam overlay.")
    _, share, gameplay = max(candidates)
    if total > width * height * 2 and share < .42:
        raise SkipHighlight("The gameplay crop would leave too much of the detected action outside the frame.")
    return camera, gameplay


def detect_crops(source, video, duration):
    # Use square-pixel orientation from the extracted window and sample the full timeline.
    src_w, src_h = video["width"], video["height"]
    scale = min(640 / src_w, 384 / src_h)
    width, height = round(src_w * scale), round(src_h * scale)
    rate = max(3 / duration, min(1, 21 / duration))
    raw = run([binary("ffmpeg"), "-v", "error", "-threads", "2", "-i", source, "-an", "-vf",
               f"fps={rate:.6f},scale={width}:{height},format=bgr24", "-threads", "1", "-f", "rawvideo", "pipe:1"],
              text=False, timeout=75).stdout
    frames = np.frombuffer(raw, dtype=np.uint8).reshape(-1, height, width, 3)
    if len(frames) < 3:
        raise SkipHighlight("This clip is too short to verify a stable facecam.")
    camera, gameplay = panel_rectangles(frames, webcam_track(frames))

    def original(rect):
        x, y, w, h = rect
        return rectangle((x+w/2)*src_w/width, (y+h/2)*src_h/height,
                         w*src_w/width, h*src_h/height, src_w, src_h)

    return original(camera), original(gameplay)


def split_graph(camera, gameplay):
    def crop(rect):
        x, y, w, h = rect
        return f"crop={w}:{h}:{x}:{y},scale=1080:960:force_original_aspect_ratio=increase,crop=1080:960,setsar=1"

    return (f"[editedv]split[cam0][game0];[cam0]{crop(camera)}[cam];[game0]{crop(gameplay)}[game];"
            "[cam][game]vstack,subtitles=captions.ass,format=yuv420p[v];"
            "[editeda]loudnorm=I=-16:TP=-1.5:LRA=11,aresample=48000[a]")


def split_timeline(source, words, duration, job):
    activity = activity_timeline(source)
    if not activity or not any(row["motion"] > .035 for row in activity):
        raise SkipHighlight("The gameplay is too static for an action highlight.")
    if job["source_kind"] == "twitch_clip":
        if duration < 8 or len(words) < 5 or words[-1]["end"] - words[0]["start"] < 1.6:
            raise SkipHighlight("The clip has too little clear dialogue or context for a standalone Short.")
        # Twitch clips already mark a specific moment. Preserve the setup and payoff in order.
        plan = {"pieces": [{"start": 0, "end": duration, "output_start": 0, "kind": "story"}], "duration": duration}
    else:
        plan = edit_plan(words, duration, job, activity)
        plan["pieces"] = [piece for piece in plan["pieces"] if piece["kind"] != "cold_open"]
        offset = 0
        for piece in plan["pieces"]:
            piece["output_start"] = offset
            offset += piece["end"] - piece["start"]
        plan["duration"] = offset
    plan["style"] = "facecam_gameplay_split"
    return plan


def render_split(editor, job, output_root=None):
    from .editor import caption_files, headline

    work = Path(job["work"])
    source = work / "source.mp4"
    media = probe(source)
    duration = float(media["format"]["duration"])
    video = next((stream for stream in media["streams"] if stream["codec_type"] == "video"), None)
    if duration <= 0 or not video or not any(stream["codec_type"] == "audio" for stream in media["streams"]):
        raise SkipHighlight("The source needs both gameplay video and an audio track.")
    camera, gameplay = detect_crops(source, video, duration)
    words, language = editor.transcribe(source)
    plan = split_timeline(source, words, duration, job)
    plan.update(camera_crop=camera, gameplay_crop=gameplay)
    seconds = plan["duration"]
    retimed = retime_words(words, plan)
    caption_files(retimed, work / "captions.ass", work / "captions.srt", split_screen=True)
    title = headline(retimed, job["game"])
    stamp = time.strftime("%Y-%m-%d_%H-%M-%S")
    name = f"{stamp}_{safe_name(job['game'], 25)}_{safe_name(job['candidate']['channel'], 25)}_{job['id'][-6:]}"
    destination = (Path(output_root) if output_root else OUTPUT) / name
    destination.mkdir(parents=True, exist_ok=False)
    result = destination / "clip.mp4"
    inputs, graph = timeline_inputs(source, plan, editor.cfg.render_threads)
    try:
        run([binary("ffmpeg"), "-hide_banner", "-loglevel", "error", "-y", *inputs, "-filter_complex_threads", str(editor.cfg.render_threads),
             "-filter_complex", graph + split_graph(camera, gameplay), "-map", "[v]", "-map", "[a]", "-t", f"{seconds:.3f}",
             "-c:v", "libx264", "-preset", "veryfast", "-crf", "19", "-threads", str(editor.cfg.render_threads), "-c:a", "aac", "-b:a", "192k",
             "-movflags", "+faststart", "-map_metadata", "-1", result.resolve()], timeout=900, cwd=work)
        exported = probe(result)
        stream = next(s for s in exported["streams"] if s["codec_type"] == "video")
        if (stream["width"], stream["height"]) != (1080, 1920) or abs(float(exported["format"]["duration"]) - seconds) > .75:
            raise RuntimeError("Split-screen export failed its resolution or duration check.")
        shutil.copyfile(work / "captions.srt", destination / "captions.srt")
        atomic_json(destination / "edit_plan.json", plan)
        source_info = job["candidate"]
        description = f"Game: {job['game']}\nSource: {source_info['channel']} — {source_info['url']}\n\n#Gaming #Highlights"
        (destination / "post.txt").write_text(f"{title}\n\n{description}\n", "utf-8")
        run([binary("ffmpeg"), "-hide_banner", "-loglevel", "error", "-y", "-ss", str(min(seconds/2, 8)), "-i", result,
             "-frames:v", "1", "-q:v", "2", destination / "cover.jpg"], timeout=45)
        review = len(retimed) < (5 if job["source_kind"] == "twitch_clip" else 3)
        metadata = {**{key:value for key,value in job.items() if key not in ("work", "publish")}, "title": title,
                    "transcript": retimed, "language": language, "duration": round(seconds, 2), "resolution": "1080x1920",
                    "native_source_height": video["height"], "status": "needs_review" if review else "ready",
                    "review_reason": "Too little usable speech after editing." if review else "", "file": str(result),
                    "folder": str(destination), "created": time.time(), "paid_api_calls": 0, "render_version": 3,
                    "edit_plan": plan, "upscaled": any(rect[2] < 1080 or rect[3] < 960 for rect in (camera, gameplay))}
        atomic_json(destination / "metadata.json", metadata)
        return metadata
    except Exception:
        for name in ("clip.mp4", "captions.srt", "edit_plan.json", "edit_plan.json.tmp", "post.txt", "cover.jpg", "metadata.json.tmp"):
            (destination / name).unlink(missing_ok=True)
        destination.rmdir()
        raise
