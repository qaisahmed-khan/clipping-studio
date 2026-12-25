# Clipping Studio

**[Download ClippingStudio.exe for Windows x64](https://github.com/qaisahmed-khan/clipping-studio/raw/refs/heads/main/ClippingStudio.exe)** · [SHA-256 checksum](ClippingStudio.exe.sha256)

Turn gaming videos and recent Twitch clips into captioned **1080 × 1920 Shorts** on a Windows PC. Clipping Studio looks for a stable facecam, puts it above gameplay and times the captions to the finished edit. Speech recognition and face detection run locally.

**Start without an account.** Paste a YouTube video in **Video** mode and leave **Save locally** selected. Sign in to Twitch for discovery or connect a YouTube channel if you want to publish.

![Clipping Studio desktop, showing Video mode and the Sign in menu](docs/studio.png)

## What it does

| Mode | Input | Result |
|---|---|---|
| Video | One accessible YouTube video, Short or completed broadcast | Scans audio and motion, selects distinct moments and edits suitable shots |
| Clip Hunting | A Twitch game category and your own Twitch connection | Ranks clips from the last 24 hours by views per hour, skips repeats and aims for 10 new edits |
| YouTube | Finished exports and a connected channel | Lets you review, queue and schedule uploads |

The desktop interface processes recorded material. A hunt can wait for new clips when it runs out of suitable results. Use **Stop** to end it. The editor skips footage without a stable facecam or usable audio. Smaller crops can be upscaled. Review captions and camera framing before posting.

## Run on Windows

Download **ClippingStudio.exe** and double-click it on Windows 10 or 11 (64-bit, Intel or AMD). The first launch downloads about 1 GB of dependencies, checks their hashes and opens the desktop app. Keep the executable and double-click it again for subsequent launches. No separate Python or FFmpeg setup is needed.

The launcher is unsigned. If Windows blocks it, use the source instructions below and leave your security settings enabled. To verify the download, run `Get-FileHash .\ClippingStudio.exe -Algorithm SHA256` in PowerShell and compare the result with the checksum above.

The launcher stores the app, settings and clips under `%LOCALAPPDATA%\ClippingStudio`. Paste `%LOCALAPPDATA%\ClippingStudio\output clips` in File Explorer to find exports. The launcher uses its own settings and accounts, separate from a source checkout.

### Run from source

1. Install 64-bit [Python 3.12](https://www.python.org/downloads/windows/) and a [Windows FFmpeg build](https://ffmpeg.org/download.html) with FFprobe, libx264 and libass. Put both executables on PATH or in a local `tools` folder.
2. Clone or extract this project into a writable folder. Open **Setup Clipper.cmd**. Setup creates a virtual environment, checks pinned Python wheel hashes and downloads the small multilingual Whisper model on first use.
3. Open **Start Clipper.cmd**. In **Video**, paste one YouTube link and click **Make video clips**. Use **Clips** to preview results and **Activity** to diagnose skipped footage.

Closing the window keeps the app running in the system tray when available. Choose **Finish and quit** to stop. Keep the PC awake during processing. Network access is needed for downloads, account connections and uploads. Local inference needs no paid AI API key.

## Connect your own accounts

Open **Sign in** at the top right. Once a connection is saved, the button reads **Accounts**. Each installation uses its own developer credentials. No shared developer account or authentication server is included.

- **Twitch** — Register a Public application in the [Twitch developer console](https://dev.twitch.tv/console/apps). Select **Sign in with Twitch**, enter its Client ID and complete authorization on Twitch. The device flow requests clip permissions for broadcaster and editor downloads. The public clip downloader uses yt-dlp. Use clips you have permission to download and repost.
- **Google** — In your own [Google Cloud project](https://console.cloud.google.com/), enable YouTube Data API v3, configure consent and create a Desktop app OAuth client. Keep its JSON outside the checkout. Select **Sign in with Google**, choose the JSON, then select your channel in the browser. The app requests YouTube read-only and upload access. Quotas and account restrictions apply.

Signing in leaves publishing paused. To upload, choose a YouTube destination and confirm the run, or review individual clips in **YouTube** and start the queue. An approved publishing run can also resume previously queued items for that channel. Use **Accounts** to sign out locally. Already scheduled YouTube releases remain scheduled.

## Files and privacy

Each export has a folder in `output clips/` with the MP4, cover, SRT, post text, edit plan and metadata. The library moves older eligible exports to the Windows Recycle Bin in batches of 100 when it reaches 1,000 clips. Keep separate copies of exports you want to retain.

Local settings, source downloads, logs, clip history, tokens and the publishing database are private runtime files. Keep them out of Git. Read [Security and privacy](SECURITY.md) for storage details and [third-party notices](THIRD_PARTY.md) for asset credits.

## Development

To rebuild the Windows launcher, run `py -3.12 windows\build.py` from the repository root on Windows with the .NET Framework 4.8 compiler. This also regenerates the checksum. The launcher embeds only the files listed in [build.py](windows/build.py). Review [Launcher.cs](windows/Launcher.cs) and [install.py](windows/install.py) for the first-run downloads. Run `ClippingStudio.exe --check` in a separate writable folder to test installation under `installer-test` without opening the desktop.

Run these commands from PowerShell after setup.

```powershell
.\.venv\Scripts\python.exe -m pip install --require-hashes --only-binary=:all: -r requirements-test.txt
.\.venv\Scripts\python.exe -m pytest -q
.\.venv\Scripts\python.exe scripts/check_release.py
```

The Windows tests use temporary workspaces and simulated account responses. They do not require personal credentials or post to a channel. The release check scans tracked files, so run it in a Git checkout after staging changes.
