"""Strict platform/link validation for optional user-selected live sources."""
import re
from urllib.parse import parse_qs,urlparse,urlunparse

from .core import Candidate


def parse_video_link(text):
    raw=str(text).strip()
    if not raw or len(raw.splitlines())!=1:
        raise ValueError("Paste one YouTube video link")
    if "://" not in raw: raw="https://"+raw
    parsed=urlparse(raw)
    host=(parsed.hostname or '').lower()
    if parsed.scheme not in ('http','https') or parsed.username or parsed.password or parsed.port not in (None,80,443):
        raise ValueError("Use a normal YouTube video link")
    if host not in ('youtube.com','www.youtube.com','m.youtube.com','youtu.be','www.youtu.be'):
        raise ValueError("Video mode supports YouTube links")
    parts=[p for p in parsed.path.split('/') if p]
    video=None
    if host.endswith('youtu.be') and len(parts)==1: video=parts[0]
    elif parts==['watch']: video=parse_qs(parsed.query).get('v',[None])[0]
    elif len(parts)==2 and parts[0] in ('shorts','live','embed'): video=parts[1]
    if not video or not re.fullmatch(r'[A-Za-z0-9_-]{11}',video):
        raise ValueError("Paste a video watch, Shorts, or youtu.be link, rather than a channel or playlist")
    return 'https://www.youtube.com/watch?v='+video


def parse_stream_links(text,game="Live"):
    values=text.splitlines() if isinstance(text,str) else list(text or [])
    result=[]
    seen=set()
    for raw in values:
        raw=str(raw).strip()
        if not raw:
            continue
        if "://" not in raw:
            raw="https://"+raw
        parsed=urlparse(raw)
        host=(parsed.hostname or "").lower()
        if parsed.scheme not in ("https","http") or parsed.username or parsed.password or parsed.port not in (None,80,443):
            raise ValueError("Use a normal HTTPS YouTube or Twitch livestream link")
        parts=[p for p in parsed.path.split("/") if p]
        if host in ("twitch.tv","www.twitch.tv","m.twitch.tv"):
            if len(parts)!=1 or not re.fullmatch(r"[A-Za-z0-9_]{1,30}",parts[0]) or parts[0].lower() in ("videos","directory","downloads","settings","search","clips"):
                raise ValueError("Twitch links must point to a live channel, such as https://twitch.tv/channel")
            channel=parts[0].lower()
            url="https://www.twitch.tv/"+channel
            platform="twitch"
        elif host in ("youtube.com","www.youtube.com","m.youtube.com","youtu.be","www.youtu.be"):
            video=None
            if host.endswith("youtu.be") and len(parts)==1:
                video=parts[0]
            elif parts==["watch"]:
                video=parse_qs(parsed.query).get("v",[None])[0]
            elif len(parts)==2 and parts[0]=="live":
                video=parts[1]
            elif len(parts)==2 and parts[0].startswith("@") and parts[1]=="live":
                url="https://www.youtube.com/"+"/".join(parts)
                channel=parts[0]
            elif len(parts)==3 and parts[0]=="channel" and parts[2]=="live":
                url="https://www.youtube.com/"+"/".join(parts)
                channel=parts[1]
            else:
                raise ValueError("Paste a YouTube watch, /live/, or channel /live link")
            if video is not None:
                if not re.fullmatch(r"[A-Za-z0-9_-]{11}",video):
                    raise ValueError("That YouTube video identifier is invalid")
                url="https://www.youtube.com/watch?v="+video
                channel="YouTube "+video
            platform="youtube"
        else:
            raise ValueError("Only YouTube and Twitch links are supported")
        if url in seen:
            continue
        seen.add(url)
        result.append(Candidate(platform,url,channel,"Stream added by you",game or "Live",manual=True,
                                creator_id=url,audience_reason="Specific stream · added by you"))
    if len(result)>6:
        raise ValueError("Add at most six livestream links at once")
    return result
