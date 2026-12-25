"""Install verified media tools and model files in this version's private directory."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import hashlib
import shutil
import subprocess
import sys
import time
import urllib.request
import zipfile

ROOT = Path(__file__).resolve().parent
CACHE = ROOT.parent / "downloads"
MODEL = "https://huggingface.co/Systran/faster-whisper-small/resolve/536b0662742c02347bc0e980a01041f333bce120/"
MODEL_CHECKSUMS = """
b55496ac7940a7ae47d2c01eab40edfd8701feec1229d9cce3b40014383fb828  config.json
3e305921506d8872816023e4c273e75d2419fb89b24da97b4fe7bce14170d671  model.bin
fb7b63191e9bb045082c79fd742a3106a12c99513ab30df4a0d47fa6cb6fd0ab  tokenizer.json
34ce3fe1c5041027b3f8d42912270993f986dbc4bb34cf27f951e34a1e453913  vocabulary.txt
"""


def valid(path, digest):
    if not path.is_file():
        return False
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest() == digest


def fetch(url, path, digest):
    if valid(path, digest):
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_suffix(path.suffix + ".part")
    for attempt in range(3):
        try:
            with urllib.request.urlopen(url, timeout=120) as source, partial.open("wb") as target:
                shutil.copyfileobj(source, target, 1024 * 1024)
            if not valid(partial, digest):
                raise ValueError("Checksum mismatch for " + path.name)
            partial.replace(path)
            return
        except OSError:
            if attempt == 2:
                raise RuntimeError("Download failed for " + path.name + ". Check your connection and retry.") from None
            time.sleep(2 ** attempt)


def media_tools():
    archive = CACHE / "ffmpeg.zip"
    fetch("https://github.com/GyanD/codexffmpeg/releases/download/9.1/ffmpeg-9.1-essentials_build.zip",
          archive, "b9bbbb3acece000cbeec994f856649354e52c773807841e78908374b24d658fd")
    tools = ROOT / "tools"
    tools.mkdir(exist_ok=True)
    with zipfile.ZipFile(archive) as package:
        for name in ("ffmpeg.exe", "ffprobe.exe"):
            with package.open("ffmpeg-9.1-essentials_build/bin/" + name) as src, (tools / name).open("wb") as dst:
                shutil.copyfileobj(src, dst)
            subprocess.run([tools / name, "-version"], stdout=subprocess.DEVNULL, check=True)


def caption_model():
    for line in MODEL_CHECKSUMS.strip().splitlines():
        digest, name = line.split()
        fetch(MODEL + name, ROOT / "bundled_models" / "small" / name, digest)


def packages():
    subprocess.run([sys.executable, "-I", "-m", "pip", "--isolated", "--disable-pip-version-check",
                    "install", "--quiet", "--no-warn-script-location", "--only-binary=:all:", "--require-hashes",
                    "--timeout", "120", "-r", ROOT / "requirements-lock.txt"], check=True)
    subprocess.run([sys.executable, "-I", "-m", "pip", "check"], check=True)


if __name__ == "__main__":
    print("Installing libraries, video tools and speech model...", flush=True)
    with ThreadPoolExecutor(3) as pool:
        work = [pool.submit(step) for step in (packages, media_tools, caption_model)]
        for job in work:
            job.result()
    sys.path.insert(0, str(ROOT))
    from clipper.core import Config, State
    from clipper.editor import Editor
    from clipper.split_edit import face_model
    from clipper.desktop import MainWindow
    from PySide6.QtMultimedia import QMediaPlayer
    import yt_dlp
    import streamlink

    face_model()
    Editor(Config(), State()).prepare()
    print("Installation verified.", flush=True)
