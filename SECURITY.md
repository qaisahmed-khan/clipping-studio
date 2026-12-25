# Security and privacy

Use the application from a local folder that only trusted Windows users can modify. It runs FFmpeg and reads model and job files from disk. Keep Windows, Python and FFmpeg updated. Do not copy another user's data folder, queue database or OAuth JSON into your installation.

## What leaves the computer

Media retrieval contacts Twitch, YouTube and their delivery services. Setup retrieves Python packages and model files. Sign-in opens the provider in your browser. Google uses a temporary loopback callback with state validation and PKCE. Twitch uses a device code. Clipping Studio processes speech and video locally. Selecting a YouTube destination and confirming a publishing run authorizes automatic uploads for that run.

## Private files

Windows DPAPI protects saved Twitch and Google credentials for the current Windows user. It does not protect against software already running as that user. The original Google client JSON remains wherever you saved it. Prefer the browser sign-in flow. If you supply environment credentials, they take precedence for Twitch discovery and must be cleared separately.

The local database, upload session URLs, titles, media, transcripts, logs and job history are not encrypted by the app. Never publish `data/`, `output clips/`, local settings, browser cookies, credentials, personal media or a working copy of the runtime. Use a fresh checkout for redistribution.

## Disconnect and respond

Use **Accounts** to remove a saved connection. Signing out of YouTube pauses the local queue. Sign-out does not cancel remote schedules or revoke provider access. To withdraw grants, use [Google connections](https://myaccount.google.com/connections) or [Twitch connections](https://www.twitch.tv/settings/connections). If you exposed a secret, revoke or rotate it at its provider before cleaning up Git history.

Report suspected security problems privately to the repository owner using GitHub private vulnerability reporting if enabled. Do not include real tokens, signed URLs, raw databases or unredacted logs in public issues.
