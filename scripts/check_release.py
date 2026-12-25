"""Check staged file names and common credential patterns without printing secrets."""
import hashlib
import io
import json
import re
import subprocess
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ALLOWED_BINARY = {
    "ClippingStudio.exe",
    "assets/Inter.ttf", "assets/clipping.ico", "assets/clipping.png",
    "assets/face_detection_yunet_2023mar.onnx", "docs/studio.png",
}
PRIVATE = {"data", "output clips", "app", "build", "dist", "analysis", ".venv", "__pycache__", "music"}
SECRETS = [
    rb"-----BEGIN (?:[A-Z]+ )?PRIVATE KEY-----",
    rb"(?:gh[pousr]_|github_pat_|AIza|GOCSPX-|ya29\.|sk-proj-)[\w.-]{16,}",
    rb"(?i)(?:access_token|refresh_token|client_secret|api_key|password)[\"']?\s*[:=]\s*[\"'][A-Za-z0-9._/-]{20,}",
    rb"(?i)(?:[A-Z]:[\\/]+Users[\\/]|[A-Z]:[\\/]+Clipping[\\/])",
    rb"\d{6,}-[\w-]+\.apps\.googleusercontent\.com",
]


def git(*args):
    return subprocess.check_output(["git", *args], cwd=ROOT)


def check_launcher(data):
    digest = hashlib.sha256(data).hexdigest()
    if git("show", ":ClippingStudio.exe.sha256").decode().split() != [digest, "ClippingStudio.exe"]:
        raise SystemExit("Incorrect launcher checksum")
    expected = {"install.py": "windows/install.py", "default_settings.json": "build_resources/default_settings.json"}
    for path in git("ls-files").decode().splitlines():
        if (path in {"desktop_entry.py", "requirements-lock.txt"}
                or path.startswith("assets/")
                or (path.startswith("clipper/") and path.endswith(".py") and path != "clipper/tools.py")):
            expected[path] = path
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        if sorted(archive.namelist()) != sorted(expected):
            raise SystemExit("Unexpected launcher contents")
        for item, path in expected.items():
            source = git("show", ":" + path)
            if archive.getinfo(item).file_size != len(source) or archive.read(item) != source:
                raise SystemExit("Rebuild the launcher to include changes to " + path)
    if any(re.search(pattern, data.replace(b"\\0", b"")) for pattern in SECRETS):
        raise SystemExit("Review Windows launcher strings for private data")
    print(f"Verified the launcher checksum and {len(expected)} embedded files against the Git index.")


def main():
    files = git("ls-files", "-s", "-z").split(b"\0")
    failures = []
    for row in filter(None, files):
        attrs, raw = row.split(b"\t", 1)
        name = raw.decode("utf8")
        parts = name.lower().split("/")
        if (attrs.split()[0] not in {b"100644", b"100755"} or PRIVATE.intersection(parts)
                or parts[-1].startswith(".env") or name.lower().endswith((".pem", ".key", ".sqlite3", ".log", ".zip"))
                or ("cookie" in parts[-1]) or (name.endswith(".json") and name != "build_resources/default_settings.json")):
            failures.append(name)
            continue
        data = git("cat-file", "blob", attrs.split()[1].decode("ascii"))
        if name == "ClippingStudio.exe":
            check_launcher(data)
        if name not in ALLOWED_BINARY:
            try:
                data.decode("utf8")
            except UnicodeDecodeError:
                failures.append(name)
            if b"\0" in data or len(data) > 500_000:
                failures.append(name)
        if any(re.search(pattern, data) for pattern in SECRETS):
            failures.append(name)
        if name == "build_resources/default_settings.json":
            settings = json.loads(data)
            if any(re.search("key|token|secret|password|credential", k, re.I) for k in settings):
                failures.append(name)
    if failures:
        raise SystemExit("Review these staged files before publishing: " + ", ".join(sorted(set(failures))))
    if len(files) < 2:
        raise SystemExit("No staged files to check")
    print(f"Checked {len(files)-1} tracked files for private paths, binaries and common credentials.")


if __name__ == "__main__":
    main()
