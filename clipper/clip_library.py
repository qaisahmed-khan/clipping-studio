"""Index saved exports and move old clips to the desktop trash in batches."""

import json
import math
import sqlite3
from itertools import islice
from pathlib import Path

from .core import atomic_json
from .youtube_publish import PublishingQueue


LIBRARY_LIMIT = 1000
CLEANUP_BATCH_SIZE = 100


def saved_clips(output):
    entries = []
    for metadata in output.glob("*/metadata.json"):
        folder = metadata.parent
        try:
            if (folder.is_symlink() or folder.is_junction() or metadata.is_symlink()
                    or (folder / "clip.mp4").is_symlink() or not (folder / "clip.mp4").is_file()):
                continue
            clip = json.loads(metadata.read_text("utf-8"))
            if not isinstance(clip, dict) or clip.get("status") not in ("ready", "needs_review"):
                continue
            clip.update(folder=str(folder.resolve()), file=str((folder / "clip.mp4").resolve()))
            created = clip.get("created")
            if not isinstance(created, (int, float)) or not math.isfinite(created):
                created = metadata.stat().st_mtime
        except (ValueError, OSError, OverflowError):
            continue
        entries.append((created, folder.name, clip))
    entries.sort(key=lambda entry: (entry[0], entry[1]))
    return {name: clip for _, name, clip in entries}


def move_to_trash(path):
    try:
        from PySide6.QtCore import QFile
    except ImportError:
        raise OSError("Desktop trash support is unavailable.") from None
    item = QFile(path.as_posix())
    if not item.moveToTrash():
        raise OSError(item.errorString())


def discard_clip(queue, selection):
    output = queue.output.resolve()
    selection = Path(selection)
    folder = output / selection.name
    if (selection.parent.resolve() != output or folder.parent != output or folder.resolve() != folder
            or folder.is_symlink() or folder.is_junction()):
        raise ValueError("Choose a saved clip from the Studio library.")
    with queue.discard_before_upload(folder.name):
        try:
            clip = json.loads((folder / "metadata.json").read_text("utf-8"))
        except (OSError, ValueError):
            raise ValueError("This clip is no longer available in the Studio library.") from None
        if not isinstance(clip, dict) or clip.get("status") not in ("ready", "needs_review") or not (folder / "clip.mp4").is_file():
            raise ValueError("This clip is no longer available in the Studio library.")
        job_id = clip.get("id")
        if isinstance(job_id, str) and job_id.isalnum():
            work = queue.database.parent.resolve() / "jobs" / job_id
            source = work / "source.mp4"
            if work.resolve() == work and source.is_file() and not source.is_symlink():
                try:
                    receipt = json.loads((work / "job.json").read_text("utf-8"))
                except (OSError, ValueError):
                    receipt = {}
                if (isinstance(receipt, dict) and receipt.get("state") == "done"
                        and isinstance(receipt.get("output"), str) and Path(receipt["output"]) == folder):
                    move_to_trash(source)
        move_to_trash(folder)


def recycle_old_clips(output, data, plan_file, event):
    queue = PublishingQueue(data, output)
    with queue.protect_pending_exports() as protected:
        clips = saved_clips(output)
        pending = json.loads(plan_file.read_text("utf-8")) if plan_file.exists() else []
        if not isinstance(pending, list) or len(pending) > CLEANUP_BATCH_SIZE or any(not isinstance(name, str) for name in pending):
            raise ValueError("Invalid clip cleanup plan.")
        while pending or len(clips) >= LIBRARY_LIMIT:
            if not pending:
                pending = list(islice((name for name in clips if name.casefold() not in protected
                                       and (output / name / "cover.jpg").is_file()
                                       and (output / name / "post.txt").is_file()), CLEANUP_BATCH_SIZE))
                if len(pending) < CLEANUP_BATCH_SIZE:
                    event("Clip cleanup is waiting for enough finished clips outside the YouTube upload queue.", "warning")
                    break
                atomic_json(plan_file, pending)

            remaining = []
            recycled = 0
            for name in pending:
                if name not in clips:
                    continue
                if name.casefold() in protected:
                    remaining.append(name)
                    continue
                folder = output / name
                try:
                    if folder.resolve() != folder or folder.is_symlink() or folder.is_junction():
                        raise OSError("The export folder is a link.")
                    move_to_trash(folder)
                except (OSError, RuntimeError):
                    remaining.append(name)
                    continue
                clips.pop(name)
                recycled += 1

            if recycled:
                event(f"Moved {recycled} older clips to the Recycle Bin.")
            if remaining:
                atomic_json(plan_file, remaining)
                event(f"Clip cleanup deferred for {len(remaining)} protected or inaccessible clips.", "warning")
                break
            plan_file.unlink(missing_ok=True)
            pending = []
    return clips


def load_clip_library(output, data, event):
    linked_output = output.is_symlink() or output.is_junction()
    output = output.resolve()
    plan_file = data / "clip-retention.json"
    clips = saved_clips(output)
    if not linked_output and (len(clips) >= LIBRARY_LIMIT or plan_file.exists()):
        try:
            clips = recycle_old_clips(output, data, plan_file, event)
        except (OSError, sqlite3.Error, ValueError, TypeError):
            event("Clip cleanup could not finish. It will retry on the next library refresh.", "warning")
            clips = saved_clips(output)
    return list(islice(reversed(clips.values()), LIBRARY_LIMIT))
