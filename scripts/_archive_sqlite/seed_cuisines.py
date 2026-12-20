"""SEED: the cuisines list from Wikipedia, and the first proposed links (input/pipeline/cuisines.py).

One-time loader (curator 2026-12-03: "build the cuisines table first .. do some
research.. wikipedia has excellent resources"; "the wikipedia list looks great to
me"). Everything below is a SEED, not the source of truth: once loaded, cuisines,
parents and links live in the database and are changed in forms/cuisines.html.
Safe to run again: it adds what is missing and never changes a cuisine, parent or
link a person has touched.

What it does:
  1. Reads the wikitext of Wikipedia's "List of cuisines" through the MediaWiki API
     (a cached copy is used with --wikitext FILE) and builds the tree:
       * a bullet's nesting is its place in the tree; the section headings give the
         continent and world region (filters only, never a level);
       * the six national sub-headings (American, Chinese, Indian, Pakistani,
         Indonesian, German) are the parents of the bullets under them;
       * GROUPS (Balkan, Levantine, Nordic, ...) are "also in" parents, never a
         level: their members stay top-level cuisines;
       * "Fusion cuisine" under American is see-through: its members go under
         American;
       * a cuisine listed in two places gets both parents; "X-American" takes X
         as its main parent and American as the other (the Greek book wants
         Greek-American);
       * nothing goes deeper than three levels;
       * "Cuisine styles" and the religious DIETS are skipped (they are not
         cuisines); Jewish, Buddhist and the other "... cuisine" entries are kept;
         historical cuisines are kept under continent 'Historical'.
  2. Adds three groups the list only mentions: Mediterranean, Middle Eastern,
     Latin American.
  3. Links cuisines to places (Cretan -> Crete, ...).
  4. PROPOSES links (unconfirmed, basis 'field') from the old free text:
     dishes.ethnicity, domains.ethnicity, and the dishes linked to the
     "Greek cooking abroad" place. A value naming two cuisines ("Greek/Turkish")
     proposes two links, the first as main. Values that match nothing are listed.

    python scripts/seed_cuisines.py                 # dry run: what would change
    python scripts/seed_cuisines.py --apply
    python scripts/seed_cuisines.py --wikitext wiki/list.txt   # use a saved copy
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
import urllib.parse
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from input.pipeline import cuisines as C  # noqa: E402

API = "https://en.wikipedia.org/w/api.php"
UA = "BCC-cuisine-seed/1.0 (one-time research script)"

CONTINENTS = {"African cuisine": "Africa", "Cuisine of the Americas": "Americas", "Asian cuisine": "Asia",
              "European cuisine": "Europe", "Oceanic cuisine": "Oceania"}
GROUP_NAMES = {"Balkan", "Levantine", "Eastern Arabian", "Caucasian", "Baltic", "Nordic", "Maghrebi"}
SEE_THROUGH = {"Fusion", "Chinese religious", "Islands of the North Atlantic"}
# Article titles whose link text would collide with another cuisine once " cuisine" is dropped.
# Curator 2026-12-03 (after comparing Diane Kochilas's regions): Greek Macedonia is shown with Thrace.
TITLE_NAMES = {"Macedonian cuisine (Greek)": "Macedonia & Thrace"}
EXTRA_GROUPS = [
    # name, wikipedia title, members (names as seeded)
    ("Mediterranean", "Mediterranean cuisine",
     ["Greek", "Italian", "Spanish", "Maltese", "Turkish", "Lebanese", "Moroccan", "Tunisian", "Occitan"]),
    ("Middle Eastern", "Middle Eastern cuisine",
     ["Iranian", "Turkish", "Iraqi", "Lebanese", "Syrian", "Israeli", "Palestinian", "Jordanian", "Egyptian",
      "Saudi Arabian", "Yemeni", "Kurdish", "Assyrian"]),
    ("Latin American", "Latin American cuisine", []),
]
# Wikipedia link texts that are not the name a reader uses.
RENAMES = {"Lazian or Roman": "Roman", "Taiwan": "Taiwanese"}
# The world-region headings become groups ("North African", "Caribbean"), with the
# top-level cuisines under each heading as members; continents stay filters only.
# Other names the free-text fields use for a seeded cuisine (seed only; edited in the editor after).
EXTRA_ALIASES = {
    "Louisiana Creole": ["Creole", "New Orleans Creole", "Cajun-Creole"],
    "Roman": ["Lazian", "Roman Italian"],
    "Nordic": ["Scandinavian"],
    "Sichuan": ["Sichuan Chinese"],
    "Sicilian": ["Sicilian Italian"],
    "Chinese American": ["American-Chinese", "Chinese-American"],
    "Middle Eastern": ["Arab"],
    "Macedonia & Thrace": ["Greek Macedonian", "Macedonian (Greek)", "Thracian", "Thrace"],
    "Mainland Greece": ["Central Greece", "Thessalian", "Roumeli", "Attica"],
    "Asia Minor Greek": ["Mikrasiatiki", "Politiki"],
}
# Greek cuisines the Greek_cuisine article names that the list does not (verbatim in its Regions section).
EXTRA_GREEK = [("Peloponnesian", None), ("Aegean Islands", None), ("Asia Minor Greek", None),
               ("Mainland Greece", None)]
# Main parent moves (curator 2026-12-03): the refugee cuisines sit under Asia Minor Greek; the
# list's own parent (Turkish for Pontic) stays as a second parent. -> (cuisine, new main parent)
REPARENT = [("Pontic Greek", "Asia Minor Greek"), ("Cappadocian Greek", "Asia Minor Greek")]
# The starting "in use" set beyond every cuisine some content links to: cuisines a cookbook
# publisher obviously wants (seed only; the editor's switch is the record from then on).
IN_USE = ["Moroccan", "Lebanese", "Turkish", "Iranian", "Israeli", "Syrian", "Palestinian", "Armenian",
          "Georgian", "Egyptian", "Tunisian", "Algerian", "Ethiopian", "Nigerian", "South African",
          "Brazilian", "Argentine", "Peruvian", "Colombian", "Venezuelan", "Cuban", "Jamaican", "Puerto Rican",
          "Chinese", "Sichuan", "Cantonese", "Hunan", "Taiwanese", "Hong Kong", "Japanese", "Okinawan", "Korean",
          "Vietnamese", "Thai", "Lao", "Cambodian", "Burmese", "Filipino", "Indonesian", "Malaysian",
          "Singaporean", "Indian", "Punjabi", "Kerala", "Goan", "Bengali", "Sri Lankan", "Pakistani", "Afghan",
          "Uzbek", "Nepalese", "Spanish", "Basque", "Catalan", "Andalusian", "Portuguese", "Italian", "Sicilian",
          "Tuscan", "Roman", "Neapolitan", "Sardinian", "Venetian", "French", "Lyonnaise", "Occitan", "German",
          "Bavarian", "Austrian", "Swiss", "Belgian", "Dutch", "Danish", "Swedish", "Norwegian", "Finnish",
          "Polish", "Hungarian", "Czech", "Russian", "Ukrainian", "Romanian", "Bulgarian", "Serbian", "Croatian",
          "Albanian", "British", "English", "Scottish", "Welsh", "Irish", "American", "Southern American",
          "Cajun", "Louisiana Creole", "Soul food", "Tex-Mex", "New England", "Hawaiian", "California",
          "Canadian", "Quebec", "Mexican", "Oaxacan", "Australian", "New Zealand", "Jewish",
          "Ashkenazi Jewish", "Sephardic Jewish", "Mizrahi Jewish", "Cypriot", "Maltese"]
CUISINE_PLACES = {
    "Greek": ["gr"], "Cypriot": ["cy"], "Cretan": ["gr-crete"], "Epirotic": ["gr-epirus"],
    "Ionian Islands": ["gr-ionian"], "Macedonia & Thrace": ["gr-macedonia", "gr-thrace"],
    "Mainland Greece": ["gr-central", "gr-thessaly"], "Pontic Greek": ["gr-asia-minor"],
    "Asia Minor Greek": ["gr-asia-minor"], "Cappadocian Greek": ["gr-asia-minor"],
    "Peloponnesian": ["gr-peloponnese"], "Aegean Islands": ["gr-cyclades", "gr-dodecanese", "gr-north-aegean"],
    "Basque": [],
}


def fetch_wikitext(page: str) -> tuple[str, int]:
    q = urllib.parse.urlencode({"action": "parse", "page": page, "prop": "wikitext|revid",
                                "format": "json", "formatversion": 2})
    req = urllib.request.Request(f"{API}?{q}", headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=30) as r:
        d = json.load(r)["parse"]
    return d["wikitext"], int(d["revid"])


_LINK = re.compile(r"\[\[([^\]|]+)(?:\|([^\]]+))?\]\]")


def clean_name(text: str) -> str:
    t = re.sub(r"\s+", " ", text).strip()
    t = re.sub(r"^(the )?cuisine of (the )?", "", t, flags=re.I)
    t = re.sub(r"\s+cuisines?$", "", t, flags=re.I)
    t = re.sub(r"\s+\(.*?\)$", "", t)
    t = t[:1].upper() + t[1:] if t else t
    return RENAMES.get(t, t)


def parse(wikitext: str) -> list[dict]:
    """-> entries in reading order: {name, title, display, depth, continent, region, section,
    anchor (a level-5 heading's cuisine, or None)}."""
    out = []
    section = continent = region = anchor = None
    for line in wikitext.splitlines():
        h = re.match(r"^(={2,5})\s*(.+?)\s*\1\s*$", line)
        if h:
            lvl, title = len(h.group(1)), h.group(2)
            if lvl == 2:
                section, continent, region, anchor = title, None, None, None
                if title.lower().startswith("religious"):
                    continent = "Religious"
                elif title.lower().startswith("historical"):
                    continent = "Historical"
            elif lvl == 3:
                continent, region, anchor = CONTINENTS.get(title, title), None, None
            elif lvl == 4:
                region, anchor = title, None
            elif lvl == 5:
                anchor = clean_name(title)
                out.append({"name": anchor, "title": title, "display": title, "depth": 0, "continent": continent,
                            "region": region, "section": section, "anchor": None, "heading": True})
            continue
        if section is None or section.lower().startswith(("cuisine styles", "references", "external", "see also")):
            continue
        b = re.match(r"^(\*+)\s*(.*)$", line)
        if not b:
            continue
        depth, body = len(b.group(1)), b.group(2).strip()
        m = _LINK.search(body)
        if m:
            title, display = m.group(1).strip().replace("_", " "), (m.group(2) or m.group(1)).strip()
            if title.lower().startswith(("file:", "image:")):
                continue
        else:
            title, display = None, re.sub(r"<[^>]+>|\{\{.*?\}\}", "", body).strip()
        if not display:
            continue
        if continent == "Religious" and "cuisine" not in display.lower() and "cuisines" not in display.lower():
            continue                                   # diets, not cuisines
        name = TITLE_NAMES.get(title or "", None) or clean_name(display)
        out.append({"name": name, "title": title, "display": display, "depth": depth,
                    "continent": continent, "region": region, "section": section, "anchor": anchor,
                    "heading": False})
    return out


def build(entries: list[dict]) -> tuple[dict, list]:
    """-> ({name: record}, [(child, parent, primary_hint)]) with the rules in the docstring."""
    recs: dict = {}
    edges: list = []
    stack: list = []          # [(depth, name or None for see-through, is_group)]
    for e in entries:
        n = e["name"]
        if not n:
            continue
        if e["heading"]:
            stack = []
        else:
            while stack and stack[-1][0] >= e["depth"]:
                stack.pop()
        is_group = n in GROUP_NAMES
        see_through = n in SEE_THROUGH
        if not see_through:
            r = recs.setdefault(n, {"name": n, "kind": "group" if is_group else "cuisine",
                                    "title": e["title"], "continent": e["continent"], "region": e["region"],
                                    "aka": set()})
            if not r.get("title") and e["title"]:
                r["title"] = e["title"]
            for a in (e["display"], e["title"]):
                if a and C._norm_name(a) != C._norm_name(n):
                    r["aka"].add(a)
            # parents: the nearest non-see-through ancestor on the stack, else the heading anchor
            ancestors = [s for s in stack if s[1] is not None]
            cuisine_chain = [s[1] for s in ancestors if not s[2]]
            if e["anchor"] and e["anchor"] != n:
                cuisine_chain = [e["anchor"]] + cuisine_chain
            group_parent = next((s[1] for s in reversed(ancestors) if s[2]), None)
            if not e["heading"]:
                if group_parent and (not ancestors or ancestors[-1][1] == group_parent):
                    edges.append((n, group_parent, False))        # a member of a group: top-level + 'also in'
                elif cuisine_chain:
                    parent = cuisine_chain[-1] if len(cuisine_chain) < C.MAX_DEPTH else cuisine_chain[C.MAX_DEPTH - 2]
                    edges.append((n, parent, True))
        if not e["heading"]:          # a sub-heading is the anchor, never on the stack
            stack.append((e["depth"], None if see_through else n, is_group))
    return recs, edges


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--db", default=os.environ.get("BCC_DB", "recipes.db"))
    ap.add_argument("--wikitext", help="a saved copy of the List of cuisines wikitext")
    ap.add_argument("--init-in-use", action="store_true",
                    help="only (re)set the starting in-use set on an already seeded table, then stop")
    args = ap.parse_args()

    if args.wikitext:
        text, revid = open(args.wikitext, encoding="utf-8").read(), None
    else:
        text, revid = fetch_wikitext("List of cuisines")
    entries = parse(text)
    recs, edges = build(entries)
    for name, title in EXTRA_GREEK:
        recs.setdefault(name, {"name": name, "kind": "cuisine", "title": title, "continent": "Europe",
                               "region": "Southern European cuisine", "aka": set()})
        edges.append((name, "Greek", True))
    for child, parent in REPARENT:
        if child in recs:
            edges[:] = [(c, p, False if c == child else pr) for c, p, pr in edges
                        if not (c == child and p == "Greek")]
            edges.append((child, parent, True))
    for name, title, _members in EXTRA_GROUPS:
        r = recs.setdefault(name, {"name": name, "kind": "group", "title": title, "continent": None,
                                   "region": None, "aka": set()})
        r["kind"] = "group"
        edges[:] = [e for e in edges if not (e[1] == name and e[2])]
    for name, _t, members in EXTRA_GROUPS:
        edges += [(m, name, False) for m in members if m in recs]
    # world-region groups: members are the cuisines under that heading with no main parent
    has_primary = {e[0] for e in edges if e[2]}
    regions = sorted({e["region"] for e in entries if e["region"]})
    for reg in regions:
        gname = clean_name(reg)
        if gname in ("North American",) or gname in recs and recs[gname]["kind"] == "cuisine":
            continue
        recs.setdefault(gname, {"name": gname, "kind": "group", "title": reg, "continent": None,
                                "region": None, "aka": set()})
        edges += [(n, gname, False) for n, r in recs.items()
                  if r["region"] == reg and r["kind"] == "cuisine" and n not in has_primary]
    for name, akas in EXTRA_ALIASES.items():
        if name in recs:
            recs[name]["aka"].update(akas)
    # "X-American" / "X American": the origin cuisine is the main parent, American the other.
    for n in list(recs):
        m = re.match(r"^(.+?)[- ]American$", n)
        if m and m.group(1) in recs and n not in ("Native American", "Latin American", "New American",
                                                    "Southern American", "Midwestern American",
                                                    "Northeastern American", "Southwestern American",
                                                    "Western American", "North American", "South American",
                                                    "Central American"):
            edges = [e for e in edges if e[0] != n]
            edges += [(n, m.group(1), True), (n, "American", False)]

    print(f"Wikipedia revision {revid or '(saved copy)'}: {len(entries)} entries -> "
          f"{len(recs)} cuisines ({sum(r['kind'] == 'group' for r in recs.values())} groups), {len(edges)} parent links")

    conn = sqlite3.connect(args.db, timeout=30)
    if args.init_in_use:
        init_in_use(conn, apply=args.apply)
        conn.close()
        return
    conn.execute("PRAGMA busy_timeout = 30000")
    C.ensure_tables(conn)
    keys: dict = {}
    added = 0
    for n, r in sorted(recs.items()):
        have = C.find(conn, n)
        if have:
            keys[n] = have["key"]
            continue
        key = C.make_key(conn, n)
        keys[n] = key
        added += 1
        if args.apply:
            C.upsert(conn, key=key, name=n, kind=r["kind"], continent=r["continent"],
                     world_region=(r["region"] or "").replace(" cuisine", "") or None,
                     wikipedia_title=r["title"], also_known=sorted(r["aka"]), commit=False)
    if args.apply:
        conn.commit()
    print(f"cuisines to add: {added} (already there: {len(recs) - added})")

    # parents: primary first so depth checks see the main tree; skipped edges are reported
    done = skipped = 0
    problems = []
    for child, parent, primary in sorted(edges, key=lambda e: not e[2]):
        ck, pk = keys.get(child), keys.get(parent)
        if not ck or not pk or ck == pk:
            continue
        if not args.apply:
            done += 1
            continue
        if conn.execute("SELECT 1 FROM cuisine_parents WHERE cuisine_key=? AND parent_key=?", (ck, pk)).fetchone():
            continue
        try:
            has_primary = conn.execute("SELECT 1 FROM cuisine_parents WHERE cuisine_key=? AND is_primary=1",
                                       (ck,)).fetchone()
            C.add_parent(conn, ck, pk, primary=(primary and not has_primary), basis="wikipedia", commit=False)
            done += 1
        except ValueError as e:
            try:
                C.add_parent(conn, ck, pk, primary=False, basis="wikipedia", commit=False)
                done += 1
            except ValueError:
                skipped += 1
                problems.append(f"{child} under {parent}: {e}")
    if args.apply:
        conn.commit()
    print(f"parent links: {done} added, {skipped} skipped")
    for p in problems[:20]:
        print("   skipped:", p)

    # places
    n_pl = 0
    for name, pls in CUISINE_PLACES.items():
        for pk in pls:
            if keys.get(name) and conn.execute("SELECT 1 FROM places WHERE key=?", (pk,)).fetchone():
                n_pl += 1
                if args.apply:
                    conn.execute("INSERT OR IGNORE INTO cuisine_places (cuisine_key, place_key, created_at) "
                                 "VALUES (?,?,?)", (keys[name], pk, C._now()))
    if args.apply:
        conn.commit()
    print(f"place links: {n_pl}")

    if args.apply:
        propose(conn)
    else:
        print("(dry run: no links proposed; run with --apply)")
    conn.close()


def _terms(value: str) -> list[str]:
    """'Greek/Cypriot' -> ['Greek', 'Cypriot']; 'Mixed (American/Italian/French)' -> the three;
    'French-inspired' -> ['French']. The first term is the main one."""
    v = (value or "").strip()
    inner = re.findall(r"\(([^)]*)\)", v)
    outer = re.sub(r"\([^)]*\)", " ", v)
    parts = []
    for chunk in [outer] + inner:
        for p in re.split(r"\s*(?:/|,|&|\band\b)\s*", chunk):
            p = re.sub(r"[- ](inspired|influenced|style)\b.*$", "", p.strip(), flags=re.I)
            p = re.sub(r"^(contemporary|mixed|tropical)\s*", "", p, flags=re.I).strip()
            if p:
                parts.append(p)
    return parts


def init_in_use(conn: sqlite3.Connection, *, apply: bool) -> None:
    """The starting in-use set: every cuisine some content links to, the Greek family, the
    IN_USE list, each with its main-parent chain, and every group with a member in use.
    Everything else stays stored but hidden."""
    C.ensure_tables(conn)
    on = {r[0] for r in conn.execute("SELECT DISTINCT cuisine_key FROM cuisine_links")}
    on |= set(C.descendants(conn, "greek"))
    for name in IN_USE:
        c = C.find(conn, name)
        if c is None:
            print("   IN_USE name not found:", name)
        else:
            on.add(c["key"])
    for k in list(on):
        on |= {p["key"] for p in C.primary_path(conn, k)}
    for (g,) in conn.execute("SELECT key FROM cuisines WHERE kind = 'group'").fetchall():
        if any(ck in on for (ck,) in conn.execute("SELECT cuisine_key FROM cuisine_parents WHERE parent_key=?", (g,))):
            on.add(g)
    total = conn.execute("SELECT COUNT(*) FROM cuisines").fetchone()[0]
    print(f"in use: {len(on)} of {total}")
    if apply:
        conn.execute("UPDATE cuisines SET in_use = 0")
        conn.executemany("UPDATE cuisines SET in_use = 1 WHERE key = ?", [(k,) for k in on])
        conn.commit()


def propose(conn: sqlite3.Connection) -> None:
    """Unconfirmed links from the old free-text fields. Never touches a link that exists."""
    unmatched: dict = {}
    made = {"dish": 0, "domain": 0}

    def one(etype, ekey, value, field):
        terms = _terms(value)
        hits = []
        for t in terms:
            c = C.find(conn, t)
            if c and c["key"] not in hits:
                hits.append(c["key"])
        if not hits:
            unmatched[(etype, value)] = unmatched.get((etype, value), 0) + 1
            return
        for i, ck in enumerate(hits):
            if conn.execute("SELECT 1 FROM cuisine_links WHERE entity_type=? AND entity_key=? AND cuisine_key=?",
                            (etype, ekey, ck)).fetchone():
                continue
            C.link(conn, etype, ekey, ck, role="main" if i == 0 else "also", basis="field",
                   evidence=f"{field} = {value!r}", confirmed=False, check_entity=False, commit=False)
            made[etype] += 1

    for name, eth in conn.execute("SELECT name, ethnicity FROM dishes WHERE coalesce(ethnicity,'') <> ''").fetchall():
        one("dish", name, eth, "dishes.ethnicity")
    for dom, eth in conn.execute("SELECT domain, ethnicity FROM domains WHERE coalesce(ethnicity,'') <> ''").fetchall():
        one("domain", dom, eth, "domains.ethnicity")
    ga = C.find(conn, "Greek-American")
    if ga:
        for (dish,) in conn.execute("SELECT dish_name FROM dish_places WHERE place_key = 'gr-abroad'").fetchall():
            if not conn.execute("SELECT 1 FROM cuisine_links WHERE entity_type='dish' AND entity_key=? AND cuisine_key=?",
                                (dish, ga["key"])).fetchone():
                C.link(conn, "dish", dish, ga["key"], role="also", basis="field",
                       evidence="linked to the place 'Greek cooking abroad'", confirmed=False,
                       check_entity=False, commit=False)
                made["dish"] += 1
    conn.commit()
    print(f"proposed links: {made['dish']} for dishes, {made['domain']} for domains")
    if unmatched:
        print("values that match no cuisine (for the curator):")
        for (et, v), n in sorted(unmatched.items(), key=lambda x: -x[1]):
            print(f"   {et:6} {n:3}  {v}")


if __name__ == "__main__":
    main()
