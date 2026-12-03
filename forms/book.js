/* book.js — behaviour for the book's dish page (GET /book/<slug>).
 *
 * The server draws the page (input/pipeline/book_render.py) with the VISITOR cut
 * and embeds that same data as #bk-data. This file only adds:
 *   - opening a review in place (built on open, never up front);
 *   - "Show the other N versions";
 *   - for a signed-in reader: one request to GET /book/dishes/<name>; if the
 *     server says they read the full book, the story, the notes and every review
 *     upgrade, and staff get the Member/Visitor preview bar;
 *   - ?view=teaser keeps a full reader on the visitor cut (what the world sees).
 * An anonymous reader makes NO data request at all.
 */
(function () {
  'use strict';
  if (window.LibraryShell) LibraryShell.initNav({ currentPage: 'book' });

  // User-facing strings in one place (no catalog runtime yet).
  const STR = {
    tips: 'Tips', goesWrong: 'Where it goes wrong', turnsOn: 'What it turns on',
    readReview: 'Read our review', closeReview: 'Close review', look: 'A closer look',
    aboutCook: 'About the cook.',
    tradition: 'Against tradition', guess: 'Our guess:', wobbles: 'Where it wobbles',
    bestFor: 'Best for', tip: 'The cook’s tip', analytics: 'The analytics', tools: 'Tools worth having',
    getAt: (s) => `Get the recipe at ${s}`,
    pageCaption: 'Their page, as published. Select it to open the recipe',
    of5: 'of 5', ourRank: 'our ranking', grade: 'our grade',
    rankOf: (r, n) => `${ordinal(r)} of ${n}`,
    readersRatings: (n) => n ? `${n.toLocaleString()} readers’ ratings` : 'readers’ rating',
    lockedTitle: 'Our full review is for members.',
    sampleTitle: 'The rest of this review is for members.',
    sampleBody: 'Every version is reviewed like this one: how it sits against the tradition, where it wobbles, who it suits, and the cook’s tip.',
    lockedHas: (parts) => `It covers ${parts}.`,
    noReview: 'We have not written our review of this version yet.',
    join: 'Join Best Cooks Club',
    expired: 'Your session has expired, so this is the visitor page.', signInAgain: 'Sign in again',
    scoreLabel: 'score', recipesBtn: 'Recipes', backToList: 'Back to the recipes', backTo: (d) => `Back to ${d}`, memberView: 'Member view',
    sections: { summary: 'a summary', tradition: 'how it sits against tradition', why_changed: 'why it changed',
      our_notes: 'how it follows our notes', wobbles: 'where it wobbles', best_for: 'who it suits',
      hint: 'the cook’s tip', analytics: 'the analytics', key_tools: 'tools worth having' },
  };
  const JOIN_URL = '/';   // no subscribe flow yet; see book_render.JOIN_URL

  const el = document.getElementById('bk-data');
  if (!el) return;
  let data = JSON.parse(el.textContent);
  const params = new URLSearchParams(location.search);
  const teaserView = params.get('view') === 'teaser';

  const esc = (s) => String(s ?? '').replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  function ordinal(n) { const s = ['th', 'st', 'nd', 'rd'], v = n % 100; return n + (s[(v - 20) % 10] || s[v] || s[0]); }
  const LAUNCH = '<svg class="launch" aria-hidden="true" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M6.5 3.5H3v9.5h9.5V9.5"/><path d="M9.5 2.5h4v4"/><path d="M13.5 2.5L7.5 8.5"/></svg>';
  const listSentence = (a) => a.length < 2 ? (a[0] || '') : a.slice(0, -1).join(', ') + ' and ' + a[a.length - 1];

  // ---- opening a review in place
  function reviewHtml(r) {
    const n = data.total || data.recipes.length, v = r.review;
    const go = r.source_url ? `<a class="go" href="${esc(r.source_url)}" target="_blank" rel="noopener">${esc(STR.getAt(r.site))}${LAUNCH}</a>` : '';
    const shot = r.page_image ? `<div class="shot-wide"><a class="page-shot" href="${esc(r.source_url)}" target="_blank" rel="noopener" aria-label="${esc(STR.getAt(r.site))}"><img src="${esc(r.page_image)}" alt="" width="800" height="427" loading="lazy" decoding="async"></a><div class="caption">${esc(STR.pageCaption)}${LAUNCH}</div></div>` : '';
    // The publisher's own star rating is left out of the PANES recipe view
    // (curator 12-03: only ~14% of recipes carry one, and counts do not compare
    // across sites). The classic page still shows it.
    const nums = `<div class="nums">${!PANES && r.rating && r.rating.value ? `<div><b>${r.rating.value.toFixed(1)}</b> ${esc(STR.of5)}<div>${esc(STR.readersRatings(r.rating.count))}</div></div>` : ''}<div><b>${esc(STR.rankOf(r.rank, n))}</b><div>${esc(STR.ourRank)}</div></div></div>`;
    if (!v && r.review_preview) return sampleHtml(r, go, shot, nums);
    if (!v) {
      const parts = (r.review_locked || []).map(k => STR.sections[k]).filter(Boolean);
      const body = r.has_review
        ? `<div class="locked"><strong>${esc(STR.lockedTitle)}</strong>${parts.length ? esc(STR.lockedHas(listSentence(parts))) : ''}<br><a class="cta" href="${JOIN_URL}">${esc(STR.join)}</a></div>`
        : `<p>${esc(STR.noReview)}</p>`;
      return `<div class="review">${shot}<div class="review-main">${r.sets_apart ? `<p class="summary">${esc(r.sets_apart)}</p>` : ''}${body}<div>${go}</div></div><aside class="review-side"><div class="box"><div class="label">${esc(STR.analytics)}</div>${nums}</div></aside></div>`;
    }
    const sec = (label, text, extra = '') => text ? `<div><div class="label">${esc(label)}</div><p>${esc(text)}</p>${extra}</div>` : '';
    const cook = r.cook && (r.cook.bio_short || r.cook.photo_url)
      ? `<div class="cook">${r.cook.photo_url ? `<img src="${esc(r.cook.photo_url)}" alt="${esc(r.cook.name)}" width="96" height="96" loading="lazy" decoding="async">` : ''}<div><strong>${esc(STR.aboutCook)}</strong> ${esc(r.cook.bio_short || '')}</div></div>` : '';
    const tools = (v.key_tools || []).length
      ? `<div class="box"><div class="label">${esc(STR.tools)}</div>${v.key_tools.map(t => `<div><strong>${esc(t.name)}.</strong> ${esc(t.why)}</div>`).join('')}</div>` : '';
    return `<div class="review">${shot}<div class="review-main">${cook}${v.summary ? `<p class="summary">${esc(v.summary)}</p>` : ''}
      ${sec(STR.tradition, v.tradition, v.why_changed ? `<p class="guess">${esc(STR.guess)} ${esc(v.why_changed)}</p>` : '')}
      ${sec(STR.wobbles, v.wobbles)}<div class="pair">${sec(STR.bestFor, v.best_for)}${sec(STR.tip, v.hint)}</div><div>${go}</div></div>
      <aside class="review-side"><div class="box"><div class="label">${esc(STR.analytics)}</div>${nums}${v.analytics ? `<p style="margin:0">${esc(v.analytics)}</p>` : ''}</div>${tools}</aside></div>`;
  }

  // A visitor's one sample: our opening sentences, then the review's real
  // shape under a haze. The hazed sections are placeholders; their text was
  // never sent (book_page.TEASER_PREVIEW_SENTENCES).
  function sampleHtml(r, go, shot, nums) {
    const ghost = (label, w) => `<div><div class="label">${esc(label)}</div><i style="width:${w[0]}%"></i><i style="width:${w[1]}%"></i><i style="width:${w[2]}%"></i></div>`;
    const sections = ghost(STR.tradition, [96, 88, 70]) + ghost(STR.wobbles, [92, 60, 0])
      + `<div class="pair">${ghost(STR.bestFor, [90, 75, 0])}${ghost(STR.tip, [94, 66, 0])}</div>`;
    return `<div class="review">${shot}<div class="review-main"><p class="summary">${esc(r.review_preview.lead)}</p>
      <div class="haze sample"><div class="haze-cards" aria-hidden="true">${sections}</div>
      <div class="haze-cta"><strong>${esc(STR.sampleTitle)}</strong><span>${esc(STR.sampleBody)}</span><a class="cta" href="${JOIN_URL}">${esc(STR.join)}</a></div></div>
      <div>${go}</div></div><aside class="review-side"><div class="box"><div class="label">${esc(STR.analytics)}</div>${nums}</div></aside></div>`;
  }

  // A review opening in place grows from the top down, and folds back up when
  // closed (curator 12-02: appearing all at once reads as a new page). Off
  // when the reader asks for reduced motion; never on a redraw or deep link.
  const MOTION = !matchMedia('(prefers-reduced-motion: reduce)').matches;
  function setOpen(card, open, animate = false) {
    const i = +card.dataset.i, r = data.recipes[i], btn = card.querySelector('[data-toggle]');
    const old = card.querySelector('.review');
    card.classList.toggle('open', open);
    if (old) {
      if (!open && animate && MOTION) {
        old.classList.remove('review');            // no longer "the" review
        old.classList.add('review-closing');
        old.style.overflow = 'hidden';
        old.animate([{ height: old.offsetHeight + 'px', opacity: 1 }, { height: '0px', opacity: 0 }],
          { duration: 450, easing: 'cubic-bezier(.4,0,.2,1)' }).onfinish = () => old.remove();
      } else old.remove();
    }
    if (open) {
      card.insertAdjacentHTML('beforeend', reviewHtml(r));
      const el = card.lastElementChild;
      if (animate && MOTION) {
        el.style.overflow = 'hidden';
        el.animate([{ height: '0px', opacity: 0 }, { height: el.scrollHeight + 'px', opacity: 1 }],
          { duration: 900, easing: 'cubic-bezier(.4,0,.2,1)' }).onfinish = () => { el.style.overflow = ''; };
      }
    }
    btn.setAttribute('aria-expanded', String(open));
    btn.textContent = open ? STR.closeReview : (r.has_review ? STR.readReview : STR.look);
  }

  // ---- PANES layout (?layout=panes, book_render.render): a strip of panels,
  // two in view. A card opens its recipe in the next panel instead of in place;
  // the back button in the header's control bar (or the browser's Back) slides
  // back; with one panel in view, "Recipes" there moves on to the list. History:
  // opening from the list pushes #v<rank>; switching recipes replaces it.
  const strip = document.getElementById('bk-strip');
  const PANES = !!strip;
  const backBtn = document.getElementById('bk-back');
  const fwdBtn = document.getElementById('bk-fwd');
  const PAGE_TITLE = document.title;
  const BOOK_TITLE = PAGE_TITLE.split(' · ').pop();     // "The Greek Cookbook"
  // The recipe view's tab title: its own name and cook, then the book. The dish
  // name is NOT repeated (a recipe is often just called "Moussaka").
  const recipeTitle = (r) => [r.title, r.author || r.site].filter(Boolean).join(' by ') + ' · ' + BOOK_TITLE;
  let shownI = -1;                       // index into data.recipes in the recipe panel

  function paneList() { return [...strip.children]; }
  function perView() {
    const p = strip.firstElementChild;
    return Math.max(1, Math.round(strip.clientWidth / (p.getBoundingClientRect().width || strip.clientWidth)));
  }
  function leftIndex() { return Math.round(strip.scrollLeft / (strip.firstElementChild.getBoundingClientRect().width || 1)); }
  function setInert(left) {
    const n = perView();
    paneList().forEach((p, k) => p.toggleAttribute('inert', k < left || k >= left + n));
    // The control bar follows what is on screen. Back names where it goes: the
    // dish (from the list, or from a recipe beside the list), or the list (from
    // a recipe shown alone). "Recipes" only when the dish is shown alone.
    if (backBtn) {
      backBtn.hidden = left === 0;
      const toList = n === 1 && left >= 2;
      backBtn.querySelector('span').textContent = toList ? STR.recipesBtn : data.dish.name;
      backBtn.setAttribute('aria-label', toList ? STR.backToList : STR.backTo(data.dish.name));
    }
    if (fwdBtn) fwdBtn.hidden = !(n === 1 && left === 0);
    fitBar();
  }
  // The control bar shares the header row with the brand and the menus. When
  // they do not fit on one row, the controls drop to a line of their own
  // (.bar-wrap), and the header's real height becomes --header-h, which the
  // page and the panels are sized from.
  const hdr = document.querySelector('.app-header');
  const hdrInner = hdr && hdr.querySelector('.header-inner');
  function fitBar() {
    if (!hdrInner || !PANES) return;
    if (!hdrInner.querySelector('.bar-break')) {        // where line 2 starts, when the bar drops
      const br = document.createElement('span'); br.className = 'bar-break'; br.setAttribute('aria-hidden', 'true');
      hdrInner.appendChild(br);
    }
    hdr.classList.remove('bar-wrap');
    if (hdrInner.scrollWidth > hdrInner.clientWidth + 1) hdr.classList.add('bar-wrap');
    document.body.style.setProperty('--header-h', `${hdr.offsetHeight}px`);
  }
  // Bring pane `idx` into view as the RIGHT-most of the panels shown.
  function slideTo(idx, behavior = 'auto') {
    const left = Math.max(0, idx - (perView() - 1));
    setInert(left);
    strip.scrollTo({ left: left * strip.firstElementChild.getBoundingClientRect().width, behavior });
  }
  function detailHead(r) {
    const score = r.scores && r.scores.score;      // the ranking's blend score, as on the list
    const icon = r.site_icon ? `<img class="icon" src="${esc(r.site_icon)}" alt="" width="20" height="20" loading="lazy" referrerpolicy="no-referrer">` : '';
    const site = r.source_url ? `<a href="${esc(r.source_url)}" target="_blank" rel="noopener">${icon}${esc(r.site)}${LAUNCH}</a>` : esc(r.site);
    const who = [r.author ? `<span>${esc(r.author)}</span>` : '', site].filter(Boolean).join('<span class="sep"> &nbsp;·&nbsp; </span>');
    const stats = (r.grade ? `<div class="stat"><b>${esc(r.grade)}</b><span>${esc(STR.grade)}</span></div>` : '')
      + (score != null ? `<div class="stat"><b class="ink">${score.toFixed(1)}</b><span>${esc(STR.scoreLabel)}</span></div>` : '');
    return `<div class="detail-head"><div class="rank">${r.rank}</div><div><h2>${esc(r.title)}</h2><div class="who">${who}</div>${stats ? `<div class="stats">${stats}</div>` : ''}</div></div>`;
  }
  function showRecipe(i, { history: how = 'push', behavior = 'auto', focus = true } = {}) {
    const r = data.recipes[i];
    if (!r) return;
    shownI = i;
    const pane = document.getElementById('pane-recipe');
    document.getElementById('bk-detail').innerHTML = detailHead(r) + reviewHtml(r);
    pane.scrollTop = 0;
    document.querySelectorAll('.recs .card').forEach(c => c.classList.toggle('selected', +c.dataset.i === i));
    const hash = `#v${r.rank}`;
    if (how === 'push' && location.hash !== hash) {
      // From the list: a new history entry. Already showing one: swap it.
      if (/^#v\d+$/.test(location.hash)) history.replaceState({ pane: 1 }, '', hash);
      else history.pushState({ pane: 1 }, '', hash);
    }
    document.title = recipeTitle(r);
    slideTo(paneList().length - 1, behavior);
    // Move focus for keyboard and screen-reader users, without a ring after a mouse click.
    if (focus) backBtn.focus({ preventScroll: true, focusVisible: false });
  }
  // Leave the recipe. `to` is the pane to land on as the right-most in view:
  // the list (1) when coming back from a recipe, so one-panel screens land on
  // the list too; the first paint passes perView()-1 (the dish, shown alone).
  function showStart(behavior = 'auto', to = 1) {
    const card = document.querySelector('.recs .card.selected');
    shownI = -1;
    document.title = PAGE_TITLE;
    slideTo(to, behavior);
    card?.querySelector('.pane-open')?.focus({ preventScroll: true });
  }
  function fromLocation(behavior, first = false) {
    const m = /^#v(\d+)$/.exec(location.hash);
    const card = m && document.getElementById(`v${m[1]}`);
    if (card && card.dataset.i != null) showRecipe(+card.dataset.i, { history: 'none', behavior, focus: false });
    else showStart(behavior, first ? perView() - 1 : 1);
  }
  if (PANES) {
    // Multi-panel jumps and the first paint are instant; one step slides
    // (unless the reader asks for reduced motion: CSS scroll-behavior).
    fromLocation('instant', true);
    window.addEventListener('popstate', () => fromLocation('auto'));
    backBtn.addEventListener('click', () => {
      if (shownI >= 0 && leftIndex() + perView() > 2) {             // a recipe is on screen: leave it
        if (history.state && history.state.pane) history.back();    // undo our own push
        else { history.replaceState(null, '', location.pathname + location.search); showStart(); }   // arrived by deep link
      } else slideTo(0);                                            // one panel: the list -> the dish
    });
    fwdBtn.addEventListener('click', () => slideTo(1));
    // A trackpad swipe moves the strip without us: when it settles, keep the
    // inert panels, the arrow and the address in step with what is on screen.
    let settle;
    const settled = () => {
      const left = leftIndex();
      setInert(left);
      if (left + perView() <= 2 && /^#v\d+$/.test(location.hash)) {   // the recipe panel left the screen
        if (history.state && history.state.pane) history.back();
        else { history.replaceState(null, '', location.pathname + location.search); document.title = PAGE_TITLE; }
      }
    };
    if ('onscrollend' in window) strip.addEventListener('scrollend', settled);
    else strip.addEventListener('scroll', () => { clearTimeout(settle); settle = setTimeout(settled, 160); });
    window.addEventListener('resize', () => setInert(leftIndex()));
    // The shared header adds its menus and the sign-in badge after load.
    if (hdrInner) new MutationObserver(fitBar).observe(hdrInner, { childList: true, subtree: true });
    // TRIAL (curator 12-03): a publisher's page opens in ONE browser window of
    // its own, placed over our right-hand panel, instead of a new tab. Their
    // sites refuse to be framed (BBC, NYT, the Guardian send frame-ancestors /
    // X-Frame-Options), so it is a real window we position, not an iframe. Every
    // later publisher link reuses that window. Modified clicks, and screens too
    // narrow for two panels, keep the ordinary new tab.
    const PUB_WIN = 'bcc-publisher';
    const isPub = (href) => data.recipes.some(r => r.source_url === href);   // read live: a member upgrade replaces data
    let pubWin = null;
    // The right-hand panel's rectangle on the SCREEN (outer-window coordinates).
    function panelOnScreen() {
      const pane = document.getElementById('pane-recipe').getBoundingClientRect();
      // window.screenX/Y is the outer frame; add our own browser chrome to reach
      // the page's top-left on the screen (the side frame is split evenly).
      const chromeTop = window.outerHeight - window.innerHeight;
      const chromeSide = Math.max(0, (window.outerWidth - window.innerWidth) / 2);
      const left = Math.round(window.screenX + chromeSide + pane.left);
      const top = Math.round(window.screenY + chromeTop + pane.top);
      return { left, top, width: Math.round(pane.width), height: Math.round(pane.height) };
    }
    function placedFeatures() {
      // width/height here size the popup's CONTENT; placeWindow() then fits its
      // OUTER frame exactly, once the window exists and its frame can be measured.
      const p = panelOnScreen();
      return `popup,left=${p.left},top=${p.top},width=${p.width},height=${Math.max(300, p.height - 80)}`;
    }
    // While the new window is still about:blank it is ours, so we may move and
    // size it by its outer frame: its top and bottom then land on our panel's.
    function placeWindow(w) {
      const p = panelOnScreen();
      try { w.moveTo(p.left, p.top); w.resizeTo(p.width, p.height); } catch (_) { /* features already placed it */ }
    }
    strip.addEventListener('click', (e) => {
      const a = e.target.closest('a[href]');
      if (!a || !isPub(a.getAttribute('href'))) return;
      if (e.metaKey || e.ctrlKey || e.shiftKey || e.altKey || e.button !== 0 || perView() < 2) return;
      e.preventDefault();
      e.stopPropagation();
      if (pubWin && !pubWin.closed) {
        pubWin.location.href = a.href;               // same window, next recipe
      } else {
        pubWin = window.open('about:blank', PUB_WIN, placedFeatures());
        if (!pubWin) { window.open(a.href, '_blank', 'noopener'); return; }   // popup blocked: a tab
        placeWindow(pubWin);
        try { pubWin.opener = null; } catch (_) { /* cut the back-reference to our page */ }
        pubWin.location.href = a.href;
      }
      pubWin.focus();
    }, true);
    strip.addEventListener('click', (e) => {
      const card = e.target.closest('.recs .card[data-i]');
      if (!card) return;
      if (e.target.closest('.who a')) return;                        // the publisher's own link
      if (e.target.closest('a') && (e.metaKey || e.ctrlKey || e.shiftKey || e.button !== 0)) return;
      e.preventDefault();
      showRecipe(+card.dataset.i, { focus: e.detail === 0 });   // keyboard (detail 0) moves focus; a mouse click leaves no ring
    });
  }

  // Delegated on the page: a member's upgrade replaces the whole list.
  document.addEventListener('click', (e) => {
    if (PANES) return;                    // the strip's own handler above
    if (e.target.closest('#showMore')) {
      document.querySelectorAll('.card.extra[hidden]').forEach(c => c.hidden = false);
      e.target.closest('#showMore').remove();
      return;
    }
    // In the list, the screenshot and "more..." open the review (curator
    // 12-02); once open, the review's own screenshot links to the site. A card
    // with no review to open keeps its screenshot as the link out.
    const shot = e.target.closest('.recs .card:not(.open) .thumb-link');
    const opener = e.target.closest('.recs [data-open]');
    let btn = e.target.closest('.recs [data-toggle]');
    if ((shot || opener) && !btn) {
      const c = (shot || opener).closest('.card');
      btn = c.querySelector('[data-toggle]');
      if (!btn) return;                       // nothing to open: follow the link
      e.preventDefault();
    }
    if (!btn) return;
    const card = btn.closest('.card');
    const willOpen = !card.classList.contains('open') || !!opener || !!shot;
    // Closing the one you are reading folds it up; switching to another closes
    // the old one at once, so the new one's position does not slide under you.
    document.querySelectorAll('.card.open').forEach(c => setOpen(c, false, !willOpen));
    if (willOpen) { setOpen(card, true, true); card.scrollIntoView({ block: 'start', behavior: 'smooth' }); }
  });
  // A link to #v<rank> (e.g. from search) shows and opens that version, on load
  // and when the hash changes on an already-open page.
  function openFromHash() {
    if (!/^#v\d+$/.test(location.hash)) return;
    const card = document.querySelector(location.hash);
    if (!card) return;
    card.hidden = false;
    document.querySelectorAll('.card.open').forEach(c => { if (c !== card) setOpen(c, false); });
    if (!card.classList.contains('open')) setOpen(card, true);
    card.scrollIntoView({ block: 'start' });
  }
  if (!PANES) {                           // panes: fromLocation() + popstate above
    openFromHash();
    window.addEventListener('hashchange', openFromHash);
  }

  // "more..." only when the summary really runs past its two lines.
  function markSnips() {
    document.querySelectorAll('.snip').forEach(s => {
      const p = s.querySelector('p');
      s.classList.toggle('fits', p.scrollHeight <= p.clientHeight + 1);
    });
  }
  markSnips();
  window.addEventListener('resize', markSnips);

  // ---- the full book, for readers who have it
  function signedIn() {
    try { const v = localStorage.getItem('app:self_user_id'); return v != null && v !== ''; } catch (e) { return false; }
  }
  function upgrade(full) {
    const d = full.dish;
    const story = document.getElementById('bk-story');
    if (story && d.story.length) story.innerHTML = d.story.map(p => `<p>${esc(p)}</p>`).join('');
    const notes = document.getElementById('bk-notes');
    const col = (label, items) => items.length ? `<div><div class="label">${esc(label)}</div>${items.map(t => `<div>${esc(t)}</div>`).join('')}</div>` : '';
    if (notes) notes.innerHTML = col(STR.turnsOn, d.turns_on) + col(STR.tips, d.tips) + col(STR.goesWrong, d.goes_wrong);
    data = full;
    // The visitor's list is the first few only; a member gets every version.
    const list = document.getElementById('bk-list');
    if (list && full.list_html) {
      list.innerHTML = full.list_html; document.getElementById('bk-haze')?.remove();
      if (!PANES) openFromHash();
      markSnips();
    }
    if (PANES) {                          // redraw the recipe panel with the full review
      if (shownI >= 0) showRecipe(shownI, { history: 'none', behavior: 'instant', focus: false });
    } else document.querySelectorAll('.card.open').forEach(c => setOpen(c, true));   // redraw an open one
  }
  // Staff only: one box, "Member view". Ticked = what a member sees; unticked
  // = the visitor page. In the panes layout it sits in the header's control
  // bar; the classic page shows it above the content.
  function staffBar(viewer) {
    if (!viewer || !viewer.can_read_full) return;
    const lay = PANES ? 'layout=panes' : '';      // the preview keeps the layout being viewed
    const go = (teaser) => {
      const p = [lay, teaser ? 'view=teaser' : ''].filter(Boolean).join('&');
      location.href = location.pathname + (p ? `?${p}` : '') + location.hash;
    };
    let box = document.querySelector('#bk-member');
    if (!box) {
      document.getElementById('bk-staff').innerHTML =
        `<div class="bk-staff"><label class="bar-check" id="bk-member"><input type="checkbox"> ${esc(STR.memberView)}</label></div>`;
      box = document.querySelector('#bk-member');
    }
    box.hidden = false;
    const cb = box.querySelector('input');
    cb.checked = !teaserView;
    cb.addEventListener('change', () => go(!cb.checked));
  }
  function expiredBar() {
    // Where to sign in: the customer host's front door is its sign-in page;
    // the staff host signs in from Users (as the shared header's own link does).
    const customer = /(^|\.)bestcooksclub\.com$|(^|\.)bestcooks\.club$/.test(location.hostname);
    const href = customer ? '/' : '/forms/users.html';
    document.getElementById('bk-staff').innerHTML = `<div class="bk-expired" role="status">${esc(STR.expired)} <a href="${href}">${esc(STR.signInAgain)}</a></div>`;
  }
  if (signedIn()) {
    const qs = [teaserView ? 'view=teaser' : '', PANES ? 'layout=panes' : ''].filter(Boolean).join('&');
    fetch(`/book/dishes/${encodeURIComponent(data.dish.name)}${qs ? `?${qs}` : ''}`)
      .then(r => r.ok ? r.json() : null)
      .then(full => {
        if (!full) return;
        // This browser remembers a sign-in the server no longer accepts: the
        // session lapsed. Say so, instead of quietly showing the visitor page.
        if (!(full.viewer && full.viewer.signed_in)) { expiredBar(); return; }
        staffBar(full.viewer);
        if (full.full) upgrade(full);
      })
      .catch(() => { /* the teaser already on the page stands */ });
  }
})();
