"""Write a cook's biography from pages we can point to, and check it.

    python -m intake.chef_bios --seed --ethnicity Greek --top 10     # make chef rows from the most-credited authors
    python -m intake.chef_bios --write --top 10                      # write biographies for chefs that have none
    python -m intake.chef_bios --write --name "Diane Kochilas" --force

How one biography is made:
  1. FIND the sources (`gather_pages`): the "about" page of the cook's home site and
     the author link on one of their own recipe pages; the cook's Wikipedia summary
     (taken only when the entry is plainly about food); and what we already hold
     about their home site (`domains.story`). Plain free fetches. With no source at
     all the cook is recorded as `no_source` and nothing is written.
  2. WRITE: one model call, given only those pages' text, returns the short and the
     longer biography, the name in Latin script, and whether this is a person, a
     team or a site. It is told to return nothing where the pages say nothing.
  3. CHECK: a second call reads every statement against the same text. One
     unsupported statement holds the biography back (`needs_review`).
The pages used are stored in `bio_sources`. A photo found with them is copied into
our own image store (the common image path, folder chef-photos), used at once, and
flagged for a curator's look; the authors editor filters on that flag.
"""
from __future__ import annotations

import collections
import json
import re
import sqlite3
from typing import Any, Callable, Optional
from urllib.parse import urljoin, urlparse

from input.pipeline import chefs as _chefs

METHOD_ID = "chef_bio_v2"
MODEL = "claude-sonnet-4-6"
_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36"
_ABOUT = re.compile(r"\babout|\bbio\b|biograph|who[- ]?(we|i)[- ]?a|our[- ]story|\bmeet\b|σχετικά|βιογραφ|ποια είμαι|ποιοι είμαστε", re.I)
_FOOD = re.compile(r"cook|chef|food|culinar|recipe|restaur|gastronom|baker|cuisine|μάγειρ|σεφ|γαστρονομ|συνταγ|ζαχαροπλ", re.I)
_WIKI_UA = "recipe-research-script/1.0"
_AUTHOR = re.compile(r"/(author|authors|contributor|chef|profile|people|syntaktes|sef)/", re.I)
_MAX_PAGE_CHARS = 9000
_MAX_PAGE_BYTES = 3_000_000


# ------------------------------------------------------------------- the authors

def _author_name(d: dict) -> str:
    a = d.get("author")
    if isinstance(a, list):
        a = a[0] if a else None
    n = str((a.get("name") if isinstance(a, dict) else a) or "").strip()
    return "" if n.lower().startswith(("http://", "https://", "www.")) else n


def _host(d: dict) -> str:
    try:
        return ((d.get("_source") or {}).get("originalUrl") or "").split("/")[2].removeprefix("www.")
    except Exception:
        return ""


def credited_authors(conn: sqlite3.Connection, ethnicity: Optional[str] = None) -> list[dict]:
    """Every credited author in the master library (optionally only under dishes of
    one ethnicity), most recipes first: [{name, count, home_domain, sample_url}]."""
    dishes = None
    if ethnicity:
        dishes = {r[0] for r in conn.execute("SELECT name FROM dishes WHERE lower(ethnicity) LIKE ?",
                                             (f"%{ethnicity.lower()}%",))}
    count, hosts, sample = collections.Counter(), collections.defaultdict(collections.Counter), {}
    # On Postgres only the three fields read below, not whole documents
    # (docs/postgres-optimization-log.md F2).
    from input.pipeline import db as db_lib
    for (data,) in conn.execute(db_lib.sql(
            "SELECT data FROM master_recipes",
            "SELECT jsonb_build_object('author', data->'author', '_source', data->'_source', "
            "'_master', data->'_master') FROM master_recipes")):
        try:
            d = data if isinstance(data, dict) else json.loads(data)
        except Exception:
            continue
        if dishes is not None and (d.get("_master") or {}).get("dish") not in dishes:
            continue
        n, h = _author_name(d), _host(d)
        if not n:
            continue
        count[n] += 1
        if h:
            hosts[n][h] += 1
            if "youtube." not in h:
                sample.setdefault((n, h), (d.get("_source") or {}).get("originalUrl"))
    out = []
    for n, k in count.most_common():
        web = [(h, c) for h, c in hosts[n].most_common() if "youtube." not in h]
        home = (web or hosts[n].most_common() or [("", 0)])[0][0]
        out.append({"name": n, "count": k, "home_domain": home, "sample_url": sample.get((n, home))})
    return out


def seed(conn: sqlite3.Connection, ethnicity: Optional[str], top: int, log: Callable[[str], None] = print) -> list[str]:
    """Create a chef row for each of the `top` most-credited authors that has none.
    Add-only: an existing chef is left exactly as it is."""
    _chefs.ensure_chefs_table(conn)
    index = _chefs.author_index(conn)
    made = []
    for a in credited_authors(conn, ethnicity)[:top]:
        if _chefs.credit_key(a["name"]) in index:
            continue
        _chefs.upsert_chef(conn, a["name"], home_domain=a["home_domain"], recipe_count=a["count"],
                           sample_url=a["sample_url"] or None)
        made.append(a["name"])
        log(f"[CHEF] added {a['name']} ({a['count']} recipes, {a['home_domain']})")
    return made


# --------------------------------------------------------------------- the pages

def _get(url: str) -> Optional[tuple[str, str]]:
    """(final url, html) by a plain free fetch, or None."""
    import requests
    if not _chefs.is_public_http_url(url):          # a home site is typed by a person: never fetch a private address
        return None
    try:
        with requests.get(url, headers={"User-Agent": _UA, "Accept-Language": "en,el;q=0.8"}, timeout=20, stream=True) as r:
            if r.status_code != 200 or "html" not in (r.headers.get("content-type") or "html"):
                return None
            if not _chefs.is_public_http_url(r.url):  # nor follow a redirect onto one
                return None
            body = b""
            for chunk in r.iter_content(65536):
                body += chunk
                if len(body) > _MAX_PAGE_BYTES:
                    break
            enc = r.encoding if (r.encoding or "").lower() not in ("iso-8859-1", "") else None
            try:
                return r.url, body.decode(enc or "utf-8", errors="replace")
            except LookupError:
                return r.url, body.decode("utf-8", errors="replace")
    except Exception:
        pass
    return None


def _page_text(html: str) -> tuple[str, str, list[tuple[str, str]]]:
    """(readable text, og:image, [(link text, href)]) from a page."""
    from bs4 import BeautifulSoup
    soup = BeautifulSoup(html, "html.parser")
    og = soup.find("meta", attrs={"property": "og:image"})
    image = (og.get("content") or "").strip() if og else ""
    links = [(a.get_text(" ", strip=True)[:80], a["href"]) for a in soup.find_all("a", href=True)]
    for t in soup(["script", "style", "noscript", "svg", "form", "nav", "footer", "header", "aside"]):
        t.decompose()
    main = soup.find("main") or soup.find("article") or soup.body or soup
    text = re.sub(r"\n{3,}", "\n\n", main.get_text("\n", strip=True))
    return text, image, links


def find_pages(home_domain: str, sample_url: Optional[str], name: str) -> list[dict]:
    """Up to two pages about the cook: [{url, text, image, how}]."""
    pages, seen = [], set()

    def take(url: str, how: str) -> bool:
        key = url.split("#")[0].rstrip("/")
        if key in seen or len(pages) >= 2:        # two pages from the cook's own site, at most
            return False
        seen.add(key)
        got = _get(url)
        if not got:
            return False
        text, image, _ = _page_text(got[1])
        if len(text) < 300:
            return False
        pages.append({"url": got[0], "text": text[:_MAX_PAGE_CHARS], "image": image, "how": how})
        return True

    # the author's own page, linked from one of their recipes
    if sample_url:
        got = _get(sample_url)
        if got:
            _, _, links = _page_text(got[1])
            first = name.split()[0].casefold() if name.split() else ""
            for text, href in links:
                full = urljoin(got[0], href)
                if urlparse(full).netloc.removeprefix("www.") != urlparse(got[0]).netloc.removeprefix("www."):
                    continue
                if _AUTHOR.search(full) or (first and first in text.casefold() and _ABOUT.search(full)):
                    if take(full, "the author link on one of their recipes"):
                        break
    # the site's about page
    if home_domain:
        got = _get(f"https://{home_domain}/") or _get(f"https://www.{home_domain}/")
        if got:
            _, _, links = _page_text(got[1])
            ranked = []
            for text, href in links:
                full = urljoin(got[0], href)
                if urlparse(full).netloc.removeprefix("www.") != urlparse(got[0]).netloc.removeprefix("www."):
                    continue
                path = urlparse(full).path
                if _ABOUT.search(path) or _ABOUT.search(text):
                    ranked.append((0 if re.search(r"about|σχετικ|βιογραφ", path + " " + text, re.I) else 1, len(path), full))
            for _, _, full in sorted(set(ranked))[:4]:
                if take(full, "the site's about page"):
                    break
    return pages


def wikipedia_page(name: str) -> Optional[dict]:
    """The cook's Wikipedia summary as a source page, or None. English first, then
    Greek for a name in Greek script. Taken only when the entry is a single article
    (not a list of people sharing the name) and is plainly about food, so a
    namesake in another field is not mistaken for the cook. Its picture is freely
    licensed, which a cook's own site photo is not."""
    import requests
    clean = re.sub(r",\s*(MS|RD|RDN|PhD|MD|MSc|CNS)\b.*$", "", name or "").strip()
    if not clean or len(clean.split()) < 2:
        return None
    langs = ["el", "en"] if re.search(r"[\u0370-\u03ff]", clean) else ["en"]
    for lang in langs:
        try:
            r = requests.get(f"https://{lang}.wikipedia.org/api/rest_v1/page/summary/{clean.replace(' ', '_')}",
                             headers={"User-Agent": _WIKI_UA}, timeout=20)
            if r.status_code != 200:
                continue
            j = r.json()
        except Exception:
            continue
        text = (j.get("extract") or "").strip()
        if j.get("type") != "standard" or len(text) < 80 or not _FOOD.search(text + " " + (j.get("description") or "")):
            continue
        url = ((j.get("content_urls") or {}).get("desktop") or {}).get("page") or f"https://{lang}.wikipedia.org/wiki/{clean.replace(' ', '_')}"
        return {"url": url, "text": text, "image": ((j.get("thumbnail") or {}).get("source") or ""), "how": "Wikipedia",
                "free_image": True}
    return None


def site_record_page(conn: sqlite3.Connection, home_domain: str) -> Optional[dict]:
    """What we already hold about the cook's home site (`domains.story` and what it
    is known for), as a source. It describes the SITE; the writer may use it for a
    cook only where it names them."""
    if not home_domain:
        return None
    try:
        row = conn.execute("SELECT display_name, story, known_for, country, cuisine_focus FROM domains "
                           "WHERE domain IN (?, ?) LIMIT 1", (home_domain, "www." + home_domain)).fetchone()
    except Exception:
        row = None
    if not row or not (row[1] or "").strip():
        return None
    extra = "; ".join(f"{k}: {v}" for k, v in (("known for", row[2]), ("country", row[3]), ("cuisine", row[4])) if v)
    return {"url": f"our site record for {home_domain}", "image": "", "how": "our site record",
            "text": f"SITE: {row[0] or home_domain}\n{row[1].strip()}" + (f"\n{extra}" if extra else "")}


def gather_pages(conn: sqlite3.Connection, chef: dict) -> list[dict]:
    """Every source for one cook, best first: their own pages, Wikipedia, our site record."""
    sample = (chef.get("sample_url") or "").strip() or None
    pages = find_pages(chef.get("home_domain") or "", sample if sample and sample.startswith("http") else None, chef["name"])
    for nm in dict.fromkeys([chef.get("display_name") or "", chef["name"], *chef.get("aliases", [])]):
        wiki = wikipedia_page(nm) if nm else None
        if wiki:
            pages.append(wiki)
            break
    rec = site_record_page(conn, chef.get("home_domain") or "")
    if rec:
        pages.append(rec)
    return pages


# ------------------------------------------------------------- write and check

_WRITE_TOOL = {"name": "report_bio", "description": "The biography, written only from the pages given.",
               "input_schema": {"type": "object", "properties": {
                   "about_this_cook": {"type": "boolean", "description": "False if the pages are not about this cook or this site at all."},
                   "kind": {"type": "string", "enum": list(_chefs.KINDS)},
                   "name_latin": {"type": "string", "description": "The name in Latin script as the pages themselves write it; if they give only Greek script, a standard transliteration. Without titles or credentials."},
                   "bio_short": {"type": "string", "description": "One phrase, at most 20 words, no full stop needed: who this is. Empty if the pages do not say."},
                   "bio": {"type": "string", "description": "Two or three sentences, at most 70 words: who the cook is, where they cook or write from, what they are known for. Empty if the pages do not say."}},
                   "required": ["about_this_cook", "kind", "name_latin", "bio_short", "bio"]}}

_WRITE_SYSTEM = (
    "You write short biographies of cooks for a cookbook that credits them. A biography is a claim about a real "
    "person, so you write ONLY what the pages you are given state. You are given the name a recipe is credited "
    "to and the text of one or two pages from the cook's own site.\n\n"
    "RULES.\n"
    "1. Every fact must be stated on the pages: where they are from or based, their training or profession, "
    "books, television, awards, what they cook. If the pages do not state it, leave it out. Never fill in from "
    "what you may know of this person.\n"
    "2. Our own words, third person, plain and factual. No praise words (renowned, beloved, acclaimed, "
    "celebrated, passionate) unless you are reporting a specific named award or title.\n"
    "3. No numbers that the page does not give exactly. No dates unless given.\n"
    "4. Say what kind of author this is: a person, a team of named cooks, or a site with no named cook.\n"
    "5. If the pages are about someone or something else, set about_this_cook false and leave the texts empty.\n"
    "6. A thin page gives a thin biography. One true line is better than three guessed ones. But a biography "
    "must say something about the PERSON: if all the pages show is that this name publishes recipes on a site, "
    "that is not a biography; return both texts empty.\n"
    "7. Sources differ. The cook's own page and Wikipedia speak about the cook. 'Our site record' describes the "
    "SITE: use it for a person only where it names them, and freely when the author IS the site.\n"
    "8. name_latin: spell the name exactly as the cook's own pages or Wikipedia spell it in Latin script.")

_CHECK_TOOL = {"name": "report_check", "description": "The check of the biography against the pages.",
               "input_schema": {"type": "object", "properties": {
                   "reasoning": {"type": "string"},
                   "unsupported": {"type": "array", "items": {"type": "string"},
                                   "description": "Each statement in the biography that the pages do not state. Empty if all are supported."},
                   "wrong_person": {"type": "boolean", "description": "True if the pages are not about the credited cook or site."}},
                   "required": ["reasoning", "unsupported", "wrong_person"]}}

_CHECK_SYSTEM = (
    "You check a short biography of a cook against the pages it was written from. List every statement of fact "
    "in the biography (short and long versions) that the pages do not state. Be strict about facts: a place, a "
    "profession, a book, a programme, an award or a credential must appear on the pages. Do not object to "
    "wording, and do not object to a fair summary of what the pages say. If everything is supported, return an "
    "empty list.")


def _call(create, **kw):
    resp = create(**kw)
    return next((b.input for b in resp.content if getattr(b, "type", None) == "tool_use"), None) or {}


def write_bio(conn: sqlite3.Connection, name: str, *, create: Optional[Callable[..., Any]] = None,
              pages: Optional[list[dict]] = None, force: bool = False, log: Callable[[str], None] = print,
              photo_store: Optional[Callable[[str], Optional[str]]] = None, strict: bool = False) -> dict:
    """Find the pages, write, check and store one chef's biography. -> the chef row,
    with `_outcome`: 'passed' | 'held' | 'no_source' | 'kept' (a shown biography left
    as it was because nothing better could be read) | 'unchanged'. `strict` raises
    when the writing call itself fails, so a caller never reports it as written."""
    chef = _chefs.get_chef(conn, name)
    if not chef:
        raise ValueError(f"no chef named {name!r}")
    if chef["bio_status"] == "ok" and not force:
        return dict(chef, _outcome="unchanged")
    shown = chef["bio_status"] == "ok"            # a biography readers see is never thrown away for want of a source
    if create is None:
        import llm
        create = llm.create
    if pages is None:
        pages = gather_pages(conn, chef)
    if not pages:
        log(f"[CHEF] {name}: no page about them could be read; nothing written")
        if shown:
            return dict(chef, _outcome="kept")
        return dict(_chefs.upsert_chef(conn, name, bio_status="no_source", bio_method=METHOD_ID), _outcome="no_source")
    source_text = "\n\n".join(f"PAGE {i}, {p.get('how') or 'a page'} ({p['url']}):\n{p['text']}" for i, p in enumerate(pages, 1))
    user = f"CREDITED AS: {name}\nTHEIR RECIPES ARE MOSTLY ON: {chef.get('home_domain') or 'unknown'}\n\n{source_text}"
    try:
        w = _call(create, operation="chef_bio_write", model=MODEL, max_tokens=1200, system=_WRITE_SYSTEM,
                  tools=[_WRITE_TOOL], tool_choice={"type": "tool", "name": "report_bio"},
                  messages=[{"role": "user", "content": user}])
    except Exception as e:                        # noqa: BLE001
        log(f"[CHEF] {name}: write call failed: {type(e).__name__}: {str(e)[:120]}")
        if strict:
            raise RuntimeError(f"the writing call failed: {type(e).__name__}") from e
        return dict(chef, _outcome="unchanged")
    if not w.get("about_this_cook") or not (str(w.get("bio") or "").strip() or str(w.get("bio_short") or "").strip()):
        log(f"[CHEF] {name}: the pages found say nothing usable about them")
        if shown:
            return dict(chef, _outcome="kept")
        return dict(_chefs.upsert_chef(conn, name, bio_status="no_source", bio_method=METHOD_ID,
                                       bio_sources=[p["url"] for p in pages]), _outcome="no_source")
    try:
        c = _call(create, operation="chef_bio_check", model=MODEL, max_tokens=1500, system=_CHECK_SYSTEM,
                  tools=[_CHECK_TOOL], tool_choice={"type": "tool", "name": "report_check"},
                  messages=[{"role": "user", "content": f"CREDITED AS: {name}\n\nBIOGRAPHY, SHORT: {w.get('bio_short')}\n"
                                                        f"BIOGRAPHY, LONG: {w.get('bio')}\n\nTHE PAGES:\n\n{source_text}"}])
        checked = True
    except Exception as e:                        # noqa: BLE001
        log(f"[CHEF] {name}: check call failed: {type(e).__name__}: {str(e)[:120]}")
        c, checked = {}, False
    bad = [str(x) for x in (c.get("unsupported") or [])]
    ok = checked and not bad and not c.get("wrong_person")
    kind = w.get("kind") if w.get("kind") in _chefs.KINDS else "person"
    # a freely licensed picture (Wikipedia) is preferred to one lifted from the cook's own site
    best = next((p for p in pages if p.get("image") and p.get("free_image")), None) or \
        next((p for p in pages if p.get("image")), None)
    photo = best["image"] if best else ""
    fields = dict(bio_short=str(w.get("bio_short") or "").strip(), bio=str(w.get("bio") or "").strip(),
                  bio_status="ok" if ok else "needs_review", bio_sources=[p["url"] for p in pages],
                  bio_check=json.dumps({"checked": checked, "unsupported": bad, "wrong_person": bool(c.get("wrong_person"))},
                                       ensure_ascii=False),
                  bio_method=METHOD_ID, bio_model=MODEL, bio_written_at=_chefs._now(), about_url=pages[0]["url"])
    # The printed name and the kind are the curator's once set: a rewrite fills them
    # only where they are still blank or untouched.
    latin = str(w.get("name_latin") or "").strip()
    if latin and not chef.get("display_name"):
        fields["display_name"] = latin
    if chef["bio_status"] in ("none", "no_source"):
        fields["kind"] = kind
    photo_page = best["url"] if best else ""
    log(f"[CHEF] {name}: biography {'passed' if ok else 'HELD BACK'}" + (f" ({len(bad)} unsupported)" if bad else ""))
    out = _chefs.upsert_chef(conn, name, **fields)
    if photo:
        # taken into our own image store and used at once, flagged for a curator's look
        out = _chefs.set_photo(conn, name, photo, photo_page, store=photo_store) or out
    return dict(out, _outcome="passed" if ok else "held")


def main(argv: Optional[list[str]] = None) -> int:
    import argparse
    ap = argparse.ArgumentParser(description="Chef rows and their biographies.")
    ap.add_argument("--seed", action="store_true")
    ap.add_argument("--write", action="store_true")
    ap.add_argument("--ethnicity")
    ap.add_argument("--top", type=int, default=10)
    ap.add_argument("--name")
    ap.add_argument("--force", action="store_true")
    a = ap.parse_args(argv)
    from input.pipeline import acquisition
    from input.pipeline.db import connect
    conn = connect(acquisition.DB_PATH)
    _chefs.ensure_chefs_table(conn)
    conn.commit()
    if a.seed:
        print(f"[CHEF] {len(seed(conn, a.ethnicity, a.top))} added")
    if a.write:
        names = [a.name] if a.name else [r[0] for r in conn.execute(
            "SELECT name FROM chefs WHERE bio_status IN ('none', 'needs_review', 'no_source') "
            "ORDER BY recipe_count DESC LIMIT ?", (a.top,))]
        for n in names:
            try:
                write_bio(conn, n, force=a.force)
            except Exception as e:                # noqa: BLE001 - one cook must not stop the rest
                print(f"[CHEF] {n}: failed: {type(e).__name__}: {e}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
