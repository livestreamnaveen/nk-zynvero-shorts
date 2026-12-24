"""Visual sourcing: per-scene stock footage and photos (Pexels, Pixabay), your own media folder,
and AI-generated images (OpenAI gpt-image-1 / DALL·E, Pollinations). Clips are never reused across
videos, portrait footage is preferred, and a scene always gets *something* (animated gradient)."""

from __future__ import annotations

import base64
import concurrent.futures
import logging
import random
import re
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import quote

from .config import Settings
from .utils import PermanentError, download, http, raise_for_status, redact, with_retries

log = logging.getLogger("purffle")

VIDEO_EXT = {".mp4", ".mov", ".m4v", ".webm", ".mkv"}
IMAGE_EXT = {".jpg", ".jpeg", ".png", ".webp"}
STOP_WORDS = {"the", "a", "an", "of", "and", "in", "on", "with", "for", "to", "at", "by", "from", "closeup"}


@dataclass
class MediaItem:
    source: str
    id: str
    kind: str                     # video | image | generated
    url: str = ""
    width: int = 0
    height: int = 0
    duration: float = 0.0
    credit: str = ""
    path: Path | None = None
    query: str = ""
    extra: dict = field(default_factory=dict)

    @property
    def key(self) -> str:
        return f"{self.source}:{self.id}"

    @property
    def portrait(self) -> bool:
        return self.height > self.width


# ------------------------------------------------------------------------------------------ Pexels
def _pexels_pick_file(files: list[dict], prefer_4k: bool) -> dict | None:
    files = [f for f in files if f.get("link") and f.get("width") and f.get("height")
             and f.get("file_type", "video/mp4") == "video/mp4"]
    if not files:
        return None
    cap = 4096 if prefer_4k else 2160

    def short(f):
        return min(f["width"], f["height"])
    good = [f for f in files if 1080 <= short(f) <= cap]
    if good:
        return min(good, key=short) if not prefer_4k else max(good, key=short)
    return max(files, key=short)


def pexels_videos(query: str, key: str, prefer_4k: bool = False, orientation: str = "portrait") -> list[MediaItem]:
    params = {"query": query, "per_page": 15, "size": "medium"}
    if orientation:
        params["orientation"] = orientation
    r = http().get("https://api.pexels.com/videos/search", params=params, headers={"Authorization": key}, timeout=20)
    raise_for_status(r, "Pexels video search")
    items = []
    for v in r.json().get("videos", []):
        f = _pexels_pick_file(v.get("video_files", []), prefer_4k)
        if not f:
            continue
        items.append(MediaItem("pexels", str(v["id"]), "video", f["link"], f["width"], f["height"],
                               float(v.get("duration") or 0), (v.get("user") or {}).get("name", ""), query=query,
                               extra={"desc": _slug_words(v.get("url", ""))}))
    return items


def _slug_words(url: str) -> str:
    """Pexels page URLs describe the clip: https://www.pexels.com/video/a-sadhu-meditating-by-a-river-123/"""
    slug = (url or "").rstrip("/").rsplit("/", 1)[-1]
    return " ".join(w for w in slug.split("-") if not w.isdigit())


def pexels_photos(query: str, key: str, orientation: str = "portrait") -> list[MediaItem]:
    params = {"query": query, "per_page": 15}
    if orientation:
        params["orientation"] = orientation
    r = http().get("https://api.pexels.com/v1/search", params=params, headers={"Authorization": key}, timeout=20)
    raise_for_status(r, "Pexels photo search")
    items = []
    for p in r.json().get("photos", []):
        src = p.get("src") or {}
        url = src.get("original")
        if not url:
            continue
        url += ("&" if "?" in url else "?") + "auto=compress&cs=tinysrgb&h=2400"
        items.append(MediaItem("pexels-photo", str(p["id"]), "image", url, p.get("width", 0), p.get("height", 0),
                               credit=p.get("photographer", ""), query=query,
                               extra={"desc": f'{p.get("alt") or ""} {_slug_words(p.get("url", ""))}'}))
    return items


# ------------------------------------------------------------------------------------------ Pixabay
def pixabay_videos(query: str, key: str, prefer_4k: bool = False) -> list[MediaItem]:
    r = http().get("https://pixabay.com/api/videos/", timeout=20, params={
        "key": key, "q": query[:100], "per_page": 20, "safesearch": "true"})
    raise_for_status(r, "Pixabay video search")
    order = ["large", "medium", "small"] if prefer_4k else ["medium", "large", "small"]
    items = []
    for h in r.json().get("hits", []):
        vids = h.get("videos") or {}
        f = next((vids[q] for q in order if (vids.get(q) or {}).get("url")), None)
        if not f:
            continue
        items.append(MediaItem("pixabay", str(h["id"]), "video", f["url"], f.get("width", 0), f.get("height", 0),
                               float(h.get("duration") or 0), h.get("user", ""), query=query,
                               extra={"desc": h.get("tags", "")}))
    return items


def pixabay_photos(query: str, key: str, orientation: str = "vertical") -> list[MediaItem]:
    r = http().get("https://pixabay.com/api/", timeout=20, params={
        "key": key, "q": query[:100], "image_type": "photo", "orientation": orientation,
        "per_page": 20, "safesearch": "true"})
    raise_for_status(r, "Pixabay photo search")
    return [MediaItem("pixabay-photo", str(h["id"]), "image", h["largeImageURL"], h.get("imageWidth", 0),
                      h.get("imageHeight", 0), credit=h.get("user", ""), query=query, extra={"desc": h.get("tags", "")})
            for h in r.json().get("hits", []) if h.get("largeImageURL")]


# ------------------------------------------------------------------------------------------ Wikimedia Commons
COMMONS_API = "https://commons.wikimedia.org/w/api.php"
_OK_LICENSE = re.compile(r"^(cc[ -]by(-sa)?([ -][\d.]+)?|cc0|public domain|pd\b.*|no restrictions)", re.I)
_BAD_FILE = re.compile(r"\b(map|logo|flag|coat of arms|emblem|diagram|plan|chart|stamp|coin|signature|seal|"
                       r"icon|locator|svg|scan|page|manuscript|text|inscription|newspaper|poster)\b", re.I)


def _plain(html: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html or "")).strip()


_GENERIC_NAME = {"temple", "temples", "ancient", "india", "indian", "hindu", "fort", "city", "cave", "caves", "lost",
                 "ruins", "mystery", "hidden", "great", "old", "the", "and", "with", "from", "sri", "shri", "mandir",
                 "palace", "lake", "river", "hill", "valley", "village", "town", "state", "district", "festival"}


def _names_subject(item: MediaItem, subject: str) -> bool:
    """True if the photo's own title/description names the subject (a distinctive word such as "Kailasa" or "Ellora")."""
    want = {w.lower() for w in re.findall(r"[A-Za-z]{4,}", subject or "")} - _GENERIC_NAME
    if not want:
        return True
    have = {w.lower() for w in re.findall(r"[A-Za-z]{4,}", (item.extra or {}).get("desc", ""))}
    return bool(want & have)


_NSFW_WORDS = re.compile(r"\b(nud(e|es|ity|ism|ist)|naked|topless|nipple|breasts?|buttocks?|erotic|sexy|sexual|porn"
                         r"|lingerie|underwear|bikini|swimsuit|body ?paint(ing)?|boudoir|pin-?up|fetish|nsfw)\b", re.I)


def commons_photos(query: str, landscape: bool = False, limit: int = 30) -> list[MediaItem]:
    """Real photos of named places/monuments from Wikimedia Commons, only freely reusable licences
    (CC BY, CC BY-SA, CC0, public domain); never NC/ND. Each keeps its own author + licence for the credits."""
    params = {
        "action": "query", "format": "json", "formatversion": "2", "generator": "search", "gsrnamespace": "6",
        "gsrsearch": f"{query} filetype:bitmap", "gsrlimit": str(limit), "prop": "imageinfo",
        "iiprop": "url|size|mime|extmetadata", "iiurlwidth": "1920" if landscape else "1600",
        "iiextmetadatafilter": "LicenseShortName|Artist|ImageDescription|Restrictions|Categories|ObjectName",
    }
    r = http().get(COMMONS_API, params=params, timeout=20)
    raise_for_status(r, "Wikimedia Commons search")
    pages = (r.json().get("query") or {}).get("pages") or []
    if isinstance(pages, dict):
        pages = list(pages.values())
    items = []
    for pg in sorted(pages, key=lambda x: x.get("index", 0)):
        info = (pg.get("imageinfo") or [{}])[0]
        meta = info.get("extmetadata") or {}
        lic = _plain((meta.get("LicenseShortName") or {}).get("value", ""))
        title = pg.get("title", "")
        name = re.sub(r"^File:", "", title)
        name = re.sub(r"\.(jpe?g|png|tiff?|webp)$", "", name, flags=re.I)
        w, h = int(info.get("width") or 0), int(info.get("height") or 0)
        url = info.get("thumburl") or info.get("url")
        if (not url or info.get("mime") not in ("image/jpeg", "image/png", "image/webp")
                or not _OK_LICENSE.match(lic) or re.search(r"\b(nc|nd)\b", lic, re.I)
                or (meta.get("Restrictions") or {}).get("value") or min(w, h) < 900
                or _BAD_FILE.search(name)):
            continue
        cats = " ".join(_plain((meta.get(k) or {}).get("value", "")) for k in ("Categories", "ImageDescription", "ObjectName"))
        if _NSFW_WORDS.search(f"{name} {cats}"):  # nude / body paint / lingerie... (the image check is the 2nd layer)
            continue
        artist = _plain((meta.get("Artist") or {}).get("value", "")) or "Unknown author"
        desc = f"{name} {_plain((meta.get('ImageDescription') or {}).get('value', ''))[:300]}"
        items.append(MediaItem("commons", str(pg.get("pageid") or name), "image", url, w, h,
                               credit=f"{name} by {artist[:60]} ({lic}) {info.get('descriptionurl', '')}".strip(),
                               query=query, extra={"desc": desc}))
    return items


# ------------------------------------------------------------------------------------------ AI images
def openai_image(prompt: str, dest: Path, key: str, model: str) -> Path:
    body = {"model": model, "prompt": prompt, "n": 1}
    if model.startswith("dall-e"):
        body.update(size="1024x1792", response_format="b64_json", quality="hd" if model == "dall-e-3" else "standard")
    else:
        body.update(size="1024x1536", quality="medium")

    def _do():
        r = http().post("https://api.openai.com/v1/images/generations", json=body, timeout=240,
                        headers={"Authorization": f"Bearer {key}"})
        raise_for_status(r, "OpenAI image")
        d = r.json()["data"][0]
        if d.get("b64_json"):
            dest.write_bytes(base64.b64decode(d["b64_json"]))
        else:
            download(d["url"], dest)
        return dest

    return with_retries(_do, attempts=2, label="OpenAI image")


_POLLINATIONS_LOCK = threading.Lock()
AI_SOURCES = ("openai-images", "ai", "dalle", "gpt-image", "cloudflare", "pollinations")


def _strip_badge(path: Path, width: int, height: int) -> Path:
    """Anonymous Pollinations images can carry a small "pollinations.ai" badge in the bottom corner even with
    nologo=true: trim the bottom 7% and scale back to the target size so it never shows in the video."""
    try:
        from PIL import Image
        with Image.open(path) as im:
            im = im.convert("RGB")
            w, h = im.size
            dx = int(w * 0.035)  # trim the sides equally so the picture keeps its shape
            im = im.crop((dx, 0, w - dx, int(h * 0.93))).resize((width, height), Image.LANCZOS)
            im.save(path, quality=92)
    except Exception as e:  # never fail a video over this
        log.warning("Could not trim AI image badge: %s", e)
    return path


_POLLINATIONS_LAST = 0.0


def cloudflare_image(prompt: str, dest: Path, width: int, height: int) -> Path:
    """FLUX.1 schnell on Cloudflare Workers AI: free plan = 10,000 neurons/day (~55 images), no 45 s gap.
    Needs CF_ACCOUNT_ID and CF_API_TOKEN (a token with Workers AI permission); POLLINATIONS_SEED doubles as the
    fixed seed so the recurring character stays the same. Output is square: cropped to the video's shape."""
    import base64
    import os
    acct, token = os.getenv("CF_ACCOUNT_ID", "").strip(), os.getenv("CF_API_TOKEN", "").strip()
    if not (acct and token):
        raise PermanentError("Cloudflare Workers AI is not set up (CF_ACCOUNT_ID / CF_API_TOKEN)")
    r = http().post(f"https://api.cloudflare.com/client/v4/accounts/{acct}/ai/run/@cf/black-forest-labs/flux-1-schnell",
                    headers={"Authorization": f"Bearer {token}"}, timeout=120,
                    json={"prompt": prompt[:2000], "steps": int(os.getenv("CF_FLUX_STEPS") or 6)})
    # Dec 2026: Cloudflare's flux-1-schnell rejects a 'seed' (HTTP 400 "unevaluated properties '/seed'"), so every
    # Cloudflare image had failed and fallen back to Pollinations. The look stays consistent through the prompt.
    if r.status_code != 200:
        raise RuntimeError(f"HTTP {r.status_code}: {r.text[:200]}")
    img = ((r.json() or {}).get("result") or {}).get("image")
    if not img:
        raise RuntimeError("no image in the response")
    from io import BytesIO
    from PIL import Image, ImageOps
    im = Image.open(BytesIO(base64.b64decode(img))).convert("RGB")
    ImageOps.fit(im, (width, height), method=Image.LANCZOS, centering=(0.5, 0.45)).save(dest, quality=92)
    return dest


def pollinations_image(prompt: str, dest: Path, width: int, height: int) -> Path:
    # POLLINATIONS_SEED: one fixed seed for every image (weekly stories) keeps the recurring character looking the
    # same from scene to scene and video to video; without it each image gets a random seed.
    import os
    seed = int(os.getenv("POLLINATIONS_SEED") or 0) or random.randint(1, 10**9)
    url = (f"https://image.pollinations.ai/prompt/{quote(prompt[:900])}"
           f"?width={width}&height={height}&nologo=true&model=flux&seed={seed}")
    # Anonymous use allows one queued request per IP; parallel scenes would all get HTTP 429.
    # Since Nov 2026 the free tier also allows only 1 image every 45 s per IP: pace requests instead of hammering.
    gap = float(os.getenv("POLLINATIONS_MIN_INTERVAL") or 0)
    with _POLLINATIONS_LOCK:
        global _POLLINATIONS_LAST
        if gap:
            wait = _POLLINATIONS_LAST + gap - time.time()
            if wait > 0:
                time.sleep(wait)
        # free tier: one queued request per IP; back off patiently on 429 "Queue full" / 5xx instead of giving up
        last = None
        for attempt in range(4):
            try:
                got = download(url, dest, timeout=180, max_bytes=30 * 1024 * 1024)
                _POLLINATIONS_LAST = time.time()
                return _strip_badge(got, width, height)
            except Exception as e:  # noqa: BLE001 - retried below
                _POLLINATIONS_LAST = time.time()
                last = e
                if attempt == 3:
                    break
                limited = "402" in str(e) or "FREE_LIMIT" in str(e)
                wait = gap if (gap and limited) else max(gap, 20 * (attempt + 1))  # free limit: one full interval
                log.info("Pollinations busy (%s); waiting %.0fs before retrying", str(e)[:60], wait)
                time.sleep(wait)
        raise last


# ------------------------------------------------------------------------------------------ selection
def simplify_query(query: str) -> str:
    words = [w for w in re.findall(r"[A-Za-z]+", query.lower()) if w not in STOP_WORDS]
    return " ".join(words[:2])


def _stem(w: str) -> str:
    w = w.lower()
    for suf in ("ing", "es", "s"):
        if len(w) > 4 and w.endswith(suf):
            return w[: -len(suf)]
    return w


def relevance(item: MediaItem, query: str) -> int | None:
    """How many query words appear in the clip's own description/tags (None = the site gave no description)."""
    desc = (item.extra or {}).get("desc", "")
    if not desc.strip():
        return None
    want = {_stem(w) for w in re.findall(r"[A-Za-z]+", query) if w.lower() not in STOP_WORDS and len(w) > 2}
    have = {_stem(w) for w in re.findall(r"[A-Za-z]+", desc)}
    return len(want & have)


def _score(item: MediaItem, need: float, landscape: bool = False) -> float:
    s = 3.0 * (relevance(item, item.query) or 0)
    if item.portrait != landscape and item.width != item.height:
        s += 3
    if item.kind == "video":
        s += 2 if item.duration >= need else (1 if item.duration >= need * 0.6 else 0)
    if min(item.width, item.height) >= 1080:
        s += 1
    return s + random.uniform(0, 1.5)  # a little variety between similar candidates


def _too_dark(path) -> bool:
    """Mean brightness under OPENING_MIN_BRIGHTNESS (0-255, default 85) or very low contrast."""
    import os
    try:
        from PIL import Image, ImageStat
        im = Image.open(path).convert("L")
        im.thumbnail((256, 256))
        st = ImageStat.Stat(im)
        return st.mean[0] < float(os.getenv("OPENING_MIN_BRIGHTNESS") or 85) or st.stddev[0] < 28
    except Exception:
        return False


class Visuals:
    def __init__(self, settings: Settings, used_keys: set[str] | None = None):
        self.s = settings
        self.used = set(used_keys or ())
        self.lock = threading.Lock()
        self._search_cache: dict[tuple[str, str], list[MediaItem]] = {}
        self.sources = [x for x in settings.visual_sources if x]
        if settings.offline:
            self.sources = ["local"]
        self.credits: set[str] = set()
        self.photo_credits: list[str] = []   # per-photo attribution (Wikimedia Commons licences require it)
        self.ai_first = False
        self.topic = ""
        if not settings.offline and getattr(settings, "use_commons", True) and "commons" not in self.sources:
            ai = [i for i, x in enumerate(self.sources) if x in AI_SOURCES]
            self.sources.insert(ai[0] if ai else len(self.sources), "commons")  # real photos before AI art
        self.landscape = settings.width > settings.height

    def prefer_ai(self, subject: str) -> bool:
        """Mythology/temple topics: stock sites have no real footage, so try the AI image source first."""
        pattern = getattr(self.s, "visual_ai_first", "")
        ai = [x for x in self.sources if x in AI_SOURCES]
        if pattern and ai and re.search(pattern, subject or "", re.I):
            self.sources = ai + [x for x in self.sources if x not in ai]
            self.ai_first = True
        return self.ai_first

    def prefer_commons(self, topic: str) -> None:
        """Named places, temples, ruins, festivals: real photos of the actual place beat stock and AI art."""
        self.topic = topic
        if "commons" in self.sources:
            self.sources = ["commons"] + [x for x in self.sources if x != "commons"]

    # -- search per source (cached per query) --
    def _search(self, source: str, query: str) -> list[MediaItem]:
        ck = (source, query.lower())
        if ck in self._search_cache:
            return self._search_cache[ck]
        s = self.s
        items: list[MediaItem] = []
        try:
            orient = "landscape" if self.landscape else "portrait"
            pix_orient = "horizontal" if self.landscape else "vertical"
            if source == "pexels" and s.pexels_api_key:
                items = pexels_videos(query, s.pexels_api_key, s.prefer_4k, orientation=orient)
                if len(items) < 3:
                    items += pexels_videos(query, s.pexels_api_key, s.prefer_4k, orientation="")
                if not items:
                    items = pexels_photos(query, s.pexels_api_key, orientation=orient)
            elif source == "pexels-photos" and s.pexels_api_key:
                items = pexels_photos(query, s.pexels_api_key, orientation=orient)
            elif source == "pixabay" and s.pixabay_api_key:
                items = (pixabay_videos(query, s.pixabay_api_key, s.prefer_4k)
                         or pixabay_photos(query, s.pixabay_api_key, pix_orient))
            elif source == "pixabay-photos" and s.pixabay_api_key:
                items = pixabay_photos(query, s.pixabay_api_key, pix_orient)
            elif source == "commons":
                items = commons_photos(query, self.landscape)
            elif source == "local":
                items = self._local(query)
            seen: set[str] = set()
            items = [i for i in items if not (i.key in seen or seen.add(i.key))]
        except PermanentError as e:
            log.warning("%s search failed permanently (%s); disabling it for this video", source, redact(e))
            self.sources = [x for x in self.sources if x != source]
        except Exception as e:
            log.warning("%s search for %r failed: %s", source, query, redact(e))
        self._search_cache[ck] = items
        return items

    def _local(self, query: str) -> list[MediaItem]:
        root = Path(self.s.media_dir)
        if not root.is_dir():
            return []
        words = set(simplify_query(query).split()) | set(query.lower().split())
        items = []
        for p in root.rglob("*"):
            ext = p.suffix.lower()
            if ext not in VIDEO_EXT | IMAGE_EXT:
                continue
            stem = set(re.findall(r"[a-z]+", p.stem.lower()))
            item = MediaItem("local", str(p), "video" if ext in VIDEO_EXT else "image", path=p, query=query)
            item.extra["overlap"] = len(words & stem)
            items.append(item)
        items.sort(key=lambda i: i.extra["overlap"], reverse=True)
        return items

    def _claim(self, candidates: list[MediaItem], need: float) -> MediaItem | None:
        with self.lock:
            fresh = [c for c in candidates if c.key not in self.used]
            if not fresh:
                return None
            if fresh[0].source == "local":
                best = fresh[0] if fresh[0].extra.get("overlap") else random.choice(fresh)
            else:
                # skip clips whose own description shares no word with the search (Pexels returns loose matches)
                fresh = [c for c in fresh if relevance(c, c.query) != 0]
                if not fresh:
                    return None
                best = max(fresh, key=lambda c: _score(c, need, self.landscape))
            self.used.add(best.key)
            return best

    def _fetch(self, item: MediaItem, dest_dir: Path, idx: int) -> MediaItem:
        if item.source == "local":
            return item
        ext = ".mp4" if item.kind == "video" else ".jpg"
        # a slow source gives up after 30 s (instead of 60) and the scene moves on to the next candidate
        item.path = download(item.url, dest_dir / f"scene{idx:02d}_{item.source}_{item.id}{ext}", timeout=30)
        return item

    def _ai(self, source: str, prompt: str, dest_dir: Path, idx: int) -> MediaItem | None:
        s = self.s
        import os
        if os.getenv("STYLE_FIRST", "").lower() == "true":  # recurring character: style/character described first
            full = f"{s.visual_style}. Scene: {prompt}. No text, no letters, no watermark."
        else:
            full = f"{prompt}. {s.visual_style}. No text, no letters, no watermark."
        dest = dest_dir / f"scene{idx:02d}_ai.png"
        try:
            if source in ("openai-images", "ai", "dalle", "gpt-image") and s.openai_api_key:
                openai_image(full, dest, s.openai_api_key, s.image_model)
            elif source == "pollinations":
                pollinations_image(full, dest.with_suffix(".jpg"), s.width, s.height)
                dest = dest.with_suffix(".jpg")
            elif source == "cloudflare":
                cloudflare_image(full, dest.with_suffix(".jpg"), s.width, s.height)
                dest = dest.with_suffix(".jpg")
            else:
                return None
        except Exception as e:
            if source == "cloudflare" and (isinstance(e, PermanentError) or any(
                    k in str(e) for k in ("429", "4006", "neurons", "daily", "401", "403"))):
                self._cf_off = True  # not set up / free daily limit used up: use the next source for the rest
                log.warning("Cloudflare images off for this run: %s", redact(e))
                return None
            log.warning("AI image (%s) for scene %d failed: %s", source, idx + 1, redact(e))
            return None
        from . import safety
        bad, why = safety.is_unsafe(dest)
        if bad:
            log.warning("Scene %d: AI image rejected by the nudity check (%s)", idx + 1, why)
            return None
        log.info("Scene %d: %s image", idx + 1, source)
        return MediaItem(source, dest.name, "image", path=dest, width=s.width, height=s.height, query=prompt)

    def for_scene(self, idx: int, query: str, image_prompt: str, topic: str, need: float, dest_dir: Path) -> MediaItem:
        queries = []
        for q in (query, simplify_query(query), simplify_query(topic), topic):
            q = (q or "").strip()
            if q and q.lower() not in [x.lower() for x in queries]:
                queries.append(q)
        for source in list(self.sources):
            if source in AI_SOURCES:
                if source == "cloudflare" and getattr(self, "_cf_off", False):
                    continue  # daily free limit reached / not set up: straight to the next source
                item = self._ai(source, image_prompt or query, dest_dir, idx)
                if item:
                    return item
                continue
            qs = queries
            if source == "commons":
                # Commons is searched by the named subject (e.g. "Kailasa temple Ellora"), not generic stock words
                base = (self.topic or topic or "").strip()
                qs = [x for x in dict.fromkeys([f"{base} {simplify_query(query)}".strip(), base]) if x]
            for q in qs:
                cand = self._search(source, q)
                if source == "commons":  # the photo must be of THIS place, not any temple that matched a word
                    cand = [c for c in cand if _names_subject(c, self.topic or topic)]
                item = self._claim(cand, need)
                if not item:
                    continue
                try:
                    self._fetch(item, dest_dir, idx)
                except Exception as e:
                    log.warning("Download failed for %s: %s", item.key, redact(e))
                    continue
                from . import safety
                from . import ffmpeg as _ff
                bad, why = safety.media_unsafe(item.path, item.kind, _ff.ffmpeg_bin())
                if bad:
                    log.warning("Scene %d: %s %s rejected by the nudity check (%s)", idx + 1, item.source, item.key, why)
                    continue
                if idx == 0 and item.kind == "image" and _too_dark(item.path):
                    # the first frame decides the swipe: a dim photo (Gandikota, 9% stayed) loses it - try another
                    log.info("Scene 1: %s photo is too dark for the opening frame; trying another", item.source)
                    continue
                if item.source.startswith("pexels"):
                    self.credits.add("Pexels")
                elif item.source.startswith("pixabay"):
                    self.credits.add("Pixabay")
                elif item.source == "commons":
                    with self.lock:
                        self.photo_credits.append(item.credit)
                log.info("Scene %d: %s %s (%r)", idx + 1, item.source, item.kind, q)
                return item
        log.info("Scene %d: no footage found for %r — using an animated background", idx + 1, query)
        return MediaItem("generated", f"gradient-{idx}", "generated", query=query)

    def for_scenes(self, jobs: list[tuple[str, str, float]], topic: str, dest_dir: Path) -> list[MediaItem]:
        """jobs: [(search_query, image_prompt, seconds_needed)] -> one MediaItem per scene."""
        dest_dir.mkdir(parents=True, exist_ok=True)
        workers = 2 if any(s in AI_SOURCES for s in self.sources) else 4
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as ex:
            futs = [ex.submit(self.for_scene, i, q, p, topic, need, dest_dir) for i, (q, p, need) in enumerate(jobs)]
            return [f.result() for f in futs]
