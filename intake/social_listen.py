"""Listen to a social video whose caption does not hold the recipe.

A Stanley Tucci reel's whole caption was "minestrone."; the recipe was what he
said over two and a half minutes (curator, 2026-12-20: "we need a path that
listens to the vid"). This is that path, for Instagram reels and (same day)
Facebook reels and videos and TikTok videos, and (2026-12-22) a YouTube video
whose description, comments and captions hold no recipe - only when the person
asks, from the live import's "Listen to the video" button, never in a batch:

    1. videokit.media downloads the post's audio to a temp file (how each
       platform names its file is recorded there);
    2. it is listened to on this machine (voicekit.stt.transcribe_long: local
       Whisper, no audio leaves BAILEY, no charge) and deleted. We keep the
       words, never the video;
    3. words the listener was unsure of are marked "(?)" and clipped
       (voicekit.stt.mark_unsure, voicekit.audio.word_clips), so a misheard bean
       ("tamarind beans": three models heard three different words) reaches
       the form as a question, not a fact; words the dish's recipes use are
       then confirmed (intake/spoken_vocab.py).

Anything that fails returns None and the import goes on with the caption.
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field
from typing import Callable, Optional

from videokit import ids, media


def max_seconds() -> int:
    """The longest video worth listening to (setting listen_max_minutes)."""
    try:
        from input.pipeline.system_config import get_setting
        return int(float(get_setting("listen_max_minutes", 20)) * 60)
    except Exception:  # noqa: BLE001
        return 20 * 60

# What is KEPT (curator, 2026-12-20: "after i got the transcript why do i need
# to keep the source voice words confidence etc"): only text. The store holds
# the transcript with every low-scoring content word already marked "(?)"; the
# book check (intake/spoken_vocab.py) removes the marks from words the dish's
# recipes use, at read time, so the marks still improve as the book grows. No
# per-word scores, no timing. The recipe keeps the checked transcript and a
# `spoken` flag; everything else is a log line.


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


# THE CLIP OF EACH UNSURE WORD (curator 12-20: "create a clip of the word in
# question and a play symbol allowing the modification inline"). Cut while the
# video is still on disk - the only time we have its audio - from a second
# before the word to a second after, so the person hears it in its phrase. One
# clip per distinct word (its first saying), ~12 KB each, only for marked words:
# never the whole audio. Cut by voicekit.audio.word_clips; kept in the image store
# under audio/.
def _store_clips(path: str, code: str, marked, log: Callable[[str], None]) -> dict[str, str]:
    """-> {word: image-store URL of its clip}."""
    out: dict[str, str] = {}
    try:
        import uuid
        from voicekit import audio
        from input.pipeline.image_store import get_image_store
        store = get_image_store()
        for key, mp3 in audio.word_clips(path, marked).items():
            safe = re.sub(r"[^a-z0-9]+", "-", key).strip("-") or "word"
            out[key] = store.put(f"audio/listen/{code}/{safe}-{uuid.uuid4().hex[:8]}.mp3", mp3,
                                 content_type="audio/mpeg")
    except Exception as e:  # noqa: BLE001 - the clips are a courtesy over the text
        log(f"[LISTEN] clips skipped: {type(e).__name__}: {e}")
    return out


# STORED ONCE (curator, 2026-12-20: "are we caching this?"): the marked text, in
# the same table as YouTube's transcripts (video_transcripts, id
# "instagram:<code>", source "listen:<model>"), so a reel imported again - by
# anyone - is not downloaded or listened to again.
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
    word, replacement = (word or "").strip(), (replacement or "").strip()
    if not word or not replacement or len(replacement) > 80:
        return False
    key = ids.video_key(media.resolve_link(url))
    if not key:
        return False
    doc = _stored(key)
    if not doc:
        return False
    from voicekit import stt
    new_text = stt.correct_marked(doc["text"], word, replacement)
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
    key = ids.video_key(url)
    try:
        with media.download(url, kind="audio", max_seconds=max_seconds(), log=log) as path:
            if not path:
                return None
            from voicekit import stt
            t = stt.transcribe_long(path)
            dur = (t.stats.get("audio_ms") or 0) / 1000
            if dur > max_seconds():
                log(f"[LISTEN] {dur:.0f} s is not a recipe clip; transcript dropped")
                return None
            if not t.text:
                log(f"[LISTEN] nothing said ({t.reason}) in {dur:.0f} s of {url[:80]}")
                return None
            text, marked = stt.mark_unsure(t.words)
            clips = _store_clips(path, (key or "post").replace(":", "/"), marked, log)
        log(f"[LISTEN] heard {len(t.words)} words from {dur:.0f} s of {url[:80]} "
            f"({stt.LONG_MODEL}); {len(clips)} clip(s)")
        doc = {"text": text or t.text, "clips": clips}
        if key:
            _store(key, doc, stt.LONG_MODEL)
        return doc
    except Exception as e:  # noqa: BLE001 - listening is a courtesy over the caption
        log(f"[LISTEN] failed on {url[:80]}: {type(e).__name__}: {e}")
        return None


def listen(url: str, *, caption: str = "", log: Callable[[str], None] = print) -> Optional[Heard]:
    """What the cook said in the post's video, unsure words marked "(?)" with a
    clip of each; None when there is no video or anything fails (the caller
    keeps the caption). A post heard before comes from the store. `caption`
    helps name the dish whose recipes confirm unsure words
    (intake/spoken_vocab.py)."""
    t0 = time.time()
    # A short link (vm.tiktok.com, fb.watch) becomes the full link first, so a
    # video imported both ways is heard and stored once.
    url = media.resolve_link(url, log=log)
    key = ids.video_key(url)
    doc = _stored(key) if key else None
    stored = doc is not None
    if doc is None:
        doc = _hear(url, log)
    if not doc or not doc.get("text"):
        return None
    marked, all_clips = doc["text"], doc.get("clips") or {}
    from intake import spoken_vocab
    from voicekit import stt
    plain = marked.replace(stt.MARK, "")
    dish, known = spoken_vocab.known_words_for(caption, plain, log=log)
    text, unsure, confirmed = stt.confirm_known(marked, known, fold=spoken_vocab.fold)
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
