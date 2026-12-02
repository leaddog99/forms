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
    of5: 'of 5', ourRank: 'our ranking',
    rankOf: (r, n) => `${ordinal(r)} of ${n}`,
    readersRatings: (n) => n ? `${n.toLocaleString()} readers’ ratings` : 'readers’ rating',
    lockedTitle: 'Our full review is for members.',
    sampleTitle: 'The rest of this review is for members.',
    sampleBody: 'Every version is reviewed like this one: how it sits against the tradition, where it wobbles, who it suits, and the cook’s tip.',
    lockedHas: (parts) => `It covers ${parts}.`,
    noReview: 'We have not written our review of this version yet.',
    join: 'Join Best Cooks Club',
    viewing: 'Staff preview. Viewing as:', asMember: 'Member', asVisitor: 'Visitor',
    openDish: 'Open', dishPh: 'another dish',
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
    const nums = `<div class="nums">${r.rating && r.rating.value ? `<div><b>${r.rating.value.toFixed(1)}</b> ${esc(STR.of5)}<div>${esc(STR.readersRatings(r.rating.count))}</div></div>` : ''}<div><b>${esc(STR.rankOf(r.rank, n))}</b><div>${esc(STR.ourRank)}</div></div></div>`;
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

  // Delegated on the page: a member's upgrade replaces the whole list.
  document.addEventListener('click', (e) => {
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
  openFromHash();
  window.addEventListener('hashchange', openFromHash);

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
    if (list && full.list_html) { list.innerHTML = full.list_html; document.getElementById('bk-haze')?.remove(); openFromHash(); markSnips(); }
    document.querySelectorAll('.card.open').forEach(c => setOpen(c, true));   // redraw an open one
  }
  function staffBar(viewer) {
    if (!viewer || !viewer.can_read_full) return;
    const base = location.pathname;
    document.getElementById('bk-staff').innerHTML = `<div class="bk-staff"><span>${esc(STR.viewing)}</span>
      <span class="seg"><a href="${base}" aria-current="${!teaserView}">${esc(STR.asMember)}</a><a href="${base}?view=teaser" aria-current="${teaserView}">${esc(STR.asVisitor)}</a></span>
      <form id="dishForm"><input name="d" placeholder="${esc(STR.dishPh)}" aria-label="${esc(STR.dishPh)}"><button type="submit">${esc(STR.openDish)}</button></form></div>`;
    document.getElementById('dishForm').addEventListener('submit', (e) => {
      e.preventDefault();
      const v = new FormData(e.target).get('d')?.toString().trim();
      if (v) location.href = `/book/${encodeURIComponent(v)}${teaserView ? '?view=teaser' : ''}`;
    });
  }
  if (signedIn()) {
    fetch(`/book/dishes/${encodeURIComponent(data.dish.name)}${teaserView ? '?view=teaser' : ''}`)
      .then(r => r.ok ? r.json() : null)
      .then(full => {
        if (!full) return;
        staffBar(full.viewer);
        if (full.full) upgrade(full);
      })
      .catch(() => { /* the teaser already on the page stands */ });
  }
})();
