"""Native Qt desktop frontend with an in-process capture and editing engine."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sqlite3
import sys
import threading
import time
from dataclasses import asdict
from pathlib import Path

from PySide6.QtCore import Qt,QSize,QTimer,QUrl,Signal,QObject
from PySide6.QtGui import QAction,QColor,QDesktopServices,QFont,QFontDatabase,QIcon,QPixmap
from PySide6.QtNetwork import QLocalServer,QLocalSocket
from PySide6.QtWidgets import (QApplication,QComboBox,QDialog,QFrame,QGridLayout,QHBoxLayout,QInputDialog,QLabel,
    QLineEdit,QListWidget,QListWidgetItem,QMainWindow,QMenu,QMessageBox,QPlainTextEdit,QPushButton,
    QScrollArea,QSlider,QSplitter,QSystemTrayIcon,QTabWidget,QVBoxLayout,QWidget)

from .core import BUNDLE,DATA,LOG,OUTPUT,ROOT,Config,State,atomic_json,binary,setup
from .clip_library import discard_clip
from .engine import Engine
from .links import parse_video_link
from .youtube_tab import YouTubeTab

STYLE="""
QWidget {background:#101510;color:#edf3e8;font-family:'Inter';font-size:10pt;}
QMainWindow,QDialog{background:#101510;}
QFrame#card{background:#1a211a;border:1px solid #354132;border-radius:12px;}
QLabel{background:transparent;border:0;}
QLabel#muted{color:#a5b09e;font-size:9pt;}
QLabel#eyebrow{color:#bdf77e;font-size:9pt;font-weight:700;}
QLabel#heading{font-size:27pt;font-weight:700;}
QLabel#stat{font-size:20pt;font-weight:700;color:#c4fc85;}
QLabel#section{font-size:15pt;font-weight:600;}
QLineEdit,QPlainTextEdit,QComboBox {background:#111810;border:1px solid #4d5a45;border-radius:6px;padding:9px;color:#f2f6ee;}
QLineEdit{font-size:13pt;font-weight:600;}
QLineEdit:focus,QPlainTextEdit:focus{border:1px solid #bdf77e;}
QPushButton{background:#bdf77e;color:#17220e;padding:10px 17px;border:0;border-radius:6px;font-weight:600;}
QPushButton:hover{background:#d0ffa0;}
QPushButton:disabled{background:#394832;color:#8b9684;}
QPushButton#secondary{background:#20291e;border:1px solid #4b5b43;color:#edf3e8;}
QPushButton#secondary:hover{background:#34432c;}
QTabWidget::pane{border:0;}
QTabBar::tab{background:#101510;color:#a5b09e;padding:12px 25px;border-bottom:2px solid transparent;}
QTabBar::tab:selected{color:#c2fa81;border-bottom:2px solid #bdf77e;}
QListWidget{background:#101510;border:0;outline:0;}
QListWidget::item{background:#1a211a;border:1px solid #354132;border-radius:9px;padding:10px;margin:5px;}
QListWidget::item:selected{border:2px solid #bdf77e;background:#25301e;}
QScrollArea{border:0;}
QScrollBar:vertical{background:#151c13;width:10px;}
QScrollBar::handle:vertical{background:#45533d;border-radius:5px;min-height:30px;}
QSlider::groove:horizontal{background:#3d4b35;height:5px;}
QSlider::handle:horizontal{background:#bdf77e;width:12px;margin:-4px 0;border-radius:5px;}
QMenu{background:#1a211a;border:1px solid #4d5a45;}
QMenu::item{padding:9px 24px;}QMenu::item:selected{background:#3d4b35;}
"""


def label(text,kind=None):
    widget=QLabel(text)
    widget.setTextFormat(Qt.TextFormat.PlainText)
    if kind: widget.setObjectName(kind)
    widget.setWordWrap(True)
    return widget


def card():
    frame=QFrame();frame.setObjectName("card")
    layout=QVBoxLayout(frame);layout.setContentsMargins(18,15,18,15);layout.setSpacing(7)
    return frame,layout


def desktop_icon():
    for p in (BUNDLE/"assets/clipping.ico",ROOT/"assets/clipping.ico"):
        if p.exists(): return QIcon(str(p))
    return QIcon()


def pipe_name():
    return "ClippingDesktop_"+hashlib.sha256(str(ROOT).lower().encode()).hexdigest()[:18]


def send_message(message):
    socket=QLocalSocket()
    socket.connectToServer(pipe_name())
    if not socket.waitForConnected(500): return False
    socket.write(json.dumps(message).encode())
    socket.flush();socket.waitForBytesWritten(1000)
    socket.disconnectFromServer()
    return True


class ClipPlayer(QDialog):
    def __init__(self,clip,parent=None,*,discard=None):
        super().__init__(parent)
        self.setWindowTitle("Clipping — "+clip.get("title","Preview"))
        self.resize(530,780)
        layout=QVBoxLayout(self)
        layout.addWidget(label(clip.get("title","Clip preview"),"section"))
        self.player=None
        try:
            from PySide6.QtMultimedia import QAudioOutput,QMediaPlayer
            from PySide6.QtMultimediaWidgets import QVideoWidget
            video=QVideoWidget();video.setMinimumSize(280,400)
            layout.addWidget(video,1)
            self.player=QMediaPlayer(self)
            self.audio=QAudioOutput(self);self.audio.setVolume(.65)
            self.player.setAudioOutput(self.audio);self.player.setVideoOutput(video)
            self.player.setSource(QUrl.fromLocalFile(clip["file"]))
            self.seek=QSlider(Qt.Orientation.Horizontal);self.seek.setRange(0,0)
            self.player.durationChanged.connect(lambda n:self.seek.setRange(0,n))
            self.player.positionChanged.connect(self.seek.setValue)
            self.seek.sliderMoved.connect(self.player.setPosition)
            layout.addWidget(self.seek)
            row=QHBoxLayout()
            play=QPushButton("Play / Pause")
            play.clicked.connect(lambda:self.player.pause() if self.player.isPlaying() else self.player.play())
            row.addWidget(play)
            error=label("","muted")
            self.player.errorOccurred.connect(lambda *_:error.setText("Preview unavailable. Use Open video to play in your default player."))
            layout.addLayout(row);layout.addWidget(error)
        except ImportError:
            poster=QLabel();poster.setAlignment(Qt.AlignmentFlag.AlignCenter)
            pix=QPixmap(str(Path(clip["folder"])/"cover.jpg"))
            poster.setPixmap(pix.scaled(370,560,Qt.AspectRatioMode.KeepAspectRatio,Qt.TransformationMode.SmoothTransformation))
            layout.addWidget(poster,1)
        row=QHBoxLayout()
        for title,path in (("Open video",Path(clip["file"])),("Open clip folder",Path(clip["folder"]))):
            button=QPushButton(title);button.setObjectName("secondary")
            button.clicked.connect(lambda _,p=path:QDesktopServices.openUrl(QUrl.fromLocalFile(str(p))))
            row.addWidget(button)
        if discard:
            discard_button = QPushButton("Discard")
            discard_button.setObjectName("secondary")

            def discard_preview():
                if self.player:
                    self.player.stop()
                    self.player.setSource(QUrl())
                if discard(clip["folder"], self):
                    self.reject()
                elif self.player:
                    self.player.setSource(QUrl.fromLocalFile(clip["file"]))

            discard_button.clicked.connect(discard_preview)
            row.addWidget(discard_button)
        layout.addLayout(row)

    def closeEvent(self,event):
        if self.player: self.player.stop()
        super().closeEvent(event)


class TwitchLinkDialog(QDialog):
    grant_ready = Signal(str, str)
    connection_ready = Signal(str)
    connection_failed = Signal(str)

    def __init__(self, client, parent):
        super().__init__(parent)
        self.setWindowTitle("Connect Twitch")
        self.status = QLabel("Requesting a Twitch sign-in code…")
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        self.status.setWordWrap(True)
        self.open_twitch = QPushButton("Open Twitch")
        self.open_twitch.setEnabled(False)
        cancel = QPushButton("Cancel")
        cancel.clicked.connect(self.reject)
        layout = QVBoxLayout(self)
        layout.addWidget(self.status)
        layout.addWidget(self.open_twitch)
        layout.addWidget(cancel)
        self.setMinimumWidth(360)
        self.stop = threading.Event()
        self.finished.connect(lambda _result: self.stop.set())
        self.grant_ready.connect(self.show_grant)
        self.connection_ready.connect(self.complete)
        self.connection_failed.connect(self.show_error)
        threading.Thread(target=self.link, args=(client,), daemon=True).start()

    def link(self, client):
        from .clip_hunt import TwitchError, finish_twitch_link, start_twitch_link

        try:
            grant = start_twitch_link(client)
            self.grant_ready.emit(grant["verification_uri"], grant["user_code"])
            identity = finish_twitch_link(client, grant, self.stop)
            if identity:
                self.connection_ready.emit(identity.get("login") or "Twitch account")
        except (TwitchError, OSError, ValueError) as exc:
            self.connection_failed.emit(str(exc))
        except (KeyError, TypeError):
            self.connection_failed.emit("Twitch did not return the information needed to connect.")

    def show_grant(self, url, code):
        self.status.setText(f"Open Twitch, check the code {code}, and authorize Clipping Studio.")
        self.open_twitch.clicked.connect(lambda: QDesktopServices.openUrl(QUrl(url)))
        self.open_twitch.setEnabled(True)

    def complete(self, login):
        self.login = login
        self.accept()

    def show_error(self, message):
        self.open_twitch.setEnabled(False)
        self.status.setText(message)


class MainWindow(QMainWindow):
    def __init__(self,app,cfg,server,game=None):
        super().__init__()
        self.app,self.cfg,self.server=app,cfg,server
        for font_path in (BUNDLE/"assets/Inter.ttf",ROOT/"assets/Inter.ttf"):
            if font_path.is_file():
                QFontDatabase.addApplicationFont(str(font_path));app.setFont(QFont("Inter",10));break
        self.engine=Engine(cfg,finite_only=True)
        self.quitting=False;self.close_notice=False;self.clip_key=None;self.source_key=None;self.last_snapshot=0
        self.setWindowTitle("Clipping Studio")
        self.setWindowIcon(desktop_icon());self.resize(1280,820);self.setMinimumSize(1040,700)
        body=QWidget();self.setCentralWidget(body)
        outer=QVBoxLayout(body);outer.setContentsMargins(28,18,28,18);outer.setSpacing(14)
        header=QHBoxLayout()
        brand=label("clipping ↗");brand.setFont(QFont("Inter",23,QFont.Weight.Bold))
        header.addWidget(brand);header.addStretch()
        header.addWidget(label("TWITCH + YOUTUBE  ·  LOCAL AI","eyebrow"))
        self.accounts=QPushButton("Sign in")
        self.accounts.setAccessibleName("Sign in or manage connected accounts")
        self.accounts.setToolTip("Use your own Twitch or Google app. Video editing works without signing in.")
        self.account_menu=QMenu(self.accounts)
        self.account_menu.aboutToShow.connect(self.populate_accounts)
        self.accounts.setMenu(self.account_menu)
        header.addWidget(self.accounts)
        self.tabs=QTabWidget();outer.addLayout(header);outer.addWidget(self.tabs,1)
        studio=QWidget();studio_scroll=QScrollArea();studio_scroll.setWidgetResizable(True);studio_scroll.setWidget(studio)
        self.tabs.addTab(studio_scroll,"Studio")
        studio_layout=QVBoxLayout(studio);studio_layout.setContentsMargins(0,15,0,0);studio_layout.setSpacing(16)
        hero=QHBoxLayout();hero.setSpacing(28)
        intro=QVBoxLayout();intro.addWidget(label("YOUR GAME. YOUR CREATORS.","eyebrow"))
        intro.addWidget(label("More moments.\nOne desktop studio.","heading"))
        intro.addWidget(label("Find recent Twitch highlights or cut a video link into captioned split-screen Shorts.","muted"))
        intro.addStretch();hero.addLayout(intro,1)
        controls,form=card()
        self.mode=QComboBox();self.mode.addItem("Video","video");self.mode.addItem("Clip Hunting","hunt")
        self.mode.setCurrentIndex(1 if (DATA/"twitch-clips-access.json").exists() else 0)
        self.mode.setAccessibleName("Source mode")
        form.addWidget(label("SOURCE MODE","muted"));form.addWidget(self.mode)
        self.video_label=label("YOUTUBE VIDEO LINK","muted")
        self.video_url=QLineEdit();self.video_url.setPlaceholderText("Paste a YouTube video or Shorts link")
        self.video_url.setAccessibleName("YouTube video link")
        form.addWidget(self.video_label);form.addWidget(self.video_url)
        self.game=QLineEdit(cfg.game);self.game.setPlaceholderText("Game name, e.g. GTA V");self.game.setAccessibleName("Game name")
        self.game_label=label("GAME NAME","muted")
        form.addWidget(self.game_label);form.addWidget(self.game)
        self.hunt_download=QComboBox()
        self.hunt_download.addItem("Public clips · yt-dlp", "public")
        self.hunt_download.addItem("Twitch API · broadcaster or editor", "helix")
        self.hunt_download.setAccessibleName("Twitch clip downloader")
        self.hunt_download.setToolTip("Use yt-dlp for public clips you have permission to download and repost.")
        form.addWidget(self.hunt_download)
        publish_row=QHBoxLayout()
        self.hunt_destination=QComboBox()
        for name,value in (("Save locally","local"),("YouTube · public schedule","public"),("YouTube · private","private"),("YouTube · unlisted","unlisted")):
            self.hunt_destination.addItem(name, value)
        self.hunt_destination.setAccessibleName("Clip hunt destination")
        self.hunt_audience=QComboBox()
        self.hunt_audience.addItem("Select audience",None);self.hunt_audience.addItem("Made for kids",True);self.hunt_audience.addItem("Not made for kids",False)
        self.hunt_audience.setAccessibleName("YouTube video audience")
        publish_row.addWidget(self.hunt_destination,1);publish_row.addWidget(self.hunt_audience)
        form.addLayout(publish_row)
        self.input_hint=label("","muted")
        form.addWidget(self.input_hint)
        actions=QHBoxLayout()
        self.twitch_setup=QPushButton("Twitch API setup");self.twitch_setup.setObjectName("secondary");self.twitch_setup.clicked.connect(self.configure_twitch)
        self.start_button=QPushButton("Run clip hunt");self.start_button.clicked.connect(self.start_run)
        self.stop_button=QPushButton("Stop");self.stop_button.setObjectName("secondary");self.stop_button.clicked.connect(self.engine.stop)
        for button in (self.start_button,self.stop_button,self.twitch_setup): actions.addWidget(button)
        form.addLayout(actions)
        self.phase=label("Ready","eyebrow");form.addWidget(self.phase)
        hero.addWidget(controls,1);studio_layout.addLayout(hero)
        stats=QHBoxLayout();self.stats={};self.stat_labels={}
        for key,title,value in (("sources","RUN PROGRESS","0%"),("clips","SAVED CLIPS","0"),("queue","IN PRODUCTION","0"),("disk","FREE SPACE","—")):
            frame,box=card();n=label(value,"stat");caption=label(title,"muted");box.addWidget(n);box.addWidget(caption);stats.addWidget(frame,1);self.stats[key]=n;self.stat_labels[key]=caption
        studio_layout.addLayout(stats)
        results_panel,results_layout=card();self.hunt_results_panel=results_panel
        self.hunt_results_label=label("Ranked Twitch clips","section");results_layout.addWidget(self.hunt_results_label)
        self.hunt_results=QListWidget();self.hunt_results.setMinimumHeight(180)
        self.hunt_results.setAccessibleName("Ranked public Twitch clips")
        self.hunt_result_ids=()
        self.hunt_results.itemActivated.connect(self.open_hunt_result)
        results_layout.addWidget(self.hunt_results)
        results_layout.addWidget(label("Double-click a result to open its clip on Twitch.","muted"))
        studio_layout.addWidget(results_panel)
        studio_layout.addWidget(label("Video sources","section"))
        self.source_host=QWidget();self.sources=QGridLayout(self.source_host);self.sources.setContentsMargins(0,0,0,0)
        studio_layout.addWidget(self.source_host,1)
        studio_layout.addWidget(label("Editing and the YouTube queue can continue in the system tray.","muted"))
        library=QWidget();library_layout=QVBoxLayout(library);library_layout.setContentsMargins(0,15,0,0)
        library_header=QHBoxLayout();library_header.addWidget(label("Your finished clips","section"));library_header.addStretch()
        self.filter=QComboBox();self.filter.addItems(["All clips","Split-screen","Previous styles"]);self.filter.currentIndexChanged.connect(self.refresh_library)
        library_header.addWidget(self.filter)
        open_folder=QPushButton("Open output folder");open_folder.setObjectName("secondary");open_folder.clicked.connect(self.open_output)
        library_header.addWidget(open_folder);library_layout.addLayout(library_header)
        library_layout.addWidget(label("Double-click a clip to preview or discard it. Right-click for its folder, captions, or post text.","muted"))
        self.clip_list=QListWidget();self.clip_list.setViewMode(QListWidget.ViewMode.IconMode)
        self.clip_list.setResizeMode(QListWidget.ResizeMode.Adjust);self.clip_list.setMovement(QListWidget.Movement.Static)
        self.clip_list.setIconSize(QSize(155,240));self.clip_list.setGridSize(QSize(210,340));self.clip_list.setWordWrap(True)
        self.clip_list.itemDoubleClicked.connect(self.play_clip)
        self.clip_list.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu);self.clip_list.customContextMenuRequested.connect(self.clip_menu)
        library_layout.addWidget(self.clip_list,1);self.tabs.addTab(library,"Clips")
        self.youtube=YouTubeTab(self.preview_youtube_clip,self.discard_saved_clip,self);self.tabs.addTab(self.youtube,"YouTube")
        self.engine.publisher=self.youtube.queue
        activity=QWidget();activity_layout=QVBoxLayout(activity);activity_layout.setContentsMargins(0,15,0,0)
        activity_layout.addWidget(label("Studio activity","section"));self.activity=QPlainTextEdit();self.activity.setReadOnly(True)
        activity_layout.addWidget(self.activity,1)
        self.failed=QComboBox();self.failed.setAccessibleName("Failed clip jobs")
        retry=QPushButton("Retry selected clip");retry.clicked.connect(self.retry_selected)
        failed_row=QHBoxLayout();failed_row.addWidget(self.failed,1);failed_row.addWidget(retry);activity_layout.addLayout(failed_row)
        self.tabs.addTab(activity,"Activity")
        footer=QHBoxLayout();self.notice=label("Exports are saved in the output clips folder.","muted")
        self.notice.setToolTip(str(OUTPUT));footer.addWidget(self.notice,1)
        quit_button=QPushButton("Finish and quit");quit_button.setObjectName("secondary");quit_button.clicked.connect(self.request_quit)
        footer.addWidget(quit_button);outer.addLayout(footer)
        self.tray=QSystemTrayIcon(desktop_icon(),self);self.tray.setToolTip("Clipping Studio")
        menu=QMenu()
        for name,callback in (("Open Clipping",self.restore),("Stop current run",self.engine.stop),("Open output clips",self.open_output),("Finish edits and quit",self.request_quit)):
            action=menu.addAction(name);action.triggered.connect(callback)
        self.tray.setContextMenu(menu)
        self.tray.activated.connect(lambda reason:self.restore() if reason in (QSystemTrayIcon.ActivationReason.Trigger,QSystemTrayIcon.ActivationReason.DoubleClick) else None)
        if QSystemTrayIcon.isSystemTrayAvailable(): self.tray.show()
        server.newConnection.connect(self.new_connection)
        self.timer=QTimer(self);self.timer.timeout.connect(self.refresh);self.timer.start(1200)
        self.mode.currentIndexChanged.connect(self.update_input_mode)
        self.hunt_destination.currentIndexChanged.connect(self.update_input_mode)
        self.update_input_mode()
        self.refresh()
        if game: QTimer.singleShot(250,lambda:self.start_run(game=game))

    def restore(self):
        self.showNormal();self.raise_();self.activateWindow()

    def new_connection(self):
        socket=self.server.nextPendingConnection()
        if not socket: return
        def consume():
            try:
                message=json.loads(bytes(socket.readAll()))
                if message.get("action")=="quit": self.request_quit()
                else:
                    self.restore()
                    if message.get("connect_youtube"):
                        self.connect_youtube(message["connect_youtube"])
                    elif message.get("game") and not self.engine.state.snapshot()["running"]:
                        self.start_run(game=message["game"])
            except Exception: pass
            socket.disconnectFromServer();socket.deleteLater()
        socket.readyRead.connect(consume)
        if socket.bytesAvailable(): consume()

    def connect_youtube(self, filename):
        self.tabs.setCurrentWidget(self.youtube)
        self.youtube.begin_connection(Path(filename))

    def populate_accounts(self):
        from .clip_hunt import load_twitch_access
        menu = self.account_menu
        menu.clear()
        twitch = bool(load_twitch_access())
        youtube = self.youtube.queue.connection()
        idle = not self.engine.state.snapshot()["running"] and not self.quitting
        menu.addSection("Twitch · Clip Hunting")
        action = menu.addAction("Reconnect Twitch" if twitch else "Sign in with Twitch")
        action.triggered.connect(lambda: self.configure_twitch(direct=True))
        action.setEnabled(idle)
        if (DATA/"twitch-clips-access.json").exists():
            action = menu.addAction("Sign out of Twitch")
            action.triggered.connect(self.disconnect_twitch)
            action.setEnabled(idle)
        menu.addSection("YouTube · Publishing")
        if youtube:
            title = str(youtube.get("channel_title") or "Channel").replace("&","&&")
            menu.addAction(title).setEnabled(False)
        action = menu.addAction("Cancel YouTube sign-in" if self.youtube.operation=="connect"
                                else "Reconnect YouTube" if youtube else "Sign in with Google")
        action.setEnabled(idle and self.youtube.operation in (None,"connect") and self.youtube.queue.active is None)
        action.triggered.connect(self.sign_in_youtube)
        if self.youtube.queue.token_file.exists():
            action = menu.addAction("Sign out of YouTube")
            action.setEnabled(idle and not self.youtube.operation and self.youtube.queue.active is None)
            action.triggered.connect(self.sign_out_youtube)
        menu.addSeparator()
        local = menu.addAction("Edit a video locally")
        local.setEnabled(idle)
        local.triggered.connect(self.edit_locally)

    def edit_locally(self):
        self.tabs.setCurrentIndex(0)
        self.mode.setCurrentIndex(0)
        self.hunt_destination.setCurrentIndex(0)
        self.video_url.setFocus()

    def sign_in_youtube(self):
        self.tabs.setCurrentWidget(self.youtube)
        self.youtube.connect_channel()

    def sign_out_youtube(self):
        self.youtube.disconnect_channel()
        self.hunt_destination.setCurrentIndex(0)
        self.notice.setText(self.youtube.result)

    def disconnect_twitch(self):
        try:
            (DATA/"twitch-clips-access.json").unlink(missing_ok=True)
            self.notice.setText("Twitch credentials removed from this app. Environment settings still apply.")
        except OSError:
            self.error("Could not remove the Twitch connection. Check access to the data folder.")

    def configure_twitch(self, checked=False, *, direct=False):
        from .clip_hunt import load_twitch_access, save_twitch_access

        client, accepted=QInputDialog.getText(self,"Sign in with Twitch" if direct else "Twitch API setup",
            "Enter your Public app Client ID from dev.twitch.tv/console/apps.\nTwitch will ask you to authorize clip access in your browser." if direct else "Client ID from the Twitch Developer Console",
            text=load_twitch_access().get("client_id", "") or os.getenv("TWITCH_CLIPS_CLIENT_ID",""))
        if not accepted:
            return
        client = client.strip()
        if not client:
            self.error("Enter the Client ID from the Twitch Developer Console.")
            return
        options=["Connect with Twitch · Public desktop client", "Client Secret · find public clips",
                 "User Access Token · find clips and download where authorized"]
        access, accepted=(options[0], True) if direct else QInputDialog.getItem(self,"Twitch API setup","Choose how to connect",options,0,False)
        if not accepted:
            return
        if access == options[0]:
            dialog = TwitchLinkDialog(client, self)
            if dialog.exec():
                self.notice.setText(f"Twitch connected as {dialog.login}.")
                self.mode.setCurrentIndex(1)
                self.tabs.setCurrentIndex(0)
            return
        use_secret=access==options[1]
        credential, accepted=QInputDialog.getText(self,"Twitch API setup","Client Secret" if use_secret else "User Access Token",QLineEdit.EchoMode.Password)
        if accepted:
            try:
                save_twitch_access(client,credential,app_secret=use_secret)
                self.notice.setText("Twitch access saved securely for this Windows user.")
            except (OSError,ValueError) as exc:
                self.error(str(exc))

    def start_run(self,checked=False,game=None):
        try:
            if game:
                self.mode.setCurrentIndex(1)
                self.game.setText(game)
            video=self.mode.currentData()=="video"
            if video:
                url=parse_video_link(self.video_url.text())
            destination=self.hunt_destination.currentData()
            publish=None
            if destination!="local":
                connection=self.youtube.queue.connection()
                if not connection:
                    raise ValueError("Connect your YouTube account from the YouTube tab first.")
                kids=self.hunt_audience.currentData()
                if kids is None:
                    raise ValueError("Choose the YouTube audience for this run.")
                source_notice="the linked video" if video else "the Twitch clips selected for this run"
                answer=QMessageBox.question(self,"Publish results to YouTube",
                    f"Use {connection['channel_title']} and {self.hunt_destination.currentText().split(' · ')[-1]} visibility?\n\n"
                    "This starts the YouTube queue, including any previously approved clips on this channel. "
                    f"Successful edits use generated titles and source credit. Confirm you have permission to repost from {source_notice}.",
                    QMessageBox.StandardButton.Yes|QMessageBox.StandardButton.Cancel,QMessageBox.StandardButton.Cancel)
                if answer!=QMessageBox.StandardButton.Yes:
                    return
                publish={"channel":connection["channel_id"],"privacy":destination,"kids":kids}
            if video:
                self.engine.start_video(url,publish)
            else:
                self.engine.start_hunt(self.game.text(),publish,public_download=self.hunt_download.currentData()=="public")
            self.refresh()
        except Exception as exc: self.error(str(exc))

    def update_input_mode(self,*args):
        video=self.mode.currentData()=="video"
        self.video_label.setVisible(video);self.video_url.setVisible(video)
        for widget in (self.game_label,self.game,self.twitch_setup,self.hunt_download): widget.setVisible(not video)
        self.hunt_results_panel.setVisible(not video and bool(self.hunt_results.count()))
        self.hunt_audience.setVisible(self.hunt_destination.currentData()!="local")
        self.input_hint.setText("Cut a YouTube video into facecam-and-gameplay Shorts." if video else "Search the last 24 hours on Twitch and save 10 new clips, skipping repeats.")
        self.start_button.setText("Make video clips" if video else "Run clip hunt")

    def open_hunt_result(self, item):
        url=QUrl(item.data(Qt.ItemDataRole.UserRole))
        if url.scheme()=="https" and (url.host()=="twitch.tv" or url.host().endswith(".twitch.tv")):
            QDesktopServices.openUrl(url)

    def error(self,message):
        self.notice.setText(message)
        QMessageBox.warning(self,"Clipping",message)

    def open_output(self): QDesktopServices.openUrl(QUrl.fromLocalFile(str(OUTPUT)))

    def refresh_library(self,*args):
        self.clip_key=None
        self.refresh()

    def play_clip(self,item):
        clip=item.data(Qt.ItemDataRole.UserRole)
        if clip:
            dialog=ClipPlayer(clip,self,discard=self.discard_saved_clip);dialog.exec()

    def preview_youtube_clip(self,clip):
        path=clip["path"]
        ClipPlayer({"title":clip["title"],"file":str(path),"folder":str(path.parent)},
                   self,discard=self.discard_saved_clip).exec()

    def discard_saved_clip(self, folder, parent):
        try:
            discard_clip(self.youtube.queue, folder)
        except (ValueError, OSError, sqlite3.Error) as exc:
            QMessageBox.warning(parent, "Discard clip", str(exc))
            return False
        self.engine._load_clips()
        self.refresh_library()
        self.youtube.result = "Clip moved to the Recycle Bin."
        self.youtube.refresh()
        self.notice.setText(self.youtube.result)
        return True

    def clip_menu(self,position):
        item=self.clip_list.itemAt(position)
        if not item: return
        clip=item.data(Qt.ItemDataRole.UserRole);menu=QMenu(self)
        action=menu.addAction("Preview clip");action.triggered.connect(lambda:self.play_clip(item))
        for title,name in (("Open clip folder",None),("Open captions","captions.srt"),("Open post text","post.txt")):
            path=Path(clip["folder"])/(name or "")
            action=menu.addAction(title);action.triggered.connect(lambda _,p=path:QDesktopServices.openUrl(QUrl.fromLocalFile(str(p))))
        action=menu.addAction("Copy post text")
        action.triggered.connect(lambda:QApplication.clipboard().setText((Path(clip["folder"])/"post.txt").read_text("utf-8")))
        menu.exec(self.clip_list.mapToGlobal(position))

    def retry_selected(self):
        value=self.failed.currentData()
        if not value: return
        try: self.engine.retry(value)
        except Exception as exc: self.error(str(exc))

    def refresh(self):
        state=self.engine.status();self.current_state=state
        running=state["running"]
        linked=(DATA/"twitch-clips-access.json").is_file() or self.youtube.queue.token_file.is_file()
        self.accounts.setText("Accounts" if linked else "Sign in")
        self.accounts.setEnabled(not self.quitting)
        self.start_button.setEnabled(not running and not self.quitting)
        self.stop_button.setEnabled(running and not self.quitting)
        self.game.setEnabled(not running and not self.quitting)
        self.mode.setEnabled(not running and not self.quitting);self.video_url.setEnabled(not running and not self.quitting)
        self.hunt_destination.setEnabled(not running and not self.quitting);self.hunt_audience.setEnabled(not running and not self.quitting)
        self.hunt_download.setEnabled(not running and not self.quitting)
        self.twitch_setup.setEnabled(not running and not self.quitting)
        self.phase.setText("Finishing clips, then closing…" if self.quitting else state["phase"].capitalize())
        sources=state.get("sources",[])
        task=state.get("video_task") or {}
        self.stats["sources"].setText(f"{task.get('progress_percent',0):.0f}%")
        if not self.quitting and task.get("clips_target"):
            details = f"{task.get('clips_saved', 0)}/{task['clips_target']} saved"
            if task.get("clips_duplicate"):
                details += f" · {task['clips_duplicate']} repeats skipped"
            if task.get("clips_blocked"):
                details += f" · {task['clips_blocked']} Twitch downloads denied"
            self.phase.setText(f"{state['phase'].capitalize()} · {details}")
        elif task.get("phase") == "video complete":
            self.phase.setText(f"Video complete · {task.get('clips_saved', 0)} clips saved")
        hunt_results=state.get("hunt_results",[])
        result_ids=tuple(clip["id"] for clip in hunt_results)
        if result_ids!=self.hunt_result_ids:
            self.hunt_result_ids=result_ids
            self.hunt_results.clear()
            for clip in hunt_results:
                title=f"{clip['title']} · {clip['broadcaster_name']} · {clip['view_count']:,} views · {clip['views_per_hour']:,.0f}/hr"
                item=QListWidgetItem(title)
                item.setData(Qt.ItemDataRole.UserRole,clip["url"])
                self.hunt_results.addItem(item)
            self.hunt_results_label.setText(f"Ranked Twitch clips ({len(hunt_results)})")
            self.hunt_results_panel.setVisible(self.mode.currentData()=="hunt" and bool(hunt_results))
        self.stats["clips"].setText(str(len(state["clips"])));self.stats["queue"].setText(str(self.engine.jobs.unfinished_tasks))
        self.stats["disk"].setText(f"{state['free_gb']:.0f} GB")
        source_key=json.dumps([{k:c.get(k) for k in ("url","channel","phase","height","chat","audience_reason","error","metrics","clips_queued")} for c in sources],sort_keys=True)
        if source_key!=self.source_key:
            self.source_key=source_key
            while self.sources.count():
                item=self.sources.takeAt(0)
                if item.widget(): item.widget().deleteLater()
            for i,c in enumerate(sources):
                frame,box=card();box.addWidget(label(f"{c['platform'].upper()}  ·  {c.get('height','—')}p","eyebrow"))
                box.addWidget(label(c["channel"],"section"));box.addWidget(label(c.get("audience_reason",""),"muted"))
                box.addWidget(label(c.get("phase","").capitalize()+" · "+c.get("chat",""),"muted"))
                if state.get("input_mode")=="video":
                    box.addWidget(label(c.get("title",""),"muted"))
                    box.addWidget(label(f"{c.get('metrics',{}).get('progress_percent',0):.0f}% · local video processing","muted"))
                elif c.get("phase")=="watching":
                    metrics=c.get("metrics",{})
                    box.addWidget(label(metrics.get("detection_status","Buffering first video segments…"),"muted"))
                    box.addWidget(label(f"{metrics.get('buffer_seconds',0)}s buffered · {c.get('clips_queued',0)} clips queued","muted"))
                if c.get("error"): box.addWidget(label(c["error"][-160:],"muted"))
                self.sources.addWidget(frame,i//3,i%3)
            if not sources:
                frame,box=card();box.addWidget(label("No active video source","muted"));self.sources.addWidget(frame,0,0)
        clips=[c for c in state["clips"] if self.filter.currentIndex()==0 or (c.get("render_version")==3)==(self.filter.currentIndex()==1)]
        clip_key=tuple(c["folder"] for c in clips)
        if clip_key!=self.clip_key:
            self.clip_key=clip_key;self.clip_list.clear()
            for c in clips:
                tag="SPLIT-SCREEN" if c.get("render_version")==3 else "PREVIOUS STYLE"
                if c.get("status")=="needs_review": tag="CHECK AUDIO"
                text=f"{tag} · {round(c['duration'])}s\n{c['candidate']['channel']}\n{c['title'][:68]}"
                item=QListWidgetItem(QIcon(str(Path(c["folder"])/"cover.jpg")),text)
                preview = {key: c[key] for key in ("title", "file", "folder")}
                item.setData(Qt.ItemDataRole.UserRole,preview);item.setToolTip(c["title"]);self.clip_list.addItem(item)
            self.tabs.setTabText(1,f"Clips ({len(state['clips'])})")
        events="\n\n".join(time.strftime("%H:%M:%S",time.localtime(e["time"]))+"  "+e["message"] for e in state["events"][:55])
        if self.activity.toPlainText()!=events: self.activity.setPlainText(events or "Your studio is ready.")
        failed_key=tuple(j["id"] for j in state["failed_jobs"])
        if getattr(self,"failed_key",None)!=failed_key:
            self.failed_key=failed_key;self.failed.clear()
            for j in state["failed_jobs"]: self.failed.addItem(j["error"][-150:],j["id"])
        self.tray.setToolTip(f"Clipping · {state['phase']} · {self.engine.jobs.unfinished_tasks} edits")
        if time.monotonic()-self.last_snapshot>3:
            self.last_snapshot=time.monotonic()
            atomic_json(DATA/"desktop-status.json",{"interface":"native-qt","pid":os.getpid(),"time":time.time(),
                "window_visible":self.isVisible(),"quitting":self.quitting,"engine":state})
        if self.quitting and not running and self.engine.jobs.unfinished_tasks==0:
            self.timer.stop();self.tray.hide();self.server.close();self.app.quit()

    def request_quit(self):
        self.quitting=True;self.youtube.shutdown();self.engine.stop();self.restore();self.refresh()

    def closeEvent(self,event):
        if self.quitting:
            event.accept();return
        if self.tray.isVisible():
            event.ignore();self.hide()
            if not self.close_notice:
                self.close_notice=True
                self.tray.showMessage("Clipping is still running","Your current run and the YouTube queue continue in the system tray. Use Finish and quit to close completely.")
        else:
            event.ignore();self.request_quit()


def diagnose():
    setup()
    from .editor import Editor
    from .media import Source
    cfg=Config.load()
    data={"root":str(ROOT),"bundle":str(BUNDLE),"frozen":bool(getattr(sys,"frozen",False)),
          "ffmpeg":binary("ffmpeg"),"ffprobe":binary("ffprobe"),"qt":True,"model":False}
    import certifi,requests,traceback
    data["ca_path"]=certifi.where();data["ca_exists"]=Path(certifi.where()).is_file()
    try:
        response=requests.get("https://www.youtube.com",timeout=15)
        data["https_status"]=response.status_code
    except Exception:
        data["https_error"]=traceback.format_exc()
    try:
        Editor(cfg,State()).prepare()
        data["model"]=True;data["status"]="ready"
    except Exception as exc: data["error"]=str(exc);data["status"]="failed"
    atomic_json(DATA/"desktop-diagnostics.json",data)


def main():
    parser=argparse.ArgumentParser(description="Clipping Studio for Windows")
    parser.add_argument("--game");parser.add_argument("--quit",action="store_true")
    parser.add_argument("--connect-youtube", type=Path, metavar="CLIENT_JSON",
                        help="Open Google sign-in using a Desktop OAuth client file")
    args=parser.parse_args()
    if args.connect_youtube and (args.quit or args.game):
        parser.error("--connect-youtube cannot be combined with --quit or --game")
    client_file = str(args.connect_youtube.resolve()) if args.connect_youtube else None
    setup()
    if os.name=="nt":
        import ctypes
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("Clipping.Studio.Desktop")
    app=QApplication(sys.argv[:1]);app.setApplicationName("Clipping Studio");app.setOrganizationName("Clipping")
    app.setStyle("Fusion");app.setStyleSheet(STYLE);app.setWindowIcon(desktop_icon());app.setQuitOnLastWindowClosed(False)
    if send_message({"action":"quit" if args.quit else "show","game":args.game,"connect_youtube":client_file}): return
    if args.quit: return
    server=QLocalServer();QLocalServer.removeServer(pipe_name())
    server.setSocketOptions(QLocalServer.SocketOption.UserAccessOption)
    if not server.listen(pipe_name()):
        QMessageBox.warning(None,"Clipping","Another copy is opening. Please try again.");return
    window=MainWindow(app,Config.load(),server,args.game);window.show()
    if client_file:
        QTimer.singleShot(0, lambda: window.connect_youtube(client_file))
    app.exec()


if __name__=="__main__": main()
