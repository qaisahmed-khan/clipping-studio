"""Desktop controls for reviewing, queuing and scheduling exports on YouTube."""

import re
import sqlite3
import threading
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import QObject, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QAbstractItemView, QComboBox, QDialog, QFileDialog, QGridLayout, QHBoxLayout, QLabel,
    QLineEdit, QListWidget, QListWidgetItem, QMessageBox, QPlainTextEdit, QPushButton,
    QScrollArea, QSpinBox, QVBoxLayout, QWidget,
)

from . import youtube_api as api
from .youtube_publish import PublishingQueue, approved_metadata, finished_clips


class WorkerSignals(QObject):
    browser = Signal(str)
    complete = Signal(object, str)


class ReviewDialog(QDialog):
    def __init__(self, clips, channel, minutes, discard, parent):
        super().__init__(parent)
        self.setWindowTitle("Review YouTube uploads")
        self.resize(660, 420 if len(clips) == 1 else 590)
        self.fields = []
        self.edits = []
        self.channel = channel
        self.minutes = minutes
        self.discard = discard
        layout = QVBoxLayout(self)
        self.heading = QLabel()
        self.heading.setTextFormat(Qt.TextFormat.PlainText)
        self.heading.setWordWrap(True)
        layout.addWidget(self.heading)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        contents = QWidget()
        forms = QVBoxLayout(contents)
        for index, clip in enumerate(clips, 1):
            entry = QWidget()
            entry_layout = QVBoxLayout(entry)
            entry_layout.setContentsMargins(0, 0, 0, 0)
            header = QHBoxLayout()
            source = QLabel(clip["source"])
            source.setTextFormat(Qt.TextFormat.PlainText)
            header.addWidget(source, 1)
            discard_button = QPushButton("Discard")
            discard_button.setObjectName("secondary")
            discard_button.setAccessibleName(f"Discard {clip['title']}")
            header.addWidget(discard_button)
            entry_layout.addLayout(header)
            title = QLineEdit(re.sub(r"[<>]", "", clip["title"]))
            title.setAccessibleName(f"Title for clip {index}")
            entry_layout.addWidget(title)
            description = QPlainTextEdit(clip["description"])
            description.setAccessibleName(f"Description for clip {index}")
            description.setFixedHeight(100)
            entry_layout.addWidget(description)
            fields = (clip["folder"], title, description)
            self.fields.append(fields)
            discard_button.clicked.connect(
                lambda _, folder=clip["path"].parent, row=entry, fields=fields: self.discard_entry(folder, row, fields)
            )
            forms.addWidget(entry)
        self.update_heading()
        forms.addStretch()
        scroll.setWidget(contents)
        layout.addWidget(scroll, 1)
        options = QHBoxLayout()
        options.addWidget(QLabel("Visibility"))
        self.privacy = QComboBox()
        for text, value in (("Private", "private"), ("Public · scheduled", "public"), ("Unlisted", "unlisted")):
            self.privacy.addItem(text, value)
        options.addWidget(self.privacy)
        options.addStretch()
        options.addWidget(QLabel("Made for kids"))
        self.kids = QComboBox()
        self.kids.addItem("Choose for this batch", None)
        self.kids.addItem("No", False)
        self.kids.addItem("Yes", True)
        options.addWidget(self.kids)
        layout.addLayout(options)
        terms = QLabel("By clicking 'Queue uploads to YouTube,' you certify that the content you are uploading "
                       "complies with the <a style='color:#bdf77e' href='https://www.youtube.com/t/terms'>YouTube Terms of Service</a> "
                       "(including the YouTube Community Guidelines). Please be sure not to violate others' copyright or privacy rights.")
        terms.setWordWrap(True)
        terms.setOpenExternalLinks(True)
        layout.addWidget(terms)
        buttons = QHBoxLayout()
        buttons.addStretch()
        cancel = QPushButton("Cancel")
        cancel.setObjectName("secondary")
        cancel.clicked.connect(self.reject)
        queue = QPushButton("Queue uploads to YouTube")
        queue.clicked.connect(self.validate)
        buttons.addWidget(cancel)
        buttons.addWidget(queue)
        layout.addLayout(buttons)

    def update_heading(self):
        count = len(self.fields)
        noun = "clip" if count == 1 else "clips"
        self.heading.setText(f"{count} {noun} for {self.channel} · {self.minutes} minutes between posts")

    def discard_entry(self, folder, row, fields):
        if self.discard(folder, self):
            self.fields.remove(fields)
            row.hide()
            row.deleteLater()
            if self.fields:
                self.update_heading()
            else:
                self.reject()

    def validate(self):
        try:
            self.edits = [(folder, *approved_metadata(title.text(), description.toPlainText(), self.privacy.currentData(),
                                                       self.kids.currentData()))
                          for folder, title, description in self.fields]
        except ValueError as exc:
            QMessageBox.warning(self, "YouTube upload details", str(exc))
            return
        self.accept()


class YouTubeTab(QWidget):
    def __init__(self, preview, discard, parent=None):
        super().__init__(parent)
        self.queue = PublishingQueue()
        self.preview = preview
        self.discard = discard
        self.signals = WorkerSignals(self)
        self.signals.browser.connect(lambda url: QDesktopServices.openUrl(QUrl(url)))
        self.signals.complete.connect(self.work_done)
        self.operation = None
        self.cancelled = threading.Event()
        self.clip_key = self.job_key = None
        self.result = ""

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 15, 0, 0)
        top = QHBoxLayout()
        self.connection = QLabel()
        self.connection.setTextFormat(Qt.TextFormat.PlainText)
        self.connection.setObjectName("section")
        top.addWidget(self.connection, 1)
        self.connect_button = QPushButton("Connect YouTube")
        self.connect_button.clicked.connect(self.connect_channel)
        top.addWidget(self.connect_button)
        self.disconnect_button = QPushButton("Disconnect")
        self.disconnect_button.setObjectName("secondary")
        self.disconnect_button.clicked.connect(self.disconnect_channel)
        top.addWidget(self.disconnect_button)
        layout.addLayout(top)

        controls = QHBoxLayout()
        controls.addWidget(QLabel("Post every"))
        self.interval = QSpinBox()
        self.interval.setRange(60, 120)
        self.interval.setSuffix(" minutes")
        self.interval.setValue(self.queue.report()["minutes"])
        self.interval.setKeyboardTracking(False)
        self.interval.valueChanged.connect(self.save_interval)
        controls.addWidget(self.interval)
        self.toggle = QPushButton()
        self.toggle.clicked.connect(self.toggle_queue)
        controls.addWidget(self.toggle)
        controls.addStretch()
        layout.addLayout(controls)
        self.status = QLabel()
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        self.status.setWordWrap(True)
        layout.addWidget(self.status)

        columns = QGridLayout()
        columns.setColumnStretch(0, 1)
        columns.setColumnStretch(1, 1)
        self.clips = QListWidget()
        self.clips.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.clips.itemDoubleClicked.connect(lambda item: preview(item.data(Qt.ItemDataRole.UserRole)))
        self.clips.itemSelectionChanged.connect(self.update_buttons)
        self.jobs = QListWidget()
        self.jobs.currentItemChanged.connect(self.update_buttons)
        self.jobs.itemDoubleClicked.connect(self.open_video)
        columns.addWidget(QLabel("Ready clips"), 0, 0)
        columns.addWidget(QLabel("YouTube queue"), 0, 1)
        columns.addWidget(self.clips, 1, 0)
        columns.addWidget(self.jobs, 1, 1)
        self.review_button = QPushButton("Review selected clips")
        self.review_button.clicked.connect(self.review)
        self.remove_button = QPushButton("Remove selected from queue")
        self.remove_button.setObjectName("secondary")
        self.remove_button.clicked.connect(self.remove)
        columns.addWidget(self.review_button, 2, 0)
        columns.addWidget(self.remove_button, 2, 1)
        layout.addLayout(columns, 1)
        hint = QLabel("Double-click a clip to preview or discard it. Use Ctrl or Shift to select several. Public releases already scheduled on YouTube continue while the PC is off.")
        hint.setObjectName("muted")
        hint.setWordWrap(True)
        layout.addWidget(hint)

        self.timer = QTimer(self)
        self.timer.timeout.connect(self.refresh)
        self.timer.start(2000)
        self.queue.start()
        self.refresh()

    def refresh(self):
        if not self.isVisible():
            return
        report = self.queue.report()
        connected = bool(report["channel"])
        self.connection.setText(report["channel"] or "Connect a YouTube channel")
        self.toggle.setText("Pause queue" if report["enabled"] else "Start queue")
        self.toggle.setEnabled(connected and self.operation != "connect")
        self.connect_button.setText("Cancel sign-in" if self.operation == "connect" else "Reconnect" if connected else "Connect YouTube")
        self.connect_button.setEnabled(self.operation in (None, "connect") and report["active"] is None)
        self.disconnect_button.setEnabled(connected and self.operation is None and report["active"] is None)
        status = "Queue running" if report["enabled"] else "Queue paused"
        if report["active"]:
            status = "Checking and uploading a clip" if report["enabled"] else "Pausing the current upload"
        if self.operation == "connect":
            status = "Finish signing in and choosing your channel in your browser."
        elif self.operation == "approve":
            status = "Saving the reviewed clips to the queue."
        self.status.setText(" · ".join(filter(None, (status, report["notice"], self.result))))

        jobs = report["jobs"]
        occupied = {job["folder"] for job in jobs}
        clips = [clip for clip in finished_clips(self.queue.output) if clip["folder"] not in occupied]
        clip_key = tuple(clip["folder"] for clip in clips)
        if clip_key != self.clip_key:
            self.clip_key = clip_key
            selected = {item.data(Qt.ItemDataRole.UserRole)["folder"] for item in self.clips.selectedItems()}
            self.clips.clear()
            for clip in clips:
                item = QListWidgetItem(f"{clip['title']}\n{clip['source']}", self.clips)
                item.setData(Qt.ItemDataRole.UserRole, clip)
                item.setSelected(clip["folder"] in selected)
        job_key = (jobs, report["active"])
        if job_key != self.job_key:
            self.job_key = job_key
            previous = self.jobs.currentItem()
            current_id = previous.data(Qt.ItemDataRole.UserRole)["id"] if previous else None
            self.jobs.clear()
            labels = {"queued": "Queued", "blocked": "Needs attention", "scheduled": "Scheduled", "uploaded": "Uploaded", "check": "Check visibility"}
            for job in jobs:
                state = "Uploading" if report["active"] == job["id"] else labels[job["state"]]
                when = f" · {datetime.fromtimestamp(job['slot']):%b %d, %H:%M}" if job["video_id"] else ""
                item = QListWidgetItem(f"{job['title']}\n{state}{when} · {job['privacy'].capitalize()}", self.jobs)
                item.setData(Qt.ItemDataRole.UserRole, job)
                item.setToolTip(job["detail"])
                if current_id == job["id"]:
                    self.jobs.setCurrentItem(item)
        self.update_buttons()

    def showEvent(self, event):
        super().showEvent(event)
        self.refresh()

    def update_buttons(self):
        connection = self.queue.connection()
        self.review_button.setEnabled(bool(connection and self.clips.selectedItems() and self.operation is None))
        selected = self.jobs.currentItem()
        job = selected.data(Qt.ItemDataRole.UserRole) if selected else None
        self.remove_button.setEnabled(bool(job and not job["started"] and job["state"] in ("queued", "blocked")
                                           and job["id"] != self.queue.active))

    def work(self, operation, call):
        self.operation = operation
        self.result = ""
        self.refresh()

        def run():
            try:
                result = call()
            except (api.YouTubeError, ValueError) as exc:
                self.signals.complete.emit(None, str(exc))
            except (OSError, sqlite3.Error):
                self.signals.complete.emit(None, "Clipping Studio could not access the local YouTube queue or selected file.")
            else:
                self.signals.complete.emit(result, "")

        threading.Thread(target=run, daemon=True, name=f"youtube-{operation}").start()

    def work_done(self, value, error):
        operation = self.operation
        self.operation = None
        if error:
            self.result = error
        elif operation == "connect" and self.cancelled.is_set():
            self.result = "YouTube sign-in cancelled."
        elif operation == "connect":
            try:
                self.queue.set_connection(value)
                self.result = "Channel connected."
            except (ValueError, OSError) as exc:
                self.result = str(exc)
        elif operation == "approve":
            added, total = value
            self.result = f"Added {added} of {total} selected clips."
            if added < total:
                self.result += f" {total - added} already in this channel's queue."
        self.refresh()

    def connect_channel(self):
        if self.operation == "connect":
            self.cancelled.set()
            return
        filename, _ = QFileDialog.getOpenFileName(self, "Choose your Google Desktop app OAuth client", "", "Google OAuth client (*.json)")
        if filename:
            self.begin_connection(Path(filename))

    def begin_connection(self, filename):
        if self.operation or self.queue.active is not None:
            self.result = "Wait for the current YouTube operation to finish before connecting."
            self.refresh()
            return
        self.queue.configure(enabled=False)
        self.cancelled.clear()
        self.work("connect", lambda: api.authorize(filename, self.signals.browser.emit, self.cancelled))

    def disconnect_channel(self):
        try:
            self.queue.disconnect()
            self.result = "Disconnected. Releases already scheduled on YouTube are still scheduled."
        except (ValueError, OSError) as exc:
            self.result = str(exc)
        self.refresh()

    def toggle_queue(self):
        enabled = self.queue.report()["enabled"]
        self.queue.configure(enabled=not enabled)
        self.result = "" if not enabled else "Releases already scheduled on YouTube are still scheduled."
        self.refresh()

    def save_interval(self, minutes):
        self.queue.configure(minutes=minutes)
        self.result = "The new interval applies to clips that have yet to start uploading."
        self.refresh()

    def review(self):
        connection = self.queue.connection()
        if not connection:
            return
        clips = [item.data(Qt.ItemDataRole.UserRole) for item in self.clips.selectedItems()]
        clips.sort(key=lambda clip: clip["folder"])
        dialog = ReviewDialog(clips, connection["channel_title"], self.interval.value(), self.discard, self)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            edits = dialog.edits
            self.work("approve", lambda: (self.queue.approve(connection["channel_id"], edits), len(edits)))

    def remove(self):
        selected = self.jobs.currentItem()
        if selected:
            removed = self.queue.remove(selected.data(Qt.ItemDataRole.UserRole)["id"])
            self.result = "Clip removed from the queue." if removed else "This upload has already started."
            self.refresh()

    def open_video(self, item):
        video_id = item.data(Qt.ItemDataRole.UserRole)["video_id"]
        if video_id:
            QDesktopServices.openUrl(QUrl(f"https://studio.youtube.com/video/{video_id}/edit"))

    def shutdown(self):
        self.cancelled.set()
        self.queue.shutdown()
