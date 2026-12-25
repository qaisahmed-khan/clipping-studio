from __future__ import annotations

import json
import queue
import shutil
import threading
import time
import uuid
from pathlib import Path

from .clip_library import load_clip_library
from .core import DATA, LOG, OUTPUT, Candidate, Config, State, atomic_json, setup
from .detection import ChatReader, Detector
from .discovery import discover, eligible_creator, relevant, select_creators
from .editor import Editor
from .editing import SkipHighlight
from .media import Recorder, WindowNotReady, analyze_segment, cut_window, resolve


JOB_FILES = threading.Lock()


class Engine:
    def __init__(self, cfg=None, *, finite_only=False):
        setup()
        self.cfg = cfg or Config.load()
        self.finite_only = finite_only
        self.state = State()
        self.state.update(game=self.cfg.game, max_concurrent_streams=self.cfg.max_concurrent_streams)
        self.stop_event = threading.Event()
        self.force_event = threading.Event()
        self.monitors = {}
        self.monitor_lock = threading.RLock()
        self.failed_sources = {}
        self.lifecycle = threading.Lock()
        self.thread = None
        self.last_maintenance = 0
        self.jobs = queue.Queue(maxsize=self.cfg.max_pending_clips)
        self.editor = Editor(self.cfg, self.state)
        self.publisher = None
        self.worker = threading.Thread(target=self._worker, daemon=True, name="clip-editor")
        self.worker.start()
        self._load_clips()
        self._recover_jobs()

    def _load_clips(self):
        self.state.update(clips=load_clip_library(OUTPUT, DATA, self.state.event))

    def read_job(self, path):
        with JOB_FILES:
            root = (DATA / "jobs").resolve()
            folder = root / path.parent.name
            if (not folder.name.isalnum() or folder.resolve() != folder or path.is_symlink()
                    or path.resolve() != folder / "job.json" or (folder / "source.mp4").is_symlink()):
                raise ValueError("Invalid job folder")
            job = json.loads(path.read_text("utf-8"))
            if not isinstance(job, dict) or job.get("id", folder.name) != folder.name:
                raise ValueError("Invalid job receipt")
            job["id"] = folder.name
            job["work"] = str(folder)
            return job

    def save_job(self, path, job):
        # Windows cannot replace a receipt while another engine thread has it open.
        with JOB_FILES:
            atomic_json(path, job)

    def _recover_jobs(self):
        for file in sorted((DATA / "jobs").glob("*/job.json")):
            try:
                job = self.read_job(file)
                if self.finite_only:
                    if job.get("source_kind") not in ("youtube_video", "twitch_clip"):
                        continue
                    job["split_screen"] = True
                if job.get("state") in ("queued", "rendering") and not self.jobs.full():
                    self.jobs.put_nowait(job)
                    self.state.event("Recovered an unfinished clip from the previous session.")
            except (ValueError, OSError): pass

    def start(self, game, stream_links=None):
        game = str(game).strip()
        if not game or len(game) > 100:
            raise ValueError("Enter a game name of 1–100 characters")
        with self.lifecycle:
            if self.thread and self.thread.is_alive():
                raise ValueError("Monitoring is already running. Stop it before changing games.")
            self.stop_event = threading.Event()
            self.force_event.clear()
            self.state.update(game=game, phase="searching", running=True, source=None, sources=[],input_mode="live",video_task=None)
            self.thread = threading.Thread(target=self._run, args=(game,stream_links), daemon=True, name="stream-monitor")
            self.thread.start()

    def start_video(self,url,publish=None):
        from .links import parse_video_link
        url=parse_video_link(url)
        with self.lifecycle:
            if self.thread and self.thread.is_alive():
                raise ValueError("Stop the current source before processing a video")
            self.stop_event=threading.Event()
            self.state.update(phase="reading video",running=True,source=None,sources=[],input_mode="video",
                              video_task={"url":url,"phase":"reading video","progress_percent":0})
            self.thread=threading.Thread(target=self._run_video,args=(url,publish),daemon=True,name="youtube-video")
            self.thread.start()

    def enable_publishing_for_run(self, publish):
        connection = self.publisher.connection() if self.publisher else None
        if not connection or connection["channel_id"] != publish["channel"]:
            raise ValueError("The YouTube account changed before the run. Start again to confirm the destination.")
        self.publisher.configure(enabled=True)

    def start_hunt(self, game, publish=None, *, public_download=False):
        game = str(game).strip()
        if not 0 < len(game) <= 100:
            raise ValueError("Enter a Twitch game name of 1–100 characters.")
        with self.lifecycle:
            if self.thread and self.thread.is_alive():
                raise ValueError("Stop the current run before beginning another.")
            self.stop_event = threading.Event()
            self.state.update(game=game, phase="searching Twitch clips", running=True, source=None, sources=[], hunt_results=[],
                              input_mode="hunt", video_task={"phase":"searching Twitch clips", "progress_percent":0})
            self.thread = threading.Thread(target=self._run_hunt, args=(game, publish, public_download), daemon=True, name="clip-hunt")
            self.thread.start()

    def _run_hunt(self, game, publish, public_download):
        from .clip_hunt import (HUNT_REFRESH_SECONDS, HUNT_SAVE_TARGET, TwitchClips, TwitchError, check_stop,
                                download_public_clip, fingerprints, history, same_moment)
        from .video import VideoCancelled

        task = {"phase": "searching Twitch clips", "progress_percent": 0, "clips_saved": 0,
                "clips_target": HUNT_SAVE_TARGET, "clips_duplicate": 0, "clips_blocked": 0, "clips_unsuitable": 0}

        def progress(phase, percent):
            task.update(phase=phase, progress_percent=round(percent))
            self.state.update(phase=phase, video_task=dict(task))

        def search(api, game, on_progress=None):
            name, clips, count = api.search(game, include_backups=True, on_progress=on_progress)
            fields = ("id", "title", "url", "broadcaster_name", "view_count", "views_per_hour")
            self.state.update(hunt_results=[{key: clip[key] for key in fields} for clip in clips[:HUNT_SAVE_TARGET]])
            self.state.event(f"{name}: ranked {count} public clips. Saving the first {HUNT_SAVE_TARGET} unique, suitable edits.")
            task["clips_found"] = len(clips)
            if api.limited_windows:
                self.state.event(f"Used the top available Twitch results in {api.limited_windows} crowded search windows.")
            return name, clips

        def candidates(api, game, clips):
            checked = set()
            index = 0
            while True:
                for clip in clips:
                    check_stop(self.stop_event)
                    if clip["id"] in checked:
                        continue
                    checked.add(clip["id"])
                    index += 1
                    yield api, game, index, clip
                self.state.event(f"Saved {task['clips_saved']}/{HUNT_SAVE_TARGET}. Waiting for new Twitch clips to rank.")
                progress("waiting for new Twitch clips", 20 + task["clips_saved"] / HUNT_SAVE_TARGET * 79)
                self.stop_event.wait(HUNT_REFRESH_SECONDS)
                check_stop(self.stop_event)
                progress("refreshing Twitch clips", task["progress_percent"])
                api = TwitchClips(self.stop_event)
                if not public_download and not api.can_download:
                    raise TwitchError("The connected Twitch account no longer has download access.")
                game, clips = search(api, game)

        try:
            api = TwitchClips(self.stop_event)
            game, clips = search(api, game, lambda fraction: progress("searching Twitch clips", fraction * 20))
            if not public_download and not api.can_download:
                progress("hunt needs download access", 100)
                self.state.event("Ranked clips can be opened in Twitch. An authorized broadcaster or editor token enables automatic editing.")
                return
            if public_download:
                self.state.event("Downloading public Twitch clips with yt-dlp.")
            seen = list(history(DATA / "jobs", self.read_job))
            seen_ids = {clip["id"] for clip in seen}
            for export in self.state.snapshot()["clips"]:
                clip = export.get("twitch_clip")
                if clip and clip["id"] not in seen_ids:
                    seen.append(clip)
                    seen_ids.add(clip["id"])
            denied_channels = set()
            publishing_started = False
            failures = 0
            for api, game, index, clip in candidates(api, game, clips):
                if clip["broadcaster_id"] in denied_channels:
                    task["clips_blocked"] += 1
                    continue
                if clip["id"] in seen_ids or any(same_moment(clip, previous) for previous in seen):
                    task["clips_duplicate"] += 1
                    continue
                percent = 20 + task["clips_saved"] / HUNT_SAVE_TARGET * 79
                progress(f"reviewing Twitch candidate {index}", percent)
                job_id = uuid.uuid4().hex
                work = DATA / "jobs" / job_id
                work.mkdir()
                source = work / "source.mp4"
                receipt = work / "job.json"
                try:
                    if public_download:
                        download_public_clip(clip, source, self.cfg.minimum_free_gb, self.stop_event)
                    else:
                        api.download(clip, source, self.cfg.minimum_free_gb)
                    clip = {**clip, "fingerprints": fingerprints(source)}
                    if any(same_moment(clip, previous) for previous in seen):
                        task["clips_duplicate"] += 1
                        self.state.event(f"Skipped {clip['title']}: the footage matches a clip already processed.")
                        continue
                    check_stop(self.stop_event)
                    if publish and not publishing_started:
                        self.enable_publishing_for_run(publish)
                        publishing_started = True
                    candidate = Candidate("twitch", clip["url"], clip["broadcaster_name"], clip["title"], game, clip["view_count"])
                    job = {"id":job_id, "work":str(work), "state":"queued", "game":game, "candidate":candidate.public(),
                           "source_kind":"twitch_clip", "twitch_clip":clip, "split_screen":True,
                           "publish":publish, "created":time.time()}
                    while self.jobs.full():
                        if self.stop_event.wait(.25):
                            check_stop(self.stop_event)
                    check_stop(self.stop_event)
                    self.save_job(receipt, job)
                    self.jobs.put(job)
                    progress(f"editing Twitch candidate {index}", percent)
                    while True:
                        saved = self.read_job(receipt)
                        if saved["state"] in ("done", "skipped", "failed"):
                            task["clips_saved"] += saved["state"] == "done"
                            task["clips_unsuitable"] += saved["state"] == "skipped"
                            failures += saved["state"] == "failed"
                            seen.append({**clip, "rejected": saved["state"] == "skipped"})
                            seen_ids.add(clip["id"])
                            break
                        if self.stop_event.wait(.3):
                            check_stop(self.stop_event)
                except (TwitchError, OSError, RuntimeError, ValueError) as exc:
                    if isinstance(exc, TwitchError) and exc.status == 403:
                        denied_channels.add(clip["broadcaster_id"])
                        task["clips_blocked"] += 1
                    elif isinstance(exc, TwitchError) and exc.status in (401, 429):
                        raise
                    else:
                        failures += 1
                        self.state.event(f"Skipped {clip['title']}: {exc}", "warning")
                finally:
                    if not receipt.exists():
                        source.unlink(missing_ok=True)
                        work.rmdir()
                if task["clips_saved"] == HUNT_SAVE_TARGET:
                    break
            progress("hunt complete", 100)
            summary = (f"Clip hunt saved {task['clips_saved']}/{HUNT_SAVE_TARGET} new clips. "
                       f"Skipped {task['clips_duplicate']} repeats and {task['clips_unsuitable']} unsuitable clips. "
                       f"{failures} failed.")
            if task["clips_blocked"]:
                summary += f" Twitch denied downloads for {task['clips_blocked']} clips across {len(denied_channels)} channels."
            self.state.event(summary)
        except VideoCancelled as exc:
            progress("hunt stopped", task["progress_percent"])
            self.state.event(str(exc))
        except Exception as exc:
            LOG.exception("Twitch clip hunt failed")
            progress("hunt failed", task["progress_percent"])
            self.state.event(f"Clip hunt failed: {exc}", "warning")
        finally:
            self.state.update(running=False, video_task=dict(task), source=None)

    def _run_video(self,url,publish=None):
        from .video import VideoCancelled,choose_video_highlights,download_video,extract_video_window,scan_video
        candidate=Candidate("youtube",url,"YouTube video","Reading video…","YouTube video",manual=True,audience_reason="Video added by you")
        task={"url":url,"phase":"reading video","progress_percent":0,"clips_queued":0}
        job_ids=[]
        def progress(phase,percent,details):
            task.update(phase=phase,progress_percent=round(percent,1),**details)
            if details.get("channel"): candidate.channel=details["channel"]
            if details.get("title"): candidate.title=details["title"]
            self._source_update(candidate,phase=phase,metrics={"progress_percent":round(percent,1),**details})
            self.state.update(phase=f"{phase} ({percent:.0f}%)",video_task=dict(task))
        try:
            self.state.event("Downloading the selected YouTube video for a finite local scan; no paid AI calls.")
            source=download_video(url,self.cfg,self.stop_event,progress)
            candidate.channel=source["channel"];candidate.title=source["title"];candidate.game=source["game"]
            self._source_update(candidate,channel=candidate.channel,title=candidate.title,height=source["height"])
            rows=scan_video(source,self.cfg,self.stop_event,progress)
            highlights=choose_video_highlights(rows,source["duration"],self.cfg)
            atomic_json(Path(source["path"]).parent/"highlights.json",highlights)
            if not highlights:
                self.state.event("Video scan finished; no active audio or visual moments were found.")
            elif publish:
                self.enable_publishing_for_run(publish)
            for index,item in enumerate(highlights):
                while self.jobs.full():
                    progress("waiting for editor",index/max(1,len(highlights))*100,{"highlights_found":len(highlights)})
                    if self.stop_event.wait(.5): raise VideoCancelled("Video processing stopped")
                if self.stop_event.is_set(): raise VideoCancelled("Video processing stopped")
                start,end=item["window"]
                progress("preparing clips",index/max(1,len(highlights))*100,{"highlights_found":len(highlights)})
                job_id=uuid.uuid4().hex;work=DATA/"jobs"/job_id;work.mkdir()
                extract_video_window(source["path"],start,end,work/"source.mp4",self.cfg)
                if self.stop_event.is_set(): raise VideoCancelled("Video processing stopped before queuing the next clip")
                job={"id":job_id,"work":str(work),"state":"queued","game":candidate.game,"candidate":candidate.public(),
                     "source_kind":"youtube_video","source_video_id":source["id"],"source_video_title":source["title"],
                     "allow_upscale":True,"split_screen":True,"publish":publish,"start":start,"end":end,"detector":item,"render_version":3,"created":time.time()}
                self.save_job(work/"job.json",job)
                self.jobs.put(job);job_ids.append(job_id)
                task["clips_queued"]=len(job_ids)
                self.state.update(queue=self.jobs.unfinished_tasks,video_task=dict(task))
                self.state.event(f"Queued video highlight {index+1}/{len(highlights)} from {start:.0f}s to {end:.0f}s.")
            while job_ids:
                states=[self.read_job(DATA/"jobs"/key/"job.json")["state"] for key in job_ids]
                finished=sum(s in ("done","failed","skipped") for s in states)
                progress("editing video clips",finished/len(states)*100,{"clips_finished":finished})
                if finished==len(states):
                    task.update(clips_saved=states.count("done"),clips_skipped=states.count("skipped"),clips_failed=states.count("failed"))
                    break
                if self.stop_event.wait(.5): raise VideoCancelled("Video processing stopped; queued edits will finish")
            progress("video complete",100,{"clips_queued":len(job_ids)})
            self.state.event(f"Video processing complete: {task.get('clips_saved',0)} clips saved.")
        except VideoCancelled as exc:
            task.update(phase="video stopped",message=str(exc))
            self.state.event(str(exc))
        except Exception as exc:
            LOG.exception("YouTube video processing failed")
            task.update(phase="video failed",error=str(exc))
            self.state.event(f"Video processing failed: {exc}","warning")
        finally:
            self._source_update(candidate,phase=task["phase"],error=task.get("error"),metrics={"progress_percent":task.get("progress_percent",0)})
            self.state.update(running=False,phase=task["phase"],video_task=dict(task),source=None)

    def stop(self):
        self.stop_event.set()
        if self.thread and self.thread.is_alive():
            self.state.update(phase="stopping")
            self.state.event("Stopping the source; already queued clips will finish rendering.")

    def force_clip(self, source_url=None):
        if self.state.snapshot()["phase"] != "watching":
            raise ValueError("Wait until a stream is recording")
        with self.monitor_lock:
            if source_url and source_url not in self.monitors:
                raise ValueError("That source is no longer being recorded")
            for slot in self.monitors.values():
                if not source_url or slot["candidate"].url==source_url:
                    slot["force"].set()

    def retry(self, job_id):
        if not job_id.isalnum():
            raise ValueError("Invalid job identifier")
        file = DATA / "jobs" / job_id / "job.json"
        job = self.read_job(file)
        if self.finite_only:
            if job.get("source_kind") not in ("youtube_video", "twitch_clip"):
                raise ValueError("Retry is available for Video and Clip Hunting exports.")
            job["split_screen"] = True
        if job.get("state") != "failed":
            raise ValueError("Only failed clips can be retried")
        if self.jobs.full():
            raise ValueError("Clip queue is full")
        job["state"] = "queued"
        self.save_job(file, job)
        self.jobs.put_nowait(job)

    def _worker(self):
        while True:
            job = self.jobs.get()
            try:
                self.state.update(queue=self.jobs.unfinished_tasks, render_status="transcribing / editing")
                job["state"] = "rendering"
                self.save_job(Path(job["work"]) / "job.json", job)
                result = self.editor.render(job)
                if job.get("publish") and result["status"] == "ready":
                    self.queue_hunted_clip(job["publish"], result)
                job["state"] = "done"
                job["output"] = result["folder"]
                self.save_job(Path(job["work"]) / "job.json", job)
                self.state.event(f"Saved {result['status'].replace('_',' ')} clip: {Path(result['folder']).name}")
                self._load_clips()
                # Only intermediate files belonging to this completed job are removed.
                for name in ("source.mp4", "overlay.png", "captions.ass", "segments.txt"):
                    (Path(job["work"]) / name).unlink(missing_ok=True)
            except SkipHighlight as exc:
                job["state"],job["skip_reason"]="skipped",str(exc)
                self.save_job(Path(job["work"])/"job.json",job)
                self.state.event(f"Skipped {job['candidate']['title']}: {exc}" if job.get("split_screen") else str(exc))
                (Path(job["work"])/"source.mp4").unlink(missing_ok=True)
            except Exception as exc:
                LOG.exception("Clip production failed")
                job["state"], job["error"] = "failed", str(exc)
                self.save_job(Path(job["work"]) / "job.json", job)
                self.state.event(f"Clip failed (source kept for retry): {str(exc)[-800:]}", "warning")
            finally:
                self.jobs.task_done()
                self.state.update(queue=self.jobs.unfinished_tasks, render_status="idle" if not self.jobs.unfinished_tasks else "queued")

    def queue_hunted_clip(self, publish, clip):
        from .youtube_publish import PublishingQueue, approved_metadata

        folder = Path(clip["folder"])
        try:
            queue = self.publisher or PublishingQueue()
            title, _, description = (folder / "post.txt").read_text("utf-8").partition("\n")
            title = title.replace("<", "").replace(">", "")
            description = description.strip().replace("<", "").replace(">", "")
            approved_metadata(title, description, publish["privacy"], publish["kids"])
            if queue.approve(publish["channel"], [(folder.name, title, description, publish["privacy"], publish["kids"])]):
                self.state.event(f"Queued {clip['title']} for YouTube.")
        except Exception as exc:
            self.state.event(f"Clip saved, but YouTube could not queue {clip['title']}: {exc}", "warning")

    def _queue(self, recorder, item, candidate, game, final=False):
        if self.jobs.full():
            return False
        segments = recorder.segments()
        if not segments:
            raise WindowNotReady("Waiting for completed recording segments")
        start = max(segments[0].start, item["moment"] - self.cfg.pre_roll_seconds)
        end = start + self.cfg.clip_seconds
        if final:
            end = min(end, segments[-1].end)
            if end-start < 15 or end < item["moment"]:
                return False
        job_id = uuid.uuid4().hex
        work = DATA / "jobs" / job_id
        work.mkdir(parents=True)
        try:
            cut_window(segments, start, end, work / "source.mp4")
        except Exception:
            # No job was accepted. Do not accumulate empty job directories on retries.
            (work / "segments.txt").unlink(missing_ok=True)
            (work / "source.mp4").unlink(missing_ok=True)
            work.rmdir()
            raise
        job = {"id": job_id, "work": str(work), "state": "queued", "game": game, "candidate": candidate.public(), "session":str(recorder.folder),
               "render_version":self.cfg.render_version,
               "start": round(start, 2), "end": round(end, 2), "detector": item, "created": time.time()}
        self.save_job(work / "job.json", job)
        self.jobs.put_nowait(job)
        self.state.update(queue=self.jobs.unfinished_tasks)
        self.state.event(f"{candidate.channel}: queued {end-start:.0f}s clip: {item['reason']} (score {item['score']}).")
        return True

    def _drain_pending(self, recorder, pending, candidate, game, final=False):
        segments = recorder.segments()
        if not segments:
            return
        for item in list(pending):
            start = max(segments[0].start, item["moment"]-self.cfg.pre_roll_seconds)
            if not final and segments[-1].end < start+self.cfg.clip_seconds:
                continue
            if self.jobs.full():
                break  # Keep the selected moment and its recording until the editor has room.
            try:
                if self._queue(recorder, item, candidate, game, final=final):
                    pending.remove(item)
                    with self.state.lock:
                        source = next((s for s in self.state.data["sources"] if s["url"]==candidate.url), None)
                        if source is not None:
                            source["clips_queued"] = source.get("clips_queued", 0)+1
            except WindowNotReady:
                continue
            except Exception as exc:
                pending.remove(item)
                self.state.event(f"{candidate.channel}: could not extract highlight: {exc}", "warning")

    def _current_category(self, candidate, game):
        if candidate.manual:
            return True
        import requests
        if candidate.platform == "youtube":
            r = requests.get("https://www.youtube.com/oembed", params={"url":candidate.url,"format":"json"}, timeout=15)
            if r.status_code == 200:
                return relevant(r.json().get("title", ""), game)
            return True
        from .discovery import PUBLIC_TWITCH_CLIENT
        login = candidate.url.rstrip("/").rsplit("/", 1)[-1]
        r = requests.post("https://gql.twitch.tv/gql", json={"query": "query($login: String!){user(login:$login){stream{game{name}}}}",
                          "variables": {"login": login}}, headers={"Client-ID": PUBLIC_TWITCH_CLIENT}, timeout=15)
        r.raise_for_status()
        data = r.json()
        if data.get("errors"):
            return True  # Directory failure is not proof the stream stopped.
        stream = (data.get("data", {}).get("user") or {}).get("stream")
        return bool(stream and relevant((stream.get("game") or {}).get("name", ""), game))

    def _prune(self, recorder, pending):
        segments = recorder.segments()
        if not segments:
            return
        latest = segments[-1].end
        cutoff = latest - self.cfg.buffer_minutes*60
        if pending:
            cutoff = min(cutoff, min(i["moment"] - self.cfg.pre_roll_seconds for i in pending))
        total = sum(s.path.stat().st_size for s in segments if s.path.exists())
        for segment in segments:
            too_old = segment.end < cutoff
            over_cap = total > self.cfg.max_buffer_gb*1024**3/self.cfg.max_concurrent_streams and segment.end < latest - max(120, self.cfg.clip_seconds*2)
            if too_old or over_cap:
                try:
                    # Verify the absolute path is inside this exact session before deleting.
                    if segment.path.resolve().is_relative_to(recorder.folder.resolve()):
                        size = segment.path.stat().st_size
                        segment.path.unlink()
                        total -= size
                except OSError:
                    pass
        if time.monotonic() - self.last_maintenance > 60:
            self.last_maintenance = time.monotonic()
            expired = time.time() - max(900, self.cfg.buffer_minutes*60)
            sessions_root = (DATA / "sessions").resolve()
            for old in sessions_root.glob("*/part_*.ts"):
                try:
                    active_folders = {Path(s["folder"]).resolve() for s in self.state.snapshot()["sources"] if s.get("folder")}
                    if old.parent not in active_folders and old.stat().st_mtime < expired:
                        if old.resolve().is_relative_to(sessions_root):
                            old.unlink()
                except OSError:
                    pass

    def _source_update(self, candidate, **values):
        with self.state.lock:
            sources = self.state.data["sources"]
            row = next((s for s in sources if s["url"] == candidate.url), None)
            if row is None:
                row = candidate.public()
                sources.append(row)
            row.update(values)
            watching = [s for s in sources if s.get("phase") == "watching"]
            self.state.data["source"] = watching[0] if watching else None
            if watching:
                self.state.data["metrics"] = watching[0].get("metrics", {})

    def _watch(self, candidate, source, game, force):
        folder = DATA / "sessions" / uuid.uuid4().hex
        recorder = Recorder(source, folder, self.cfg)
        chat = None
        if candidate.platform == "twitch":
            root = self
            class ChatState:
                def update(self, **values): root._source_update(candidate, **values)
                def event(self, message, level="info"): root.state.event(f"{candidate.channel}: {message}",level)
            chat = ChatReader(candidate.url.rstrip("/").rsplit("/", 1)[-1], ChatState())
            chat.start()
        else:
            self._source_update(candidate, chat="local audio + motion")
        self._source_update(candidate, phase="watching", height=source.height, folder=str(folder))
        self.state.event(f"Watching {candidate.channel} on {candidate.platform} at native {source.height}p.")
        detector = Detector(self.cfg)
        seen, pending = set(), []
        last_data = time.monotonic()
        last_category = time.monotonic()
        verified = False
        try:
            while not self.stop_event.wait(1):
                segments = recorder.segments()
                for segment in segments:
                    if segment.path.name in seen:
                        continue
                    seen.add(segment.path.name)
                    features = analyze_segment(segment.path)
                    if features["height"] < self.cfg.minimum_source_height:
                        raise RuntimeError(f"Actual recording is {features['height']}p; trying another native 1080p source")
                    if not verified:
                        self.state.event(f"Decoded source verified: {features['width']}×{features['height']}.")
                        verified = True
                    last_data = time.monotonic()
                    count = chat.count() if chat else 0
                    item = detector.measure(segment.end, features, count)
                    if item:
                        pending.append(item)
                        self.state.event(f"{candidate.channel}: reaction selected ({item['reason']}, score {item['score']}); collecting the ending.")
                    if force.is_set() and segment.end >= self.cfg.clip_seconds:
                        pending.append({"moment": segment.end-2, "score": 0, "reason": "manual save", "features": features, "chat": count})
                        force.clear()
                    progress = "Warming up detector" if len(detector.history)<5 else "Scanning for reactions"
                    if pending:
                        wait = max(0, max(segments[0].start,pending[0]["moment"]-self.cfg.pre_roll_seconds)+self.cfg.clip_seconds-segments[-1].end)
                        progress = f"Reaction found · recording ending ({wait:.0f}s)" if wait else "Reaction waiting for editor"
                    elif detector.best:
                        progress = "Ranking recent reactions · automatic selection within 2 min"
                    self._source_update(candidate, metrics={**features, "chat_messages_10s": count, "buffer_seconds": round(segment.end-segments[0].start),
                                              "recorded_seconds": round(segment.end), "pending_highlights": len(pending),
                                              "highlight_score": detector.latest["score"], "detection_status": progress})
                if segments:
                    self._drain_pending(recorder, pending, candidate, game)
                    self._prune(recorder, pending)
                if recorder.process.poll() is not None:
                    raise RuntimeError("Broadcast capture ended; selecting another live stream")
                if time.monotonic()-last_data > 65:
                    raise RuntimeError("No video data for 65 seconds; selecting another stream")
                if shutil.disk_usage(DATA).free < self.cfg.minimum_free_gb*1024**3:
                    self.stop_event.set()
                    raise RuntimeError("Capture stopped because the disk reserve was reached")
                if time.monotonic()-last_category > 300:
                    last_category = time.monotonic()
                    try:
                        if not self._current_category(candidate, game):
                            raise ValueError("The broadcaster stopped or changed games; selecting another source")
                    except ValueError:
                        raise
                    except Exception:
                        self.state.event("Could not refresh source category; continuing the current recording.", "warning")
        finally:
            recorder.stop()
            # Stop closes the last segment. Preserve reactions already selected
            # even when the user stops before their full post-roll arrives.
            self._drain_pending(recorder, pending, candidate, game, final=True)
            if chat:
                chat.stop()
            self._source_update(candidate, chat="inactive", phase="stopped")

    def _monitor_one(self, candidate, game, force):
        try:
            self._source_update(candidate, phase="checking 1080p", chat="connecting")
            source = resolve(candidate, self.cfg.minimum_source_height)
            if candidate.manual:
                candidate.channel=source.channel or candidate.channel
                candidate.title=source.title or candidate.title
                candidate.game=source.game or candidate.game
                self._source_update(candidate,channel=candidate.channel,title=candidate.title,game=candidate.game)
            if not self.stop_event.is_set():
                self._watch(candidate, source, candidate.game if candidate.manual else game, force)
        except Exception as exc:
            with self.monitor_lock:
                self.failed_sources[candidate.url] = time.monotonic()+300
            self._source_update(candidate, phase="unavailable", error=str(exc)[-500:])
            self.state.event(f"{candidate.channel}: {str(exc)[-500:]}", "warning")

    def _run(self, game, stream_links=None):
        candidates, refresh = [], 0
        try:
            self.state.event(f"Watching your specific stream links." if stream_links else f"Finding established {game} creators on Twitch and YouTube; up to {self.cfg.max_concurrent_streams} simultaneous recordings.")
            while not self.stop_event.is_set():
                with self.monitor_lock:
                    ended = [url for url, slot in self.monitors.items() if not slot["thread"].is_alive()]
                    for url in ended:
                        self.monitors.pop(url)
                    active = list(self.monitors.values())
                if ended:
                    with self.state.lock:
                        self.state.data["sources"] = [s for s in self.state.data["sources"] if s["url"] not in ended]
                if time.monotonic() >= refresh:
                    if not active:
                        self.state.update(phase="searching")
                    if stream_links:
                        from .links import parse_stream_links
                        candidates=parse_stream_links(stream_links,game)
                        self.state.update(candidates=[c.public() for c in candidates])
                    else:
                        candidates = discover(game, self.cfg, self.state)
                    refresh = time.monotonic()+self.cfg.rediscover_seconds
                if self.stop_event.is_set():
                    break
                vacancies = self.cfg.max_concurrent_streams-len(active)
                if vacancies:
                    active_names = {s["candidate"].channel.lower() for s in active}
                    available = [c for c in candidates if c.url not in self.monitors and c.channel.lower() not in active_names
                                 and self.failed_sources.get(c.url,0) <= time.monotonic() and (c.manual or eligible_creator(c,self.cfg))]
                    chosen = select_creators(available, vacancies)
                    if active and vacancies == 1:
                        missing = {"twitch","youtube"}-{s["candidate"].platform for s in active}
                        preferred = next((c for c in available if c.platform in missing), None)
                        if preferred:
                            chosen = [preferred]
                    for c in chosen:
                        force = threading.Event()
                        thread = threading.Thread(target=self._monitor_one,args=(c,game,force),daemon=True,name=f"watch-{c.channel}")
                        with self.monitor_lock:
                            self.monitors[c.url] = {"thread":thread,"candidate":c,"force":force}
                        thread.start()
                sources = self.state.snapshot()["sources"]
                watching = sum(s.get("phase")=="watching" for s in sources)
                self.state.update(phase="watching" if watching else "checking quality" if self.monitors else "waiting for famous streamers")
                self.stop_event.wait(1)
        except Exception as exc:
            LOG.exception("Monitor coordinator failed")
            self.state.event(f"Monitor error: {exc}", "warning")
        finally:
            self.stop_event.set()
            with self.monitor_lock:
                threads = [s["thread"] for s in self.monitors.values()]
            for thread in threads:
                thread.join(timeout=75)
            with self.monitor_lock:
                self.monitors.clear()
            self.state.update(phase="idle", running=False, source=None, sources=[])

    def status(self):
        result = self.state.snapshot()
        result["free_gb"] = round(shutil.disk_usage(DATA).free/1024**3, 1)
        result["output_folder"] = str(OUTPUT)
        result["failed_jobs"] = []
        for file in (DATA / "jobs").glob("*/job.json"):
            try:
                job = self.read_job(file)
                if self.finite_only and job.get("source_kind") not in ("youtube_video", "twitch_clip"):
                    continue
                if job.get("state") == "failed":
                    result["failed_jobs"].append({"id": job["id"], "error": job.get("error", ""), "created": job.get("created")})
            except (ValueError, OSError): pass
        return result
