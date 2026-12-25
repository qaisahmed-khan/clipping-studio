"""Build the small Windows launcher using only reviewed source files."""
from pathlib import Path
import hashlib
import os
import subprocess
import tempfile
import zipfile

ROOT = Path(__file__).resolve().parents[1]
FILES = ["desktop_entry.py", "requirements-lock.txt", "build_resources/default_settings.json",
         "windows/install.py", "assets/clipping.ico", "assets/clipping.png", "assets/Inter.ttf",
         "assets/Inter-OFL.txt", "assets/YuNet-LICENSE.txt", "assets/face_detection_yunet_2023mar.onnx"]
FILES += ["clipper/" + name + ".py" for name in (
    "__init__", "clip_hunt", "clip_library", "core", "desktop", "detection", "discovery", "editing",
    "editor", "engine", "links", "media", "split_edit", "video", "youtube_api", "youtube_publish", "youtube_tab")]


def build():
    compiler = Path(os.environ["SystemRoot"]) / "Microsoft.NET/Framework64/v4.0.30319/csc.exe"
    output = ROOT / "ClippingStudio.exe"
    with tempfile.TemporaryDirectory() as temp:
        payload = Path(temp) / "app.zip"
        with zipfile.ZipFile(payload, "w") as archive:
            for name in FILES:
                path = ROOT / name
                if path.resolve() != path:
                    raise ValueError("Do not bundle linked files")
                target = path.name if name.startswith(("windows/", "build_resources/")) else name
                data = path.read_bytes()
                if path.suffix in (".py", ".txt", ".json"):
                    data = data.replace(b"\r\n", b"\n")
                archive.writestr(zipfile.ZipInfo(target), data, compress_type=zipfile.ZIP_DEFLATED)
        subprocess.run([compiler, "/nologo", "/target:winexe", "/platform:x64", "/optimize+", "/debug-",
                        "/r:System.IO.Compression.dll", "/r:System.IO.Compression.FileSystem.dll",
                        "/r:System.Windows.Forms.dll", "/r:System.Drawing.dll", "/win32icon:assets/clipping.ico",
                        "/resource:" + str(payload) + ",app.zip", "/out:" + str(output), ROOT / "windows/Launcher.cs"],
                       cwd=ROOT, check=True)
    digest = hashlib.sha256(output.read_bytes()).hexdigest()
    (ROOT / "ClippingStudio.exe.sha256").write_text(digest + "  ClippingStudio.exe\n", encoding="ascii", newline="\n")
    print(output.name, digest)


if __name__ == "__main__":
    build()
