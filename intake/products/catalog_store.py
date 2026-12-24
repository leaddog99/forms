"""Product catalog DB store — the commerce-side analog of dishes_lib +
chapters + the master_recipes persistence. Three tables mirror the recipe
trio:

    product_categories  ≈ chapters        (name PK)
    product_classes     ≈ dishes           (name PK; criteria, buying_guide, embedding…)
    products            ≈ master_recipes    (id/product_id/data JSON/embedding…)

`persist_extraction()` takes one ProductReviewExtraction (the output of a
per-source decoder in review_parsers.py) and writes the category + class +
products. Products are upserted by (product_class, name) so re-ingesting the
same review updates rather than duplicates. Cross-source merge of the SAME
product (ATK's "USA Pan 1 lb Small Loaf Pan" vs another site's wording) is the
later HOMOGENIZATION step, not done here.
"""
from __future__ import annotations

import json
from input.pipeline import db as db_lib
import uuid
from datetime import datetime, timezone

from product_model import Product, ProductSpecs, ProductVerdict, RetailerOffer

# Embedding for the match-or-create save path (product<->product similarity). Lazy-friendly:
# the module imports fine without numpy/embeddings; only save_product/find_matches need them.
try:
    import numpy as np
    from input.pipeline.embeddings import embed_text, vec_to_bytes, bytes_to_vec
    _EMBED_OK = True
except Exception:  # pragma: no cover
    _EMBED_OK = False

# sqlite-vec (vec0) index for product<->product KNN — the scalable replacement for the
# in-Python numpy scan. Best-effort import so the module still loads without the extension.
try:
    from input.pipeline import vector_store
    _VEC_OK = True
except Exception:  # pragma: no cover
    _VEC_OK = False

from intake.products.measures import normalize_product as _normalize_product

# Confident product<->product match distance (L2 on normalized OpenAI vectors). Below this
# the two extractions are almost certainly the same product from different wording; the form
# still lets the curator confirm before merging vendors.
PRODUCT_MATCH_MAX_DIST = 0.55

_KNOWN_BRANDS = [
    "USA Pan", "Williams Sonoma", "Chicago Metallic", "Le Creuset",
    "Emile Henry", "Simply Calphalon", "OXO Good Grips", "OXO", "Pyrex",
    "Cuisinart", "Trudeau", "Wilton", "Calphalon",
]


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _guess_brand(name: str) -> str:
    n = (name or "").lower()
    for b in sorted(_KNOWN_BRANDS, key=len, reverse=True):
        if n.startswith(b.lower()):
            return b
    return name.split(" ")[0] if name else ""


def ensure_product_tables(conn: db_lib.Connection) -> None:
    """Create the three product tables (idempotent). Mirrors the
    ensure_* migrations for chapters/dishes."""
    conn.execute("""
        CREATE TABLE IF NOT EXISTS product_categories (
            name        TEXT PRIMARY KEY,
            created_at  TEXT
        )""")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS product_classes (
            name          TEXT PRIMARY KEY,
            category      TEXT,
            criteria      TEXT,          -- JSON list
            buying_guide  TEXT,
            data          TEXT,          -- JSON (sources, etc.)
            embedding     BLOB,
            created_at    TEXT,
            updated_at    TEXT
        )""")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS products (
            id             INTEGER PRIMARY KEY,
            product_id     TEXT UNIQUE,   -- uuid, like recipe_id
            product_class  TEXT,
            category       TEXT,
            brand          TEXT,
            name           TEXT,
            data           TEXT,          -- JSON = the full Product model
            rank_score     REAL,
            embedding      BLOB,
            created_at     TEXT,
            updated_at     TEXT
        )""")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_products_class ON products(product_class)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_products_category ON products(category)")
    # RealRank projection (auto-migrated). The full analysis lives in the `data` blob;
    # these three are lifted out so the catalog can be SORTED and SWEPT without unpacking
    # JSON on every row — "best in class" for the affiliate surface, and "what's stale".
    # Deliberately NOT folded into rank_score: different question, different evidence.
    for col, decl in (("realrank_score", "REAL"), ("realrank_at", "TEXT"),
                      ("realrank_verdict", "TEXT"),     # legacy: verdict is RealStory's now
                      ("realstory_verdict", "TEXT"), ("realstory_at", "TEXT")):
        if col not in {r[1] for r in conn.execute("PRAGMA table_info(products)")}:
            conn.execute(f"ALTER TABLE products ADD COLUMN {col} {decl}")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_products_realrank ON products(realrank_score)")
    conn.commit()
    # vec0 index + delete trigger — after `products` exists (best-effort; the BLOB
    # column stays the source of truth, so a missing extension just disables KNN).
    # Postgres has no products_vec (pgvector index lives on products itself).
    if _VEC_OK and not getattr(conn, "is_postgres", False):
        try:
            vector_store.ensure_product_vec_tables(conn)
            # One-time backfill: index products that predate the vec table (they
            # carry embedding BLOBs, the source of truth). Guarded to the empty-index
            # case so it runs once, not on every ensure_* call.
            if conn.execute("SELECT COUNT(*) FROM products_vec").fetchone()[0] == 0:
                if conn.execute("SELECT COUNT(*) FROM products WHERE embedding IS NOT NULL").fetchone()[0]:
                    n = vector_store.rebuild_products_vec_from_blobs(conn)
                    print(f"[VEC] products_vec backfilled {n} vectors from BLOBs")
        except Exception as e:  # pragma: no cover
            print(f"[VEC] products_vec setup skipped: {e}")


def _build_product(pc: dict, p: dict) -> Product:
    """Adapt one parser product dict into the validated Product model."""
    return Product(
        product_class=pc["name"],
        category=pc.get("category", ""),
        brand=_guess_brand(p.get("name", "")),
        name=p.get("name", ""),
        specs=ProductSpecs(**(p.get("specs") or {})),
        verdicts=[ProductVerdict(**p["verdict"])] if p.get("verdict") else [],
        retailer_offers=[RetailerOffer(**o) for o in (p.get("retailer_offers") or [])],
        sources=[p["verdict"]["reviewer"]] if p.get("verdict") else [],
    )


# Verdict tiers, best -> worst, for ranking product cards within a class.
_TIER_ORDER = [
    "Co-Winner", "Winner", "Highly Recommended", "Recommended",
    "Recommended with Reservations", "Not Recommended", "Discontinued",
]


def _tier_rank(product: dict) -> int:
    verds = product.get("verdicts") or []
    tier = (verds[0].get("tier") if verds else "") or ""
    try:
        return _TIER_ORDER.index(tier)
    except ValueError:
        return len(_TIER_ORDER)


def list_catalog(conn: db_lib.Connection) -> dict:
    """Read-only catalog tree for the demo viewer: categories -> classes -> products,
    products sorted best-tier-first. Everything rich comes straight from each product's
    `data` JSON blob (the master_recipes pattern)."""
    ensure_product_tables(conn)
    categories = [r[0] for r in conn.execute(
        "SELECT name FROM product_categories ORDER BY name")]
    classes = []
    for name, category, criteria, guide, data in conn.execute(
            "SELECT name, category, criteria, buying_guide, data FROM product_classes "
            "ORDER BY category, name"):
        try:
            crit = json.loads(criteria) if criteria else []
        except Exception:
            crit = []
        try:
            sources = (json.loads(data) or {}).get("sources", []) if data else []
        except Exception:
            sources = []
        classes.append({"name": name, "category": category or "", "criteria": crit,
                        "buying_guide": guide or "", "sources": sources})
    products = []
    for pid, dj, rank in conn.execute(
            "SELECT product_id, data, rank_score FROM products"):
        try:
            d = json.loads(dj)
        except Exception:
            continue
        d["product_id"] = pid
        d["rank_score"] = rank
        products.append(d)
    products.sort(key=lambda p: (p.get("product_class", ""), _tier_rank(p), p.get("name", "")))
    return {"categories": categories, "classes": classes, "products": products}


# ============================================================================
#  Admin ACDV surface — flat list + single-product get / in-place update / delete
#  for forms/products.html (the product analog of domains.html). Distinct from
#  list_catalog (the category->class->product tree the demo viewer used) and from
#  the match-or-create save path below (which is the extraction workflow).
# ============================================================================

def _best_placement(d: dict) -> str:
    """The strongest curated placement, as a short roster label ("#1 overall", "#2 Best value").

    Overall outranks a category at the same place — winning the class is a bigger claim than
    winning a slice of it.
    """
    pls = (d.get("curation") or {}).get("placements") or []
    best = None
    for p in pls:
        try:
            place = int(p.get("place"))
        except (TypeError, ValueError):
            continue
        key = (place, 0 if not (p.get("section") or "").strip() else 1)
        if best is None or key < best[0]:
            best = (key, p)
    if not best:
        return ""
    sec = (best[1].get("section") or "").strip()
    return f"#{best[0][0]} {sec or 'overall'}"


def list_products(conn: db_lib.Connection) -> list:
    """Flat admin roster of every product (for the editor sidebar), grouped/sorted
    category -> class -> best-tier -> name. Lightweight per row (no embedding blob)."""
    ensure_product_tables(conn)
    out = []
    for pid, pc, cat, brand, name, data, rank in conn.execute(
            "SELECT product_id, product_class, category, brand, name, data, rank_score FROM products"):
        try:
            d = json.loads(data) or {}
        except Exception:
            d = {}
        verds = d.get("verdicts") or []
        out.append({
            "product_id": pid, "product_class": pc or "", "category": cat or "",
            "brand": brand or "", "name": name or "", "rank_score": rank,
            "tier": (verds[0].get("tier") if verds else "") or "",
            "bcc_pick": d.get("bcc_pick") or "",
            "has_image": bool(d.get("image_url")),
            "offers": len(d.get("retailer_offers") or []),
            # Best curated placement, so the roster shows which rows a ranking put there.
            "placement": _best_placement(d),
        })
    out.sort(key=lambda p: (p["category"], p["product_class"],
                            _tier_rank({"verdicts": [{"tier": p["tier"]}]}), p["name"]))
    return out


def get_product(conn: db_lib.Connection, product_id: str) -> dict | None:
    """One product's full `data` blob (+ product_id/rank_score), or None."""
    ensure_product_tables(conn)
    row = conn.execute(
        "SELECT product_id, data, rank_score FROM products WHERE product_id = ?",
        (product_id,)).fetchone()
    if not row:
        return None
    try:
        d = json.loads(row[1]) if row[1] else {}
    except Exception:
        d = {}
    d["product_id"] = row[0]
    if d.get("rank_score") is None:
        d["rank_score"] = row[2]
    return d


# Curator-editable fields (top-level string/scalar). specs / retailer_offers / verdicts
# are handled structurally below.
_EDITABLE_SCALAR = ("brand", "name", "product_class", "category", "image_url",
                    "description", "bcc_pick", "bcc_blurb", "critique")


def update_product(conn: db_lib.Connection, product_id: str, patch: dict) -> dict | None:
    """In-place edit of one product (curator ACDV). Merges `patch` into the stored
    `data` blob, re-normalizes + re-embeds, and keeps the top-level columns + vec index
    in lockstep. Returns the updated product, or None if it doesn't exist."""
    ensure_product_tables(conn)
    row = conn.execute("SELECT data FROM products WHERE product_id = ?", (product_id,)).fetchone()
    if not row:
        return None
    d = json.loads(row[0]) if row[0] else {}
    for f in _EDITABLE_SCALAR:
        if f in patch:
            d[f] = patch[f]
    if isinstance(patch.get("specs"), dict):
        specs = d.get("specs") or {}
        specs.update({k: v for k, v in patch["specs"].items()})
        d["specs"] = specs
    if isinstance(patch.get("retailer_offers"), list):
        d["retailer_offers"] = patch["retailer_offers"]
    if isinstance(patch.get("verdicts"), list):
        d["verdicts"] = patch["verdicts"]
    if "rank_score" in patch:
        d["rank_score"] = patch["rank_score"]
    _normalize_product(d)   # re-canonicalize size/class if class or dims changed
    now = _now()
    blob = vec = None
    if _EMBED_OK:
        try:
            vec = embed_text(compose_product_text(d))
            blob = vec_to_bytes(vec)
        except Exception:
            blob = vec = None
    if blob is not None:
        conn.execute(
            "UPDATE products SET product_class=?, category=?, brand=?, name=?, data=?, "
            "rank_score=?, embedding=?, updated_at=? WHERE product_id=?",
            (d.get("product_class", ""), d.get("category", ""), d.get("brand", ""),
             d.get("name", ""), json.dumps(d), d.get("rank_score"), blob, now, product_id))
    else:
        conn.execute(
            "UPDATE products SET product_class=?, category=?, brand=?, name=?, data=?, "
            "rank_score=?, updated_at=? WHERE product_id=?",
            (d.get("product_class", ""), d.get("category", ""), d.get("brand", ""),
             d.get("name", ""), json.dumps(d), d.get("rank_score"), now, product_id))
    conn.commit()
    if vec is not None and _VEC_OK:
        try:
            vector_store.upsert_product_vector(
                conn, product_id, vec,
                product_class=(d.get("product_class") or None),
                category=(d.get("category") or None))
        except Exception as e:  # pragma: no cover
            print(f"[VEC] update_product upsert failed for {product_id}: {e}")
    d["product_id"] = product_id
    return d


def _load(conn: db_lib.Connection, product_id: str) -> dict | None:
    row = conn.execute("SELECT data FROM products WHERE product_id = ?", (product_id,)).fetchone()
    if not row:
        return None
    return json.loads(row[0]) if row[0] else {}


def replace_amazon_offer(conn: db_lib.Connection, product_id: str, asin: str) -> int:
    """Keep exactly ONE Amazon offer on the row — the verified ASIN. Offers are
    keyed by (retailer, asin), so a corrected ASIN was being APPENDED next to
    the wrong one (ChefAlarm carried the DOT's ASIN beside its own, 2026-09-08).
    Returns how many stale Amazon offers were dropped."""
    ensure_product_tables(conn)
    d = _load(conn, product_id)
    if d is None or not asin:
        return 0
    keep, dropped = [], 0
    for o in d.get("retailer_offers") or []:
        if (o.get("retailer") or "").strip().lower() == "amazon" \
                and (o.get("asin") or "").strip().upper() != asin.strip().upper():
            dropped += 1
            continue
        keep.append(o)
    if dropped:
        d["retailer_offers"] = keep
        conn.execute("UPDATE products SET data=?, updated_at=? WHERE product_id=?",
                     (json.dumps(d), _now(), product_id))
        conn.commit()
    return dropped


def set_realrank(conn: db_lib.Connection, product_id: str, realrank: dict) -> dict | None:
    """Attach the computed SCORE half. Cheap and re-runnable on its own — a ratings refresh
    updates this without touching the write-up or its approval.

    Does NOT touch `rank_score` (expert consensus — a different number), and does NOT
    re-embed: `compose_product_text` is an allow-list over brand/name/class/specs/
    description/blurb, so review prose has never been part of product↔product similarity and
    must not start being so now, or matching drifts from what a thing IS to how it reviewed.
    """
    ensure_product_tables(conn)
    d = _load(conn, product_id)
    if d is None:
        return None
    rr = dict(realrank or {})
    rr.setdefault("computed_at", _now())
    d["realrank"] = rr
    conn.execute(
        "UPDATE products SET data=?, realrank_score=?, realrank_at=?, updated_at=? "
        "WHERE product_id=?",
        (json.dumps(d), rr.get("score"), rr.get("computed_at"), _now(), product_id))
    conn.commit()
    d["product_id"] = product_id
    return d


def set_realstory(conn: db_lib.Connection, product_id: str, realstory: dict) -> dict | None:
    """Attach the WRITTEN half — verdict, assessment, and the attributed findings.

    A re-run RESETS approval: new evidence must not silently inherit a human's sign-off on
    the old evidence. (The score half carries no approval — arithmetic needs none.)
    """
    ensure_product_tables(conn)
    d = _load(conn, product_id)
    if d is None:
        return None
    prev = d.get("realstory") or {}
    rs = dict(realstory or {})
    rs.setdefault("generated_at", _now())
    if not rs.get("approved_by") and prev.get("approved_by"):
        rs["approved_by"], rs["approved_at"] = "", ""
    d["realstory"] = rs
    conn.execute(
        "UPDATE products SET data=?, realstory_verdict=?, realstory_at=?, updated_at=? "
        "WHERE product_id=?",
        (json.dumps(d), rs.get("verdict", ""), rs.get("generated_at"), _now(), product_id))
    conn.commit()
    d["product_id"] = product_id
    return d


def find_by_asin(conn: db_lib.Connection, asin: str) -> str | None:
    """The product carrying this ASIN in any of its retailer offers, or None.

    `_mfg_key` identity is brand + GTIN/MPN/model number, none of which a review roundup
    reliably states — so a curated pick would MISS every time and create a duplicate product
    on every re-run. An ASIN is the identity those picks actually carry (it comes from the
    reviewer's own buy link, project_buy_links_revenue), and it is exact: no fuzzy match, no
    embedding, no judgment. Colour/size variants are separate ASINs, which is why this is a
    lookup for merging rather than a claim that two ASINs are the same product.
    """
    ensure_product_tables(conn)
    asin = (asin or "").strip().upper()
    if not asin:
        return None
    for pid, dj in conn.execute("SELECT product_id, data FROM products"):
        try:
            for o in (json.loads(dj).get("retailer_offers") or []):
                if (o.get("asin") or "").strip().upper() == asin:
                    return pid
        except Exception:
            continue
    return None


def find_by_name(conn: db_lib.Connection, brand: str, name: str) -> str | None:
    """The product with exactly this brand and name, or None.

    The last identity resort for a pick that carries no ASIN and no manufacturer id — a
    premium brand that sells direct (Williams Sonoma, Le Creuset) has neither, and without
    this every re-run creates a second copy of it.

    EXACT, case- and space-insensitive only. No fuzzy match and no embedding: a wrong merge
    silently fuses two products and their offers, which is far more expensive to discover than
    a duplicate. If the reviewer rewords the title between runs this misses and we duplicate —
    the honest limit of a product with no vendor-agnostic identity.
    """
    ensure_product_tables(conn)
    b, n = " ".join((brand or "").split()).lower(), " ".join((name or "").split()).lower()
    if not n:
        return None
    row = conn.execute(
        "SELECT product_id FROM products "
        "WHERE lower(trim(name)) = ? AND lower(trim(COALESCE(brand,''))) = ? LIMIT 1",
        (n, b)).fetchone()
    return row[0] if row else None


def set_curation(conn: db_lib.Connection, product_id: str, curation: dict) -> dict | None:
    """Attach/refresh the class-ranking block.

    Like set_realstory this RESETS approval on a re-run, and like set_realrank it does NOT
    re-embed — `compose_product_text` is an allow-list, and a placement is a statement about
    the competing set rather than about what this product IS. Letting it feed similarity would
    make two products match because they placed alike, which is not a resemblance.

    Placements REPLACE rather than accumulate: a run re-ranks the whole class, so last run's
    "Best value #1" is not evidence once this run put something else there. Placements from
    OTHER collections are kept — they ranked a different set and this run says nothing about
    them.
    """
    ensure_product_tables(conn)
    d = _load(conn, product_id)
    if d is None:
        return None
    prev = d.get("curation") or {}
    cur = dict(curation or {})
    cur.setdefault("ranked_at", _now())
    coll = cur.get("collection") or ""
    kept = [p for p in (prev.get("placements") or [])
            if (p.get("collection") or "") != coll]
    cur["placements"] = kept + list(cur.get("placements") or [])
    # Always present and always empty on a fresh run — an absent key and a cleared one must
    # not read differently to the surfaces that gate on approval.
    cur["approved_by"] = "" if not cur.get("approved_by") else cur["approved_by"]
    cur["approved_at"] = "" if not cur.get("approved_at") else cur["approved_at"]
    d["curation"] = cur
    conn.execute("UPDATE products SET data=?, updated_at=? WHERE product_id=?",
                 (json.dumps(d), _now(), product_id))
    conn.commit()
    d["product_id"] = product_id
    return d


def approve_curation(conn: db_lib.Connection, product_id: str, who: str) -> dict | None:
    """Staff sign-off on the placement — the same gate RealStory carries, for the same
    reason: a ranking that drives a buy link must be read by a human before it earns."""
    ensure_product_tables(conn)
    d = _load(conn, product_id)
    if not d or not d.get("curation"):
        return None
    d["curation"]["approved_by"] = who or "staff"
    d["curation"]["approved_at"] = _now()
    conn.execute("UPDATE products SET data=?, updated_at=? WHERE product_id=?",
                 (json.dumps(d), _now(), product_id))
    conn.commit()
    d["product_id"] = product_id
    return d


def approve_realstory(conn: db_lib.Connection, product_id: str, who: str) -> dict | None:
    """Staff sign-off on the WRITE-UP: fit to earn. Nothing feeds the consumer/affiliate
    surface off an unreviewed automated assessment."""
    ensure_product_tables(conn)
    d = _load(conn, product_id)
    if not d or not d.get("realstory"):
        return None
    d["realstory"]["approved_by"] = who or "staff"
    d["realstory"]["approved_at"] = _now()
    conn.execute("UPDATE products SET data=?, updated_at=? WHERE product_id=?",
                 (json.dumps(d), _now(), product_id))
    conn.commit()
    d["product_id"] = product_id
    return d


def delete_product(conn: db_lib.Connection, product_id: str) -> bool:
    """Delete one product. The AFTER DELETE trigger on `products` cleans products_vec,
    so the CALLER must have loaded sqlite-vec (enable_vec) first — same contract as the
    recipe/dish delete paths (project_vec_delete_triggers)."""
    ensure_product_tables(conn)
    cur = conn.execute("DELETE FROM products WHERE product_id = ?", (product_id,))
    conn.commit()
    return cur.rowcount > 0


def distinct_classes(conn: db_lib.Connection) -> list:
    """[(product_class, category)] actually present in the products table — powers the
    class/category datalists in the editor (the dictionary tables are under-populated)."""
    ensure_product_tables(conn)
    return [(r[0], r[1]) for r in conn.execute(
        "SELECT product_class, category FROM products "
        "WHERE product_class IS NOT NULL AND product_class <> '' "
        "GROUP BY product_class, category ORDER BY category, product_class")]


# ============================================================================
#  Match-or-create save path — the product-first workflow (one product, many vendors).
#  A product is the entity (our product_id); a vendor is one RetailerOffer. Re-extracting
#  the same item from a different vendor MERGES the offer onto the existing product instead
#  of duplicating: match on the manufacturer key (brand + mpn/gtin/model_number) — which,
#  unlike an ASIN, is vendor-agnostic — else fall back to an embedding-nearest SUGGESTION the
#  curator confirms.
# ============================================================================

def compose_product_text(p: dict) -> str:
    """Utility-register text we embed for product<->product matching (brand, name, class,
    key specs). Kept generic so review-mined attributes fold in later."""
    specs = p.get("specs") or {}
    parts = [p.get("brand", ""), p.get("name", ""), p.get("product_class", ""),
             p.get("category", "")]
    for k in ("material", "capacity", "dimensions_in"):
        if specs.get(k):
            parts.append(str(specs[k]))
    # The LLM-normalized factual description is the richest semantic signal — it
    # carries material/construction/use that the structured fields miss.
    if p.get("description"):
        parts.append(str(p["description"]))
    if p.get("bcc_blurb"):
        parts.append(p["bcc_blurb"])
    return " | ".join(x for x in parts if x)


def _mfg_key(p: dict) -> str:
    """Vendor-agnostic identity: brand + the strongest manufacturer id present (GTIN > MPN >
    model_number). '' when none — then matching falls back to the embedding."""
    specs = p.get("specs") or {}
    brand = (p.get("brand") or "").strip().lower()
    for k in ("gtin", "mpn", "model_number"):
        v = str(specs.get(k) or "").strip().lower()
        if v:
            return f"{brand}|{k}:{v}"
    return ""


def _offer_key(o: dict) -> tuple:
    """De-dupe key for one vendor offer: (retailer, its own id). Re-extracting a vendor
    UPDATES its offer (price/availability), never adds a duplicate row."""
    ident = (o.get("asin") or o.get("sku") or "").strip().lower() or \
            (o.get("source_url") or "").split("?", 1)[0].rstrip("/").lower()
    return ((o.get("retailer") or "").strip().lower(), ident)


def _merge_offers(existing: dict, new_offers: list) -> None:
    offers = existing.get("retailer_offers") or []
    idx = {_offer_key(o): i for i, o in enumerate(offers)}
    for no in new_offers or []:
        k = _offer_key(no)
        if k in idx:
            offers[idx[k]].update({kk: vv for kk, vv in no.items() if vv not in (None, "", [])})
        else:
            offers.append(no)
            idx[k] = len(offers) - 1
    existing["retailer_offers"] = offers


def _fill_missing(existing: dict, incoming: dict) -> None:
    """A later vendor may carry specs/image the first didn't — fill only what's blank."""
    for f in ("image_url", "category", "product_class", "description"):
        if not existing.get(f) and incoming.get(f):
            existing[f] = incoming[f]
    es, ins = existing.setdefault("specs", {}), (incoming.get("specs") or {})
    for k, v in ins.items():
        if v and not es.get(k):
            es[k] = v


def find_matches(conn: db_lib.Connection, product: dict, *, k: int = 3) -> dict:
    """Suggest whether an incoming product is one we already have (a new vendor of it).
    Returns {'exact': product_id|None (manufacturer-key match), 'candidates': [{product_id,
    name, distance, confident}]} (embedding-nearest). The form uses this to offer
    'add as a vendor to X?' before saving."""
    ensure_product_tables(conn)
    _normalize_product(product)   # embed the SAME canonical text the save path stores
    key = _mfg_key(product)
    exact = None
    rows = conn.execute("SELECT product_id, data, embedding FROM products").fetchall()
    if key:
        for pid, dj, _ in rows:
            try:
                if _mfg_key(json.loads(dj)) == key:
                    exact = pid
                    break
            except Exception:
                continue
    candidates = []
    if _EMBED_OK:
        try:
            vec = embed_text(compose_product_text(product))
            if _VEC_OK:
                # vec0 KNN — the engine does the scan (SIMD), we only fetch names.
                hits = vector_store.find_similar_products(conn, vec, k=k)
                ids = [h["product_id"] for h in hits]
                names = {}
                if ids:
                    ph = ",".join("?" * len(ids))
                    names = dict(conn.execute(
                        f"SELECT product_id, name FROM products WHERE product_id IN ({ph})", ids))
                candidates = [{"product_id": h["product_id"], "name": names.get(h["product_id"], ""),
                               "distance": round(h["distance"], 3),
                               "confident": h["distance"] <= PRODUCT_MATCH_MAX_DIST}
                              for h in hits]
            else:
                # Fallback: in-Python numpy scan over the BLOB column.
                scored = []
                for pid, dj, blob in rows:
                    if blob is None:
                        continue
                    d = float(np.linalg.norm(vec - bytes_to_vec(blob)))
                    nm = ""
                    try:
                        nm = json.loads(dj).get("name", "")
                    except Exception:
                        pass
                    scored.append((d, pid, nm))
                scored.sort()
                candidates = [{"product_id": pid, "name": nm, "distance": round(d, 3),
                               "confident": d <= PRODUCT_MATCH_MAX_DIST}
                              for d, pid, nm in scored[:k]]
        except Exception:
            pass
    return {"exact": exact, "candidates": candidates}


def save_product(conn: db_lib.Connection, product: dict, *,
                 merge_into: str = None, embed: bool = True) -> dict:
    """Match-or-create. If `merge_into` (a product_id) is given, append this vendor's offer
    to that product; else auto-merge on an exact manufacturer key; else CREATE a new product
    (minting product_id) and embed it. Returns {product_id, action, vendors}. The embedding-
    nearest SUGGESTION is surfaced by find_matches (pre-save), so a create here means the
    curator declined any suggested merge."""
    ensure_product_tables(conn)
    now = _now()
    p = Product.model_validate(product).model_dump()
    _normalize_product(p)   # canonicalize dimensions/capacity/class size (idempotent)

    def _embed(rec: dict):
        """Return (blob, vec) for a product record, or (None, None) when embedding is off."""
        if not (embed and _EMBED_OK):
            return None, None
        v = embed_text(compose_product_text(rec))
        return vec_to_bytes(v), v

    def _index(pid_: str, rec: dict, vec) -> None:
        """Keep products_vec in lockstep with the BLOB (best-effort)."""
        if vec is None or not _VEC_OK:
            return
        try:
            vector_store.upsert_product_vector(
                conn, pid_, vec,
                product_class=(rec.get("product_class") or None),
                category=(rec.get("category") or None))
        except Exception as e:  # pragma: no cover
            print(f"[VEC] products_vec upsert failed for {pid_}: {e}")

    target = merge_into
    if target is None:
        key = _mfg_key(p)
        if key:
            for pid, dj in conn.execute("SELECT product_id, data FROM products"):
                try:
                    if _mfg_key(json.loads(dj)) == key:
                        target = pid
                        break
                except Exception:
                    continue

    if target:
        row = conn.execute("SELECT data FROM products WHERE product_id = ?", (target,)).fetchone()
        if row:
            existing = json.loads(row[0])
            _merge_offers(existing, p.get("retailer_offers") or [])
            _fill_missing(existing, p)
            _normalize_product(existing)   # in case the earlier row predates normalization
            blob, vec = _embed(existing)
            if blob is not None:
                conn.execute("UPDATE products SET data=?, brand=?, name=?, embedding=?, updated_at=? "
                             "WHERE product_id=?",
                             (json.dumps(existing), existing.get("brand", ""),
                              existing.get("name", ""), blob, now, target))
            else:
                conn.execute("UPDATE products SET data=?, brand=?, name=?, updated_at=? WHERE product_id=?",
                             (json.dumps(existing), existing.get("brand", ""),
                              existing.get("name", ""), now, target))
            conn.commit()
            _index(target, existing, vec)
            return {"product_id": target, "action": "merged",
                    "vendors": [o.get("retailer") for o in existing.get("retailer_offers", [])]}

    pid = str(uuid.uuid4())
    blob, vec = _embed(p)
    conn.execute(
        "INSERT INTO products(product_id, product_class, category, brand, name, data, "
        "rank_score, embedding, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
        (pid, p.get("product_class", ""), p.get("category", ""), p.get("brand", ""),
         p.get("name", ""), json.dumps(p), p.get("rank_score"), blob, now, now))
    conn.commit()
    _index(pid, p, vec)
    return {"product_id": pid, "action": "created",
            "vendors": [o.get("retailer") for o in p.get("retailer_offers", [])]}


def persist_extraction(conn: db_lib.Connection, ext: dict) -> dict:
    """Write one decoded review (ProductReviewExtraction shape) to the
    catalog. Returns counts. Idempotent per (product_class, name)."""
    ensure_product_tables(conn)
    now = _now()
    pc = ext["product_class"]
    src = ext.get("review_source") or {}

    conn.execute("INSERT OR IGNORE INTO product_categories(name, created_at) VALUES (?, ?)",
                 (pc.get("category", ""), now))

    # Upsert the class; append this review source to its source list.
    row = conn.execute("SELECT data FROM product_classes WHERE name = ?", (pc["name"],)).fetchone()
    sources = []
    if row and row[0]:
        try:
            sources = (json.loads(row[0]) or {}).get("sources", [])
        except Exception:
            sources = []
    if src and not any(s.get("url") == src.get("url") for s in sources):
        sources.append(src)
    conn.execute("""
        INSERT INTO product_classes(name, category, criteria, buying_guide, data, created_at, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(name) DO UPDATE SET
            category=excluded.category, criteria=excluded.criteria,
            buying_guide=excluded.buying_guide, data=excluded.data, updated_at=excluded.updated_at
    """, (pc["name"], pc.get("category", ""), json.dumps(pc.get("criteria", [])),
          pc.get("buying_guide", ""), json.dumps({"sources": sources}), now, now))

    inserted = updated = 0
    for p in ext.get("products", []):
        product = _build_product(pc, p)
        data = json.dumps(product.model_dump())
        existing = conn.execute(
            "SELECT product_id FROM products WHERE product_class = ? AND lower(name) = lower(?)",
            (pc["name"], product.name),
        ).fetchone()
        if existing:
            conn.execute("""
                UPDATE products SET category=?, brand=?, data=?, updated_at=? WHERE product_id=?
            """, (product.category, product.brand, data, now, existing[0]))
            updated += 1
        else:
            conn.execute("""
                INSERT INTO products(product_id, product_class, category, brand, name, data, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """, (str(uuid.uuid4()), product.product_class, product.category,
                  product.brand, product.name, data, now, now))
            inserted += 1
    conn.commit()
    return {"class": pc["name"], "inserted": inserted, "updated": updated,
            "products": inserted + updated}
