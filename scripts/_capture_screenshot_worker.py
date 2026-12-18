"""Subprocess worker: headless-Chromium screenshots of recipe pages.

Spawned by screenshot_pipeline (a fresh process dodges the Windows asyncio
ProactorEventLoop that breaks Playwright inside uvicorn's worker threads).

ONE PAGE (the live extract path):
  python scripts/_capture_screenshot_worker.py <url> <vw> <vh> <capture_h> <settle_ms> <nav_timeout_ms>
  HTML on STDIN = render THAT document (base URL = <url>, so relative assets still
  resolve) instead of navigating - the unblocker rung.
  Raw JPEG on stdout, exit 0. Exit 7 = the page was an INTERSTITIAL (a block
  notice or bot check): nothing written, so no screenshot is stored.

BATCH (the refresh job; 2026-12-18):
  python scripts/_capture_screenshot_worker.py --batch <vw> <vh> <capture_h> <settle_ms> <nav_timeout_ms> <parallel>
  STDIN: JSON lines {"i": .., "url": ..}. STDOUT: one JSON line per page as it
  finishes, {"i", "code", "jpeg_b64"} or {"i", "code", "err"}, codes as above.
  ONE browser for the whole batch and <parallel> pages at a time, each in its
  own context (no cookie or consent state carried between sites). Starting a
  Python + Chromium per page and closing it gracefully had cost ~10 of ~16 s.

Both modes shoot through the same _shoot(); there is one way to take a picture.
"""
from __future__ import annotations

import asyncio
import base64
import json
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


_SWEEP_JS = """(sels) => {
            // Never remove the PAGE ITSELF. A loose class match can land on the
            // article: Dotdash Meredith sites (thespruceeats.com, marthastewart.com)
            // class their <article> "sc-ad-container", so [class*='ad-container']
            // deleted the recipe and the shot was the Related Articles grid of grey
            // boxes (curator, 2026-12-18). An ad box or a banner holds no headline
            // and no article; anything holding the h1, <main> or <article> stays.
            // NOT a text-length test: a consent banner's legal text runs to 1,000+
            // characters (OneTrust, Didomi, Cookiebot), and one tried 12-18 kept them.
            const h1 = document.querySelector('h1');
            const isContent = (e) => (h1 && e.contains(h1)) || e.matches('main, article')
                || !!e.querySelector('main, article');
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
        }"""


async def _is_interstitial(page) -> str:
    """The matched phrase when the rendered page is a block/bot-check
    interstitial rather than content, else ''. Judged on the page's own visible
    words: short body text carrying one of the known phrases."""
    try:
        text = await page.evaluate("() => (document.body && document.body.innerText) || ''")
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


async def _dismiss_consent(page) -> None:
    """Press the consent banner's own dismiss button (in every frame - the big
    consent platforms draw inside an iframe), then sweep."""
    for frame in page.frames:
        try:
            for btn in (await frame.get_by_role("button").all())[:60]:
                try:
                    label = ((await btn.inner_text(timeout=300))
                             or (await btn.get_attribute("aria-label")) or "").strip()
                except Exception:
                    continue
                if label and _CONSENT_BUTTON.match(label) and await btn.is_visible():
                    await btn.click(timeout=1500)
                    await page.wait_for_timeout(600)
                    break
        except Exception:
            continue
    await _sweep(page)


async def _sweep(page) -> None:
    """Remove consent containers, ad slots and page-covering overlays. Run once
    with the consent clicks and AGAIN just before the shot: newsletter popups
    open on a timer (Klaviyo on shop.legalseafoods.com, ~3 s after load, 12-18),
    after the first sweep had already run, and were photographed over the page."""
    try:
        await page.evaluate(_SWEEP_JS, list(_CONSENT_CONTAINERS))
    except Exception:
        pass


async def _shoot(browser, url, html, cfg) -> tuple[int, bytes | str]:
    """Take ONE page's picture in a fresh context. (0, jpeg) on success, else
    (code, reason): 7 interstitial, 4 capture failed, 5 empty."""
    context = await browser.new_context(
        # A screenshot is a picture of a page, not a trust decision. The stored
        # URL is the normalised BARE host, and some sites serve a wrong
        # certificate there and redirect to www. (edibleboston.com answers with
        # Squarespace's own cert, 2026-09-24): strict TLS refused before it could
        # follow the redirect. The fetch path runs verify=False for the same reason.
        ignore_https_errors=True,
        viewport={"width": cfg["vw"], "height": cfg["vh"]},
        user_agent=(
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/120.0.0.0 Safari/537.36"
        ),
        device_scale_factor=1.0,
    )
    try:
        page = await context.new_page()
        if html:
            # Route the DOCUMENT request to the supplied HTML; every sub-resource
            # (images, CSS, fonts) still loads from the site.
            await page.route(url, lambda route: route.fulfill(
                status=200, content_type="text/html; charset=utf-8", body=html))
        await page.goto(url, wait_until="domcontentloaded", timeout=cfg["nav_to"])
        await page.wait_for_timeout(cfg["settle"])
        await _dismiss_consent(page)
        # Late popups: give a timed one the moment it needs, then sweep again.
        await page.wait_for_timeout(1500)
        await _sweep(page)
        hit = await _is_interstitial(page)
        if hit:
            # A bot check sometimes clears itself given a few more seconds; a
            # block page never does. One more wait, one more look, then refuse.
            await page.wait_for_timeout(min(4000, max(1500, cfg["settle"])))
            hit = await _is_interstitial(page)
        if hit:
            return 7, f"interstitial: {hit!r}"
        raw = await page.screenshot(
            type="jpeg", quality=90,
            clip={"x": 0, "y": 0, "width": cfg["vw"], "height": cfg["ch"]},
            full_page=False)
        return (0, raw) if raw else (5, "empty capture")
    except Exception as e:
        return 4, f"capture failed: {str(e)[:200]}"
    finally:
        # Contexts are closed without waiting on the page's own scripts; in the
        # one-page mode the process exits straight after (see main).
        asyncio.ensure_future(_quiet_close(context))


async def _quiet_close(context) -> None:
    try:
        await context.close()
    except Exception:
        pass


async def _launch(p):
    return await p.chromium.launch(headless=True, args=[
        "--disable-blink-features=AutomationControlled",
    ])


async def _one(url, html, cfg) -> int:
    from playwright.async_api import async_playwright
    async with async_playwright() as p:
        browser = await _launch(p)
        code, out = await _shoot(browser, url, html, cfg)
        if code != 0:
            print(out, file=sys.stderr)
            return code
        try:
            sys.stdout.buffer.write(out)
            sys.stdout.buffer.flush()
        except Exception as e:
            print(f"stdout write failed: {e}", file=sys.stderr)
            return 6
        # Leave WITHOUT the graceful close: it waits on whatever the page's
        # scripts are still doing (measured 0.7 to 7.2 s). os._exit drops the pipe
        # to Playwright's driver, which takes its browser down with it (checked:
        # no headless_shell left behind).
        os._exit(0)


async def _batch(items, cfg, parallel) -> None:
    from playwright.async_api import async_playwright
    out_lock = asyncio.Lock()

    async def emit(rec):
        async with out_lock:
            sys.stdout.write(json.dumps(rec) + "\n")
            sys.stdout.flush()

    async with async_playwright() as p:
        browser = await _launch(p)
        sem = asyncio.Semaphore(max(1, parallel))
        # A page gets its navigation time plus the settle, clean-up and late
        # popup waits; past that it is abandoned, never waited on forever.
        page_budget = (cfg["nav_to"] + cfg["settle"] + 12000) / 1000

        async def run(it):
            async with sem:
                try:
                    code, out = await asyncio.wait_for(
                        _shoot(browser, it["url"], it.get("html"), cfg), page_budget)
                except asyncio.TimeoutError:
                    code, out = 4, "page budget exceeded"
                except Exception as e:
                    code, out = 4, f"capture failed: {str(e)[:200]}"
                if code == 0:
                    await emit({"i": it["i"], "code": 0,
                                "jpeg_b64": base64.b64encode(out).decode("ascii")})
                else:
                    await emit({"i": it["i"], "code": code, "err": out})

        await asyncio.gather(*(run(it) for it in items))
    os._exit(0)


def main() -> int:
    args = sys.argv[1:]
    batch = bool(args) and args[0] == "--batch"
    if batch:
        args = args[1:]
    if len(args) != (6 if batch else 6):
        print(f"usage error: {sys.argv}", file=sys.stderr)
        return 2
    try:
        if batch:
            vw, vh, ch, settle, nav_to, parallel = (int(a) for a in args)
        else:
            url = args[0]
            vw, vh, ch, settle, nav_to = (int(a) for a in args[1:])
    except Exception as e:
        print(f"arg parse error: {e}", file=sys.stderr)
        return 2
    cfg = {"vw": vw, "vh": vh, "ch": ch, "settle": settle, "nav_to": nav_to}
    try:
        import playwright.async_api  # noqa: F401
    except Exception as e:
        print(f"playwright import failed: {e}", file=sys.stderr)
        return 3

    data = b""
    if not sys.stdin.isatty():
        try:
            data = sys.stdin.buffer.read()
        except Exception:
            data = b""
    if batch:
        items = []
        for line in data.decode("utf-8", errors="replace").splitlines():
            line = line.strip()
            if line:
                try:
                    items.append(json.loads(line))
                except Exception:
                    continue
        asyncio.run(_batch(items, cfg, parallel))
        return 0
    html_in = data.decode("utf-8", errors="replace") if data else None
    try:
        return asyncio.run(_one(url, html_in, cfg))
    except Exception as e:
        print(f"capture failed: {e}", file=sys.stderr)
        return 4


if __name__ == "__main__":
    raise SystemExit(main())
