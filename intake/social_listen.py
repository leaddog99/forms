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


# What is KEPT (curator, 2026-12-20: "after i got the transcript why do i need
# to keep the source voice words confidence etc"): only text. The store holds
# the transcript with every low-scoring content word already marked "(?)"; the
# book check (intake/spoken_vocab.py) removes the marks from words the dish's
# recipes use, at read time, so the marks still improve as the book grows. No
# per-word scores, no timing. The recipe keeps the checked transcript and a
# `spoken` flag; everything else is a log line.
_MARK = " (?)"


@dataclass
class Heard:
    text: str                       # the transcript, unsure words marked "(?)"
    unsure: list[str] = field(default_factory=list)

    @property
    def words(self) -> int:
        return len(self.text.split())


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


def mark_candidates(words) -> str:
    """The transcript from voicekit Words, every low-scoring content word
    followed by " (?)". This marked text is what is stored."""
    out = []
    for w in words:
        t = w.text
        core = re.sub(r"^\W+|\W+$", "", t)
        if (core and len(core) >= 3 and core.lower() not in FILLER
                and not core.isdigit() and w.probability < UNSURE_BELOW):
            i = t.rfind(core) + len(core)
            t = f"{t[:i]}{_MARK}{t[i:]}"
        out.append(t)
    return " ".join(out).strip()


def confirm(text: str, known: frozenset, fold=str.lower) -> tuple[str, list[str], list[str]]:
    """Remove the mark from each word the dish's recipes use.
    -> (text, still unsure, confirmed)."""
    unsure, confirmed = [], []

    def one(m: re.Match) -> str:
        word = m.group(1)
        if fold(word) in known:
            confirmed.append(word)
            return word
        unsure.append(word)
        return m.group(0)

    return re.sub(r"([^\W\d_][\w'-]*)" + re.escape(_MARK), one, text), unsure, confirmed


# STORED ONCE (curator, 2026-12-20: "are we caching this?"): the marked text, in
# the same table as YouTube's transcripts (video_transcripts, id
# "instagram:<code>", source "listen:<model>"), so a reel imported again - by
# anyone - is not downloaded or listened to again.
def _store_key(url: str) -> Optional[str]:
    code = instagram_code(url)
    return f"instagram:{code}" if code else None


def _stored(key: str) -> Optional[str]:
    try:
        import gzip
        from intake.youtube_source import _caption_db
        with _caption_db() as conn:
            row = conn.execute("SELECT text_gz FROM video_transcripts WHERE video_id = ?",
                               (key,)).fetchone()
        return gzip.decompress(bytes(row[0])).decode("utf-8") if row else None
    except Exception:  # noqa: BLE001 - the store is a convenience
        return None


def _store(key: str, text: str, model: str) -> None:
    try:
        import gzip
        from datetime import datetime, timezone
        from input.pipeline import db as db_lib
        from intake.youtube_source import _caption_db
        with _caption_db() as conn:
            conn.execute(db_lib.sql(
                "INSERT OR REPLACE INTO video_transcripts VALUES (?,?,?,?,?,?,?)",
                "INSERT INTO video_transcripts VALUES (%s,%s,%s,%s,%s,%s,%s) "
                "ON CONFLICT (video_id) DO UPDATE SET language = excluded.language, "
                "is_generated = excluded.is_generated, words = excluded.words, "
                "text_gz = excluded.text_gz, source = excluded.source, "
                "fetched_at = excluded.fetched_at"),
                (key, "en", 1, len(text.split()), gzip.compress(text.encode("utf-8")),
                 f"listen:{model}", datetime.now(timezone.utc).isoformat()))
    except Exception:  # noqa: BLE001
        pass


def _hear(url: str, log: Callable[[str], None]) -> Optional[str]:
    """Fetch the video, listen, delete. -> the marked transcript, or None."""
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
        log(f"[LISTEN] heard {len(t.words)} words from {dur:.0f} s of {url[:80]} ({stt.LONG_MODEL})")
        text = mark_candidates(t.words) or t.text
        key = _store_key(url)
        if key:
            _store(key, text, stt.LONG_MODEL)
        return text
    except Exception as e:  # noqa: BLE001
        log(f"[LISTEN] failed on {url[:80]}: {type(e).__name__}: {e}")
        return None
    finally:
        if path:
            try:
                os.remove(path)
            except OSError:
                pass


def listen(url: str, *, caption: str = "", log: Callable[[str], None] = print) -> Optional[Heard]:
    """What the cook said in the post's video, unsure words marked "(?)"; None
    when there is no video or anything fails (the caller keeps the caption). A
    post heard before comes from the store. `caption` helps name the dish whose
    recipes confirm unsure words (intake/spoken_vocab.py)."""
    t0 = time.time()
    key = _store_key(url)
    marked = _stored(key) if key else None
    stored = marked is not None
    if marked is None:
        marked = _hear(url, log)
    if not marked:
        return None
    from intake import spoken_vocab
    plain = marked.replace(_MARK, "")
    dish, known = spoken_vocab.known_words_for(caption, plain, log=log)
    text, unsure, confirmed = confirm(marked, known, spoken_vocab.fold)
    log(f"[LISTEN] {url[:80]}: {len(text.split())} words in {time.time() - t0:.1f} s"
        f"{' (stored)' if stored else ''}; dish: {dish or 'none named'} ({len(known)} words); "
        f"confirmed: {', '.join(confirmed) or 'none'}; unsure: {', '.join(unsure) or 'none'}")
    return Heard(text=text, unsure=unsure)


def transcript_section(heard: Heard) -> str:
    """The staged markdown section the extractor reads beside the caption."""
    note = (f"heard by our listener, {heard.words} words"
            + ("; a word followed by (?) is one it was unsure of" if heard.unsure else ""))
    return f"\n## Spoken in the video ({note})\n\n{heard.text}\n"
