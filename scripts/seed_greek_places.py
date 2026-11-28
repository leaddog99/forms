"""SEED: the places of Greece and the first dish links (input/pipeline/places.py).

One-time loader for phase 1 of controlled locations (2026-11-28). The lists below
are a SEED, not the source of truth: once loaded, places and links live in the
database and are changed there. Safe to run again - it adds what is missing,
refreshes the wording of its own proposals, and never touches a link the curator
has confirmed or made.

What gets loaded, and how sure it is:
  * every link is stored as an UNCONFIRMED PROPOSAL, except the five Epirus
    dishes the curator approved on 2026-11-28;
  * `model`    = Claude's reading of the dish's name, description and origin text;
  * `articles` = a tally of articles about a region's food (the Epirus research:
                 6 searches, 37 articles read);
  * `field`    = nothing narrower is known, so the dish is linked to the country
                 its ethnicity field names.

    python scripts/seed_greek_places.py            # dry run: what would change
    python scripts/seed_greek_places.py --apply
    python scripts/seed_greek_places.py --export   # rewrite docs/greek-dishes-by-region.md from the database
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

PLACES = [
    # key, name, kind, parent, other names, order
    ("gr", "Greece", "country", None, ["Hellas", "Ελλάδα"], 1),
    ("cy", "Cyprus", "country", None, ["Κύπρος"], 2),
    ("gr-crete", "Crete", "region", "gr", ["Kriti", "Κρήτη"], 1),
    ("gr-cyclades", "Cyclades", "region", "gr", ["Κυκλάδες"], 2),
    ("gr-dodecanese", "Dodecanese", "region", "gr", ["Δωδεκάνησα"], 3),
    ("gr-north-aegean", "North Aegean islands", "region", "gr", ["Βόρειο Αιγαίο"], 4),
    ("gr-ionian", "Ionian Islands", "region", "gr", ["Eptanisa", "Επτάνησα"], 5),
    ("gr-peloponnese", "Peloponnese", "region", "gr", ["Πελοπόννησος"], 6),
    ("gr-central", "Central Greece, Attica and the Saronic islands", "region", "gr", ["Roumeli", "Sterea Ellada"], 7),
    ("gr-thessaly", "Thessaly and the Sporades", "region", "gr", ["Θεσσαλία"], 8),
    ("gr-epirus", "Epirus", "region", "gr", ["Ipiros", "Ήπειρος"], 9),
    ("gr-macedonia", "Macedonia", "region", "gr", ["Μακεδονία"], 10),
    ("gr-thrace", "Thrace", "region", "gr", ["Θράκη"], 11),
    ("gr-asia-minor", "Asia Minor, Constantinople and Pontos", "region", "gr", ["Mikra Asia", "Politiki kouzina"], 12),
    ("gr-abroad", "Greek cooking abroad", "diaspora", "gr", ["Greek-American"], 13),
    ("gr-cyclades-santorini", "Santorini", "locality", "gr-cyclades", [], None),
    ("gr-cyclades-naxos", "Naxos", "locality", "gr-cyclades", [], None),
    ("gr-cyclades-sifnos", "Sifnos", "locality", "gr-cyclades", [], None),
    ("gr-cyclades-andros", "Andros", "locality", "gr-cyclades", [], None),
    ("gr-cyclades-kimolos", "Kimolos", "locality", "gr-cyclades", [], None),
    ("gr-cyclades-syros", "Syros", "locality", "gr-cyclades", [], None),
    ("gr-ionian-corfu", "Corfu", "locality", "gr-ionian", ["Kerkyra"], None),
    ("gr-ionian-kefalonia", "Kefalonia", "locality", "gr-ionian", ["Cephalonia"], None),
    ("gr-ionian-zakynthos", "Zakynthos", "locality", "gr-ionian", ["Zante"], None),
    ("gr-macedonia-thessaloniki", "Thessaloniki", "locality", "gr-macedonia", ["Salonica"], None),
    ("gr-macedonia-veria", "Veria", "locality", "gr-macedonia", [], None),
    ("gr-thessaly-pelion", "Pelion", "locality", "gr-thessaly", [], None),
    ("gr-central-spetses", "Spetses", "locality", "gr-central", [], None),
    ("gr-north-aegean-chios", "Chios", "locality", "gr-north-aegean", [], None),
    ("gr-peloponnese-kalamata", "Kalamata", "locality", "gr-peloponnese", [], None),
    ("gr-asia-minor-constantinople", "Constantinople", "locality", "gr-asia-minor", ["Istanbul", "Poli"], None),
    ("gr-asia-minor-smyrna", "Smyrna", "locality", "gr-asia-minor", ["Izmir"], None),
    ("gr-asia-minor-pontos", "Pontos", "locality", "gr-asia-minor", ["Pontus"], None),
    ("gr-epirus-metsovo", "Metsovo", "locality", "gr-epirus", [], None),
    ("gr-epirus-ioannina", "Ioannina", "locality", "gr-epirus", ["Giannena"], None),
    ("gr-epirus-zagori", "Zagori", "locality", "gr-epirus", ["Zagorohoria"], None),
]

FIRST = "first-pass reading on 2026-11-28 of the dish's name, description and origin text"


def _ep(n):
    return f"named as a dish of Epirus by {n} of the 37 articles read on 2026-11-28"


# dish -> [(place, role, basis, evidence, note)]
LINKS = {
    # Crete
    "Dakos": [("gr-crete", "origin", "model", FIRST, None)],
    "Kalitsounia": [("gr-crete", "origin", "model", FIRST, None)],
    "Gamopilafo": [("gr-crete", "origin", "model", FIRST, None)],
    "Boureki": [("gr-crete", "origin", "model", FIRST, None)],
    "Rakomelo": [("gr-crete", "origin", "model", FIRST, None)],
    "Paximadia": [("gr-crete", "signature", "model", FIRST, "barley rusks are made across the islands; Crete's are the known ones")],
    "Sfougato": [("gr-crete", "signature", "model", FIRST, "also claimed by Lesbos and Rhodes")],
    "Soumada": [("gr-crete", "signature", "model", FIRST, "also Nisyros and Lefkada")],
    # Cyclades
    "Tomatokeftedes": [("gr-cyclades-santorini", "origin", "model", FIRST, None)],
    "Fava": [("gr-cyclades-santorini", "signature", "model", FIRST, "Santorini fava is the protected one; the dish is made everywhere")],
    "Revithokeftedes": [("gr-cyclades-sifnos", "origin", "model", FIRST, None)],
    "Melopita": [("gr-cyclades-sifnos", "origin", "model", FIRST, None)],
    "Revithia": [("gr-cyclades-sifnos", "signature", "model", FIRST, "the Sifnos revithada is the famous one; the soup is made everywhere")],
    "Froutalia": [("gr-cyclades-andros", "origin", "model", FIRST, None)],
    "Kalogeros": [("gr-cyclades-naxos", "origin", "model", FIRST, None)],
    "Ladenia": [("gr-cyclades-kimolos", "origin", "model", FIRST, None)],
    "Loukoumi": [("gr-cyclades-syros", "signature", "model", FIRST, "Syros is its Greek home; the sweet itself is Ottoman")],
    "Amygdalota": [("gr-cyclades", "signature", "model", FIRST, "island almond sweets generally (Andros, Mykonos, Hydra, Spetses)")],
    # North Aegean
    "Kaimaki Ice Cream": [("gr-north-aegean-chios", "signature", "model", FIRST, "placed for Chios mastic")],
    # Ionian
    "Pastitsada": [("gr-ionian-corfu", "origin", "model", FIRST, None)],
    "Sofrito (Corfu)": [("gr-ionian-corfu", "origin", "model", FIRST, None)],
    "Mandolato": [("gr-ionian-zakynthos", "signature", "model", FIRST, None)],
    "Kreatopita": [("gr-ionian-kefalonia", "signature", "model", FIRST, "the stored origin text says Cephalonia"),
                   ("gr-epirus", "signature", "articles", _ep(8), None)],
    # Peloponnese
    "Diples": [("gr-peloponnese", "origin", "model", FIRST, None)],
    "Hilopites me Kotopoulo": [("gr-peloponnese", "signature", "model", FIRST, "hilopites are strongest in the Peloponnese but made widely")],
    "Strapatsada": [("gr-peloponnese", "signature", "model", FIRST, "as kagianas it is Peloponnesian; as strapatsada it is general and Ionian")],
    "Marinated Olives": [("gr-peloponnese-kalamata", "signature", "model", FIRST, "placed for Kalamata olives; the preparation is general")],
    # Central Greece
    "Psari Spetsiota": [("gr-central-spetses", "origin", "model", FIRST, None)],
    "Arni Souvlas": [("gr-central", "signature", "model", FIRST, "the Roumeli Easter lamb, now national")],
    "Kontosouvli": [("gr-central", "signature", "model", FIRST, "a Roumeli spit-roast, now national"),
                    ("gr-epirus-metsovo", "signature", "articles",
                     "named as a Metsovo dish by 8 of the 37 articles read on 2026-11-28", None)],
    # Thessaly
    "Spetsofai": [("gr-thessaly-pelion", "origin", "model", FIRST, None)],
    # Macedonia
    "Bougatsa": [("gr-macedonia-thessaloniki", "signature", "model", FIRST, "Serres also claims it")],
    "Bouyiourdi": [("gr-macedonia-thessaloniki", "origin", "model", FIRST, None)],
    "Koulouri Thessalonikis": [("gr-macedonia-thessaloniki", "origin", "model", FIRST, None)],
    "Trigona Panoramatos": [("gr-macedonia-thessaloniki", "origin", "model", FIRST, None)],
    "Midopilafo": [("gr-macedonia-thessaloniki", "signature", "model", FIRST, None)],
    "Greek Frappe": [("gr-macedonia-thessaloniki", "origin", "model", FIRST, "invented at the 1957 Thessaloniki fair")],
    "Midia Saganaki": [("gr-macedonia-thessaloniki", "signature", "model", FIRST, "Thessaloniki and Halkidiki; also general")],
    "Revani": [("gr-macedonia-veria", "signature", "model", FIRST, "placed for Veria; the cake is made everywhere")],
    "Tahini Halva": [("gr-macedonia", "signature", "model", FIRST, "'Makedonikos' is a style name")],
    # Asia Minor, Constantinople, Pontos
    "Soutzoukakia": [("gr-asia-minor-smyrna", "origin", "model", FIRST, None)],
    "Politiki Salata": [("gr-asia-minor-constantinople", "origin", "model", FIRST, None)],
    "Anginares a la Polita": [("gr-asia-minor-constantinople", "origin", "model", FIRST, None)],
    "Ypovrichio": [("gr-asia-minor-constantinople", "signature", "model", FIRST, None)],
    "Samali": [("gr-asia-minor-constantinople", "signature", "model", FIRST, None)],
    "Ekmek Kataifi": [("gr-asia-minor-constantinople", "signature", "model", FIRST, "Constantinople origin, now national")],
    "Peinirli": [("gr-asia-minor-pontos", "origin", "model", FIRST, None)],
    "Greek Kebab": [("gr-asia-minor", "signature", "model", FIRST, "refugee cooking from Asia Minor")],
    "Touloumbes": [("gr-asia-minor", "signature", "model", FIRST, "Ottoman origin, now national")],
    # Epirus
    "Kotopita": [("gr-epirus", "signature", "articles", _ep(4), "chicken pie is Epirote by reputation; made widely")],
    "Galatopita": [("gr-epirus", "signature", "articles", _ep(10), None)],
    "Hortopita": [("gr-epirus", "signature", "articles", _ep(6), None)],
    "Trahanas": [("gr-epirus", "also", "articles", _ep(6), "made all over Greece and in Cyprus")],
    "Tiropita": [("gr-epirus", "also", "articles", _ep(5), "made all over Greece")],
    "Blatsaria": [("gr-epirus-zagori", "origin", "curator", "created as an Epirus dish on the curator's approval, 2026-11-28; " + _ep(11), None)],
    "Alevropita": [("gr-epirus-zagori", "origin", "curator", "created as an Epirus dish on the curator's approval, 2026-11-28; named by about 10 of 37 articles", None)],
    "Gianniotiko": [("gr-epirus-ioannina", "origin", "curator", "created as an Epirus dish on the curator's approval, 2026-11-28; " + _ep(6), None)],
    "Lahanopita": [("gr-epirus", "signature", "curator", "created as an Epirus dish on the curator's approval, 2026-11-28; " + _ep(5), None)],
    "Makaronopita": [("gr-epirus", "signature", "curator", "created as an Epirus dish on the curator's approval, 2026-11-28; " + _ep(4), None)],
    # Cyprus
    "Fried Halloumi": [("cy", "origin", "model", FIRST, None)],
    "Pligouri": [("cy", "signature", "model", FIRST, "pourgouri is Cypriot; bulgur pilaf is also Cretan and Pontic")],
    # Abroad
    "Greek-Style Pan Pizza": [("gr-abroad", "origin", "model", FIRST, "New England pizza shops")],
    "Greek Pizza": [("gr-abroad", "origin", "model", FIRST, None)],
    "Spaghetti with Browned Butter and Mizithra": [("gr-abroad", "origin", "model", FIRST, "an American restaurant dish built on a Greek idea")],
    "Greek Seasoning": [("gr-abroad", "origin", "model", FIRST, None)],
    "Whipped Feta": [("gr-abroad", "origin", "model", FIRST, "an American restaurant dip built on Greek feta")],
    "Greek Orzo Salad": [("gr-abroad", "origin", "model", FIRST, None)],
    "Frozen Greek Yogurt": [("gr-abroad", "origin", "model", FIRST, None)],
    "Greek Baked Omelet": [("gr-abroad", "origin", "model", FIRST, "an American breakfast casserole idea")],
    "Greek Salad Dressing": [("gr-abroad", "origin", "model", FIRST, "the bottled-style dressing is an American form of ladoxido")],
}


def main() -> int:
    from input.pipeline import acquisition, places
    from input.pipeline.db import connect
    apply = "--apply" in sys.argv
    conn = connect(acquisition.DB_PATH)
    places.ensure_places_tables(conn)
    if "--export" in sys.argv:
        return export(conn, places)

    greek = [(n, e or "") for n, e in conn.execute(
        "SELECT name, ethnicity FROM dishes WHERE lower(ethnicity) LIKE '%greek%' OR lower(ethnicity) LIKE '%cypr%'")]
    names = {n for n, _ in greek}
    missing = sorted(set(LINKS) - names)
    if missing:
        print("These seed dishes are not Greek dishes in the catalog (skipped):", missing)

    plan = []          # (dish, place, role, basis, evidence, note)
    for dish, eth in greek:
        links = list(LINKS.get(dish, []))
        if not any(role == "origin" for _, role, *_ in links):
            # No narrower home: the country its ethnicity names. Cypriot dishes go to Cyprus.
            country = "cy" if ("cypr" in eth.lower() and "greek" not in eth.lower()) else "gr"
            if not any(p == country for p, *_ in links):
                links.append((country, "origin", "field",
                              f"its ethnicity is recorded as {eth!r} and no narrower home is known", None))
        if "cypr" in eth.lower() and "greek" in eth.lower() and not any(p == "cy" for p, *_ in links):
            links.append(("cy", "also", "field", f"its ethnicity is recorded as {eth!r}", None))
        for p, role, basis, ev, note in links:
            plan.append((dish, p, role, basis, ev, note))

    have_places = {r[0] for r in conn.execute("SELECT key FROM places")}
    existing = {(d, p): (basis, conf) for d, p, basis, conf in conn.execute(
        "SELECT dish_name, place_key, basis, confirmed FROM dish_places")}
    new_places = [p for p in PLACES if p[0] not in have_places]
    add = [x for x in plan if (x[0], x[1]) not in existing]
    kept = [x for x in plan if (x[0], x[1]) in existing]
    print(f"places: {len(PLACES)} in the seed, {len(new_places)} to add")
    print(f"links:  {len(plan)} in the seed for {len(names)} dishes; {len(add)} to add, {len(kept)} already there")
    if not apply:
        print("DRY RUN - no place or link written (the two tables are created if missing). Use --apply.")
        return 0
    # Places are added only on a first load. Afterwards a seed place that is
    # missing was merged or deleted on purpose, and is not brought back.
    first_load = not have_places
    if not first_load:
        new_places = []
    for key, name, kind, parent, aka, order in PLACES:
        if first_load and key not in have_places:
            places.upsert_place(conn, key=key, name=name, kind=kind, parent_key=parent,
                                also_known=aka, sort_order=order)
    # ADD ONLY (audit 2026-11-28). Once the curator works in the editor, the
    # database is the truth: a re-run must not reset a role or note they changed,
    # bring back a link they removed, or re-link a dish they have dealt with. So an
    # existing link is never touched, a dish that already has ANY link gets none
    # added, and a link to a place that no longer exists (merged or deleted) is
    # skipped. The first run still loads everything.
    linked_dishes = {d for (d,) in conn.execute("SELECT DISTINCT dish_name FROM dish_places")}
    now_places = {r[0] for r in conn.execute("SELECT key FROM places")}
    made = left = gone = 0
    for dish, p, role, basis, ev, note in plan:
        if (dish, p) in existing or dish in linked_dishes:
            left += 1
            continue
        if p not in now_places:
            gone += 1
            continue
        places.link_dish(conn, dish, p, role=role, basis=basis, evidence=ev, note=note,
                         confirmed=(basis == "curator"))
        made += 1
    print(f"written: {len(new_places)} places, {made} links ({left} left alone because the dish already has "
          f"links; {gone} skipped because their place no longer exists)")
    return 0


def export(conn, places) -> int:
    tree = places.list_places(conn)
    total = conn.execute("SELECT COUNT(DISTINCT dish_name) FROM dish_places").fetchone()[0]
    unconf = conn.execute("SELECT COUNT(*) FROM dish_places WHERE confirmed = 0").fetchone()[0]
    out = ["# Greek dishes by place", "",
           f"Written from the database (`places`, `dish_places`): {total} dishes linked, "
           f"{unconf} links still unconfirmed proposals.", "",
           "A dish under a town also counts for that town's region. `origin` = it comes from there; "
           "`signature` = made more widely, but that place's version is the known one; `also` = also a local "
           "dish there. A link marked (proposed) has not been accepted by the curator.", ""]
    for p in tree:
        head = "#" * (2 + p["depth"])
        out.append(f"{head} {p['name']} ({p['dishes_total']})")
        out.append("")
        rows = places.dishes_for_place(conn, p["key"], include_descendants=False)
        if p["key"] in ("gr", "cy") and rows:
            by = {}
            for r in rows:
                by.setdefault(r["chapter"] or "No chapter", []).append(r["display_name"])
            out.append(f"Linked to {p['name']} as a whole, with no narrower home ({len(rows)}):")
            out.append("")
            for ch in sorted(by):
                out.append(f"- {ch} ({len(by[ch])}): " + "; ".join(sorted(by[ch])))
        elif rows:
            for r in rows:
                tail = "" if r["confirmed"] else " (proposed)"
                why = f" - {r['evidence']}" if r["basis"] == "articles" else ""
                note = f" Note: {r['note']}." if r["note"] else ""
                out.append(f"- {r['display_name']} - {r['role']}{tail}{why}.{note}")
        elif not p["dishes_total"]:
            out.append("No dish is linked here yet.")
        out.append("")
    path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "docs", "greek-dishes-by-region.md")
    open(path, "w", encoding="utf-8").write("\n".join(out))
    print("wrote", path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
