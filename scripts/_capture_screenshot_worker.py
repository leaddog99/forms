"""Subprocess worker: capture one screenshot via Playwright + write to
stdout as raw bytes. Spawned from screenshot_pipeline.capture_screenshot
to dodge the Windows asyncio ProactorEventLoop incompatibility that
breaks `sync_playwright()` when called inside uvicorn's worker threads.

Usage (not for direct user invocation):
  python -m scripts._capture_screenshot_worker <url> <viewport_w> <viewport_h> <capture_h> <settle_ms> <nav_timeout_ms>

With HTML on STDIN, the browser renders THAT document (base URL = <url>, so relative
images and stylesheets still resolve) instead of navigating to the site - the
unblocker rung: the page was fetched through the paid unblocker, which solved the
site's bot check; a headless Chromium at our own address never could.

Writes raw JPEG bytes (quality=90) to stdout on success.
Writes nothing + non-zero exit on any failure (caller treats as None).
Exit 7 = the page was an INTERSTITIAL (a block notice or a bot check), not the
recipe: nothing is written, so no screenshot is stored - see _is_interstitial.
"""
from __future__ import annotations

import os
import re
import sys


# Words a BLOCK PAGE or BOT CHECK says, and a real recipe page never does above
# the fold. Measured 2026-09-24: williams-sonoma.com served "Sorry, due to
# website restrictions we are unable to display the requested page" to all 72
# captures of a run (every blob 3,809 bytes, identical), smittenkitchen.com
# "Checking your browser", instantpot.com Cloudflare's "Your connection needs to
# be verified" - 305 such blobs across 10 hosts had been STORED as screenshots,
# because a block page has enough contrast to pass the blank detector (stddev
# 7-14 against a refuse line of 2). A stored block page is a permanent wrong
# answer on every surface; NO screenshot is honest and re-capturable, and the
# nightly refresh's failure latch then paces the retries.
_INTERSTITIAL = (
    "unable to display the requested page", "due to website restrictions",
    "checking your browser", "verify you are human", "verify you are a human",
    "connection needs to be verified", "just a moment", "attention required",
    "access denied", "access to this page has been denied", "request blocked",
    "please enable cookies", "enable javascript and cookies to continue",
    "are you a robot", "bot detection", "captcha", "press and hold",
    "pardon our interruption", "why do i have to complete a captcha",
    "this site can't be reached", "503 service", "403 forbidden",
    # A bot check that never clears for a headless browser: the whole page is
    # a spinner and two words (timoleondiamantis.gr, 20 of 20 captures, 2026-09-24).
    "please wait", "loading...", "one moment", "redirecting",
    # Cloudflare's managed challenge, once the spinner resolves.
    "performing security verification", "security service to protect against",
    "verifies you are not a bot", "verifies that you are not a bot",
    "checking if the site connection is secure", "needs to review the security",
    # A host firewall's own block page (coleycooks.com, 2026-12-18: "Blocked
    # because of Malicious Activities", stored as a near-blank screenshot).
    "blocked because of", "protect firewall",
)
# A page whose ENTIRE visible text is this short is not a recipe page, whatever
# it says: a spinner, a logo, a cookie wall with no content behind it.
_INTERSTITIAL_MIN_CHARS = 40
# A real page carries far more text than this above the fold even before its
# images load; an interstitial is a sentence or two.
_INTERSTITIAL_MAX_CHARS = 600


def _is_interstitial(page) -> str:
    """The matched phrase when the rendered page is a block/bot-check
    interstitial rather than content, else ''. Judged on the page's own visible
    words: short body text carrying one of the known phrases."""
    try:
        text = page.evaluate("() => (document.body && document.body.innerText) || ''")
    except Exception:
        return ""
    body = " ".join(str(text).split()).lower()
    if len(body) > _INTERSTITIAL_MAX_CHARS:
        return ""
    for phrase in _INTERSTITIAL:
        if phrase in body:
            return phrase
    if len(body) < _INTERSTITIAL_MIN_CHARS:
        return f"almost no text ({len(body)} chars)"
    return ""


# Consent banners (2026-12-02: the Guardian's "Your privacy" sheet was the whole
# stored capture). First try the banner's own dismiss button, in every frame -
# the big consent platforms draw inside an iframe - then remove the known
# platform containers outright. Best-effort: nothing here may fail a capture.
_CONSENT_BUTTON = re.compile(
    r"^\s*(accept( all( cookies)?)?|i accept|agree|i agree|allow( all)?( cookies)?|"
    r"yes,? i'?m happy|got it|ok(ay)?|continue|close|dismiss|reject( all)?|"
    r"accept and continue|accept & close)\s*$", re.I)
_CONSENT_CONTAINERS = (
    "[id^='sp_message_container']", "iframe[id^='sp_message_iframe']",
    "#onetrust-consent-sdk", "#onetrust-banner-sdk", "#CybotCookiebotDialog",
    ".fc-consent-root", ".qc-cmp2-container", "#didomi-host", "#usercentrics-root",
    "#truste-consent-track", ".cmp-container", "#cmpbox", "#cmpbox2",
    # Ad slots: in a headless capture they are reserved boxes that never fill,
    # so the page photographs as a blank band above the recipe (BBC Good Food,
    # 2026-12-02). Removing them lets the recipe rise into the frame.
    "[id^='div-gpt-ad']", "[id^='google_ads']", "ins.adsbygoogle", "[data-ad-slot]",
    "[class*='ad-slot']", "[id*='ad-slot']", "[class*='leaderboard']", "[class*='ad-container']",
    "[class*='advert']", "[id*='advert']", "[data-ad]", "[data-testid*='ad-slot']",
)


def _dismiss_consent(page) -> None:
    for frame in page.frames:
        try:
            for btn in frame.get_by_role("button").all()[:60]:
                try:
                    label = (btn.inner_text(timeout=300) or btn.get_attribute("aria-label") or "").strip()
                except Exception:
                    continue
                if label and _CONSENT_BUTTON.match(label) and btn.is_visible():
                    btn.click(timeout=1500)
                    page.wait_for_timeout(600)
                    break
        except Exception:
            continue
    _sweep(page)


def _sweep(page) -> None:
    """Remove consent containers, ad slots and page-covering overlays. Run once
    with the consent clicks and AGAIN just before the shot: newsletter popups
    open on a timer (Klaviyo on shop.legalseafoods.com, ~3 s after load, 12-18),
    after the first sweep had already run, and were photographed over the page."""
    try:
        page.evaluate("""(sels) => {
            // Never remove the PAGE ITSELF. A loose class match can land on the
            // article: Dotdash Meredith sites (thespruceeats.com, marthastewart.com)
            // class their <article> "sc-ad-container", so [class*='ad-container']
            // deleted the recipe and the shot was the Related Articles grid of grey
            // boxes (curator, 2026-12-18). An ad box or a banner holds no headline
            // and little text; anything holding the h1, <main>, or real prose stays.
            const h1 = document.querySelector('h1');
            const isContent = (e) => (h1 && e.contains(h1)) || e.matches('main, article')
                || !!e.querySelector('main, article')
                || ((e.innerText || '').length > 400);
            for (const s of sels) document.querySelectorAll(s).forEach(e => { if (!isContent(e)) e.remove(); });
            // Then any pinned overlay big enough to hide the page (a donation
            // or newsletter sheet): fixed/sticky and over a quarter of the
            // viewport. A site's own slim header bar is left alone.
            const vw = innerWidth, vh = innerHeight;
            for (const e of document.querySelectorAll('body *')) {
                const cs = getComputedStyle(e);
                if (cs.position !== 'fixed' && cs.position !== 'sticky') continue;
                const r = e.getBoundingClientRect();
                const w = Math.min(r.right, vw) - Math.max(r.left, 0);
                const h = Math.min(r.bottom, vh) - Math.max(r.top, 0);
                if (w > 0 && h > 0 && (w * h) / (vw * vh) > 0.25 && !(h1 && e.contains(h1))) e.remove();
            }
            // An open modal (sign-up box, survey) of any size: aria-modal says
            // it blocks the page, so it never belongs in a picture of the page.
            for (const e of document.querySelectorAll('[aria-modal="true"], dialog[open]')) {
                if (!(h1 && e.contains(h1))) e.remove();
            }
            for (const el of [document.documentElement, document.body]) {
                if (el) { el.style.overflow = ''; el.classList.remove('sp-message-open'); }
            }
        }""", list(_CONSENT_CONTAINERS))
    except Exception:
        pass


def main() -> int:
    if len(sys.argv) != 7:
        print(f"usage error: {sys.argv}", file=sys.stderr)
        return 2
    _, url, vw, vh, ch, settle, nav_to = sys.argv
    html_in = None
    if not sys.stdin.isatty():
        try:
            data = sys.stdin.buffer.read()
            html_in = data.decode("utf-8", errors="replace") if data else None
        except Exception:
            html_in = None
    try:
        viewport_w = int(vw)
        viewport_h = int(vh)
        capture_h = int(ch)
        settle_ms = int(settle)
        nav_timeout_ms = int(nav_to)
    except Exception as e:
        print(f"arg parse error: {e}", file=sys.stderr)
        return 2

    try:
        from playwright.sync_api import sync_playwright
    except Exception as e:
        print(f"playwright import failed: {e}", file=sys.stderr)
        return 3

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True, args=[
                "--disable-blink-features=AutomationControlled",
            ])
            context = browser.new_context(
                # A screenshot is a picture of a page, not a trust decision. The
                # stored URL is the normalised BARE host, and some sites serve a
                # wrong certificate there and redirect to www. (edibleboston.com
                # answers with Squarespace's own cert, 2026-09-24): strict TLS
                # refused before it could follow the redirect. The fetch path
                # already runs verify=False for the same reason.
                ignore_https_errors=True,
                viewport={"width": viewport_w, "height": viewport_h},
                user_agent=(
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/120.0.0.0 Safari/537.36"
                ),
                device_scale_factor=1.0,
            )
            page = context.new_page()
            try:
                if html_in:
                    # Route the DOCUMENT request to the supplied HTML; every
                    # sub-resource (images, CSS, fonts) still loads from the
                    # site, which serves assets to anyone.
                    page.route(url, lambda route: route.fulfill(
                        status=200, content_type="text/html; charset=utf-8", body=html_in))
                page.goto(url, wait_until="domcontentloaded",
                          timeout=nav_timeout_ms)
                page.wait_for_timeout(settle_ms)
                _dismiss_consent(page)
                # Late popups: give a timed one the moment it needs, then sweep again.
                page.wait_for_timeout(1500)
                _sweep(page)
                hit = _is_interstitial(page)
                if hit:
                    # A bot check sometimes clears itself given a few more
                    # seconds; a block page never does. One more wait, one
                    # more look, then refuse.
                    page.wait_for_timeout(min(4000, max(1500, settle_ms)))
                    hit = _is_interstitial(page)
                if hit:
                    print(f"interstitial: {hit!r}", file=sys.stderr)
                    return 7
                raw = page.screenshot(
                    type="jpeg",
                    quality=90,
                    clip={
                        "x": 0, "y": 0,
                        "width": viewport_w,
                        "height": capture_h,
                    },
                    full_page=False,
                )
                # Hand the picture back and leave WITHOUT the graceful close
                # (2026-12-18). Closing waits on whatever the page's scripts are
                # still doing: measured 0.7 to 7.2 s, up to half of a capture.
                # os._exit drops the pipe to Playwright's driver, which takes its
                # browser down with it (checked: no headless_shell left behind).
                if raw:
                    try:
                        sys.stdout.buffer.write(raw)
                        sys.stdout.buffer.flush()
                    except Exception as e:
                        print(f"stdout write failed: {e}", file=sys.stderr)
                        os._exit(6)
                    os._exit(0)
            finally:
                browser.close()
    except Exception as e:
        print(f"capture failed: {e}", file=sys.stderr)
        return 4

    if not raw:
        return 5
    # Ensure stdout is binary so we can write JPEG bytes.
    try:
        sys.stdout.buffer.write(raw)
    except Exception as e:
        print(f"stdout write failed: {e}", file=sys.stderr)
        return 6
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
