# Food Network "Best Recipes" → dishes: work log

Source: https://www.foodnetwork.com/recipes/photos/food-network-kitchen-s-best-recipes
(104 slides, read 2026-12-20; the site refuses plain fetches, so the list came from a
page reader. Slides 1-41 are verbatim; 42-104 were summarised and must be re-checked
against the page before they are used.)

Curator's rules (2026-12-20):
- Title: drop "The Best" / "Best"; rename if a better dish name exists.
- Duplicate (same dish by name, alias, or recipe vectors): add the title as an ALIAS
  when the name differs; nothing else.
- New dish: two search lines, "<title>" (40 results) and "<title> recipe" (40
  results); 15 saved. A foreign dish (ethnic name) also gets a native-language line:
  25 results, 5 keeps. Videos: the global setting seats up to 3 that pass the method
  check. Then queue its refresh. (Corrected by the curator the same day: first
  written as "40 searched / 40 kept".)
- Run in batches of five; curator reviews each batch.

Columns: # · slide title · dish name used · outcome · notes.

## Batch 1 (slides 1-5), 2026-12-20

| # | Slide | Dish | Outcome | Notes |
|---|---|---|---|---|
| 1 | The Best Chicken and Rice | Chicken and Rice | exists | dish already there (40 searched / 15 kept); left as is |
| 2 | The Best Stuffed Shells | Baked Stuffed Shells | alias added | "Stuffed Shells"; vectors: 13 of 13 recipes sit nearest Baked Stuffed Shells |
| 3 | The Best Turkey Meatloaf | Turkey Meatloaf | exists | (100 searched / 10 kept); no parent yet - Meatloaf is the natural one |
| 4 | The Best Potato Skins | Potato Skins | exists | its parent is **Potato Latkes**, which looks wrong (Potatoes?) - for the curator |
| 5 | The Best Buttermilk Waffles | Waffles | alias added | "Buttermilk Waffles"; a buttermilk waffle is the classic waffle |

No new dishes in batch 1, so no jobs queued.

**Rerun (curator: "rerun those 5 thru the process ... meaning do the extract"):**
the five dishes brought to the standard shape where they fell short (Turkey
Meatloaf: added "Turkey Meatloaf Recipe", 100/10 -> 40/15; Potato Skins: 10 -> 15
saved; Waffles left at 4 lines / 50 / 20, more than standard) and a refresh queued
for each: jobs 4426 Chicken and Rice, 4427 Baked Stuffed Shells, 4428 Turkey
Meatloaf, 4429 Potato Skins, 4430 Waffles. Results: (to fill in when they finish)

## Batch 2 (slides 6-10), 2026-12-20

| # | Slide | Dish | Outcome | Notes |
|---|---|---|---|---|
| 6 | The Best Chicken-Fried Steak | Chicken Fried Steak | **created** | lines "Chicken Fried Steak" 40 + "... Recipe" 40, 15 saved; alias "Chicken-Fried Steak"; chapter Meat. Jobs 4433 (dish check), 4434 (refresh) |
| 7 | The Best Stuffed Peppers | Stuffed Peppers | exists | already standard (2 lines, 40, 15) |
| 8 | The Best Honey-Glazed Salmon | Glazed Salmon | alias added | "Honey-Glazed Salmon", "Honey Glazed Salmon"; its description already names a honey glaze. Note: Glazed Salmon saves 10, not 15 |
| 9 | The Best Steak Tips | Steak Tips | exists | already standard |
| 10 | The Best Minestrone | Minestrone Soup | exists | already standard; vectors agree (tier "same") |

## Batch 3 (slides 11-20), 2026-12-20

| # | Slide | Dish | Outcome | Notes |
|---|---|---|---|---|
| 11 | The Best Blueberry Muffins | Blueberry Muffins | exists | under Muffins; 100 searched / 20 saved |
| 12 | The Best Grilled Chicken Breasts | Grilled Chicken Breast | **created** | singular, like Baked Chicken Breast; alias "Grilled Chicken Breasts"; chapter Poultry; job 4435 |
| 13 | The Best Baingan Bharta | Baingan Bharta | exists | foreign dish; 40 / 10 (not yet standard, no native-language line) |
| 14 | The Best Shrimp and Grits | Shrimp and Grits | exists | 120 / 20 |
| 15 | The Best Shish Kebabs | Kebabs | exists | "Shish Kebabs" is already an alias of Kebabs |
| 16 | The Best Cheesy Potatoes | Funeral Potatoes | alias added | "Cheesy Potatoes", "Cheesy Potato Casserole": the same cheesy potato casserole |
| 17 | The Best Baked Salmon | Baked Salmon | exists | standard |
| 18 | The Best Pepper Steak | Pepper Steak | exists | 1 line, 50 / 12 |
| 19 | The Best Chicken Cacciatore | Chicken Cacciatore | exists | standard |
| 20 | The Best Pork Fried Rice | Pork Fried Rice | **created** | child of Fried Rice; chapter Rice & Grains; job 4436 |

Dish check (rematch) for the new dishes: job 4437. From batch 3 on, jobs run four at a time
(curator: "let's do four in parallel").

**Re-run of every existing dish (curator 2026-12-20):** "run all these jobs since many
don't have videos". Every dish the slides map to gets a refresh on the current pipeline
(video lane included). Standard applied to the old ones: two lines and 15 saved; a dish
with MORE (extra lines, bigger search counts) keeps them ("if they have more leave them").
Changed: Pepper Steak (added "Recipe" line, 50/12 -> 40/15), Glazed Salmon (10 -> 15),
Baingan Bharta (10 -> 15, plus Hindi line "बैंगन का भरता" 25 results / 5 keeps, gl=in),
Waffles (20 -> 15 saved; keeps 4 lines, 50), Blueberry Muffins (20 -> 15; keeps 100),
Shrimp and Grits (20 -> 15; keeps 120). Refreshes queued: 4439-4448
(Stuffed Peppers, Minestrone Soup, Glazed Salmon, Blueberry Muffins, Baingan Bharta,
Shrimp and Grits, Kebabs, Baked Salmon, Pepper Steak, Chicken Cacciatore); Steak Tips
was already running (job 4438, curator's).

## Slides 21-104, 2026-12-20 (curator: "you might as well add the rest to the queue")

Slides 42-82 were confirmed by two independent reads and by each recipe's own link; 83-104 read verbatim.
Every dish a slide maps to was brought to the standard (15 saved; search count raised to 40 if lower;
"<name>" / "<name> Recipe" added when it had fewer than two lines; more left alone) and refreshed.
All dish TTLs set to 180 days the same day (curator: "all ttls should be 180"; manual-only dishes unchanged).

| # | Slide | Dish | Outcome |
|---|---|---|---|
| 21 | The Best Pot Roast | Pot Roast | saved 20->15 |
| 22 | The Best Eggs Benedict | Eggs Benedict | CREATED (chapter Eggs & Breakfast) |
| 23 | The Best Beer Batter | Beer Batter | CREATED (chapter Sauces, Dressings & Condiments) |
| 24 | The Best Prime Rib | Prime Rib | saved 12->15 |
| 25 | The Best Italian Wedding Soup | Italian Wedding Soup | saved 10->15 |
| 26 | The Best Mahi-Mahi | Mahi Mahi | CREATED (aliases Mahi-Mahi; chapter Fish & Shellfish) |
| 27 | The Best Quiche Lorraine | Quiche Lorraine | saved 10->15; added "Quiche Lorraine", "Quiche Lorraine Recipe" |
| 28 | The Best Shrimp Pad Thai | Pad Thai | alias Shrimp Pad Thai; saved 20->15 |
| 29 | The Best Spaghetti and Meatballs | Spaghetti and Meatballs | saved 10->15; added "Spaghetti and Meatballs Recipe" |
| 30 | The Best Caesar Salad | Caesar Salad | saved 20->15 |
| 31 | The Best Gazpacho | Gazpacho | saved 10->15 |
| 32 | The Best Scrambled Eggs | Scrambled Eggs | saved 10->15; added "Scrambled Eggs", "Scrambled Eggs Recipe" |
| 33 | The Best Chicken Cutlets | Chicken Milanese | alias Chicken Cutlets, Breaded Chicken Cutlets; already standard |
| 34 | The Best Hummus | Hummus | saved 20->15 |
| 35 | The Best Sloppy Joes | Sloppy Joes | already standard |
| 36 | The Best Grilled Chicken Salad | Grilled Chicken Salad | CREATED (chapter Salads) |
| 37 | The Best Swedish Meatballs | Swedish Meatballs | already standard |
| 38 | The Best Baked Mostaccioli | Baked Ziti | alias Baked Mostaccioli; already standard |
| 39 | The Best Roasted Asparagus | Roasted Asparagus | saved 10->15 |
| 40 | The Best Roast Chicken | Roast Chicken | saved 20->15; added "Roast Chicken", "Roast Chicken Recipe" |
| 41 | The Best Grilled Lobster Tails | Grilled Lobster Tail | CREATED (aliases Grilled Lobster Tails; chapter Fish & Shellfish) |
| 42 | The Best Baked Mac and Cheese | Macaroni and Cheese | alias Baked Mac and Cheese, Baked Macaroni and Cheese; saved 20->15 |
| 43 | The Best Fried Chicken | Fried Chicken | already standard |
| 44 | The Best Broccoli-Cheddar Soup | Broccoli Cheddar Soup | already standard |
| 45 | The Best Garlic Bread | Garlic Bread | saved 10->15 |
| 46 | The Best Potato and Cheese Pierogi | Pierogi | CREATED (native line pl; aliases Potato and Cheese Pierogi, Pierogi Ruskie; chapter Sandwiches, Pizza & Savory Pastry) |
| 47 | The Best Tofu Scramble | Tofu Scramble | CREATED (chapter Eggs & Breakfast) |
| 48 | The Best Pulled Pork | Pulled Pork | already standard |
| 49 | The Best Shrimp Scampi | Shrimp Scampi | saved 20->15 |
| 50 | The Best Chicken Tikka Masala | Chicken Tikka Masala | CREATED (chapter Poultry) |
| 51 | The Best Chicken Noodle Soup | Chicken Noodle Soup | saved 20->15 |
| 52 | The Best Lasagna | Lasagna | saved 10->15; searched 25->40; added "Lasagna", "Lasagna Recipe" |
| 53 | The Best Buttermilk Pancakes | Buttermilk Pancakes | saved 10->15; searched 35->40 |
| 54 | The Best Bread Pudding | Bread Pudding | already standard |
| 55 | The Best Chicken Piccata | Chicken Piccata | saved 16->15 |
| 56 | The Best Lentil Soup | Lentil Soup | saved 20->15 |
| 57 | The Best Chicken Parmesan | Chicken Parmigiana | alias Chicken Parmesan, Chicken Parm; saved 20->15 |
| 58 | The Best Beef Stew | Beef Stew | saved 25->15 |
| 59 | The Best Crepes | Crêpes | alias Crepes; already standard |
| 60 | The Best Marinade for Chicken Wings | Chicken Wings | saved 30->15 |
| 61 | The Best Cinnamon Rolls | Cinnamon Roll | saved 10->15 |
| 62 | The Best Grilled Salmon | Grilled Salmon | CREATED (chapter Fish & Shellfish) |
| 63 | The Best Focaccia | Focaccia | saved 20->15 |
| 64 | The Best Carbonara | Carbonara | saved 10->15 |
| 65 | The Best Meatloaf | Meatloaf | saved 10->15 |
| 66 | The Best American Potato Salad | Potato Salad | alias American Potato Salad, Classic American Potato Salad; saved 20->15 |
| 67 | The Best Bacon Cheeseburger | Bacon Cheeseburger | CREATED (under Hamburger; chapter Sandwiches, Pizza & Savory Pastry) |
| 68 | The Best Crab Cakes | Crab Cakes | saved 30->15 |
| 69 | The Best Samosas | Samosas | CREATED (native line hi; aliases Samosa, Aloo Samosa; chapter Sandwiches, Pizza & Savory Pastry) |
| 70 | The Best Vinegar Coleslaw | Coleslaw | alias Vinegar Coleslaw, Vinegar Slaw; already standard |
| 71 | The Best Butter Chicken | Butter Chicken | already standard |
| 72 | The Best French Toast | French Toast | saved 10->15; added "French Toast Recipe" |
| 73 | The Best Ratatouille | Ratatouille | saved 10->15 |
| 74 | The Best Corn Casserole | Corn Casserole | saved 10->15 |
| 75 | The Best Red Chicken Enchiladas | Chicken Enchiladas | CREATED (under Enchiladas; aliases Red Chicken Enchiladas; chapter Casseroles & Baked Dishes) |
| 76 | The Best Chili | Chili | already standard |
| 77 | The Best Egg Salad | Egg Salad | CREATED (chapter Salads) |
| 78 | The Best Turkey Meatballs | Turkey Meatballs | saved 10->15; searched 25->40 |
| 79 | The Best Spinach Artichoke Dip | Spinach Artichoke Dip | saved 5->15; searched 30->40 |
| 80 | The Best Deviled Eggs | Deviled Eggs | saved 10->15; searched 30->40 |
| 81 | The Best Bolognese | Bolognese | saved 30->15 |
| 82 | The Best Beef Stroganoff | Stroganoff | saved 10->15 |
| 83 | The Best Guacamole | Guacamole | saved 10->15 |
| 84 | The Best Pork Enchiladas | Enchiladas | alias Pork Enchiladas; saved 20->15 |
| 85 | The Best Scones | Scones | already standard |
| 86 | The Best Chicken Marsala | Chicken Marsala | already standard |
| 87 | The Best Tuna Salad | Tuna Salad | already standard |
| 88 | The Best Crispy Tofu | Crispy Tofu | CREATED (chapter Beans, Legumes & Tofu) |
| 89 | The Best Chicken Salad | Chicken Salad | already standard |
| 90 | The Best Granola | Granola | saved 20->15 |
| 91 | The Best French Onion Soup | French Onion Soup | already standard |
| 92 | The Best Baked Beans | Boston Baked Beans | alias Baked Beans; saved 30->15; added "Boston Baked Beans" |
| 93 | The Best French Toast Casserole | French Toast Casserole | CREATED (under French Toast; chapter Eggs & Breakfast) |
| 94 | The Best Parker House Rolls | Parker House Rolls | CREATED (chapter Breads) |
| 95 | The Best Homemade Applesauce | Apple Sauce | alias Applesauce, Homemade Applesauce; already standard |
| 96 | The Best Roasted Brussels Sprouts | Roasted Brussels Sprouts | already standard |
| 97 | The Best Chicken and Dumplings | Chicken and Dumplings | already standard |
| 98 | The Best Risotto | Risotto | saved 10->15; added "Risotto" |
| 99 | The Best Shepherd's Pie | Shepherds Pie | saved 20->15 |
| 100 | The Best Tomato Sauce | Tomato Sauce | saved 20->15 |
| 101 | The Best Roasted Fennel | Roasted Fennel | CREATED (under Fennel; chapter Vegetables) |
| 102 | The Best Slow-Cooker Little Smokies | Little Smokies | CREATED (aliases Slow-Cooker Little Smokies, Cocktail Smokies; chapter Appetizers & Starters) |
| 103 | The Best Ganache | Ganache | CREATED (chapter Sauces, Dressings & Condiments) |
| 104 | The Best Brisket | Brisket | CREATED (parent of Braised Brisket; chapter Meat) |

Queued 85 jobs: 4450..4534 (last is the dish check). Jobs run four at a time.

Totals for slides 1-104: 23 dishes created (3 in slides 1-20, 20 in 21-104), 15 slides became aliases (4 + 11), the other 66 map to existing dishes.

## Native-language lines on existing foreign dishes, 2026-12-20
Curator: "add the foreign line to existing dishes that are foreign but don't include .. use the 25-5 pattern".
Each line: 25 results, 5 keeps, the cuisine's language and country. Every refresh was still queued, so
each runs with its new line (a refresh reads the dish when it starts). Left out on purpose: Italian-American
dishes with no Italian original (Spaghetti and Meatballs, Chicken Parmigiana, Piccata, Marsala, Baked Ziti)
and Pork Fried Rice (Chinese-American).

- Carbonara: + spaghetti alla carbonara ricetta [it/it] (latest refresh job: queued)
- Bolognese: + ragù alla bolognese ricetta [it/it] (latest refresh job: queued)
- Lasagna: already has [('ricetta lasagna', 'it')]
- Focaccia: + focaccia genovese ricetta [it/it] (latest refresh job: queued)
- Risotto: + risotto ricetta [it/it] (latest refresh job: queued)
- Minestrone Soup: + minestrone di verdure ricetta [it/it] (latest refresh job: queued)
- Chicken Cacciatore: + pollo alla cacciatora ricetta [it/it] (latest refresh job: queued)
- Italian Wedding Soup: + minestra maritata ricetta [it/it] (latest refresh job: queued)
- Chicken Milanese: already has [('ricetta pollo alla milanese', 'it')]
- Ratatouille: + ratatouille niçoise recette [fr/fr] (latest refresh job: queued)
- Quiche Lorraine: + quiche lorraine recette [fr/fr] (latest refresh job: queued)
- Crêpes: + pâte à crêpes recette [fr/fr] (latest refresh job: queued)
- French Onion Soup: + soupe à l'oignon gratinée recette [fr/fr] (latest refresh job: queued)
- Gazpacho: + gazpacho andaluz receta [es/es] (latest refresh job: queued)
- Guacamole: + guacamole receta mexicana [es/mx] (latest refresh job: queued)
- Enchiladas: + enchiladas rojas receta [es/mx] (latest refresh job: queued)
- Chicken Enchiladas: + enchiladas de pollo receta [es/mx] (latest refresh job: queued)
- Hummus: + حمص بالطحينة [ar/lb] (latest refresh job: queued)
- Swedish Meatballs: + köttbullar recept [sv/se] (latest refresh job: queued)
- Butter Chicken: already has [('बटर चिकन रेसिपी', 'hi')]
- Chicken Tikka Masala: + चिकन टिक्का मसाला रेसिपी [hi/in] (latest refresh job: queued)
- Pad Thai: already has [('สูตรผัดไทย', 'th')]
- Stroganoff: + бефстроганов рецепт [ru/ru] (latest refresh job: queued)
- Kebabs: + şiş kebap tarifi [tr/tr] (latest refresh job: queued)
