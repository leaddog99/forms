"""host_gate.py — what the PUBLIC hostname is allowed to serve.

Two hostnames reach the same app through the same tunnel:

    bestcooksclub.com    customers        (public, no Cloudflare Access)
    recipes.tbotb.com    staff/curators   (admin; Access belongs HERE, only)

That split is the BCC/TBOTB architecture expressed in DNS, and it only works if
the app can tell the hostnames apart. Until 2026-07-30 it could not — both served
the full API, which is why putting Cloudflare Access on recipes.tbotb.com
protected nothing at all: the identical admin surface answered on
bestcooksclub.com with no login.

DENY BY DEFAULT. On a public host only the paths listed below exist; everything
else 404s (not 403 — a public visitor should not learn that /domains is a real
endpoint). The point is that a route someone forgets to gate is not automatically
public. This is a perimeter, NOT a replacement for _require_perm: staff hosts
still enforce permissions, and defence in depth means both.

Adding a customer feature means adding its path here. That is deliberate — the
failure mode is a visibly broken feature, never a silently exposed admin route.
"""
from __future__ import annotations

import os
import re
from typing import Iterable, Optional

# Hosts treated as the customer-facing surface. Port and case are stripped before
# matching. Override with BCC_PUBLIC_HOSTS (comma-separated) — a self-hoster
# points their own domain here without touching code.
#
# bestcooks.club is the SAME customer product as bestcooksclub.com, not a second
# thing — an alias of the front door. It was missing here while home.html's own
# (now deleted) hostname test did count it as customer, which is the drift that
# made a single list worth having: this tuple is the only place the question is
# answered, so adding a customer domain is one edit and the front-door router
# follows automatically.
#
# Anything NOT listed is treated as the admin surface, so a new customer domain
# that is forgotten here serves the back office. Add both apex and www.
_DEFAULT_PUBLIC_HOSTS = (
    "bestcooksclub.com", "www.bestcooksclub.com",
    "bestcooks.club", "www.bestcooks.club",
)


def public_hosts() -> frozenset[str]:
    raw = os.environ.get("BCC_PUBLIC_HOSTS")
    if raw:
        return frozenset(h.strip().lower() for h in raw.split(",") if h.strip())
    return frozenset(_DEFAULT_PUBLIC_HOSTS)


# --- Served hosts: which names answer at all (2026-12-19) ----------------------
# The curator, during the controlled beta: members use bestcooksclub.com, staff
# use recipes.tbotb.com, every other name is switched off for now. Loopback
# names stay open so health_check, backup_check's standby probe and the batch
# jobs (all on 127.0.0.1:8009) keep working. www.bestcooksclub.com redirects to
# the apex rather than serving a second copy. Override with BCC_SERVED_HOSTS
# (comma-separated); to re-open bestcooks.club or bailey.tbotb.com later, add
# them there or to this tuple. Nothing was deleted: the public-host list above
# still names bestcooks.club, so re-opening it restores the customer surface.
_DEFAULT_SERVED_HOSTS = (
    "bestcooksclub.com", "recipes.tbotb.com",
    "127.0.0.1", "localhost", "::1", "[::1]",
)
_REDIRECT_HOSTS = {"www.bestcooksclub.com": "bestcooksclub.com"}


def _bare(host: Optional[str]) -> str:
    h = (host or "").strip().lower()
    if h.startswith("["):                 # [::1]:8009
        return h.split("]")[0] + "]"
    return h.split(":")[0]


def served_hosts() -> frozenset[str]:
    raw = os.environ.get("BCC_SERVED_HOSTS")
    if raw:
        return frozenset(h.strip().lower() for h in raw.split(",") if h.strip())
    return frozenset(_DEFAULT_SERVED_HOSTS)


def redirect_target(host: Optional[str]) -> Optional[str]:
    """The host to 301 to, or None."""
    return _REDIRECT_HOSTS.get(_bare(host))


def host_served(host: Optional[str]) -> bool:
    return _bare(host) in served_hosts()


def staff_site() -> str:
    """The staff (admin) host, for sending staff who are on the public host to
    the place where admin unlock works. Handed out only to signed-in staff
    (/auth/me), never on a public page. Override with BCC_STAFF_HOST."""
    return (os.environ.get("BCC_STAFF_HOST") or "recipes.tbotb.com").strip().lower()


def is_public_host(host: Optional[str]) -> bool:
    if not host:
        return False
    return host.split(":")[0].strip().lower() in public_hosts()


# --- The allowlist ----------------------------------------------------------
# Each entry is (regex, allowed methods). The regex must match the WHOLE path.
# Ordered loosely by traffic. Keep the comments — the reason a path is public is
# the thing a reviewer needs, and it is what makes removing one safe later.

_ALLOW: tuple[tuple[str, frozenset[str]], ...] = (
    # --- app shell + assets ------------------------------------------------
    # /forms/ is allowed PAGE BY PAGE, and the list mirrors the `group: 'user'`
    # entries in library-shell.js NAV_ITEMS — the customer hamburger. That is the
    # split: two menus, and the public host serves exactly what the customer menu
    # can reach. Everything in the `group: 'admin'` burger (domains, dishes,
    # products, reviews, users, system, jobs, chapters, taxonomy…) is absent and
    # 404s here.
    #
    # KEEP THIS IN SYNC WITH NAV_ITEMS. A new customer page needs an entry here;
    # a new admin page needs nothing, and is private the moment it is written.
    #
    # Note the recipe form IS customer-facing — same page for both audiences.
    # What differs is privilege, not the file: master rows are read-only without
    # the edit_master permission, which _require_perm already enforces. The menu
    # is the affordance; the permission is the control.
    (r"/forms/recipe_form_styled\.html", frozenset({"GET"})),
    (r"/forms/install\.html", frozenset({"GET"})),       # the grab bookmarklet
    (r"/forms/importing\.html", frozenset({"GET"})),     # the bookmarklet's in-progress page
    (r"/forms/cook\.html", frozenset({"GET"})),
    # Customer-menu pages that were missing (2026-12-19): menus, the iPhone
    # Shortcut page and the privacy page all 404'd on the customer host.
    (r"/forms/menus\.html", frozenset({"GET"})),
    (r"/forms/shortcut_install\.html", frozenset({"GET"})),
    (r"/forms/privacy\.html", frozenset({"GET"})),
    (r"/forms/[^/]+\.(css|js)", frozenset({"GET"})),     # shared shell assets
    (r"/r/.+", frozenset({"GET"})),                      # short permalink -> the form
    (r"/", frozenset({"GET"})),
    (r"/generated/.*", frozenset({"GET"})),             # hero + og images
    (r"/branding", frozenset({"GET"})),
    (r"/robots\.txt", frozenset({"GET"})),
    (r"/healthz", frozenset({"GET"})),           # liveness; leaks nothing
    (r"/status-messages", frozenset({"GET"})),          # the funny wait messages
    # Patterns are FULL matches. The form and the in-progress page actually call
    # /status-messages/active, poll /extract-progress/<token> for the honest
    # progress bar, and ask /staged-latest?url= when the fragment hand-off loses
    # its race — all three 404'd on the customer host until 2026-10-06. None
    # leaks anything: a token the caller minted, a url the caller already has,
    # and the wait messages.
    (r"/status-messages/active", frozenset({"GET"})),
    (r"/extract-progress/[^/]+", frozenset({"GET"})),
    (r"/staged-latest", frozenset({"GET"})),
    (r"/messages", frozenset({"GET"})),

    # --- identity ----------------------------------------------------------
    # Customers must be able to sign in, so /auth/login belongs here — it was
    # missed on the first pass, which left the public host with no way to
    # authenticate at all. /auth/master stays absent: that is the CURATOR
    # password, and it has no business being reachable from the customer domain.
    (r"/auth/me", frozenset({"GET"})),
    (r"/auth/login", frozenset({"POST"})),
    # Self-signup is the ONLY account-creation path that belongs on the public
    # host. POST /users is the admin create — it takes a role — and is absent
    # here on purpose.
    (r"/auth/signup", frozenset({"POST"})),
    # Verification links are CLICKED FROM A MAIL CLIENT, so they must resolve on
    # the customer hostname — the one the address belongs to. A link built from
    # public_base_url would point at the admin host and 404 for the person it was
    # sent to. Any path that appears in customer email needs an entry here;
    # otherwise the mail is fine and the link is dead on arrival.
    (r"/auth/verify", frozenset({"GET"})),
    (r"/auth/send-verification", frozenset({"POST"})),
    (r"/auth/session", frozenset({"POST", "DELETE"})),  # header session -> navigation cookie
    # Two-factor setup acts only on the caller's own account, and has to work
    # while admin is still locked (it is what unlocking needs).
    (r"/auth/2fa", frozenset({"GET"})),
    (r"/auth/2fa/(setup|confirm)", frozenset({"POST"})),
    # Passkeys and trusted devices (2026-12-20): the caller's own account, same
    # as two-factor setup; and authkit's browser script (code, no data).
    (r"/auth/passkeys", frozenset({"GET", "POST"})),
    (r"/auth/passkeys/options", frozenset({"POST"})),
    (r"/auth/passkeys/\d+", frozenset({"DELETE"})),
    (r"/auth/passkey/challenge", frozenset({"POST"})),
    (r"/auth/trusted", frozenset({"DELETE"})),
    (r"/authkit/[A-Za-z0-9_.\-]+\.js", frozenset({"GET"})),

    # --- a customer's own recipes ------------------------------------------
    (r"/recipes", frozenset({"GET", "POST"})),
    (r"/recipes/[^/]+", frozenset({"GET", "POST", "PATCH", "DELETE"})),
    (r"/recipes/[^/]+/.*", frozenset({"GET", "POST", "PATCH", "DELETE"})),
    (r"/recipes/measure", frozenset({"POST"})),
    (r"/recipes/similar-master", frozenset({"POST"})),  # "clone one from curated"
    (r"/claim-recipe.*", frozenset({"POST"})),

    # --- the grab-a-recipe bookmarklet + the form's own extract paths -------
    # The customer bookmarklet only. /extract-product and /extract-review are
    # curator tools and are deliberately absent.
    (r"/extract-from-url", frozenset({"POST"})),
    (r"/extract-from-image", frozenset({"POST"})),
    (r"/extract-from-pdf", frozenset({"POST"})),
    (r"/extract-from-markdown", frozenset({"POST"})),
    (r"/enrich-recipe", frozenset({"POST"})),
    (r"/stage-markdown", frozenset({"POST"})),
    (r"/stage-capture", frozenset({"POST"})),           # the CSP-fallback door (typed capture)
    (r"/capture-source", frozenset({"GET"})),           # what kind of page; what to expect
    (r"/staged-markdown.*", frozenset({"GET"})),
    (r"/stage-image(/[^/]+)?", frozenset({"POST"})),  # the bookmarklet posts to /stage-image/<token>
    (r"/stage-share", frozenset({"POST"})),             # the phone door (iPhone Shortcut, paste page)
    (r"/images", frozenset({"POST"})),                  # photo upload from the form (signed in)
    (r"/staged-image.*", frozenset({"GET"})),
    (r"/images/.*", frozenset({"POST"})),               # own-recipe uploads
    (r"/url-metadata.*", frozenset({"GET"})),
    (r"/screenshot.*", frozenset({"GET"})),

    # --- the cook view: the end-user surface --------------------------------
    (r"/cook/.*", frozenset({"GET", "POST"})),

    # --- a customer's own menus and settings (2026-12-19) -------------------
    # Every one of these checks the owner itself (_require_owner); until that
    # date they trusted ?user_id= and were left off this list, which hid the
    # hole here and broke the features.
    (r"/menus(/.*)?", frozenset({"GET", "POST", "PUT", "DELETE"})),
    (r"/search-defaults", frozenset({"GET"})),
    (r"/users", frozenset({"GET"})),                    # a member sees only their own record
    (r"/public-score", frozenset({"GET"})),             # arithmetic on numbers the caller sent

    # --- curated content, READ ONLY ----------------------------------------
    # Customers browse dishes/collections; they never write them. Writes fall
    # through to the deny and 404 on this host.
    (r"/dishes", frozenset({"GET"})),
    (r"/dishes/[^/]+", frozenset({"GET"})),
    (r"/dishes/[^/]+/(top|recipes)", frozenset({"GET"})),
    (r"/collections.*", frozenset({"GET"})),
    (r"/master-recipes.*", frozenset({"GET"})),
    (r"/product-catalog", frozenset({"GET"})),          # the affiliate product block
    (r"/product-facts.*", frozenset({"GET"})),

    # --- the book: THE customer product (2026-12-03) ------------------------
    # The dish page is server-rendered for everyone (the visitor cut, in the
    # HTML); a signed-in member's page then asks /book/dishes/<name>, which cuts
    # visitor/member ON THE SERVER (book_page.build) - so the member data route
    # is safe here: an anonymous caller gets exactly the visitor cut. /book/media
    # serves the dish photos and page screenshots the page embeds. All read-only.
    (r"/book/dishes/[^/]+", frozenset({"GET"})),
    (r"/book/media/.+", frozenset({"GET"})),
    (r"/book/[^/]+", frozenset({"GET"})),

    # --- the book gateway (MCP), 2026-12-20 ---------------------------------
    # Signs in by its own Bearer key and refuses anyone not staff itself
    # (input/pipeline/book_gateway.py); listed so no host gate stands in front.
    (r"/book-gateway", frozenset({"GET", "POST", "DELETE"})),
)

_COMPILED = tuple((re.compile(rf"^{pat}$"), meths) for pat, meths in _ALLOW)


def is_allowed(path: str, method: str) -> bool:
    """True iff `path`+`method` is on the customer allowlist."""
    m = (method or "GET").upper()
    if m in ("HEAD", "OPTIONS"):          # let CORS preflight and HEAD through
        m = "GET"
    for rx, meths in _COMPILED:
        if rx.match(path) and m in meths:
            return True
    return False


def blocked_reason(host: str, path: str, method: str) -> Optional[str]:
    """None when the request may proceed; a short log string when it must 404.
    Kept separate from the middleware so it is unit-testable without ASGI."""
    if not is_public_host(host):
        return None
    if is_allowed(path, method):
        return None
    return f"public-host block {host} {method} {path}"


# --- The admin host: staff only beyond the customer list (2026-12-19) ----------
# Every other host serves the whole app, and Cloudflare Access was taken off
# recipes.tbotb.com in July, so until this date the jobs list, system settings,
# logs, the enrichment API and every unguarded write (delete a product, change a
# scheduled job, start a paid refresh) answered anyone on the internet.
#
# So the admin host serves the customer list to everyone (those routes check
# their own callers, exactly as on the public host), and everything else only to
# unlocked staff. The exceptions are what a staff member needs BEFORE unlocking:
# the pages themselves (code, no data) and the unlock endpoint.

_ADMIN_OPEN: tuple[tuple[str, frozenset[str]], ...] = (
    (r"/forms/.*", frozenset({"GET"})),
    (r"/auth/master", frozenset({"POST", "DELETE"})),
    (r"/auth/session", frozenset({"POST", "DELETE"})),
    (r"/auth/unlock-options", frozenset({"GET"})),     # what THIS device must show to unlock
    (r"/favicon\.ico", frozenset({"GET"})),
)
_ADMIN_OPEN_COMPILED = tuple((re.compile(rf"^{pat}$"), meths) for pat, meths in _ADMIN_OPEN)


def staff_only(host: str, path: str, method: str) -> bool:
    """True when this request needs an unlocked staff caller. Never on a public
    host (blocked_reason has already decided there). OPTIONS always passes:
    a CORS preflight carries no credentials by design."""
    m = (method or "GET").upper()
    if m == "OPTIONS" or is_public_host(host):
        return False
    if is_allowed(path, m):
        return False
    if m == "HEAD":
        m = "GET"
    return not any(rx.match(path) and m in meths for rx, meths in _ADMIN_OPEN_COMPILED)


# --- Controlled beta: members only, on every host (2026-12-19) -----------------
# The curator: "right now visitors should get nothing but a message". So an
# anonymous caller reaches only what signing in needs, plus the bookmarklet's
# hand-off doors (they take a page IN under a random token and give nothing out;
# the signed-in popup does the rest). Everything else needs a signed-in member,
# by header (pages, bookmarklet key) or by the session cookie (navigations).

_ANON_OPEN: tuple[tuple[str, frozenset[str]], ...] = (
    (r"/", frozenset({"GET"})),                                   # home = the sign-in form
    (r"/forms/[^/]+\.(css|js|png|svg|ico|jpg|webp|woff2?)", frozenset({"GET"})),  # code + chrome, no data
    (r"/branding", frozenset({"GET"})),
    (r"/robots\.txt", frozenset({"GET"})),
    (r"/favicon\.ico", frozenset({"GET"})),
    (r"/healthz", frozenset({"GET"})),
    (r"/auth/(me|login|verify)", frozenset({"GET", "POST"})),
    (r"/auth/signup", frozenset({"POST"})),                       # refuses while the beta is closed
    (r"/auth/(master|session)", frozenset({"POST", "DELETE"})),
    (r"/stage-(markdown|capture|share)", frozenset({"POST"})),
    (r"/stage-image(/[^/]+)?", frozenset({"POST"})),
    (r"/book-gateway", frozenset({"GET", "POST", "DELETE"})),     # book gateway: its own Bearer key
)
_ANON_OPEN_COMPILED = tuple((re.compile(rf"^{pat}$"), meths) for pat, meths in _ANON_OPEN)


def anonymous_ok(path: str, method: str) -> bool:
    """True when a caller who is not signed in may make this request."""
    m = (method or "GET").upper()
    if m == "OPTIONS":
        return True
    if m == "HEAD":
        m = "GET"
    return any(rx.match(path) and m in meths for rx, meths in _ANON_OPEN_COMPILED)
