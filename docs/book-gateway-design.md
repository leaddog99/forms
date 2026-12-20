# The book gateway: our data, reached from a public chat

Status: DESIGN, 2026-12-20. Read-only staff prototype being built alongside (§9).
Related: memory/project_jacques_waiter.md (Jacques), docs/llm-gateway.md (our
own model calls, a different thing), input/pipeline/book_page.py (the
member/visitor cut), input/pipeline/query_reader.py (the sentence reader).

## 1. The idea

Someone already living in ChatGPT or Claude asks "what should I make tonight,
something light, no pancetta". Today the chat answers from the open web. With
the gateway it can ask **our book**: the curated dishes, the ranked versions of
each, our reviews, the cooks behind them. That person subscribes to our plugin
the way they would subscribe to the site, and the chat becomes a door into the
book.

The thing the curator remembered from f2n (custom GPTs with Actions, used there
for mnemonics) has become a standard since: the **Model Context Protocol
(MCP)**. Claude's connectors and ChatGPT's apps both speak it, so one gateway
serves both and whatever adopts it next. A gateway is a small set of *tools*,
each a typed function the chat's model may call, served over HTTPS behind
sign-in.

## 2. Why now, and why it is not giving the product away

Two things we built this month make it cheap. The meaning search finds what a
person means rather than the words they typed. The sentence reader turns a
sentence into parts (must contain, must not, a named dish, qualities). In a
public chat, **the user's own model does the reading**: it fills in those parts
and calls our search directly. We stop paying for the Haiku read, and the
conversation (asking back, "which of these would I like?") is the host's,
at their cost.

The fear that comes with this ("a software company giving up its UX") is fair
but does not fit us well. A chat is good at *deciding what to eat*. It is poor
at cooking alongside you, browsing a book, building a shopping list, showing a
page image. So every answer carries a link back: the dish page in the book, the
cook view, the menu. **The chat is the front door, and the app stays the
kitchen.** Jacques and the gateway are the same tools behind two front ends:
our own voice waiter, and someone else's chat (one canonical path, two
consumers, memory: feedback_single_path).

## 3. The tools

Read-only first; each returns plain facts plus our links. Names are verbs a
model reads well.

| Tool | Does | Built on |
|---|---|---|
| `find_recipes` | search the book by parts: include, exclude, dish, words, qualities, meaning | `_recipes_search_impl` with pre-read parts (the reader's own schema) |
| `find_dishes` | which dishes the book has by name, alias or family | dish table, aliases, `parent` |
| `get_dish` | one dish page: description, story, ranked versions, our reviews | `book_page.build`, the SAME member/visitor cut the site uses |
| `get_recipe` | one version: ingredients, times, yield, our verdict, link out | the master row's card and data |

Later, as writes, each confirmed in the chat:

| Tool | Does |
|---|---|
| `add_to_cookbook` | file a version into one of my cookbooks |
| `plan_menu` / `shopping_list` | the menus feature (forms/menus.html) |
| `remember_taste` | Jacques' profile: likes, dislikes, what was cooked |

Rules every tool keeps:
- It returns what the reader is entitled to and no more. The book's cut lives
  in `book_page.py`; the gateway calls it and never makes its own.
- It never sends recipe instructions in full for corpus recipes. Facts
  (ingredients, times) and our own writing are ours to give; the method is the
  publisher's, and the link out is the relationship (memory:
  project_discover_vs_possess, project_user_as_publisher).
- Every answer names the source site and links to it, plus our page.
- Buy links travel as our tracked `/go/` links, never a harvested one (memory:
  project_buy_links_revenue).
- End-user text never names our vendors (memory: feedback_no_vendor_names_to_users).

## 4. Who may call it: sign-in and subscription

| Phase | Sign-in | Who |
|---|---|---|
| Prototype (now) | a **gateway key** per person, sent as `Authorization: Bearer` | staff only |
| Beta | **OAuth 2.1** account linking: the chat sends the person to our sign-in page once, we hand back a token | invited members |
| Public | OAuth, plus the subscription check on every call | subscribers |

Gateway keys are the account's own API keys (`user_api_keys`, the bookmarklet's
table: hashed, labelled "Book gateway ...", listed and revocable per person),
not a second key system. A key proves WHO is calling, never staff powers: a key
caller reads as role 'member', and what they may read is their subscription's
cut. The prototype admits only accounts whose real role is staff. OAuth is the real door because both hosts expect it for
per-user apps. It belongs in **authkit** (memory: feedback_use_the_kits). It
shares its foundation with the Google, Apple, Microsoft and Facebook sign-in
already queued: authkit becomes both an OAuth *client* (sign in with Google)
and a small OAuth *server* (link your account to the chat).

The subscription is ours, not the store's: `users.subscription_tier`, the field
the book's cut already reads. A free account gets the visitor cut through the
gateway exactly as on the site.

## 5. Limits and abuse

A gateway makes bulk copying easy, so:
- **Per-key limits**: per minute (a burst) and per day (a scraper). Over the
  limit gets a polite tool error, not a 500.
- **Page size**: at most 10 versions per search; no "all recipes" tool.
- **Every call logged** (`gateway_calls`: key, tool, arguments, rows returned,
  time taken). The daily health check reads it (memory:
  feedback_daily_health_check).
- **Origin check**: a browser page cannot drive the endpoint (MCP's own
  DNS-rebinding advice).
- The paid parts of search (meaning, reader) follow the same `system_config`
  switches and report as on the site.

## 6. What it costs us

Per call: one Postgres query and, for a meaning search, one embedding (about
$0.00002; cached an hour). No model call of ours, because the host reads the
sentence. A heavy user making 50 calls a day costs well under a cent a day. The
server work is the same search the site already runs.

## 7. What we earn: a subscription, nothing else (curator, 2026-12-20)

"This is a subscription service... no ads, no affiliate unless we incorporate
affiliate stuff into our response."

- **The subscription is the business.** Someone who uses the book through their
  chat pays for the book, on the same tier as the site (`users.subscription_tier`).
  A free account gets the visitor cut, as on the site.
- **No ads.** Never in tool answers, never as sponsored placement in a ranking.
  The ranking stays our judgment (two-stage selection: traffic selects, OU ranks).
- **Affiliate links only as part of our own answer.** When a tool's answer
  includes equipment or an ingredient worth buying (our key tools, the product
  block), the link is our tracked `/go/` link. It is something we chose to
  recommend, not a slot sold to anyone. No separate "deals" tool, no product
  placement in search results.
- **Clicks back** to our pages are for the experience (cook view, menus), not
  for ad inventory.
- **Distribution**: the stores (ChatGPT's app directory, Claude's connector
  directory) are a channel we do not have to buy.

## 8. Open questions

1. **Store payments.** Do either of the hosts take payment inside the chat for
   an app, and at what cut? To verify before beta. Account linking to our own
   subscription works either way.
2. **Review and listing rules** for each directory (privacy policy, terms,
   data-use statements). We need public privacy and terms pages before beta
   (the controlled-beta go-public checklist already lists them).
3. **Widgets**: ChatGPT apps can render small UI cards inside the chat. Worth a
   look once the plain tools feel right; they are front-end work, not gateway work.
4. **The personal collection**: a member's own recipes are theirs to read in
   full. Same tools with `collection=mine`, or a separate pair? Defer until the
   book tools are settled.
5. **Jacques' profile** through a third-party chat: send only to the person's
   own linked session, never in a shared conversation's context unasked.

## 9. The prototype (built 2026-12-20)

- Module `input/pipeline/book_gateway.py`, mounted at `/book-gateway` (not `/mcp`: Norton on BAILEY breaks replies on any path ending in /mcp) on BCC. It is the
  streamable-HTTP transport, written in-house (JSON-RPC over one POST, plain
  JSON replies, stateless). The official SDK would have pulled newer Starlette
  and Pydantic under our pinned FastAPI, and the part we need is about a
  hundred lines.
- Tools: `find_recipes`, `find_dishes`, `get_dish`, `get_recipe`, all
  read-only, all on the curated book.
- Sign-in: an API key as a Bearer token, staff accounts only.
  `scripts/gateway_key.py --user N` mints one and adds it to Claude Code's
  local MCP config without printing it (Claude Code then keeps it in plain
  text in ~/.claude.json on that machine).
- `find_recipes` passes the chat's parts straight to the site's search
  (`_recipes_search_impl(parts=...)`), so no reader call of ours runs.
- Logged to `gateway_calls`; 30 calls a minute, 1,000 a day per account. The
  daily health check notes the calls and FAILS on any tool exception
  (`check_gateway`).
- Tested end to end through the middleware: both hosts answer, no key or bad
  key 401, foreign browser Origin 403, GET 405.

How to try it: in Claude Code on BAILEY, the `bcc-book` server is connected.
Ask it a dinner question.
