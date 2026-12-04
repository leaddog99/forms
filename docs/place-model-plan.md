# Place model plan: one resolved cuisine and place per recipe

Status: PLAN, 2026-12-04. Nothing here is built except step 0. Deletions in step 6 wait for the
curator's approval, field by field (no silent removal).

## Why

"Where is this dish from" is held in eight places that disagree. On the 20,174 master recipes,
measured 2026-12-04 on bcc_test:

| Field | Filled | Distinct | What it is |
|---|---|---|---|
| `recipeCuisine` | all | 1,441 | the publisher's own label ("American, Italian", "Greece"), but overwritten by dish inheritance |
| `_identity.cuisine` | all | 172 | the identity card: a model's reading of the recipe |
| `_identity.ethnicity` | all | 471 | the identity card |
| `_identity.originRegion` | 13% | 167 | the identity card |
| `provenance.ethnicity` | all | 332 | the RESOLVED value: page, then dish, then card (2026-11-28) |
| `provenance.originRegion` | 98% | 604 | the resolved region, same rule |
| `provenance.traditionalContext` | 4% | 708 | free prose, nearly every value unique |
| `provenance.fromCard`, `_master.origin_from_dish` | | | bookkeeping: which of the above were copied from where |

And on the dish: `dishes.ethnicity`, `dishes.origin_region` and their `_source` columns, free
text written by a model dish by dish.

They disagree. The card's ethnicity and the resolved one differ on 18% of recipes; the two
region fields differ on 25% of the rows that have both; a recipe's ethnicity matches its own
dish's on 67%. None of it points at the controlled lists that now exist: `cuisines` (668, with
parents) and `places` (36), with `cuisine_links` covering 848 of 883 dishes and `dish_places`
243 dishes, all proposals not yet confirmed (basis `field` / `model`).

Step 0, done 2026-12-04 (commit 6e01670): the `ethnicity` column behind the search dropdown read
the card, not the resolved value, so a curator's correction never reached search. It now reads
`provenance.ethnicity`. The book grid was never affected: it reads the dish.

## The model

Two separate facts, never mixed (memory: a cuisine is a cooking tradition, not a country).

**Cuisine** is a link from the recipe to `cuisines`, through the `cuisine_links` table that
dishes, domains and chefs already use (`entity_type = 'recipe'` is already allowed there).
Role `main`, optionally `also`; `basis` says where it came from; `confirmed` says a person
accepted it.

**Place** is a link from the recipe to `places`. `dish_places` becomes `place_links` with the
same `entity_type` / `entity_key` shape as `cuisine_links`, so dishes and recipes share one
table and one set of functions (places.py), the way cuisines.py already works.

**A recipe inherits from its dish and stores only its exceptions.** The order of authority
stays the curator's rule of 2026-11-28: the page's own statement, then the dish, then the
card. In practice most recipes say nothing the dish does not, so instead of copying the dish's
cuisine onto 11,000 recipes (and having the copies go stale when the dish is corrected), a
recipe gets its own link only when it differs: the page declares another cuisine, or a person
set one. The recipe's EFFECTIVE cuisine is its own link if it has one, otherwise its dish's,
otherwise the card's reading as an unconfirmed proposal. One SQL view, `recipe_origin`, computes
it, and everything that filters, groups or shows a recipe's origin reads that view.

The basis values for recipe links: `page` (the publisher declared it), `curator` (a person set
it), `card` (the model's reading, used only when there is no dish). A dish-derived value is
never stored on the recipe; it is read through the dish.

**Evidence stays where it is, and stops being overwritten.** `recipeCuisine` keeps exactly
what the publisher wrote (it is also the schema.org field we export, so the export writes the
effective cuisine's name there instead of the stored text). `_identity.*` keeps the card's
reading; the matcher and embeddings use it. Inheritance no longer writes into either.

## Field by field

| Field | Becomes | When it goes |
|---|---|---|
| `recipeCuisine` | publisher's label only; inheritance stops writing it | stays (evidence, schema.org) |
| `_identity.cuisine / ethnicity / originRegion` | card evidence, unchanged | stays |
| `provenance.ethnicity` | recipe `cuisine_links` row (basis page / curator / card) | step 6, after readers move |
| `provenance.originRegion` | recipe `place_links` row | step 6 |
| `provenance.fromCard` | the link's `basis` | step 6 |
| `_master.origin_from_dish` | nothing: inheritance is read, not copied | step 6 |
| `provenance.traditionalContext` | prose, not a place: moves to the dish story (project_dish_story_ethnicity) | curator decides |
| `dishes.ethnicity / origin_region (+ _source)` | the sentence a person reads, as places.py already says; nothing filters on them | stays as text |
| column `ethnicity` | `recipe_origin.cuisine_key` facet | step 5 |
| column `cuisine` | retired (it is the card's reading) | step 5 |

## The recipe model (recipe_model.py) and the five edges

The model changes first, before any code (memory: recipe model first). `ProvenanceInfo` loses
`ethnicity`, `originRegion` and `fromCard` only at step 6; until then they are read-only
compatibility fields, marked deprecated in the model. The recipe payload gains an `origin`
block that the API fills from `recipe_origin` on load and accepts on save:

    origin: {cuisine: {key, name, basis, confirmed}, also: [...],
             places: [{key, name, role, basis, confirmed}]}

It is not stored in `data`: it is the links, read in and written back. Every edge of the
round trip is covered in the same change (memory: DB to form, five edges):

1. DB to form load (`loadForm`): the Cuisine and Origin fields show `origin`, with the
   basis (from the page / from the dish / proposed) beside each.
2. Metadata panel: unchanged.
3. Form save to DB: the Cuisine and Origin fields become pickers over `cuisines` and
   `places`; a pick saves a `curator` link. Clearing a recipe's own link falls back to the
   dish; "none" is an explicit choice, so a cleared value stays cleared.
4. Extract to form (`populateFormFromRecipe`): same as 1.
5. Payload to model to DB: `origin` validated against the lists; links written in the save
   transaction; nothing written into `data`.

## Steps

Each step is checked on both engines (SQLite snapshot and bcc_test) before it ships.

1. **Lists ready.** Places grows to cover what recipes name: today 604 region strings
   against 36 places. Countries first (all of them, one pass), then regions as the cookbooks
   need them. The generic labels ("Asian", "European", "Southern", "International") are
   decided by the curator: groups in `cuisines`, or left unmapped.
2. **Dish links confirmed.** The 880 `field` dish links and 243 place links are proposals;
   the curator confirms them in the cuisines and places editors. Recipes inherit only what a
   dish has CONFIRMED, otherwise the dish's link counts as a proposal on the recipe too.
3. **Recipe links seeded.** One pass writes a recipe link where the recipe differs from its
   dish: from the page (`recipeCuisine` and the page's region, canonicalised and found in
   the lists) or from a curator edit already in `provenance` (where `fromCard` and
   `origin_from_dish` do not account for it). Measured: 96% of resolved ethnicity values and
   91% of canonicalised `recipeCuisine` values already map to a cuisine.
4. **Model, API and form.** recipe_model.py first, then the five edges above; the save path's
   `_fill_origin_from_card` and `_inherit_dish_origin` stop writing into `data`.
5. **Readers move.** Search facets, the book pages, cohort and coverage code, exports read
   `recipe_origin`. The `ethnicity` and `cuisine` columns are retired; the facet is
   `cuisine_key` (filter keys are columns: memory project_json_vs_columns_tiers).
6. **Delete the duplicates**, field by field, with the curator's approval: the `provenance`
   place fields, `fromCard`, `origin_from_dish`. A grep and the field-reference inventory
   (scratch field_refs.py) show no reader left before each goes.

## Open questions for the curator

1. Generic labels: should "Asian", "European", "Southern" and "International" be groups in
   `cuisines`, or should a recipe carrying only that stay unmapped until someone picks?
2. Places depth: countries everywhere now, regions only for the cuisines that have
   cookbooks (Greek first)? Or regions wherever recipes name them?
3. `traditionalContext`: move to the dish story, or keep on the recipe as prose?
4. Should a recipe be allowed a different cuisine from its dish without a person confirming
   it (the page says so), or does a page-declared difference stay a proposal?
