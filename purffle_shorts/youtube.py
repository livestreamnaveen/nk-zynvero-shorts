"""YouTube Data API v3: OAuth (token.json), resumable uploads with retries, scheduled publishing,
AI-content disclosure, playlists and quota awareness."""

from __future__ import annotations

import logging
import os
import pickle
import random
import threading
import time
from datetime import datetime, timedelta, timezone
from datetime import time as dtime
from pathlib import Path

from .config import Settings

log = logging.getLogger("purffle")

SCOPE_UPLOAD = "https://www.googleapis.com/auth/youtube.upload"
SCOPE_MANAGE = "https://www.googleapis.com/auth/youtube"
SCOPE_ANALYTICS = "https://www.googleapis.com/auth/yt-analytics.readonly"
SCOPE_COMMENTS = "https://www.googleapis.com/auth/youtube.force-ssl"  # post the channel's own first comment
# Asked for on a new login: upload + playlists/channel settings + read analytics (weekly report).
# Only upload is REQUIRED, so an older upload-only token keeps working (playlists/report are then skipped).
REQUEST_SCOPES = [SCOPE_UPLOAD, SCOPE_MANAGE, SCOPE_ANALYTICS, SCOPE_COMMENTS]
RETRY_STATUS = {500, 502, 503, 504}

_lock = threading.Lock()


class QuotaExceeded(RuntimeError):
    pass


class NotAuthorized(RuntimeError):
    pass


def scopes_for(settings: Settings) -> list[str]:
    return [SCOPE_UPLOAD]


def has_scope(settings: Settings, scope: str) -> bool:
    try:
        from google.oauth2.credentials import Credentials
        return Credentials.from_authorized_user_file(str(settings.token_file)).has_scopes([scope])
    except Exception:
        return False


def _load_legacy_pickle():
    """PurffleShorts 1.x stored credentials in token.pickle; migrate them once to token.json."""
    p = Path("token.pickle")
    if not p.exists():
        return None
    try:
        with open(p, "rb") as f:
            return pickle.load(f)  # file written by this app on this machine
    except Exception as e:
        log.warning("Could not read legacy token.pickle: %s", e)
        return None


def get_credentials(settings: Settings, interactive: bool = True):
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    from google_auth_oauthlib.flow import InstalledAppFlow

    scopes = scopes_for(settings)
    token = Path(settings.token_file)
    creds = None
    if token.exists():
        creds = Credentials.from_authorized_user_file(str(token))
    else:
        creds = _load_legacy_pickle()
    if creds is not None and not creds.has_scopes(scopes):
        log.info("Saved YouTube authorization lacks required scopes; asking again")
        creds = None
    if creds is not None and not creds.valid and creds.expired and creds.refresh_token:
        try:
            creds.refresh(Request())
        except Exception as e:
            log.warning("Refreshing YouTube token failed (%s); re-authorization needed", e)
            creds = None
    if creds is None or not creds.valid:
        if not interactive:
            raise NotAuthorized("YouTube is not authorized. Run:  python -m purffle_shorts auth")
        secrets = Path(settings.client_secrets)
        if not secrets.exists():
            raise NotAuthorized(
                f"{secrets} not found. Create an OAuth client (Desktop app) in Google Cloud Console with the "
                "YouTube Data API v3 enabled, download its JSON as credentials.json, then run the auth command.")
        flow = InstalledAppFlow.from_client_secrets_file(str(secrets), REQUEST_SCOPES)
        creds = flow.run_local_server(port=0, prompt="select_account consent")
    token.write_text(creds.to_json())
    try:
        os.chmod(token, 0o600)
    except OSError:
        pass
    return creds


def service(settings: Settings, interactive: bool = True):
    from googleapiclient.discovery import build
    return build("youtube", "v3", credentials=get_credentials(settings, interactive), cache_discovery=False)


def _tz(settings: Settings):
    if settings.timezone:
        from zoneinfo import ZoneInfo
        return ZoneInfo(settings.timezone)
    return datetime.now().astimezone().tzinfo


def next_publish_slot(settings: Settings, taken: list[str], now: datetime | None = None) -> datetime | None:
    """Next free PUBLISH_TIMES slot (local time) at least 15 minutes from now, skipping taken ones."""
    if not settings.publish_times:
        return None
    tz = _tz(settings)
    now = (now or datetime.now(timezone.utc)).astimezone(tz)
    slots = []
    for t in settings.publish_times:
        try:
            hh, mm = (int(x) for x in t.split(":"))
            slots.append(dtime(hh, mm))
        except ValueError:
            log.warning("Ignoring bad PUBLISH_TIMES entry %r (use HH:MM)", t)
    taken_set = {x for x in taken if x}
    # Catch-up: if a failed or late run means today would end with fewer Shorts than PUBLISH_TIMES has slots, add a
    # same-day publish time (kept 90+ min from other Shorts) instead of pushing everything to tomorrow.
    if os.getenv("CATCH_UP_SLOT", "true").lower() != "false":
        def _parse(x):
            try:
                return datetime.fromisoformat(x.replace("Z", "+00:00")).astimezone(tz)
            except ValueError:
                return None
        taken_dt = [d for d in map(_parse, taken_set) if d]
        today_taken = sum(1 for d in taken_dt if d.date() == now.date())
        upcoming = [datetime.combine(now.date(), sl, tzinfo=tz) for sl in sorted(slots)]
        upcoming = [c for c in upcoming if c >= now + timedelta(minutes=15) and to_rfc3339(c) not in taken_set]
        soon = upcoming and upcoming[0] - now <= timedelta(hours=2)
        if len(slots) > today_taken + len(upcoming) and not soon:
            busy = taken_dt + upcoming
            cand = (now + timedelta(minutes=20)).replace(second=0, microsecond=0)
            for _ in range(10):
                clash = [d for d in busy if abs((d - cand).total_seconds()) < 90 * 60]
                if not clash:
                    break
                cand = max(clash) + timedelta(minutes=90)
            if cand.date() == now.date() and cand.hour < 22 and \
                    all(abs((d - cand).total_seconds()) >= 90 * 60 for d in busy):
                log.info("Today is short of Shorts - catch-up publish at %s", cand.strftime("%H:%M"))
                return cand
    for day in range(0, 60):
        date = (now + timedelta(days=day)).date()
        for slot in sorted(slots):
            cand = datetime.combine(date, slot, tzinfo=tz)
            if cand < now + timedelta(minutes=15):
                continue
            iso = to_rfc3339(cand)
            if iso not in taken_set:
                return cand
    return None


def to_rfc3339(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def build_body(settings: Settings, title: str, description: str, tags: list[str], category_id: str,
               language: str, publish_at: datetime | None = None) -> dict:
    status = {
        "privacyStatus": "private" if publish_at else settings.privacy,
        "selfDeclaredMadeForKids": settings.made_for_kids,
        "embeddable": True,
    }
    if settings.synthetic_media:
        status["containsSyntheticMedia"] = True
    if publish_at:
        status["publishAt"] = to_rfc3339(publish_at)
    return {
        "snippet": {
            "title": title[:100],
            "description": description[:4900],
            "tags": tags,
            "categoryId": category_id,
            "defaultLanguage": language,
            "defaultAudioLanguage": language,
        },
        "status": status,
    }


def upload(settings: Settings, video: Path, body: dict) -> dict:
    """Resumable upload with exponential backoff. Returns the API video resource."""
    from googleapiclient.errors import HttpError
    from googleapiclient.http import MediaFileUpload

    with _lock:  # one upload at a time; the API client is not thread-safe
        yt = service(settings, interactive=False)
        media = MediaFileUpload(str(video), mimetype="video/mp4", chunksize=8 * 1024 * 1024, resumable=True)
        part = "snippet,status,localizations" if body.get("localizations") else "snippet,status"
        request = yt.videos().insert(part=part, body=body, media_body=media)
        response, retry, last_pct = None, 0, -1
        while response is None:
            try:
                status, response = request.next_chunk()
                if status:
                    pct = int(status.progress() * 100)
                    if pct >= last_pct + 25:
                        log.info("Upload %d%%", pct)
                        last_pct = pct
            except HttpError as e:
                text = str(e)
                if e.resp.status == 403 and ("quotaExceeded" in text or "uploadLimitExceeded" in text):
                    raise QuotaExceeded(text) from e
                if e.resp.status not in RETRY_STATUS:
                    raise
                retry += 1
            except (ConnectionError, TimeoutError, OSError) as e:
                log.warning("Upload connection error: %s", e)
                retry += 1
            else:
                continue
            if retry > 8:
                raise RuntimeError("Upload failed after 8 retries")
            wait = min(64, 2 ** retry) + random.random()
            log.warning("Upload retry %d in %.0fs", retry, wait)
            time.sleep(wait)

        if settings.playlist_id and response.get("id") and not has_scope(settings, SCOPE_MANAGE):
            log.warning("Playlist skipped: the YouTube login has no playlist permission (re-run the auth command)")
        elif settings.playlist_id and response.get("id"):
            try:
                yt.playlistItems().insert(part="snippet", body={"snippet": {
                    "playlistId": settings.playlist_id,
                    "resourceId": {"kind": "youtube#video", "videoId": response["id"]}}}).execute()
            except Exception as e:
                log.warning("Could not add video to playlist %s: %s", settings.playlist_id, e)
        return response


# ------------------------------------------------------------------------------------------ first comment
def has_own_comment(yt, video_id: str, channel_id: str) -> bool:
    """True if the channel already commented on the video (1 quota unit)."""
    r = yt.commentThreads().list(part="snippet", videoId=video_id, maxResults=50, order="time").execute()
    for item in r.get("items", []):
        top = ((item.get("snippet") or {}).get("topLevelComment") or {}).get("snippet") or {}
        if (top.get("authorChannelId") or {}).get("value") == channel_id:
            return True
    return False


def upload_captions(settings: Settings, video_id: str, srt_path: Path, language: str = "en") -> bool:
    """Upload the narration as real closed captions (400 quota units): YouTube can index the spoken words for search,
    and viewers who watch muted get proper CC. Never fails the upload - returns False on any problem."""
    if not has_scope(settings, SCOPE_COMMENTS):  # captions.insert needs the youtube.force-ssl permission
        log.info("Captions: skipped (the YouTube login has no force-ssl permission)")
        return False
    try:
        from googleapiclient.http import MediaFileUpload
        yt = service(settings, interactive=False)
        lang = (language or "en").split("-")[0]
        yt.captions().insert(part="snippet", body={"snippet": {"videoId": video_id, "language": lang,
                                                               "name": "", "isDraft": False}},
                             media_body=MediaFileUpload(str(srt_path), mimetype="application/octet-stream")).execute()
        log.info("Captions: uploaded for %s", video_id)
        return True
    except Exception as e:
        log.warning("Captions: upload failed for %s (%s)", video_id, str(e)[:150])
        return False


def post_comment(yt, video_id: str, text: str) -> str:
    """Post a top-level comment as the channel (50 quota units). Returns the comment id."""
    body = {"snippet": {"videoId": video_id, "topLevelComment": {"snippet": {"textOriginal": text[:9000]}}}}
    r = yt.commentThreads().insert(part="snippet", body=body).execute()
    return r.get("id", "")
