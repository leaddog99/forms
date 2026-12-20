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
    # word (lower case) -> URL of a ~3 s mp3 of the cook saying it, for each
    # word still marked: the form's play button and correction box.
    clips: dict[str, str] = field(default_factory=dict)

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


def mark_candidates(words) -> tuple[str, list[tuple[str, int, int]]]:
    """The transcript from voicekit Words, every low-scoring content word
    followed by " (?)". This marked text is what is stored. Also -> each marked
    word with its timing (start_ms, end_ms), used once to cut its clip."""
    out, marked = [], []
    for w in words:
        t = w.text
        core = re.sub(r"^\W+|\W+$", "", t)
        if (core and len(core) >= 3 and core.lower() not in FILLER
                and not core.isdigit() and w.probability < UNSURE_BELOW):
            i = t.rfind(core) + len(core)
            t = f"{t[:i]}{_MARK}{t[i:]}"
            marked.append((core, int(w.start_ms), int(w.end_ms)))
        out.append(t)
    return " ".join(out).strip(), marked


# THE CLIP OF EACH UNSURE WORD (curator 12-20: "create a clip of the word in
# question and a play symbol allowing the modification inline"). Cut while the
# video is still on disk - the only time we have its audio - from a second
# before the word to a second after, so the person hears it in its phrase. One
# clip per distinct word (its first saying), ~12 KB each, only for marked words:
# never the whole audio. Kept in the image store under audio/.
CLIP_PAD_MS = 1000


def _cut_clips(path: str, code: str, marked: list[tuple[str, int, int]],
               log: Callable[[str], None]) -> dict[str, str]:
    clips: dict[str, str] = {}
    try:
        import uuid
        from voicekit import audio
        from input.pipeline.image_store import get_image_store
        store = get_image_store()
        for word, start, end in marked:
            key = word.lower()
            if key in clips:
                continue
            mp3 = audio.cut(path, start - CLIP_PAD_MS, end + CLIP_PAD_MS)
            if not mp3:
                continue
            safe = re.sub(r"[^a-z0-9]+", "-", key).strip("-") or "word"
            clips[key] = store.put(f"audio/listen/{code}/{safe}-{uuid.uuid4().hex[:8]}.mp3", mp3,
                                   content_type="audio/mpeg")
    except Exception as e:  # noqa: BLE001 - the clips are a courtesy over the text
        log(f"[LISTEN] clips skipped: {type(e).__name__}: {e}")
    return clips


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


def _stored(key: str) -> Optional[dict]:
    """-> {"text": marked transcript, "clips": {word: url}} or None. A plain-text
    entry (before clips, 2026-12-20) reads as text with no clips."""
    try:
        import gzip
        from intake.youtube_source import _caption_db
        with _caption_db() as conn:
            row = conn.execute("SELECT text_gz FROM video_transcripts WHERE video_id = ?",
                               (key,)).fetchone()
        if not row:
            return None
        raw = gzip.decompress(bytes(row[0])).decode("utf-8")
        if raw.startswith("{"):
            doc = json.loads(raw)
            return {"text": doc.get("text") or "", "clips": doc.get("clips") or {},
                    "corrections": doc.get("corrections") or []}
        return {"text": raw, "clips": {}}
    except Exception:  # noqa: BLE001 - the store is a convenience
        return None


def _store(key: str, doc: dict, model: str) -> None:
    text = doc.get("text") or ""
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
                (key, "en", 1, len(text.split()), gzip.compress(json.dumps(doc).encode("utf-8")),
                 f"listen:{model}", datetime.now(timezone.utc).isoformat()))
    except Exception:  # noqa: BLE001
        pass


# CORRECTIONS ARE WRITTEN BACK (curator 12-20: yes to the write-back). A staff
# correction of a heard word ("tamarind (?)" -> "cannellini") goes into this
# post's stored transcript, so everyone who imports the reel afterwards gets the
# right word with no mark: one correction per reel, not one per person. The
# caller decides who may write back (staff only: one member's guess must not
# change what every later importer sees). Each correction is noted (word, to,
# by, at) - a few bytes, and the only way to see who changed a heard word.
def correct(url: str, word: str, replacement: str, *, by: Optional[int] = None) -> bool:
    """Replace "word (?)" with `replacement` in the post's stored transcript
    and drop that word's clip. -> True when the store changed."""
    key = _store_key(url)
    word, replacement = (word or "").strip(), (replacement or "").strip()
    if not key or not word or not replacement or len(replacement) > 80:
        return False
    doc = _stored(key)
    if not doc:
        return False
    pat = re.compile(r"(?<![\w])" + re.escape(word) + re.escape(_MARK), re.I)
    new_text = pat.sub(replacement, doc["text"])
    if new_text == doc["text"]:
        return False
    from datetime import datetime, timezone
    clips = {k: v for k, v in (doc.get("clips") or {}).items() if k != word.lower()}
    notes = list(doc.get("corrections") or [])
    notes.append({"word": word, "to": replacement, "by": by,
                  "at": datetime.now(timezone.utc).isoformat(timespec="seconds")})
    _store(key, {"text": new_text, "clips": clips, "corrections": notes}, "corrected")
    return True


def _hear(url: str, log: Callable[[str], None]) -> Optional[dict]:
    """Fetch the video, listen, cut the unsure words' clips, delete.
    -> {"text": marked transcript, "clips": {word: url}}, or None."""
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
        text, marked = mark_candidates(t.words)
        clips = _cut_clips(path, instagram_code(url) or "post", marked, log)
        log(f"[LISTEN] heard {len(t.words)} words from {dur:.0f} s of {url[:80]} "
            f"({stt.LONG_MODEL}); {len(clips)} clip(s)")
        doc = {"text": text or t.text, "clips": clips}
        key = _store_key(url)
        if key:
            _store(key, doc, stt.LONG_MODEL)
        return doc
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
    """What the cook said in the post's video, unsure words marked "(?)" with a
    clip of each; None when there is no video or anything fails (the caller
    keeps the caption). A post heard before comes from the store. `caption`
    helps name the dish whose recipes confirm unsure words
    (intake/spoken_vocab.py)."""
    t0 = time.time()
    key = _store_key(url)
    doc = _stored(key) if key else None
    stored = doc is not None
    if doc is None:
        doc = _hear(url, log)
    if not doc or not doc.get("text"):
        return None
    marked, all_clips = doc["text"], doc.get("clips") or {}
    from intake import spoken_vocab
    plain = marked.replace(_MARK, "")
    dish, known = spoken_vocab.known_words_for(caption, plain, log=log)
    text, unsure, confirmed = confirm(marked, known, spoken_vocab.fold)
    clips = {w.lower(): all_clips[w.lower()] for w in unsure if w.lower() in all_clips}
    log(f"[LISTEN] {url[:80]}: {len(text.split())} words in {time.time() - t0:.1f} s"
        f"{' (stored)' if stored else ''}; dish: {dish or 'none named'} ({len(known)} words); "
        f"confirmed: {', '.join(confirmed) or 'none'}; unsure: {', '.join(unsure) or 'none'}; "
        f"clips: {len(clips)}")
    return Heard(text=text, unsure=unsure, clips=clips)


def transcript_section(heard: Heard) -> str:
    """The staged markdown section the extractor reads beside the caption."""
    note = (f"heard by our listener, {heard.words} words"
            + ("; a word followed by (?) is one it was unsure of" if heard.unsure else ""))
    return f"\n## Spoken in the video ({note})\n\n{heard.text}\n"
