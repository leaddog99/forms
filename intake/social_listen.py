"""Listen to a social video whose caption does not hold the recipe.

A Stanley Tucci reel's whole caption was "minestrone."; the recipe was what he
said over two and a half minutes (curator, 2026-12-20: "we need a path that
listens to the vid"). This is that path, for Instagram:

    1. the post's EMBED page (/reel/<code>/embed/captioned/) names the video
       file; the post page itself does not, to an anonymous request. One GET,
       the single post the person chose to import - the same request as the
       link preview we already make for its picture and caption;
    2. the file is downloaded to a temp file, listened to on this machine
       (voicekit.stt.transcribe_long: local Whisper, no audio leaves BAILEY,
       no charge), and deleted. We keep the words, never the video;
    3. words the listener was unsure of are marked "(?)" (see UNSURE_BELOW), so
       a misheard bean ("tamarind beans": three models heard three different
       words) reaches the form as a question, not a fact.

Anything that fails returns None and the import goes on with the caption.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import time
from dataclasses import dataclass, field
from typing import Callable, Optional

_UA = ("Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 "
       "(KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1")
_IG_POST = re.compile(r"^https?://(?:www\.|m\.)?instagram\.com/(?:[\w.]+/)?(?:reels?|p|tv)/([\w-]+)", re.I)
# The embed page carries the post as escaped JSON: "video_url":"https:\/\/...".
_VIDEO_URL = re.compile(r'video_url\\*"\s*:\s*\\*"(https?:.*?)\\*"')
MAX_BYTES = 300 * 1024 * 1024        # a reel is ~25 MB; refuse anything absurd
MAX_SECONDS = 20 * 60                # a 20-minute "reel" is not a recipe clip

# A word the recogniser gave less than this probability is marked "(?)".
# Measured on the Tucci reel (small.en): the misheard bean scored 0.44 and an
# Italian name it got right 0.58; ordinary content words sat above 0.6. Filler
# ("maybe", "and", "it") also scores low and is not worth a mark, so only
# content words of 3+ letters outside FILLER are marked.
UNSURE_BELOW = 0.6
FILLER = frozenset("""
a an and are as at be but by can could do for from get go going gonna had has have
he her here hi his i i'm if in into is it it's its just like maybe me my now of oh ok
okay on or our out so some that that's the their them then there these they this those
to too up us very was we well what when which will with would yeah you you'll your
anyway really actually right um uh because about
""".split())


@dataclass
class Heard:
    text: str                       # the transcript, unsure words marked "(?)"
    words: int
    unsure: list[str] = field(default_factory=list)
    duration_s: float = 0.0
    speech_s: float = 0.0
    seconds: float = 0.0            # how long fetching + listening took
    model: str = ""
    dish: Optional[str] = None      # the dish whose recipes checked the unsure words
    confirmed: list[str] = field(default_factory=list)   # unsure, but the dish's recipes use them


def instagram_code(url: str) -> Optional[str]:
    m = _IG_POST.match((url or "").strip())
    return m.group(1) if m else None


def instagram_video_url(url: str, *, get=None) -> Optional[str]:
    """The video file of an Instagram post, read from its embed page, or None
    (a photo post, a private post, or Instagram changed the page)."""
    code = instagram_code(url)
    if not code:
        return None
    if get is None:
        import requests
        get = requests.get
    r = get(f"https://www.instagram.com/reel/{code}/embed/captioned/",
            headers={"User-Agent": _UA, "Accept-Language": "en-US,en;q=0.9"}, timeout=20)
    m = _VIDEO_URL.search(getattr(r, "text", "") or "")
    if not m:
        return None
    raw = m.group(1).replace("\\\\", "\\")
    try:
        found = json.loads('"' + raw.replace('"', '\\"') + '"')
    except ValueError:
        found = raw
    return found.replace("\\/", "/").replace("\\", "")


def mark_unsure(words, known: frozenset = frozenset(), fold=str.lower
                ) -> tuple[str, list[str], list[str]]:
    """Rebuild the text from voicekit Words, marking unsure content words.
    -> (text, unsure, confirmed). An unsure word in `known` (the dish's own
    recipe words, intake/spoken_vocab.py) is CONFIRMED rather than marked."""
    out, unsure, confirmed = [], [], []
    for w in words:
        t = w.text
        core = re.sub(r"^\W+|\W+$", "", t)
        if (core and len(core) >= 3 and core.lower() not in FILLER
                and not core.isdigit() and w.probability < UNSURE_BELOW):
            if fold(core) in known:
                confirmed.append(core)
            else:
                i = t.rfind(core) + len(core)
                t = f"{t[:i]} (?){t[i:]}"
                unsure.append(core)
        out.append(t)
    return " ".join(out).strip(), unsure, confirmed


# STORED ONCE (curator, 2026-12-20: "are we caching this?"). What the listener
# heard is kept in the same table as YouTube's transcripts (video_transcripts,
# id "instagram:<code>", source "listen:<model>"), so the same reel imported
# again - by anyone - is not downloaded or listened to again. Each word is kept
# WITH its probability and timing (JSON in text_gz), because the "(?)" marks are
# decided at read time against the dish's recipes, which grow.
def _store_key(url: str) -> Optional[str]:
    code = instagram_code(url)
    return f"instagram:{code}" if code else None


def _stored(key: str):
    """-> (words, duration_s, speech_s, model) or None."""
    try:
        import gzip
        from types import SimpleNamespace as NS
        from intake.youtube_source import _caption_db
        with _caption_db() as conn:
            row = conn.execute("SELECT text_gz, source FROM video_transcripts WHERE video_id = ?",
                               (key,)).fetchone()
        if not row:
            return None
        doc = json.loads(gzip.decompress(bytes(row[0])).decode("utf-8"))
        words = [NS(text=w[0], probability=w[1], start_ms=w[2], end_ms=w[3]) for w in doc["words"]]
        return words, doc.get("duration_s", 0.0), doc.get("speech_s", 0.0), (row[1] or "").removeprefix("listen:")
    except Exception:  # noqa: BLE001 - the store is a convenience
        return None


def _store(key: str, words, duration_s: float, speech_s: float, model: str) -> None:
    try:
        import gzip
        from datetime import datetime, timezone
        from input.pipeline import db as db_lib
        from intake.youtube_source import _caption_db
        doc = {"words": [[w.text, w.probability, w.start_ms, w.end_ms] for w in words],
               "duration_s": duration_s, "speech_s": speech_s}
        with _caption_db() as conn:
            conn.execute(db_lib.sql(
                "INSERT OR REPLACE INTO video_transcripts VALUES (?,?,?,?,?,?,?)",
                "INSERT INTO video_transcripts VALUES (%s,%s,%s,%s,%s,%s,%s) "
                "ON CONFLICT (video_id) DO UPDATE SET language = excluded.language, "
                "is_generated = excluded.is_generated, words = excluded.words, "
                "text_gz = excluded.text_gz, source = excluded.source, "
                "fetched_at = excluded.fetched_at"),
                (key, "en", 1, len(words), gzip.compress(json.dumps(doc).encode("utf-8")),
                 f"listen:{model}", datetime.now(timezone.utc).isoformat()))
    except Exception:  # noqa: BLE001
        pass


def _finish(url: str, caption: str, words, *, duration_s: float, speech_s: float, model: str,
            t0: float, stored: bool, log: Callable[[str], None]) -> Heard:
    from intake import spoken_vocab
    plain = " ".join(w.text for w in words)
    dish, known = spoken_vocab.known_words_for(caption, plain, log=log)
    text, unsure, confirmed = mark_unsure(words, known, spoken_vocab.fold)
    heard = Heard(text=text or plain, words=len(words), unsure=unsure, duration_s=round(duration_s, 1),
                  speech_s=round(speech_s, 1), seconds=round(time.time() - t0, 1), model=model,
                  dish=dish, confirmed=confirmed)
    log(f"[LISTEN] {url[:80]}: {heard.words} words from {heard.duration_s} s "
        f"in {heard.seconds} s ({'stored' if stored else heard.model}); dish: {dish or 'none named'} "
        f"({len(known)} words); confirmed: {', '.join(confirmed) or 'none'}; "
        f"unsure: {', '.join(unsure) or 'none'}")
    return heard


def listen(url: str, *, caption: str = "", log: Callable[[str], None] = print) -> Optional[Heard]:
    """Fetch the post's video, listen, delete. None when there is no video or
    anything fails; the caller keeps the caption. `caption` helps name the dish
    whose recipes confirm unsure words (intake/spoken_vocab.py). A post heard
    before is read from the store, not listened to again."""
    t0 = time.time()
    key = _store_key(url)
    hit = _stored(key) if key else None
    if hit:
        words, dur, speech, model = hit
        return _finish(url, caption, words, duration_s=dur, speech_s=speech, model=model,
                       t0=t0, stored=True, log=log)
    try:
        video = instagram_video_url(url)
    except Exception as e:  # noqa: BLE001 - listening is a courtesy over the caption
        log(f"[LISTEN] embed page failed for {url[:80]}: {type(e).__name__}: {e}")
        return None
    if not video:
        log(f"[LISTEN] no video file on {url[:80]} (a photo post, private, or the page changed)")
        return None
    path = None
    try:
        import requests
        from voicekit import stt
        with requests.get(video, headers={"User-Agent": _UA}, timeout=60, stream=True) as r:
            r.raise_for_status()
            fd, path = tempfile.mkstemp(suffix=".mp4", prefix="bcc_listen_")
            size = 0
            with os.fdopen(fd, "wb") as f:
                for chunk in r.iter_content(1 << 20):
                    size += len(chunk)
                    if size > MAX_BYTES:
                        log(f"[LISTEN] video over {MAX_BYTES >> 20} MB, not listened to")
                        return None
                    f.write(chunk)
        t = stt.transcribe_long(path)
        dur = (t.stats.get("audio_ms") or 0) / 1000
        if dur > MAX_SECONDS:
            log(f"[LISTEN] {dur:.0f} s is not a recipe clip; transcript dropped")
            return None
        if not t.text:
            log(f"[LISTEN] nothing said ({t.reason}) in {dur:.0f} s of {url[:80]}")
            return None
        speech = (t.stats.get("speech_ms") or 0) / 1000
        if key:
            _store(key, t.words, dur, speech, stt.LONG_MODEL)
        return _finish(url, caption, t.words, duration_s=dur, speech_s=speech,
                       model=stt.LONG_MODEL, t0=t0, stored=False, log=log)
    except Exception as e:  # noqa: BLE001
        log(f"[LISTEN] failed on {url[:80]}: {type(e).__name__}: {e}")
        return None
    finally:
        if path:
            try:
                os.remove(path)
            except OSError:
                pass


def transcript_section(heard: Heard) -> str:
    """The staged markdown section the extractor reads beside the caption."""
    note = (f"heard by our listener from {heard.duration_s:.0f} s of video, {heard.words} words"
            + ("; a word followed by (?) is one it was unsure of" if heard.unsure else ""))
    return f"\n## Spoken in the video ({note})\n\n{heard.text}\n"
