# The recipe editor for members: a variant of the staff form

*Design note, 2026-12-21. Status: proposal, nothing built.*

## 1. Where we are

There is one recipe page, `forms/recipe_form_styled.html`, and both audiences use it:

- **Staff** use it on recipes.tbotb.com.
- **Members** reach the same file on bestcooksclub.com, through the bookmarklet, the phone door, `/r/<id>` links and the customer menu.

The public host allows the file (input/pipeline/host_gate.py, "the recipe form IS customer-facing — same page for both audiences"). Permissions stop a member from changing library rows, but every admin affordance still renders for them:

- scores (PA, DA, OU, the recipe-text score);
- the Dish, Match and Nearest chips;
- the extraction trace, with timings, prompt and model;
- the processing-metadata panel and batch tags;
- Enrich, Rework for cooking, the Menu actions;
- the collection switcher with user ids ("John Landry (#1)").

The page is about 10,000 lines and was built for a curator at a desk. Members mostly arrive on a phone, holding a recipe they just captured.

## 2. What a member is doing on this page

1. **Capture.** A URL, a photo, pasted text or a forwarded mail becomes a recipe in *My recipes*.
2. **Check and correct.** Fix the title, an ingredient, a step or the servings, swap the photo, add a note. Nothing more technical than that.
3. **Find.** Search their own recipes and the library with the same sidebar search: words, Dish, Site, Channel, chips, Undo.
4. **Use.** Cook it, add it to a menu or a cookbook, share the link.

They never need to know how a recipe was scored, matched, extracted or paid for. Those answers belong to the curator.

## 3. Proposal: one model and one save path, two pages

The member page is its own file, `forms/my_recipe.html`, built from shared parts. It is not the staff form with sections hidden.

**Why not hide sections in one page?**

- A hidden admin control is still in the page source, still in the bundle and still one CSS slip from showing.
- The page stays a 10,000-line desk tool on a phone.
- Every staff change becomes a question of whether a member can see it, which is the drift the customer-menu split already solved for the hamburger.

**What stays single** (memory: single canonical path):

- The recipe model (recipe_model.py).
- The save path (`_save_recipe_core`).
- The extract endpoints, with the dish matched at extract.
- Permissions (`_require_owner`, `_require_perm`).
- The search endpoint and its log.

The member page is a different view of the same record, not a second pipeline.

**What gets lifted into shared files**, so neither page owns a copy (memory: reuse layout components):

- **Sidebar search** → `forms/recipe-search.js`: the search box, the Filters dialog, chips, count, Undo, recovery, address state and search-log reporting. Both pages mount it. This is the part that must be best in class (memory: search is the raison d'être), so it lives once.
- **The field kit** (`LibraryShell.dressFields`): the style guide's 44/48 px fields with launch, copy and clear icons. The staff form does not use it yet; adopting it there is a separate restyle.
- **Ingredient and step editors**, if they can be cut cleanly from the staff form. If not, the member page gets simpler ones over the same model fields.

## 4. The member page, field by field

- **Top:** photo, title, and the source as a link to the original (`Serious Eats ↗`, or the channel for a video), with the author's credit. No scores.
- **Filed under:** the dish, read-only, linking to the book's dish page (`/book/<slug>`), not to a sidebar search. The library's own term is used only where the member would recognise it.
- **Course:** the staff "Chapter" renamed, as a member-facing select.
- **Ingredients, steps, servings, times, notes:** editable with the field kit. Servings rescales on the cook view as it does today.
- **Actions:**
  - one primary button, Save, using the unsaved-state rule (memory);
  - Cook, Add to menu and Share as secondary buttons;
  - Delete as the quiet danger button.
- **Absent:** scores, chips, the trace, metadata, Enrich, Rework, batch tags, user ids, model and cost text, vendor names (memory: no vendor names to users).

Rework and Enrich come back later only as member features with their own words and pricing ("Make it cook-ready"), never as the staff buttons.

## 5. Routing

- **bestcooksclub.com** serves `my_recipe.html` for the bookmarklet's hand-off, the phone door, `/r/<id>` and the customer menu. `recipe_form_styled.html` leaves the public allow-list, so a member cannot reach the staff form even by typing its address.
- **recipes.tbotb.com** keeps the staff form for staff. A staff link can open any recipe in the member view to check it ("View as member").

## 6. Order of work

1. Lift the sidebar search into `recipe-search.js`, with the staff form as its first user. No visible change; this proves the seam.
2. Build `my_recipe.html` to the style guide, phone first: finger sizes, one column, the field kit.
3. Move the public routes to it and take the staff form off the public allow-list. Check the bookmarklet, the phone door, mail-in and `/r/` links end to end.
4. Restyle the staff form onto the field kit and the Foundations rules. It is the larger job and has no member impact.

## 7. Open questions

1. Can a member edit a **library** recipe? Today they claim a copy into their own collection; that seems right, and the member page should say "Save a copy to my recipes" there, not show a disabled form.
2. **Course vs Chapter:** one taxonomy shown under two names, or does the member side need its own grouping, such as their own cookbook sections?
3. Should the member's **search defaults** and the sidebar's collection switch become "My recipes · Library" tabs instead of a user-id field?
4. What does a member see when **extraction fails**? Today's staff trace is the wrong answer. A plain retry, paste-the-text and add-a-photo panel is probably the right one.
