"""
Subject-song preview: fetch the store's 30-second preview of the song a story is about, for use as
the background track (stdlib only; no keys, cookies or scraping).

    fetch_for(storyboard, build_dir) -> {"file", "title", "artist", "source"} | None

iTunes Search API first, Deezer second. A result is accepted only if BOTH the track name and the
artist match, so karaoke, covers, tributes, live takes and remixes are rejected. Any problem at all
(no song, no match, network error, odd file) returns None and the mix uses the generic bed.

USE_SUBJECT_SONG=false turns it off.

NOTE ON RIGHTS: previews are copyrighted recordings offered for store promotion. Using one in a
published video is not licensed by these APIs and can trigger Content ID claims, muting or takedowns.
The Telegram caption says whenever a preview was used, so that stays a per-video decision.
"""
from __future__ import annotations

import difflib
import json
import os
import re
import time
import unicodedata
import urllib.parse
import urllib.request
from pathlib import Path

UA = "auto-shorts/1.0"
LIMIT = 3
MAX_S = 40  # give up and use generic music rather than hold up the job
MIN_BYTES, MAX_BYTES = 50_000, 5_000_000
# Only download from the stores' own audio hosts, whatever URL an API response contains.
PREVIEW_HOSTS = (".itunes.apple.com", ".mzstatic.com", ".dzcdn.net")
NOT_ORIGINAL = re.compile(
    r"\b(karaoke|tribute|cover(?:ed|s)?|instrumental|remix(?:ed)?|mix|live|acoustic|demo|rehearsal|session|"
    r"lullaby|orchestral|8[- ]bit|sped up|slowed|nightcore|made famous|originally performed|in the style of|re-?recorded)\b", re.I)


def enabled() -> bool:
    return os.environ.get("USE_SUBJECT_SONG", "true").strip().lower() not in ("false", "0", "no", "off")


# ---------------------------------------------------------------- matching
def norm(text: str) -> str:
    text = unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode()
    text = re.sub(r"['`]", "", text.lower().replace("&", " and "))
    return " ".join(re.findall(r"[a-z0-9]+", text))


def base_title(title: str) -> str:
    """'Song (Remastered 2011) [feat. X]' / 'Song - 2011 Remaster' -> 'Song'."""
    t = re.sub(r"[(\[][^)\]]*[)\]]", " ", title or "")
    return re.split(r"\s[-–]\s", t)[0].strip()


def title_matches(want: str, got: str) -> bool:
    if norm(want) == norm(got):
        return True
    a, b = norm(base_title(want)), norm(base_title(got))
    return bool(a and b) and (a == b or difflib.SequenceMatcher(None, a, b).ratio() >= 0.92)


def artist_matches(want: str, got: str) -> bool:
    def key(x: str) -> str:
        return re.sub(r"^the ", "", norm(x))

    if not key(want):
        return False
    parts = re.split(r"\s*(?:&|,|;|/|\band\b|\bwith\b|\bx\b|\bfeat\.?|\bft\.?|\bfeaturing\b)\s*", got or "", flags=re.I)
    return key(want) in {key(got), *(key(p) for p in parts)}


def score(want_title: str, want_artist: str, hit: dict) -> float:
    """0 = reject. Higher is better; store ranking breaks ties."""
    if not hit["url"] or not title_matches(want_title, hit["title"]) or not artist_matches(want_artist, hit["artist"]):
        return 0.0
    wanted_words = norm(f"{want_title} {want_artist}").split()
    for m in NOT_ORIGINAL.finditer(f"{hit['title']} {hit['artist']}"):
        if norm(m.group()) not in wanted_words:  # "Live and Let Die" may contain "live"; "(Live)" may not
            return 0.0
    s = 1.0
    if norm(hit["title"]) == norm(want_title):
        s += 0.5
    if NOT_ORIGINAL.search(hit["album"]):  # an unlabelled track on a live/karaoke album
        s -= 0.6
    return s


# ---------------------------------------------------------------- stores
def _get(url: str, max_bytes: int = 2_000_000) -> bytes:
    last: Exception | None = None
    for attempt in range(2):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": UA}), timeout=12) as r:
                data = r.read(max_bytes + 1)
            if len(data) > max_bytes:
                raise ValueError("response too large")
            return data
        except ValueError:
            raise
        except Exception as e:  # noqa: BLE001 - flaky network or throttling: short retry
            last = e
            time.sleep(1.5 * (attempt + 1))
    raise RuntimeError(f"{type(last).__name__}: {last}")


def search_itunes(title: str, artist: str) -> list[dict]:
    q = urllib.parse.urlencode({"term": f"{title} {artist}", "media": "music", "entity": "song", "limit": LIMIT})
    rows = json.loads(_get(f"https://itunes.apple.com/search?{q}")).get("results", [])
    return [{"title": r.get("trackName", ""), "artist": r.get("artistName", ""), "album": r.get("collectionName", ""),
             "url": r.get("previewUrl", ""), "source": "iTunes"} for r in rows]


def search_deezer(title: str, artist: str) -> list[dict]:
    q = urllib.parse.urlencode({"q": f"{title} {artist}", "limit": LIMIT})
    rows = json.loads(_get(f"https://api.deezer.com/search?{q}")).get("data", [])
    return [{"title": r.get("title", ""), "artist": (r.get("artist") or {}).get("name", ""),
             "album": (r.get("album") or {}).get("title", ""), "url": r.get("preview", ""), "source": "Deezer"} for r in rows]


def _download(url: str, build: Path) -> Path:
    u = urllib.parse.urlparse(url)
    if u.scheme != "https" or not ("." + (u.hostname or "")).endswith(PREVIEW_HOSTS):
        raise ValueError(f"unexpected preview host {u.hostname}")
    data = _get(url, MAX_BYTES)
    if len(data) < MIN_BYTES:
        raise ValueError("preview too small")
    if data[4:8] == b"ftyp":
        ext = "m4a"
    elif data[:3] == b"ID3" or (data[0] == 0xFF and data[1] & 0xE0 == 0xE0):
        ext = "mp3"
    else:
        raise ValueError("preview is not m4a/mp3")
    out = build / f"subject_song.{ext}"
    out.write_bytes(data)
    return out


# ---------------------------------------------------------------- entry
def candidates(storyboard: dict) -> list[tuple[str, str]]:
    """(title, artist) pairs to try: Stage 1's own answer, then the queue subject 'Artist - Song'."""
    out = []
    song = storyboard.get("song") or {}
    if song.get("title") and song.get("artist"):
        out.append((song["title"], song["artist"]))
    for sep in (" - ", " – "):
        if sep in (storyboard.get("subject") or ""):
            a, b = (x.strip() for x in storyboard["subject"].split(sep, 1))
            out += [(b, a), (a, b)]  # matching is strict, so trying both orders is safe
            break
    return list(dict.fromkeys(c for c in out if all(c)))


def fetch_for(storyboard: dict, build: Path, log=print) -> dict | None:
    for old in build.glob("subject_song.*"):  # never reuse the previous job's song
        old.unlink()
    if not enabled():
        log("  [song] USE_SUBJECT_SONG is off -> generic background music")
        return None
    pairs = candidates(storyboard)
    if not pairs:
        log("  [song] this story isn't about one identifiable song -> generic background music")
        return None
    t0 = time.monotonic()
    for title, artist in pairs:
        for search in (search_itunes, search_deezer):
            if time.monotonic() - t0 > MAX_S:
                log("  [song] lookup too slow -> generic background music")
                return None
            try:
                hits = search(title, artist)
            except Exception as e:  # noqa: BLE001 - try the other store
                log(f"  [song] {search.__name__} failed: {str(e)[:120]}")
                continue
            ranked = sorted(((score(title, artist, h), -i, h) for i, h in enumerate(hits)), key=lambda x: x[:2], reverse=True)
            for s, _, hit in ranked:
                if s <= 0:
                    break
                try:
                    path = _download(hit["url"], build)
                except Exception as e:  # noqa: BLE001 - try the next match
                    log(f"  [song] {hit['source']} preview rejected: {str(e)[:120]}")
                    continue
                log(f"  [song] {hit['source']}: {hit['title']} - {hit['artist']} ({path.stat().st_size / 1024:.0f} KB)")
                return {"file": f"build/{path.name}", "title": hit["title"], "artist": hit["artist"], "source": hit["source"]}
    log(f"  [song] no exact match for {pairs[0][0]} - {pairs[0][1]} -> generic background music")
    return None
