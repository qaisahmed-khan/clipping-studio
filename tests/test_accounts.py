import json
import secrets
import threading
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

from clipper import clip_hunt, engine, youtube_api as api, youtube_publish as publish
from clipper.clip_library import saved_clips


def test_sign_in_menu_and_local_sign_out(tmp_path, monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication, QInputDialog
    from PySide6.QtNetwork import QLocalServer
    from clipper import desktop, youtube_tab

    app = QApplication.instance() or QApplication([])
    data = tmp_path / "data"
    output = tmp_path / "output"
    (data / "jobs").mkdir(parents=True)
    output.mkdir()
    for module in (desktop, engine, clip_hunt):
        monkeypatch.setattr(module, "DATA", data)
    monkeypatch.setattr(engine, "OUTPUT", output)
    monkeypatch.setattr(engine, "setup", lambda: None)
    queue = publish.PublishingQueue(data, output)
    monkeypatch.setattr(queue, "start", lambda: None)
    monkeypatch.setattr(youtube_tab, "PublishingQueue", lambda: queue)
    monkeypatch.setattr(desktop.QSystemTrayIcon, "isSystemTrayAvailable", lambda: False)
    window = desktop.MainWindow(app, desktop.Config(), QLocalServer())
    def actions():
        window.populate_accounts()
        return {action.text(): action for action in window.account_menu.actions()}
    try:
        assert window.accounts.text() == "Sign in"
        assert window.hunt_destination.currentData() == "local"
        assert window.mode.currentData() == "video"
        calls = []
        monkeypatch.setattr(window.youtube, "connect_channel", lambda: calls.append("google"))
        monkeypatch.setattr(QInputDialog, "getText", lambda *a, **k: ("example", True))
        class FakeDialog:
            login = "tester"
            def __init__(self, client, parent):
                calls.append(client)
            def exec(self):
                return True
        monkeypatch.setattr(desktop, "TwitchLinkDialog", FakeDialog)
        actions()["Sign in with Google"].trigger()
        actions()["Sign in with Twitch"].trigger()
        assert calls == ["google", "example"]
        window.hunt_destination.setCurrentIndex(1)
        actions()["Edit a video locally"].trigger()
        assert window.mode.currentData() == "video"
        assert window.hunt_destination.currentData() == "local"
        sample = secrets.token_urlsafe(24)
        clip_hunt.save_twitch_access("test-client", sample)
        queue.set_connection({"channel_id": "test", "channel_title": "Test", "refresh_token": sample})
        queue.configure(enabled=True)
        for path in (queue.token_file, data / "twitch-clips-access.json"):
            assert sample not in path.read_text("utf8")
        assert clip_hunt.load_twitch_access()["access_token"] == sample
        window.refresh()
        assert window.accounts.text() == "Accounts"
        actions()["Sign out of YouTube"].trigger()
        actions()["Sign out of Twitch"].trigger()
        assert not queue.connection() and not queue.report()["enabled"]
        assert not clip_hunt.load_twitch_access()
        assert not queue.token_file.exists() and not (data / "twitch-clips-access.json").exists()
    finally:
        window.timer.stop()
        window.youtube.timer.stop()
        window.youtube.shutdown()
        window.hide()
        app.processEvents()


def test_google_oauth_uses_loopback_state_and_pkce(tmp_path, monkeypatch):
    import requests
    client = tmp_path / "desktop.json"
    client.write_text(json.dumps({"installed": {"client_id": "test", "client_secret": "fixture"}}))
    callbacks = []
    def browser(url):
        assert urlsplit(url).hostname == "accounts.google.com"
        params = parse_qs(urlsplit(url).query)
        assert params["code_challenge_method"] == ["S256"]
        redirect = params["redirect_uri"][0]
        assert urlsplit(redirect).hostname == "127.0.0.1"
        def finish():
            with requests.Session() as session:
                session.trust_env = False
                for state in ("wrong", params["state"][0]):
                    callbacks.append(session.get(redirect, params={"state":state, "code":"fixture"},
                                                 timeout=5).status_code)
        worker = threading.Thread(target=finish, daemon=True)
        worker.start()
        callbacks.append(worker)
    def token(client, **values):
        assert values["code_verifier"] and values["code"] == "fixture"
        return {"refresh_token":"fake-refresh","access_token":"fake-access"}
    class Response:
        status_code = 200
        def json(self):
            return {"items":[{"id":"test","snippet":{"title":"Test channel"}}]}
    monkeypatch.setattr(api, "token_request", token)
    monkeypatch.setattr(api, "request", lambda *a, **k: Response())
    account = api.authorize(client, browser, threading.Event())
    callbacks[0].join(6)
    assert callbacks[1:] == [400, 200]
    assert account["channel_title"] == "Test channel"
    assert "access_token" not in account


def test_job_and_clip_paths_are_derived_from_the_library(tmp_path, monkeypatch):
    monkeypatch.setattr(engine, "DATA", tmp_path)
    folder = tmp_path / "jobs" / "sample"
    folder.mkdir(parents=True)
    receipt = folder / "job.json"
    receipt.write_text(json.dumps({"id":"sample","work":str(tmp_path)}))
    studio = engine.Engine.__new__(engine.Engine)
    assert Path(studio.read_job(receipt)["work"]) == folder
    with pytest.raises(ValueError):
        studio.read_job(tmp_path / "other" / "job.json")
    (folder / "clip.mp4").write_bytes(b"fixture")
    (folder / "metadata.json").write_text(json.dumps({"status":"ready","file":"outside","folder":"elsewhere"}))
    clip = saved_clips(folder.parent)["sample"]
    assert Path(clip["file"]) == folder / "clip.mp4"
    assert Path(clip["folder"]) == folder
