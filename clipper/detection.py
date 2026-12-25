from __future__ import annotations

import collections
import os
import random
import socket
import ssl
import statistics
import threading
import time


class ChatReader:
    """Best-effort read-only IRC. Audio/motion detection continues if IRC fails."""
    def __init__(self, channel, state):
        self.channel = channel
        self.state = state
        self.messages = collections.deque()
        self.lock = threading.Lock()
        self.stop_event = threading.Event()
        self.socket = None
        self.thread = threading.Thread(target=self._run, daemon=True, name="chat-reader")

    def start(self):
        self.thread.start()

    def count(self, seconds=10):
        with self.lock:
            now = time.monotonic()
            while self.messages and self.messages[0] < now - 180:
                self.messages.popleft()
            return sum(t > now - seconds for t in self.messages)

    def _run(self):
        token = os.getenv("TWITCH_CHAT_TOKEN", "").removeprefix("oauth:")
        username = os.getenv("TWITCH_CHAT_USERNAME", "")
        nick = username if token and username else f"justinfan{random.randint(100000, 999999)}"
        while not self.stop_event.is_set():
            try:
                sock = ssl.create_default_context().wrap_socket(socket.create_connection(("irc.chat.twitch.tv", 6697), timeout=10), server_hostname="irc.chat.twitch.tv")
                self.socket = sock
                sock.settimeout(5)
                password = f"oauth:{token}" if token and username else "SCHMOOPIIE"
                sock.sendall(f"PASS {password}\r\nNICK {nick}\r\nJOIN #{self.channel}\r\n".encode())
                buffer = ""
                joined = False
                deadline = time.monotonic() + 20
                while not self.stop_event.is_set():
                    try:
                        data = sock.recv(65536)
                    except socket.timeout:
                        if not joined and time.monotonic() > deadline:
                            raise RuntimeError("Chat join timed out")
                        continue
                    if not data:
                        raise ConnectionError("Chat disconnected")
                    buffer += data.decode("utf-8", errors="replace")
                    while "\r\n" in buffer:
                        line, buffer = buffer.split("\r\n", 1)
                        if line.startswith("PING"):
                            sock.sendall((line.replace("PING", "PONG", 1) + "\r\n").encode())
                        if "Login authentication failed" in line or "Improperly formatted auth" in line:
                            raise RuntimeError("Anonymous chat unavailable; optional TWITCH_CHAT_TOKEN can enable authenticated reading")
                        if f" JOIN #{self.channel}" in line or " 366 " in line:
                            if not joined:
                                self.state.event("Twitch chat connected; chat spikes are enabled.")
                                self.state.update(chat="connected")
                                joined = True
                        if " PRIVMSG #" in line:
                            with self.lock:
                                self.messages.append(time.monotonic())
            except Exception as exc:
                if not self.stop_event.is_set():
                    self.state.update(chat="unavailable — audio/motion active")
                    self.state.event(f"Chat: {exc}", "warning")
            finally:
                if self.socket:
                    try: self.socket.close()
                    except OSError: pass
            self.stop_event.wait(60)

    def stop(self):
        self.stop_event.set()
        if self.socket:
            try: self.socket.close()
            except OSError: pass
        self.thread.join(timeout=3)


class Detector:
    def __init__(self, cfg):
        self.cfg = cfg
        self.history = collections.deque(maxlen=90)
        self.last_clip = -1e9
        self.best = None
        self.latest = None

    def measure(self, moment, features, chat):
        baseline = [x for x in self.history if x[0] > moment - 180]
        db = statistics.median(x[1]["rms_db"] for x in baseline) if baseline else features["rms_db"]
        motion = statistics.median(x[1]["motion"] for x in baseline) if baseline else features["motion"]
        chat_base = statistics.median(x[2] for x in baseline) if baseline else 0
        chat_spike = chat >= max(self.cfg.chat_minimum_messages, self.cfg.chat_spike_multiplier * max(1, chat_base))
        audio_delta = max(0, features["rms_db"] - db)
        motion_ratio = features["motion"] / max(.025, motion)
        score = min(4, audio_delta / 4) + min(3, max(0, motion_ratio - 1))
        if chat_spike:
            score += 4 + min(3, chat / max(1, chat_base) / 3)
        reason = "chat reaction" if chat_spike else "audio excitement + action" if audio_delta >= 5 and motion_ratio > 1.2 else "strongest recent action"
        item = {"moment": moment, "score": round(score, 2), "reason": reason, "features": features, "chat": chat}
        self.latest = item
        self.history.append((moment, features, chat))
        warmed = len(self.history) >= 5
        ready = moment - self.last_clip >= self.cfg.cooldown_seconds
        enough_before = moment >= self.cfg.pre_roll_seconds
        active = features["rms_db"] > -48 and features["motion"] > .012
        # Keep only meaningful variations with enough pre-roll, rather than an
        # arbitrary slice chosen just because a timer elapsed.
        if warmed and ready and enough_before and active and score >= self.cfg.minimum_best_moment_score:
            if self.best is None or item["score"] >= self.best["score"]:
                self.best = item
        spike = chat_spike or (audio_delta >= 9 and motion_ratio >= 1.6) or score >= self.cfg.minimum_highlight_score
        # Chat and audio/motion triggers are independent. Requiring the generic
        # score as well discarded genuine 2.5x chat spikes and 9 dB reactions.
        if warmed and ready and enough_before and spike and features["rms_db"] > -48 and (active or chat_spike):
            return self._take(item)
        if warmed and self.cfg.best_moment_interval_seconds > 0 and moment - max(0, self.last_clip) >= self.cfg.best_moment_interval_seconds and self.best:
            if self.best["moment"] > self.last_clip + self.cfg.cooldown_seconds:
                return self._take({**self.best, "reason": "best recent reaction"})
        return None

    def _take(self, item):
        self.last_clip = item["moment"]
        self.best = None
        return item
