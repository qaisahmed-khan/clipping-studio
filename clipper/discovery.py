"""Game-only discovery across public directories. Provider failures remain visible."""
from __future__ import annotations

import concurrent.futures
import math
import os
import re
import time
from urllib.parse import quote, urlencode

import requests

from .core import DATA, Candidate, Config, State, atomic_json

PUBLIC_TWITCH_CLIENT = os.getenv("TWITCH_CLIENT_ID", "")
ALIASES = {
    "gta v": ("Grand Theft Auto V", ["gta v", "gta 5", "gtav", "gta5", "grand theft auto v", "fivem", "gta rp"]),
    "gta 5": ("Grand Theft Auto V", ["gta v", "gta 5", "gtav", "gta5", "grand theft auto v", "fivem", "gta rp"]),
    "grand theft auto v": ("Grand Theft Auto V", ["gta v", "gta 5", "gtav", "gta5", "grand theft auto v", "fivem", "gta rp"]),
    "cs2": ("Counter-Strike", ["cs2", "counter strike", "counter-strike"]),
    "warzone": ("Call of Duty: Warzone", ["warzone"]),
    "lol": ("League of Legends", ["league of legends", "lol"]),
}
_GTA_VI = ("Grand Theft Auto VI", ["gta vi", "gta 6", "gtavi", "gta6", "grand theft auto vi", "grand theft auto 6"])
for _alias in _GTA_VI[1]:
    ALIASES[_alias] = _GTA_VI
HEADERS = {"User-Agent": "Mozilla/5.0", "Accept": "application/json"}


def normalize(game):
    return ALIASES.get(game.lower().strip(), (game.strip(), [game.lower().strip()]))


def relevant(text, game):
    _, aliases = normalize(game)
    return any(re.search(r"(?<!\w)" + re.escape(a) + r"(?!\w)", text.lower()) for a in aliases)


def twitch(game, cfg):
    canonical, _ = normalize(game)
    client = os.getenv("TWITCH_CLIENT_ID")
    secret = os.getenv("TWITCH_CLIENT_SECRET")
    if client and secret:
        token = requests.post("https://id.twitch.tv/oauth2/token", data={"client_id": client,
                              "client_secret": secret, "grant_type": "client_credentials"}, timeout=20)
        token.raise_for_status()
        headers = {"Client-ID": client, "Authorization": "Bearer " + token.json()["access_token"]}
        r = requests.get("https://api.twitch.tv/helix/games", params={"name": canonical}, headers=headers, timeout=20)
        r.raise_for_status()
        games = r.json()["data"]
        if not games:
            r = requests.get("https://api.twitch.tv/helix/search/categories", params={"query": canonical, "first": 5}, headers=headers, timeout=20)
            r.raise_for_status()
            games = r.json()["data"]
        if not games:
            return []
        exact = next((g for g in games if g["name"].lower() == canonical.lower()), games[0])
        r = requests.get("https://api.twitch.tv/helix/streams", params={"game_id": exact["id"], "first": 25}, headers=headers, timeout=20)
        r.raise_for_status()
        return [Candidate("twitch", "https://twitch.tv/" + x["user_login"], x["user_name"], x["title"],
                          x["game_name"], x["viewer_count"], x.get("language", "")) for x in r.json()["data"]]
    if not PUBLIC_TWITCH_CLIENT:
        raise RuntimeError("Set your Twitch Client ID for live directory discovery.")
    query = '''query($name: String!) { game(name: $name) { id name
      streams(first: 25, options: {sort: VIEWER_COUNT}) { edges { node {
      id viewersCount title broadcaster { login displayName language followers { totalCount } roles { isPartner } } game { name }
      } } } } }'''
    r = requests.post("https://gql.twitch.tv/gql", json={"query": query, "variables": {"name": canonical}},
                      headers={**HEADERS, "Client-ID": PUBLIC_TWITCH_CLIENT}, timeout=25)
    r.raise_for_status()
    data = r.json()
    if data.get("errors"):
        raise RuntimeError("Public Twitch directory: " + str(data["errors"][0].get("message")))
    item = data.get("data", {}).get("game")
    if not item:
        return []
    results = []
    for edge in item["streams"]["edges"]:
        x = edge["node"]
        u = x["broadcaster"]
        results.append(Candidate("twitch", "https://twitch.tv/" + u["login"], u["displayName"],
                                 x["title"], item["name"], int(x.get("viewersCount") or 0), u.get("language") or "",
                                 followers=int((u.get("followers") or {}).get("totalCount") or 0),
                                 verified=bool((u.get("roles") or {}).get("isPartner")), creator_id=u["login"]))
    return results


class QuietLogger:
    def debug(self, msg): pass
    def warning(self, msg): pass
    def error(self, msg): pass


def youtube(game, cfg):
    from yt_dlp import YoutubeDL
    canonical, aliases = normalize(game)
    key = os.getenv("YOUTUBE_API_KEY")
    if key:
        r = requests.get("https://www.googleapis.com/youtube/v3/search", headers={"X-Goog-Api-Key":key}, allow_redirects=False, params={"part": "snippet",
            "q": canonical, "type": "video", "eventType": "live", "order": "viewCount", "maxResults": 12}, timeout=20)
        r.raise_for_status()
        ids = [x["id"]["videoId"] for x in r.json().get("items", [])]
        if not ids:
            return []
        r = requests.get("https://www.googleapis.com/youtube/v3/videos", headers={"X-Goog-Api-Key":key}, allow_redirects=False, params={"part": "snippet,liveStreamingDetails",
                         "id": ",".join(ids)}, timeout=20)
        r.raise_for_status()
        return [Candidate("youtube", "https://youtube.com/watch?v=" + x["id"], x["snippet"]["channelTitle"],
                          x["snippet"]["title"], canonical, int(x.get("liveStreamingDetails", {}).get("concurrentViewers", 0)),
                          x["snippet"].get("defaultAudioLanguage", "")) for x in r.json().get("items", [])
                if relevant(x["snippet"]["title"] + " " + x["snippet"].get("description", ""), game)]
    query = aliases[0] + " live"
    url = "https://www.youtube.com/results?" + urlencode({"search_query": query, "sp": "EgJAAQ=="})
    with YoutubeDL({"extract_flat": True, "quiet": True, "logger": QuietLogger(), "socket_timeout": 15,
                    "retries": 1, "extractor_retries": 1, "playlistend": 15}) as ydl:
        info = ydl.extract_info(url, download=False) or {}
    results = []
    for x in info.get("entries", []):
        if not x or not (x.get("is_live") or x.get("live_status") == "is_live"):
            continue
        if not relevant(x.get("title", "") + " " + str(x.get("description", "")), game):
            continue
        results.append(Candidate("youtube", x.get("url") or "https://youtube.com/watch?v=" + x["id"],
                                 x.get("channel") or x.get("uploader") or "YouTube", x.get("title", ""), canonical,
                                 int(x.get("concurrent_view_count") or 0), x.get("language") or "",
                                 followers=int(x.get("channel_follower_count") or 0), verified=bool(x.get("channel_is_verified")),
                                 creator_id=x.get("channel_id") or x.get("channel_url") or x.get("channel") or ""))
    # Public channel metadata, cached per creator, supplies subscriber counts without an API key.
    cache_path = DATA / "audiences.json"
    try:
        import json
        cache = json.loads(cache_path.read_text("utf-8"))
    except (OSError, ValueError):
        cache = {}
    def enrich(c):
        key = c.creator_id
        cached = cache.get(key, {})
        if cached.get("expires", 0) > time.time():
            c.followers = int(cached.get("followers", 0))
            c.verified = bool(cached.get("verified", c.verified))
            return c
        if key:
            channel_url = key if key.startswith("https://") else "https://www.youtube.com/channel/" + key
            try:
                with YoutubeDL({"extract_flat": True, "playlist_items": "0", "quiet": True,
                                "logger": QuietLogger(), "socket_timeout": 10, "retries": 0, "extractor_retries": 0}) as ydl:
                    profile = ydl.extract_info(channel_url, download=False) or {}
                c.followers = int(profile.get("channel_follower_count") or c.followers)
                c.verified = bool(profile.get("channel_is_verified") or c.verified)
                cache[key] = {"followers": c.followers, "verified": c.verified, "expires": time.time()+21600}
            except Exception:
                pass
        return c
    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
        results = list(pool.map(enrich, results[:12]))
    atomic_json(cache_path, cache)
    return results


def discover(game: str, cfg: Config, state: State):
    found = []
    providers = {"twitch": twitch, "youtube": youtube}
    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
        pending = {pool.submit(providers[p], game, cfg): p for p in cfg.platforms if p in providers}
        for future in concurrent.futures.as_completed(pending):
            name = pending[future]
            try:
                items = future.result()
                found.extend(items)
                state.event(f"{name.title()}: found {len(items)} live streams for {game}.")
            except Exception as exc:
                state.event(f"{name.title()} discovery unavailable: {exc}", "warning")
    unique = {x.url: x for x in found}
    for item in unique.values():
        rank_creator(item, cfg)
    ranked = sorted((x for x in unique.values() if eligible_creator(x, cfg)), key=lambda x: x.score, reverse=True)
    rejected = len(unique)-len(ranked)
    if rejected:
        state.event(f"Excluded {rejected} smaller or unverified-audience channels; established-creators filter is active.")
    state.update(candidates=[x.public() for x in ranked])
    return ranked


def eligible_creator(item, cfg):
    if item.platform not in ("twitch", "youtube"):
        return False
    return not cfg.famous_only or item.followers >= cfg.minimum_followers or item.viewers >= cfg.minimum_live_viewers


def rank_creator(item, cfg):
    item.score = round(math.log10(max(1, item.followers)+1)*18 + math.log10(max(1, item.viewers)+1)*8 +
                       (6 if item.language.lower().split("-")[0] == cfg.preferred_language else 0) + (4 if item.verified else 0), 2)
    item.audience_reason = (f"{item.followers:,} followers/subscribers" if item.followers else "public follower total unavailable") + f" · {item.viewers:,} live viewers"
    return item.score


def select_creators(candidates, count):
    """Distinct creators, with both enabled platforms represented when eligible."""
    ranked = sorted(candidates, key=lambda x:x.score, reverse=True)
    picked, identities = [], set()
    def take(c):
        identity = re.sub(r"[^a-z0-9]", "", c.channel.lower())
        if identity not in identities and len(picked) < count:
            picked.append(c)
            identities.add(identity)
    for platform in ("twitch", "youtube"):
        first = next((c for c in ranked if c.platform == platform), None)
        if first and count > 1:
            take(first)
    for candidate in ranked:
        take(candidate)
    return sorted(picked, key=lambda x:x.score, reverse=True)
