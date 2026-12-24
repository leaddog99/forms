"""Curated picks -> catalog product records.

The end of the run, and the reason it exists: a brief nobody can act on is an essay. What
comes out the far side is a row in `products` carrying the placement, the reasoning, the
owner evidence and the buy links.

Three rules the mapping is built around:

  IDENTITY IS THE ASIN. `catalog_store._mfg_key` matches on brand + GTIN/MPN/model number,
  and a review roundup states none of those reliably — so every re-run would create a
  duplicate. An ASIN taken from the reviewer's own buy link is the identity these picks
  actually carry, and it is exact.

  ONE PRODUCT, MANY PLACEMENTS. The same pan can be overall #2 and "Best value" #1. That is
  one product record holding two placements, not two records.

  A SUSPECT LISTING PUBLISHES NO BUY LINK. When enrichment flagged the ASIN as a different
  product, the record is still created — a reviewer really did rank that product — but the
  Amazon offer is dropped rather than published. Dropping an offer costs one placement;
  emitting the wrong one sends a reader (and our commission) to the wrong thing.
"""
from __future__ import annotations

from input.pipeline import db as db_lib

from intake.products import catalog_store


def _identity(p: dict) -> tuple:
    """Group placements that describe the SAME product. ASIN when we have one; otherwise the
    brand+title, which is all a pick without a verified listing gives us."""
    asin = (p.get("asin") or "").strip().upper()
    if asin:
        return ("asin", asin)
    return ("name", (p.get("manufacturer") or "").strip().lower(),
            (p.get("product_title") or "").strip().lower())


def _pick_label(p: dict) -> str:
    sec = p.get("section") or "overall"
    return f"{sec} #{p.get('place')}"


# `bcc_pick` is deliberately NOT written from a run. Filling it looked free — a create could
# stamp "Best Overall" and existing surfaces would light up — but `save_product`'s merge path
# never rewrites it, so a product demoted to #3 by a later run kept the badge from the first
# one (measured: the USA Pan 1140LF, still reading "Best Overall" at overall #3). A field we
# can set but cannot refresh is a staleness trap. The placement is authoritative and lives in
# `curation`, where it is replaced wholesale every run; bcc_pick stays a human field.


def _offers_for(picks: list, *, drop_amazon: bool) -> list:
    """RetailerOffer rows from the enriched buy links.

    `source_url` holds the CLEAN destination — every tracking parameter already stripped by
    buy_links.clean_url, because a harvested link carries the REVIEWER's affiliate tag and
    republishing it would pay them on our sale. `affiliate_url` stays blank on purpose: our
    codes are minted at click time, so nothing is stored pre-tagged.
    """
    seen, out = set(), []
    for p in picks:
        asin = (p.get("asin") or "").strip().upper()
        for o in (p.get("offers") or []):
            retailer = (o.get("retailer") or "").strip()
            url = (o.get("url") or "").strip()
            if not url:
                continue
            is_amazon = "amazon." in url.lower() or retailer.lower() == "amazon"
            if is_amazon and drop_amazon:
                continue
            key = (retailer.lower(), url.split("?")[0].rstrip("/").lower())
            if key in seen:
                continue
            seen.add(key)
            out.append({"retailer": retailer or "source", "source_url": url,
                        "asin": asin if is_amazon else "",
                        "affiliate_url": "",
                        "price": p.get("current_price") or p.get("typical_price")})
    if not drop_amazon:
        asin = next((("" + (p.get("asin") or "")).strip().upper() for p in picks
                     if (p.get("asin") or "").strip()), "")
        if asin and not any((o.get("asin") or "") == asin for o in out):
            out.append({"retailer": "Amazon", "asin": asin,
                        "source_url": f"https://www.amazon.com/dp/{asin}",
                        "affiliate_url": "", "price": None})
    # Amazon FIRST (curator policy 2026-08-31): Prime shipping makes it the
    # preferred buy path wherever it carries the product; other retailers
    # (Walmart, Kohl's, Shopify stores) follow. Stable within each group.
    out.sort(key=lambda o: 0 if (o.get("retailer") or "").lower() == "amazon"
             or "amazon." in (o.get("source_url") or "").lower() else 1)
    return out


def _realrank_from(picks: list, collection: str) -> dict | None:
    """The owner half, when enrichment got a real histogram. Arithmetic over the feed — never
    the model's opinion — which is why it needs no approval."""
    src = next((p for p in picks if p.get("owner_count") and p.get("realrank_score") is not None),
               None)
    if not src:
        return None
    return {
        "score": src.get("realrank_score"),
        "score_basis": f"Amazon owner histogram, {int(src['owner_count']):,} ratings "
                       f"(curated run: {collection})",
        "owner": {"avg_rating": src.get("owner_rating"),
                  "review_count": src.get("owner_count"),
                  "histogram": src.get("owner_histogram") or [],
                  "polarization": ({"label": src.get("rating_shape")}
                                   if src.get("rating_shape") else {}),
                  # Amazon's AI review summary + attribute sentiment — owner voice,
                  # standard since 2026-09-14 (absent when the listing had none).
                  "summary": src.get("owner_summary") or "",
                  "themes": src.get("owner_themes") or [],
                  "sources": [{"source": "amazon", "listing_id": src.get("asin") or "",
                               "avg_rating": src.get("owner_rating"),
                               "count": src.get("owner_count"),
                               "histogram": src.get("owner_histogram") or []}]},
    }


def _curation_from(picks: list, *, collection: str, product_class: str,
                   job_id: int | None) -> dict:
    return {
        "collection": collection,
        "product_class": product_class,
        "job_id": job_id,
        "placements": [{
            "collection": collection,
            "section": p.get("section") or "",
            "place": p.get("place"),
            "best_for": p.get("best_for") or "",
            "why_it_ranks_here": p.get("why_it_ranks_here") or "",
            "edge_over_next": p.get("edge_over_next") or "",
            "important_tradeoff": p.get("important_tradeoff") or "",
            "typical_price": p.get("typical_price"),
            "current_price": p.get("current_price"),
            "price_type": p.get("price_type") or "",
            "source_links": p.get("source_links") or [],
        } for p in picks],
    }


def _existing_row(conn: db_lib.Connection, rows: list, asin: str, suspect: bool,
                  brand: str, title: str) -> str | None:
    """Which catalog row this pick already IS, strongest evidence first.

    Getting this wrong in either direction is expensive, so the order is deliberate:

      1. the product_id the LAST RUN linked to this pick — a fact we recorded, not a guess;
      2. the ASIN, exact, when the listing wasn't flagged as a different product;
      3. brand + name exactly — the only identity a direct-sell product carries.

    A miss creates a duplicate on every re-run (measured: the Williams Sonoma pan, which has
    no ASIN and no manufacturer id, forked a second row on the second run). Falling through
    to `save_product`'s own manufacturer-key match is the last step, not the first.
    """
    for r in rows:
        pid = (r.get("product_id") or "").strip()
        if pid:
            return pid
    if asin and not suspect:
        hit = catalog_store.find_by_asin(conn, asin)
        if hit:
            return hit
    return catalog_store.find_by_name(conn, brand, title)


def _suspect(p: dict) -> bool:
    """Should the product record withhold this pick's ASIN?

    Only when the LISTING-IDENTITY scorer rejected the listing (identity.py,
    2026-09-08). Any identity_warning used to count — including the on-class
    title-phrasing flag, which is a class-membership question, not a listing
    one — so Lansinoh's glass bottle and the Laguiole set lost their ASINs on
    the catalog row while the pick itself was verified. A curator ack clears it."""
    if p.get("warning_ack"):
        return False
    if (p.get("verified_title") or "").strip():
        return False                     # verified or weak-listed by the scorer
    score = p.get("identity_score")
    if score is not None:
        try:
            return float(score) < 0.34   # identity.WEAK — the reject band
        except (TypeError, ValueError):
            pass
    return bool(p.get("identity_warning"))


def materialize(conn: db_lib.Connection, *, collection: str, product_class: str,
                picks: list, job_id: int | None = None,
                on_result=None) -> dict:
    """Turn a run's placements into catalog rows. Returns a summary.

    `on_result(slot, product_id, action)` is called per placement so the caller can write the
    link back onto the pick row without this module knowing about that table.
    """
    groups: dict[tuple, list] = {}
    for p in picks:
        groups.setdefault(_identity(p), []).append(p)

    created = merged = skipped = 0
    for ident, rows in groups.items():
        title = (rows[0].get("product_title") or "").strip()
        brand = (rows[0].get("manufacturer") or "").strip()
        if not title:
            skipped += len(rows)
            continue
        asin = (rows[0].get("asin") or "").strip().upper()
        suspect = _suspect(rows[0])
        offers = _offers_for(rows, drop_amazon=suspect)

        product = {
            "product_class": product_class,
            "brand": brand,
            "name": title,
            "specs": {"capacity": rows[0].get("capacity") or "",
                      "model_number": rows[0].get("model_number") or ""},
            "retailer_offers": offers,
            "sources": sorted({s for p in rows for s in _sources_of(p)}),
        }
        if rows[0].get("image"):
            product["image_url"] = rows[0]["image"]

        res = catalog_store.save_product(conn, product,
                                         merge_into=_existing_row(conn, rows, asin, suspect,
                                                                  brand, title))
        pid, action = res["product_id"], res["action"]
        created += action == "created"
        merged += action == "merged"
        if asin and not suspect:
            # One Amazon offer per row: a corrected ASIN must REPLACE the old
            # one, not sit beside it (offers merge by (retailer, asin)).
            stale = catalog_store.replace_amazon_offer(conn, pid, asin)
            if stale:
                print(f"[CURATE]   dropped {stale} stale Amazon offer(s) on {title[:40]}")

        rr = _realrank_from(rows, collection)
        if rr:
            catalog_store.set_realrank(conn, pid, rr)
        catalog_store.set_curation(conn, pid, _curation_from(
            rows, collection=collection, product_class=product_class, job_id=job_id))

        for p in rows:
            if on_result:
                on_result(p.get("slot") or p.get("_slot") or "", pid, action)
            note = " [ASIN withheld — listing looked like another product]" if suspect else ""
            print(f"[CURATE]   {action:<7} {_pick_label(p):<22} {brand} {title}"[:150] + note)

    # Register this run's class in the PRODUCT-CLASS REGISTRY (idempotent —
    # seed_from_catalog only adds names not already present, and embeds them
    # so snap() sees them). Without this, a curated run created products under
    # a class the registry never learned: the Tube Pan collection existed,
    # Apple Cake's signals showed tube pan at 151.7x lift, and the class
    # proposer — told to reuse registry names — proposed Springform Pan (26x)
    # instead, because Tube Pan wasn't on the list it was reusing from
    # (2026-08-30). The Amazon-search run's classes reached the registry via
    # the one-shot seeding; new curated classes now register at run end.
    try:
        from intake.products import class_registry
        seeded = class_registry.seed_from_catalog(conn)
        class_registry.ensure_embeddings(conn)
        if seeded.get("added"):
            print(f"[CURATE] class registry: added {seeded['added']}")
    except Exception as e:
        print(f"[CURATE] class-registry seeding skipped: {type(e).__name__}: {e}")

    return {"products_created": created, "products_merged": merged,
            "placements": len(picks), "skipped": skipped,
            "distinct_products": len(groups)}


def rematerialize(conn: db_lib.Connection, name: str, *, job_id: int | None = None) -> dict:
    """Re-run materialize over a collection's STORED picks — no research, no
    network. The propagation step a fix-ASIN needs (2026-09-08): the pick row
    was corrected but the catalog row it materialized still carried the old
    or withheld ASIN. Idempotent: product_id links make every row a merge."""
    from intake.products import curated_collections as ccs
    coll = ccs.get_collection(conn, name)
    if not coll:
        raise ValueError(f"no curated collection named {name!r}")
    stored = [p for p in ccs.list_picks(conn, name) if not p.get("excluded")]

    def _link(slot, pid, action):
        ccs.set_pick_product(conn, name, slot, pid, action)
    return materialize(conn, collection=name, product_class=coll["product_class"],
                       picks=stored, job_id=job_id, on_result=_link)


def _sources_of(p: dict) -> list:
    """The REVIEWERS covering this pick, by name.

    `Product.sources` means "reviewer names covering this product", so only the named
    authorities count. A pick's `source_links` are whatever was read to verify the row, which
    includes retailer product pages — the first cut derived hostnames from them and wrote
    `walmart.com` and `nordstrom.com` into the reviewer list, turning a buy link into an
    apparent review. An unrecognized host now yields nothing rather than a guess.

    Matching reuses the fetcher's own `_host_ok`, which already knows that Wirecutter is a
    PATH under nytimes.com — two copies of that rule would eventually disagree.
    """
    try:
        import realrank_research as rr
    except Exception:
        return []
    out = []
    for u in (p.get("source_links") or []):
        for label, site in rr.SOURCE_SITES:
            try:
                if rr._host_ok(str(u), site):
                    out.append(label)
                    break
            except Exception:
                continue
    return out
