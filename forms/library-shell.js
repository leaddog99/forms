/* ============================================================
   library-shell.js
   ------------------------------------------------------------
   Sidebar toggle + iOS body lock + cross-page nav + common UI
   helpers shared by list-to-detail admin pages (dishes.html,
   users.html, recipe_form_styled.html, future cookbooks.html,
   etc.). Sits beside library-shell.css.

   ------------------------------------------------------------
   EVERY NEW PAGE STARTS FROM THIS CONTRACT. Four lines and one
   block; there is no opt-out, and a page that skips it does not
   look like the rest of the system:

       <style> …page-specific rules only… </style>
       <link rel="stylesheet" href="/forms/library-shell.css">
       <link rel="stylesheet" href="/forms/tokens.css">   <-- LAST
       <script src="/forms/library-shell.js"></script>
     </head>
     <body>
       <header class="app-header">
         <div class="header-inner"><h1></h1></div>
       </header>

   and call LibraryShell.initNav({ currentPage: '…' }) — which
   fills that <h1> with the brand and mounts the identity badge
   plus both burgers (nav, who you are, unlock admin, sign out).
   Call it UNCONDITIONALLY: if your page returns early when signed
   out, brand the header yourself first or it renders as an empty
   bar.

   Do NOT define --accent/--bg/--ink/… in the page. tokens.css is
   the single palette and is loaded last so it wins; a page-local
   :root is how eight pages ended up with three different accents,
   two of them claiming to be the same clay. Page-specific tokens
   that tokens.css does not own (--warn/--ok/--info) are fine.

   Do NOT paste .nav-toggle / .nav-menu / .coming-soon-* rules in.
   library-shell.css has them; copies drift (there were four
   versions across five pages).
   ------------------------------------------------------------

   Usage in a page:

       <script src="/forms/library-shell.js"></script>
       <script>
         LibraryShell.init({
           sidebarSelector:        '#sidebar',
           sidebarToggleSelector:  '#sidebarToggle',
         });
         LibraryShell.initNav({ currentPage: 'dishes' });
       </script>

   init() wires the left sidebar (toggle, click-outside-close, iOS body
   lock). initNav() injects the right-side cross-page nav menu (⋮ icon,
   dropdown of the other admin pages, coming-soon overlay for no-ops).
   Both are safe to call independently — a page with no sidebar can
   call initNav() only.

   Helpers exposed:
     LibraryShell.openSidebar()
     LibraryShell.closeSidebar()
     LibraryShell.toggleSidebar()
     LibraryShell.isNarrow()         // window.matchMedia('(max-width:760px)')
     LibraryShell.closeOnNarrow()    // close sidebar only if narrow viewport
     LibraryShell.escapeHtml(s)
     LibraryShell.hostOf(url)        // display hostname: no scheme/www./path
     LibraryShell.fmtDate(iso)       // relative ("3 hr ago") fallback to absolute
     LibraryShell.NAV_ITEMS          // editable nav-items array (see below)
   ============================================================ */

(function () {
  const state = {
    sidebar: null,
    sidebarToggle: null,
  };

  // === X-Self-User-Id header auto-attach ===
  // Every page that loads library-shell.js (recipe form, dishes,
  // users, install) makes API calls that the server uses to check
  // permissions (gates on master writes, /auth/me identity, etc.).
  // Read app:self_user_id once from localStorage and stamp it on every
  // outbound fetch so callers don't have to thread it manually. The
  // legacy sidebar:user_id key is honored as fallback for sessions
  // pre-dating the picker login (2026-05-21). Pre-Ghost this is a
  // trust-the-client header — fine for a private app — and on Ghost
  // integration the server-side validator swaps to a session JWT.
  (function patchFetch() {
    if (window.__bccFetchPatched) return;
    window.__bccFetchPatched = true;
    const _origFetch = window.fetch.bind(window);
    function selfUid() {
      try {
        // user_id 0 is the master/curator identity (saves to master,
        // unlocks admin) — an EXPLICIT 0 is a real login and must be sent,
        // so accept >= 0 here. A missing/blank/invalid value still yields
        // no header (anonymous), never 0.
        const explicit = localStorage.getItem('app:self_user_id');
        if (explicit != null && explicit !== '') {
          const n = parseInt(explicit, 10);
          if (Number.isInteger(n) && n >= 0) return String(n);
        }
        // Legacy fallback only covers positive ids (master was never stored here).
        const legacy = localStorage.getItem('sidebar:user_id');
        if (legacy && parseInt(legacy, 10) > 0) return String(parseInt(legacy, 10));
      } catch (e) { /* private mode / no storage */ }
      return null;
    }
    window.fetch = function (input, init) {
      const uid = selfUid();
      if (uid) {
        init = init ? Object.assign({}, init) : {};
        const h = new Headers(init.headers || {});
        if (!h.has('X-Self-User-Id')) h.set('X-Self-User-Id', uid);
        // The curator token, sent for EVERY uid that has one — not just uid 0.
        // The header alone no longer grants owner (it used to, which on a public
        // hostname was a full admin bypass), so a staff role needs this token to
        // resolve as itself. Minted by POST /auth/master.
        //
        // It was gated on uid === '0', which silently broke "unlock admin" for
        // every account except Master: the password was accepted, the token was
        // stored, the page reloaded — and the token was never sent, so
        // _resolve_caller saw none, kept clamping the role to 'member', and
        // re-rendered the unlock link. Nothing reported an error because nothing
        // had failed; the credential just never left the browser. The token is
        // NOT bound to a user_id (see unlockAdmin), and the server ignores it for
        // an account whose role is already 'member', so sending it always is both
        // necessary and safe.
        if (!h.has('X-Master-Token')) {
          try {
            const t = localStorage.getItem('app:master_token');
            if (t) h.set('X-Master-Token', t);
          } catch (e) { /* private mode */ }
        }
        // Accounts WITH a password are no longer resolvable from the id header
        // alone — they need the session token minted by POST /auth/login. Sent
        // for every uid; the server ignores it where a password isn't set, which
        // is what lets accounts harden one at a time.
        if (!h.has('X-Session-Token')) {
          try {
            const st = localStorage.getItem('app:session_token');
            if (st) h.set('X-Session-Token', st);
          } catch (e) { /* private mode */ }
        }
        init.headers = h;
      }
      // A 401 means the session lapsed — the token expired, or it was cleared.
      // Say so once, plainly, instead of letting each caller surface a generic
      // failure. Previously this arrived as a permissions 403 that claimed an
      // owner account's role was 'anonymous', which reads as a contradiction
      // rather than "sign in again".
      //
      // A 401 is a SUSPICION, not a verdict (2026-12-18). localStorage is shared
      // by every tab of the site, so wiping the token on any 401 let one stale
      // tab sign every other tab out, and a mistyped password on /auth/master
      // or /auth/login (also 401) threw away a good token. Now the sign-in
      // endpoints' 401s are left to their callers, and any other 401 asks
      // /auth/me (with the CURRENT stored credentials) before anything is wiped.
      let sentMaster = null;
      try { sentMaster = localStorage.getItem('app:master_token'); } catch (e) { /* private mode */ }
      const url = (typeof input === 'string') ? input : ((input && input.url) || '');
      return _origFetch(input, init).then(function (resp) {
        if (resp && resp.status === 401 && !_AUTH_ENTRY.test(url)) _confirmLapse(sentMaster);
        return resp;
      });
    };
  })();

  // 401s that mean "wrong password", not "session gone".
  const _AUTH_ENTRY = /\/auth\/(master|login|signup)(\?|$)/;
  // One confirming /auth/me at a time; several in-flight 401s share it.
  let _confirming = null;
  function _confirmLapse(sentMaster) {
    if (_confirming) return;
    _confirming = window.fetch('/auth/me')
      .then(r => r.ok ? r.json() : null)
      .then(d => { if (d && !d.user) _sessionLapsed(sentMaster); })
      .catch(() => { /* network blip: no verdict */ })
      .finally(() => { _confirming = null; });
  }

  // Shown at most once per page — a lapsed session usually fails several
  // in-flight requests at once, and three identical banners is noise.
  let _lapsedShown = false;
  // `sentMaster`, when given, is the token the failing request carried: it is
  // removed only if it is still the stored one, so a token another tab has
  // just minted survives this tab's late verdict.
  function _sessionLapsed(sentMaster) {
    if (_lapsedShown) return;
    _lapsedShown = true;
    try {
      const cur = localStorage.getItem('app:master_token');
      if (sentMaster === undefined || cur === sentMaster) localStorage.removeItem('app:master_token');
    } catch (e) { /* private mode */ }
    const bar = document.createElement('div');
    bar.setAttribute('role', 'alert');
    bar.style.cssText =
      'position:fixed;left:0;right:0;top:0;z-index:1200;background:#a3382b;color:#fff;' +
      'padding:10px 16px;font:inherit;font-size:.9em;display:flex;gap:14px;' +
      'align-items:center;justify-content:center;box-shadow:0 2px 10px rgba(0,0,0,.2)';
    bar.innerHTML =
      '<span>Your session has expired — you are signed out.</span>' +
      '<a href="/forms/users.html" style="color:#fff;font-weight:600">Sign in again ↗</a>' +
      '<button type="button" style="background:none;border:1px solid rgba(255,255,255,.6);' +
      'color:#fff;border-radius:6px;padding:2px 9px;cursor:pointer">Dismiss</button>';
    bar.querySelector('button').addEventListener('click', () => bar.remove());
    (document.body || document.documentElement).appendChild(bar);
  }

  // ── Session watchdog (2026-08-30) ─────────────────────────────────────────
  // Identity was fetched ONCE at boot and believed forever — an iPhone Safari
  // resumed from background showed the persisted picker ("user 5") all evening
  // while the server said anonymous, and the mismatch surfaced only as missing
  // buttons. Re-validate /auth/me on focus, on returning to the tab, every
  // 5 minutes, and once shortly after boot; throttled to one check per 30s.
  //   signed-in -> anonymous  : the red lapsed banner + re-render badge/nav
  //   boot-stale (localStorage names a user, server says anonymous): same
  //   user changed elsewhere  : quiet badge/nav re-render
  // A failed fetch is a network blip, never a verdict. Pages that cache
  // identity-derived state can listen for 'bcc:identity-changed'.
  let _lastKnownUid;              // undefined = no reading yet
  let _lastSessionCheck = 0;
  function _checkSession() {
    const now = Date.now();
    if (now - _lastSessionCheck < 30000) return;
    _lastSessionCheck = now;
    window.fetch('/auth/me')
      .then(r => r.ok ? r.json() : null)
      .then(d => {
        if (!d) return;
        const uid = d.user ? d.user.user_id : null;
        const had = _lastKnownUid;
        _lastKnownUid = uid;
        const changed = (had !== undefined && uid !== had);
        if (had === undefined) {
          let stale = null;
          try { stale = localStorage.getItem('app:self_user_id'); } catch (e) { /* private mode */ }
          if (uid === null && stale !== null && stale !== '') {
            _sessionLapsed();
            refreshIdentity();
            document.dispatchEvent(new CustomEvent('bcc:identity-changed', { detail: { uid } }));
          }
          return;
        }
        if (!changed) return;
        if (uid === null) _sessionLapsed();     // was signed in, now not
        refreshIdentity();
        document.dispatchEvent(new CustomEvent('bcc:identity-changed', { detail: { uid } }));
      })
      .catch(() => { /* blip */ });
  }
  document.addEventListener('visibilitychange', () => { if (!document.hidden) _checkSession(); });
  window.addEventListener('focus', () => _checkSession());
  setInterval(() => { if (!document.hidden) _checkSession(); }, 5 * 60 * 1000);
  setTimeout(_checkSession, 4000);

  function openSidebar() {
    if (!state.sidebar) return;
    state.sidebar.classList.add('open');
    document.body.classList.add('sidebar-open');
    // The menu lives at the top of the document, so on a scrolled-down page
    // it opens above the fold. Auto-scroll to the top so it's visible without
    // the user manually scrolling up.
    try { window.scrollTo({ top: 0, behavior: 'smooth' }); }
    catch (_) { window.scrollTo(0, 0); }
  }
  function closeSidebar() {
    if (!state.sidebar) return;
    state.sidebar.classList.remove('open');
    document.body.classList.remove('sidebar-open');
  }
  function toggleSidebar() {
    if (!state.sidebar) return;
    if (state.sidebar.classList.contains('open')) closeSidebar();
    else openSidebar();
  }
  function isNarrow() {
    return window.matchMedia('(max-width: 760px)').matches;
  }
  function closeOnNarrow() {
    if (isNarrow()) closeSidebar();
  }

  // Transient confirmation toast — universal across template children.
  let _flashTimer = null;
  function flash(message, isError) {
    if (!document.getElementById('ls-flash-style')) {
      const st = document.createElement('style');
      st.id = 'ls-flash-style';
      st.textContent =
        '#ls-flash{position:fixed;left:50%;bottom:30px;' +
        'transform:translateX(-50%) translateY(8px);background:var(--ink,#1d1d1f);' +
        'color:#fff;padding:11px 20px;border-radius:9px;font:inherit;font-size:.92em;' +
        'font-weight:400;letter-spacing:-.003em;box-shadow:0 6px 24px rgba(40,30,20,.22);' +
        'z-index:1000;opacity:0;pointer-events:none;transition:opacity .18s ease,transform .18s ease;' +
        'max-width:80vw;}#ls-flash.show{opacity:.97;transform:translateX(-50%) translateY(0);}' +
        '#ls-flash.err{background:#a3382b;}';
      document.head.appendChild(st);
    }
    let el = document.getElementById('ls-flash');
    if (!el) { el = document.createElement('div'); el.id = 'ls-flash'; document.body.appendChild(el); }
    el.textContent = message || 'Saved';
    el.className = isError ? 'show err' : 'show';
    if (_flashTimer) clearTimeout(_flashTimer);
    _flashTimer = setTimeout(() => { el.className = ''; }, isError ? 4000 : 1800);
  }

  // Universal post-save flow for template children: flash a confirmation,
  // let the page clear its own form (onClear), then return to the sidebar.
  function afterSave(opts) {
    opts = opts || {};
    flash(opts.message || 'Saved', false);
    if (typeof opts.onClear === 'function') {
      try { opts.onClear(); } catch (e) { console.warn('[LibraryShell] afterSave onClear failed', e); }
    }
    if (opts.returnToSidebar !== false) openSidebar();
  }

  // App-shell header brand: site name + optional logo, linking home.
  // Config-driven via GET /branding (bcc_config.json) with the BRAND
  // const as a synchronous fallback so the header never flashes empty.
  function applyBranding(brandEl, opts) {
    opts = opts || {};
    if (!brandEl) return;
    brandEl.textContent = opts.brand || BRAND;   // immediate fallback
    if (!document.getElementById('ls-brand-style')) {
      const st = document.createElement('style');
      st.id = 'ls-brand-style';
      st.textContent =
        '.app-header h1 .brand-link{display:inline-flex;align-items:center;gap:9px;' +
        'color:inherit;text-decoration:none;}' +
        '.app-header h1 .brand-link:hover .brand-name{text-decoration:underline;}' +
        '.app-header h1 .brand-logo{height:1.3em;width:auto;display:block;}';
      document.head.appendChild(st);
    }
    window.fetch('/branding').then(r => r.ok ? r.json() : null).then(b => {
      if (!b) return;
      const name = opts.brand || b.name || BRAND;
      const a = document.createElement('a');
      a.className = 'brand-link';
      a.href = b.home_url || '#';
      if (b.logo_url) {
        const img = document.createElement('img');
        img.className = 'brand-logo'; img.src = b.logo_url; img.alt = name;
        a.appendChild(img);
      }
      const span = document.createElement('span');
      span.className = 'brand-name'; span.textContent = name;
      a.appendChild(span);
      brandEl.innerHTML = '';
      brandEl.appendChild(a);
    }).catch(() => {});
  }

  function escapeHtml(s) {
    return String(s == null ? '' : s).replace(/[&<>"']/g, c => ({
      '&':'&amp;', '<':'&lt;', '>':'&gt;', '"':'&quot;', "'":'&#39;'
    }[c]));
  }

  // Job-log text -> safe HTML with every web address a link that opens in a new
  // tab. THE one log linkifier: the jobs overlay, the Job Monitor and the dish
  // page's inline log all call it. Text is split on addresses first and each
  // piece escaped, so log content can never inject markup.
  // ---------------------------------------------------------------------
  // THE SEARCH BLOCK, shared (curator, 2026-11-29: "we should use the new
  // recipe search block in the acdv editors by default").
  //
  // The behaviour is the recipe list's (recipe_form_styled.html, 2026-10-21:
  // "the subform and the list are two things"): the box's fields - the text,
  // each filter, the sort - are a DRAFT the user edits; the list shows what
  // was last SEARCHED. They meet only on Search (Enter in the text is the
  // same verb). No field change runs anything by itself. The Search button
  // carries the state, like a Save button: accent while the draft differs
  // from the list, plain when they agree. Clear puts every field back to its
  // default and searches. Escape in the text puts the text back to what the
  // list shows and runs nothing.
  //
  //   const sb = LibraryShell.initSearchBlock(hostEl, {
  //     placeholder: 'Search a cook…', label: 'Search cooks',
  //     filters: [{ key: 'show', label: 'Show', options: [['', 'Everyone'], ['photo', 'Photo to confirm']] }],
  //     sorts:   [['recipes', 'Most recipes first'], ['name', 'Name']],      // or null
  //     defaults: { q: '', show: '', sort: 'recipes' },
  //     onSearch: (applied, changed) => { ... redraw the list ... },
  //   });
  //   sb.applied()  -> the search the list shows      sb.set({show: 'photo'}, true) -> set fields (and search)
  //
  // The page filters and sorts its own rows from `applied`; the block owns
  // only the fields and the two verbs, so it fits a list of any kind.
  function initSearchBlock(host, opts) {
    const o = Object.assign({ placeholder: 'Search…', label: 'Search', filters: [], sorts: null, defaults: {}, onSearch: null }, opts || {});
    const keys = ['q'].concat(o.filters.map(f => f.key)).concat(o.sorts ? ['sort'] : []);
    const dflt = {};
    keys.forEach(k => { dflt[k] = (o.defaults[k] != null) ? String(o.defaults[k])
      : (k === 'sort' ? String(o.sorts[0][0]) : ''); });
    const sel = (id, label, options) =>
      '<label class="ed-search-field"><span>' + escapeHtml(label) + '</span><select data-k="' + escapeHtml(id) + '">'
      + options.map(op => '<option value="' + escapeHtml(String(op[0])) + '">' + escapeHtml(String(op[1])) + '</option>').join('')
      + '</select></label>';
    host.classList.add('ed-search-block');
    host.hidden = false;
    host.innerHTML =
      '<input type="search" data-k="q" placeholder="' + escapeHtml(o.placeholder) + '" aria-label="' + escapeHtml(o.label) + '" autocomplete="off">'
      + o.filters.map(f => sel(f.key, f.label, f.options)).join('')
      + (o.sorts ? sel('sort', 'Order', o.sorts) : '')
      + '<div class="ed-search-actions">'
      + '<button type="button" class="ed-search-go">Search</button>'
      + '<button type="button" class="ed-search-reset" title="Put every field back to its default and search">Clear</button>'
      + '</div>';
    const field = (k) => host.querySelector('[data-k="' + k + '"]');
    const go = host.querySelector('.ed-search-go');
    const draft = () => { const d = {}; keys.forEach(k => { d[k] = (k === 'q') ? field(k).value.trim() : field(k).value; }); return d; };
    // A value a select does not offer (a stale deep link) is ignored, never shown as a blank control.
    const put = (v) => keys.forEach(k => {
      if (v[k] == null) return;
      const el = field(k);
      if (el.tagName === 'SELECT' && !Array.from(el.options).some(op => op.value === String(v[k]))) return;
      el.value = v[k];
    });
    let applied = null;
    const diff = (a, b) => keys.filter(k => a[k] !== b[k]);
    const arm = () => {
      const changed = applied ? diff(draft(), applied) : [];
      go.classList.toggle('armed', changed.length > 0);
      go.title = changed.length ? 'Search with what you changed' : 'The list shows this search';
    };
    const run = () => {
      const d = draft();
      const changed = applied ? diff(d, applied) : keys.slice();
      applied = d; arm();
      if (o.onSearch) o.onSearch(Object.assign({}, applied), changed);
    };
    put(dflt); applied = draft();
    host.addEventListener('input', arm);
    host.addEventListener('change', arm);
    go.addEventListener('click', run);
    host.querySelector('.ed-search-reset').addEventListener('click', () => { put(dflt); run(); });
    field('q').addEventListener('keydown', (e) => {
      if (e.key === 'Enter') { e.preventDefault(); run(); }
      // preventDefault: a search field's own Escape empties it AFTER this handler runs.
      else if (e.key === 'Escape') { e.preventDefault(); field('q').value = applied.q; arm(); }
    });
    arm();
    return {
      applied: () => Object.assign({}, applied),
      set: (values, search) => { put(values || {}); if (search) run(); else arm(); },
      reset: () => { put(dflt); run(); },
    };
  }

  function linkifyLog(text) {
    const parts = String(text == null ? '' : text).split(/(https?:\/\/[^\s<>"']+)/g);
    return parts.map((p, i) => {
      if (i % 2 === 0) return escapeHtml(p);
      const m = p.match(/[).,;:!?\]]+$/);          // sentence punctuation is not part of the address
      const url = m ? p.slice(0, -m[0].length) : p;
      return '<a href="' + escapeHtml(url) + '" target="_blank" rel="noopener noreferrer" '
        + 'style="color:inherit;text-decoration:underline">' + escapeHtml(url) + '</a>'
        + escapeHtml(m ? m[0] : '');
    }).join('');
  }

  // Display hostname of a URL: no scheme, no www., no path. THE one hostname
  // derivation — pages had grown two hand-rolled variants (one kept www., so
  // the same site displayed differently between panels on one page). Falls
  // back to string-stripping for non-URL input (a bare domain, a fragment).
  function hostOf(url) {
    try { return new URL(url).hostname.replace(/^www\./, ''); }
    catch (_) {
      return String(url == null ? '' : url)
        .replace(/^https?:\/\//, '').replace(/^www\./, '').split('/')[0];
    }
  }

  function fmtDate(s) {
    if (!s) return '—';
    try {
      // SQLite's datetime('now') yields "YYYY-MM-DD HH:MM:SS" — UTC, but with
      // no marker saying so, and JS parses that shape as LOCAL time. On EDT that
      // put a just-written timestamp four hours in the FUTURE, and since the
      // "< 1 hour" branch is also true for negatives it rendered as "-237 min
      // ago". Treat a bare space-separated stamp as the UTC it actually is.
      const iso = (typeof s === 'string' && /^\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}(\.\d+)?$/.test(s.trim()))
        ? s.trim().replace(' ', 'T') + 'Z'
        : s;
      const d = new Date(iso);
      if (Number.isNaN(d.getTime())) return s;
      const ageMs = Date.now() - d.getTime();
      const ageHrs = ageMs / 3600000;
      // Clock skew (or a stamp written a moment ago by a server a second ahead)
      // should read as "just now", never as a negative age.
      if (ageMs < 0) return ageMs > -120000 ? 'just now' : d.toLocaleString();
      if (ageHrs < 1) return Math.round(ageMs / 60000) + ' min ago';
      if (ageHrs < 24) return Math.round(ageHrs) + ' hr ago';
      if (ageHrs < 24 * 7) return Math.round(ageHrs / 24) + ' d ago';
      return d.toLocaleDateString();
    } catch (e) {
      return s;
    }
  }

  // === Identity badge in title bar ===
  // Text-only "signed in as" chip. Reference patterns: GitHub's
  // top-right account pill, Linear's workspace switcher, Notion's
  // account row. Common thread: italic editor-page name with a subtle
  // directional indicator, NO avatar circle (looks out of place at
  // form-page scale and absurd on phones), NO link underline. Reads
  // as "your byline" not "a button."
  //
  // Why this matters: every API call dispatches by X-Self-User-Id
  // (master writes, sidebar load, claim flow). Easy to think you're
  // acting as User A when you're actually User B — silent data scope
  // bugs. Putting the name in the header makes identity unambiguous.
  //
  // The right-up arrow appears on hover (or always on mobile, where
  // there's no hover state) — that's the click affordance.
  // === Sign out / lock admin =================================================
  // There was a way in (the Master password) and no way out: the only exit was
  // switching to another user or clearing localStorage by hand. Two separate
  // actions, because they answer different questions:
  //
  //   lock admin — discard the curator token, KEEP your identity. You stay
  //                yourself with your own recipes; staff permissions drop. This
  //                is the one to use on a shared screen.
  //   sign out   — discard everything, back to the picker.
  //
  // The curator token is a stateless HMAC, so "discard" is client-side only: it
  // is gone from THIS browser, but a token copied elsewhere stays valid until it
  // expires (master_session_hours, default 7 days). Real revocation needs a server-side blocklist. Acceptable
  // while the token can only be obtained by knowing the password — worth
  // revisiting if tokens ever get longer-lived.
  function clearMasterToken() {
    try { localStorage.removeItem('app:master_token'); } catch (e) { /* private mode */ }
    _dropMasterCookie();
  }

  // Unlocking also sets an HttpOnly cookie (for log links and job streams on
  // the admin host, which cannot send headers). Script cannot clear an
  // HttpOnly cookie, so ask the server to.
  function _dropMasterCookie() {
    try { window.fetch('/auth/master', { method: 'DELETE', keepalive: true }); } catch (e) { /* offline */ }
  }

  function signOut() {
    try {
      localStorage.removeItem('app:self_user_id');
      localStorage.removeItem('sidebar:user_id');
      localStorage.removeItem('app:master_token');
      localStorage.removeItem('app:session_token');
    } catch (e) { /* private mode */ }
    try { window.fetch('/auth/session', { method: 'DELETE', keepalive: true }); } catch (e) { /* offline */ }
    // The front door, not the user editor. This used to send everyone to
    // /forms/users.html, which is an ADMIN page and 404s on the customer host —
    // so signing out of bestcooksclub.com landed on a not-found page. `/` is the
    // right destination on both hosts now that it exists: it serves whichever
    // home the hostname calls for, each with its own sign-in form.
    window.location.href = '/';
  }

  // Unlock staff permissions on the CURRENT identity — no user switch. The token
  // proves you know the curator password; it is not bound to a user_id, so the
  // same one that makes uid 0 owner also unlocks a staff row's real role.
  // Resolves TRUE once the master token is stored, FALSE on any rejection, so a
  // caller can await it and branch. `opts.reload === false` suppresses the page
  // reload for in-flight work that must survive the unlock (the bookmarklet
  // staged-import retry) — the header's inline link still reloads, since there
  // the whole point is to re-render the page as a curator.
  // Two-factor since 2026-12-19: `opts.code` is the 6-digit code from the
  // signed-in staff member's authenticator app (or a recovery code).
  function unlockAdmin(password, onError, opts) {
    const doReload = !(opts && opts.reload === false);
    return window.fetch('/auth/master', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ password: password, code: (opts && opts.code) || '',
                             passkey: (opts && opts.passkey) || undefined, trust: !!(opts && opts.trust) })
    }).then(async function (r) {
      if (!r.ok) {
        const d = await r.json().catch(function () { return {}; });
        onError(r.status === 429 ? (d.detail || 'Too many attempts. Try again in a few minutes.')
              : r.status === 503 ? 'No master password is configured on this instance.'
              : (d.detail || 'Incorrect password or code.'));
        return null;
      }
      return r.json();
    }).then(function (d) {
      if (!d || !d.token) return false;
      try { localStorage.setItem('app:master_token', d.token); } catch (e) { /* private mode */ }
      if (doReload) window.location.reload();
      return true;
    }).catch(function (e) { onError('Could not reach the server: ' + e.message); return false; });
  }

  // === Password field ========================================================
  // Two entries that must match, plus an eyeball to reveal what you typed.
  // Shared so every password prompt behaves identically — a typo in a masked
  // field that only surfaces at the NEXT login is a genuinely bad failure, and
  // it is worse here than usual because a mistyped password locks an account
  // whose recovery path is a shell on the server.
  //
  // Returns { el, value(), valid(), focus() }. `value()` is '' unless both
  // entries match and clear the minimum length.
  function passwordField(opts) {
    opts = opts || {};
    const min = opts.min || 8;
    const idA = opts.id || ('pw_' + Math.floor(performance.now() * 1000));
    const idB = idA + '_confirm';
    // 'new-password' is right when SETTING one (the default), but a login must
    // say 'current-password' or password managers offer to generate instead of
    // to fill.
    const ac0 = opts.autocomplete || 'new-password';
    // The minimum is the placeholder when there IS one to state; a login has no
    // minimum to state, so it says what the box is for instead.
    const hint = opts.placeholder || ('At least ' + min + ' characters');
    const wrap = document.createElement('div');
    const row = (id, label, ac) =>
      '<div class="ed-field" style="margin-bottom:8px"><label for="' + id + '">' + escapeHtml(label) + '</label>' +
      '<div style="display:flex;gap:6px;align-items:stretch">' +
      '<input id="' + id + '" type="password" autocomplete="' + ac + '" ' +
      'placeholder="' + escapeHtml(hint) + '" style="flex:1 1 auto;min-width:0">' +
      '<button type="button" class="ls-pw-eye" data-for="' + id + '" title="Show or hide" ' +
      'aria-label="Show or hide password" style="flex:0 0 auto;padding:0 10px;cursor:pointer">👁</button>' +
      '</div></div>';
    wrap.innerHTML =
      row(idA, opts.label || 'Password', ac0) +
      row(idB, opts.confirmLabel || 'Confirm password', 'new-password') +
      '<div class="ls-pw-msg" style="font-size:.8em;min-height:1.1em;color:var(--muted,#8a7f72)"></div>';

    const a = wrap.querySelector('#' + CSS.escape(idA));
    const b = wrap.querySelector('#' + CSS.escape(idB));
    const msg = wrap.querySelector('.ls-pw-msg');

    // One eye per field rather than a global toggle — you usually want to check
    // just the one you suspect you fumbled.
    wrap.querySelectorAll('.ls-pw-eye').forEach(btn => {
      btn.addEventListener('click', () => {
        const inp = wrap.querySelector('#' + CSS.escape(btn.dataset.for));
        const showing = inp.type === 'text';
        inp.type = showing ? 'password' : 'text';
        btn.textContent = showing ? '👁' : '🙈';
        inp.focus();
      });
    });

    function state() {
      const va = a.value, vb = b.value;
      if (!va && !vb) return { ok: false, msg: '' };
      if (va.length < min) return { ok: false, msg: `At least ${min} characters.` };
      if (!vb) return { ok: false, msg: 'Confirm it.' };
      if (va !== vb) return { ok: false, msg: 'The two entries do not match.' };
      return { ok: true, msg: 'Match.' };
    }
    function refresh() {
      const s = state();
      msg.textContent = s.msg;
      msg.style.color = s.ok ? 'var(--ed-ok,#2f7a3a)' : (s.msg ? 'var(--ed-warn,#a3382b)' : 'var(--muted,#8a7f72)');
      if (typeof opts.onChange === 'function') opts.onChange(s.ok);
    }
    [a, b].forEach(i => i.addEventListener('input', refresh));

    return {
      el: wrap,
      value: () => (state().ok ? a.value : ''),
      valid: () => state().ok,
      message: () => state().msg,
      focus: () => a.focus(),
      clear: () => { a.value = ''; b.value = ''; refresh(); },
    };
  }

  // === Sign-in dialog ========================================================
  // A modal that authenticates in place and hands the caller the result. Built
  // for the staged-grab flow: the bookmarklet identified one user, the browser
  // is someone else (or nobody), and refusing outright would throw away a grab
  // the person can simply fix by signing in.
  //
  // `verify` lets the caller re-check after a successful login and reject it —
  // the dialog then stays open and says so, which is what makes "sign in as the
  // right account" a loop rather than a one-shot. It must not say WHICH account
  // is wanted: whoever holds a stray bookmarklet should not learn whose it is.
  // `mismatchMessage` overrides that wording for callers outside the grab flow.
  //
  // `userId` switches to KNOWN-ACCOUNT mode: the email field disappears and the
  // login posts {user_id, password}. Callers that already know who is signing in
  // — the user switcher clicked a specific row — must not be able to type a
  // different address and land somewhere else. `/auth/login` accepts either key.
  //
  // Resolves {ok:true, user} once verify passes, or {ok:false, cancelled:true}.
  // Cancel is always present — a modal with no way out is a trap.
  function signInDialog(opts) {
    opts = opts || {};
    const byId = opts.userId !== undefined && opts.userId !== null && opts.userId !== '';
    return new Promise(function (resolve) {
      const ov = document.createElement('div');
      ov.style.cssText =
        'position:fixed;inset:0;z-index:1300;background:rgba(42,33,27,.45);' +
        'display:flex;align-items:center;justify-content:center;padding:24px';
      ov.innerHTML =
        '<div style="background:#fff;border-radius:14px;padding:26px 28px;max-width:26rem;' +
        'width:100%;box-shadow:0 12px 36px rgba(60,40,20,.3)">' +
        '<h2 style="margin:0 0 6px;font-size:1.2rem">' + escapeHtml(opts.title || 'Sign in') + '</h2>' +
        '<p style="margin:0 0 16px;color:var(--muted,#6b5b4f);font-size:.9rem;line-height:1.45">' +
        escapeHtml(opts.message || 'Sign in to continue.') + '</p>' +
        (byId ? '' :
          '<div style="margin-bottom:8px"><input class="sd-email" type="email" autocomplete="email" ' +
          'placeholder="you@example.com" style="width:100%;padding:9px 11px;font:inherit;' +
          'border:1px solid var(--border,#e6dccf);border-radius:8px;box-sizing:border-box"></div>') +
        '<div class="sd-pw"></div>' +
        '<div class="sd-msg" style="font-size:.85rem;min-height:1.2em;margin:4px 0 12px;color:#a3382b"></div>' +
        '<div style="display:flex;gap:8px;justify-content:flex-end">' +
        '<button type="button" class="sd-cancel" style="padding:9px 16px;font:inherit;background:none;' +
        'border:1px solid var(--border,#e6dccf);border-radius:8px;cursor:pointer">Cancel</button>' +
        '<button type="button" class="sd-go" style="padding:9px 18px;font:inherit;font-weight:600;' +
        'background:var(--accent,#b8602a);color:#fff;border:none;border-radius:8px;cursor:pointer">Sign in</button>' +
        '</div></div>';
      document.body.appendChild(ov);

      // Reuse the shared password control for the reveal; a login needs no
      // confirm entry, so hide the second field.
      const pwf = passwordField({
        id: 'sd_pw', label: 'Password', min: 1,
        autocomplete: 'current-password', placeholder: 'Your password',
      });
      pwf.el.querySelectorAll('.ed-field')[1].hidden = true;
      ov.querySelector('.sd-pw').appendChild(pwf.el);

      const email = ov.querySelector('.sd-email');   // absent in known-account mode
      const msg = ov.querySelector('.sd-msg');
      const go = ov.querySelector('.sd-go');
      const pwInput = pwf.el.querySelector('input');
      (email || pwInput).focus();

      function close(result) {
        document.removeEventListener('keydown', onKey);
        ov.remove();
        resolve(result);
      }
      function onKey(e) { if (e.key === 'Escape') close({ ok: false, cancelled: true }); }
      document.addEventListener('keydown', onKey);
      ov.querySelector('.sd-cancel').addEventListener('click', () => close({ ok: false, cancelled: true }));

      async function attempt() {
        const em = email ? (email.value || '').trim() : '', pw = pwInput.value || '';
        if (byId ? !pw : (!em || !pw)) {
          msg.style.color = '#a3382b';
          msg.textContent = byId ? 'Enter your password.' : 'Email and password are both required.';
          return;
        }
        go.disabled = true; msg.style.color = 'var(--muted,#6b5b4f)'; msg.textContent = 'Signing in…';
        try {
          const r = await window.fetch('/auth/login', {
            method: 'POST', headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(byId ? { user_id: Number(opts.userId), password: pw }
                                      : { email: em, password: pw })
          });
          const d = await r.json().catch(() => ({}));
          msg.style.color = '#a3382b';
          if (!r.ok) {
            msg.textContent = d.detail ||
              (byId ? 'Incorrect password.' : 'Incorrect email or password.');
            if (byId) { pwf.clear(); pwInput.focus(); }
            return;
          }
          storeSession(d);
          if (typeof opts.verify === 'function') {
            const okNow = await opts.verify(d);
            if (!okNow) {
              // Signed in successfully, still not the account this grab belongs
              // to. Stay open and let them try another — without naming it.
              msg.textContent = opts.mismatchMessage ||
                'That account doesn’t match this bookmarklet. Try another.';
              pwf.clear();
              if (email) email.select(); else pwInput.focus();
              return;
            }
          }
          // The screen must agree with the new identity immediately.
          try { refreshIdentity(); } catch (e) { /* non-fatal */ }
          close({ ok: true, user: d });
        } catch (e) {
          msg.style.color = '#a3382b';
          msg.textContent = 'Could not reach the server: ' + e.message;
        } finally { go.disabled = false; }
      }
      go.addEventListener('click', attempt);
      [email, pwInput].filter(Boolean).forEach(el =>
        el.addEventListener('keydown', e => { if (e.key === 'Enter') attempt(); }));
    });
  }

  // The CURATOR UNLOCK prompt — the sibling of signInDialog, and not the same
  // credential. signInDialog posts /auth/login, which proves WHO you are; it
  // never mints a master token. A staff account without one resolves as
  // 'member' (staff_locked), so every edit_master endpoint answers 403 and
  // signing in again cannot fix it — the caller has to unlock.
  //
  // This existed only as the header's inline unlock link, so any FLOW that hit a
  // 403 mid-task had no way to ask for the credential it actually needed. The
  // master token lasts master_session_hours (default 7 days), so a curator who unlocked
  // yesterday morning is silently demoted today with no prompt anywhere.
  //
  // Returns {ok:true} once /auth/master accepts the password and the token is
  // stored, or {ok:false} if cancelled — same contract as signInDialog so a
  // caller can branch on either without caring which credential was missing.
  // authkit's browser half (the passkey ceremony lives there, shared by every
  // app), loaded the first time it is needed.
  let _authkitP = null;
  function loadAuthkit() {
    if (window.AuthKit && window.AuthKit.passkeyGet) return Promise.resolve(window.AuthKit);
    if (!_authkitP) _authkitP = new Promise(function (res, rej) {
      const sc = document.createElement('script');
      sc.src = '/authkit/authkit.js?v=20261220';
      sc.onload = function () { res(window.AuthKit); };
      sc.onerror = function () { _authkitP = null; rej(new Error('Could not load the passkey helper.')); };
      document.head.appendChild(sc);
    });
    return _authkitP;
  }

  // UNLOCK (2026-12-20): password, then the second factor THIS device needs -
  // none if it is trusted (30 days), one tap if it has a passkey here, else the
  // authenticator code. "Trust this device for 30 days" is on by default.
  function unlockDialog(opts) {
    opts = opts || {};
    return new Promise(function (resolve) {
      const ov = document.createElement('div');
      ov.style.cssText =
        'position:fixed;inset:0;z-index:1300;background:rgba(42,33,27,.45);' +
        'display:flex;align-items:center;justify-content:center;padding:24px';
      ov.innerHTML =
        '<div style="background:#fff;border-radius:14px;padding:26px 28px;max-width:26rem;' +
        'width:100%;box-shadow:0 12px 36px rgba(60,40,20,.3)">' +
        '<h2 style="margin:0 0 6px;font-size:1.2rem">' + escapeHtml(opts.title || 'Unlock curator tools') + '</h2>' +
        '<p style="margin:0 0 16px;color:var(--muted,#6b5b4f);font-size:.9rem;line-height:1.45">' +
        escapeHtml(opts.message || 'Your curator session has expired. Enter the master password to continue.') + '</p>' +
        '<div class="ud-pw"></div>' +
        '<div class="ud-trusted" hidden style="margin:12px 0 4px;font-size:.9rem;color:#2f7a3a"></div>' +
        '<button type="button" class="ud-pk" hidden style="width:100%;margin:12px 0 2px;min-height:44px;font:inherit;font-weight:600;' +
        'background:var(--accent,#b8602a);color:#fff;border:none;border-radius:10px;cursor:pointer">Unlock with passkey</button>' +
        '<div class="ud-coderow">' +
        '<label class="ud-codelbl" style="display:block;font-size:.85rem;margin:10px 0 4px">Code from your authenticator app</label>' +
        '<input class="ud-code" inputmode="numeric" autocomplete="one-time-code" placeholder="123456 or a recovery code" ' +
        'style="width:100%;box-sizing:border-box;padding:8px 10px;font:inherit;border:1px solid var(--border,#e6dccf);border-radius:8px">' +
        '</div>' +
        // text-transform/letter-spacing reset: page label styles (small caps) must not reach it.
        '<label class="ud-trustrow" style="display:flex;gap:10px;align-items:flex-start;font-size:.9rem;font-weight:400;' +
        'text-transform:none;letter-spacing:0;line-height:1.4;margin:12px 0 0;cursor:pointer">' +
        '<input type="checkbox" class="ud-trust" checked style="width:18px;height:18px;margin:1px 0 0;flex:0 0 auto">' +
        '<span>Trust this device for 30 days <span style="color:var(--muted,#6b5b4f)">— only the password next time</span></span></label>' +
        '<div class="ud-msg" style="font-size:.85rem;min-height:1.2em;margin:4px 0 12px;color:#a3382b"></div>' +
        '<div style="display:flex;gap:8px;justify-content:flex-end">' +
        '<button type="button" class="ud-cancel" style="padding:9px 16px;font:inherit;background:none;' +
        'border:1px solid var(--border,#e6dccf);border-radius:8px;cursor:pointer">Cancel</button>' +
        '<button type="button" class="ud-go" style="padding:9px 18px;font:inherit;font-weight:600;' +
        'background:var(--accent,#b8602a);color:#fff;border:none;border-radius:8px;cursor:pointer">Unlock</button>' +
        '</div></div>';
      document.body.appendChild(ov);

      const pwf = passwordField({
        id: 'ud_pw', label: 'Master password', min: 1,
        autocomplete: 'current-password', placeholder: 'Master password',
      });
      pwf.el.querySelectorAll('.ed-field')[1].hidden = true;   // no confirm on an unlock
      ov.querySelector('.ud-pw').appendChild(pwf.el);

      const msg = ov.querySelector('.ud-msg');
      const go = ov.querySelector('.ud-go');
      const pwInput = pwf.el.querySelector('input');
      const pkBtn = ov.querySelector('.ud-pk');
      const trustBox = ov.querySelector('.ud-trust');
      let trusted = false;
      pwInput.focus();
      window.fetch('/auth/unlock-options').then(function (r) { return r.ok ? r.json() : {}; }).then(function (o) {
        if (o.trusted_until) {
          trusted = true;
          const t = ov.querySelector('.ud-trusted');
          t.hidden = false;
          t.textContent = 'This device is trusted until ' + new Date(o.trusted_until * 1000).toLocaleDateString() +
            ' — no code needed.';
          ov.querySelector('.ud-coderow').hidden = true;
          ov.querySelector('.ud-trustrow').hidden = true;
        } else if (o.passkeys_here && o.passkeys_available && window.PublicKeyCredential) {
          pkBtn.hidden = false;
          ov.querySelector('.ud-codelbl').textContent = o.totp ? 'Or type the code from your authenticator app' : 'Or a recovery code';
        }
      }).catch(function () { /* the code path still works */ });
      pkBtn.addEventListener('click', async function () {
        const pw = pwInput.value || '';
        if (!pw) { msg.textContent = 'Enter the master password first.'; pwInput.focus(); return; }
        pkBtn.disabled = true; msg.style.color = 'var(--muted,#6b5b4f)'; msg.textContent = 'Waiting for your passkey…';
        try {
          const ak = await loadAuthkit();
          const r = await window.fetch('/auth/passkey/challenge', { method: 'POST' });
          const o = await r.json().catch(function () { return {}; });
          if (!r.ok) throw new Error(o.detail || ('HTTP ' + r.status));
          let cred;
          try { cred = await ak.passkeyGet(o); } catch (e) { throw new Error(ak.passkeyErrorText(e)); }
          msg.textContent = 'Unlocking…';
          const ok = await unlockAdmin(pw, function (err) { msg.style.color = '#a3382b'; msg.textContent = err; },
                                       { reload: false, passkey: cred, trust: trustBox.checked });
          if (ok) { try { refreshIdentity(); } catch (e) { /* non-fatal */ } close({ ok: true }); }
        } catch (e) { msg.style.color = '#a3382b'; msg.textContent = e.message; }
        finally { pkBtn.disabled = false; }
      });

      function close(result) {
        document.removeEventListener('keydown', onKey);
        ov.remove();
        resolve(result);
      }
      function onKey(e) { if (e.key === 'Escape') close({ ok: false }); }
      document.addEventListener('keydown', onKey);
      ov.querySelector('.ud-cancel').addEventListener('click', () => close({ ok: false }));
      ov.addEventListener('click', e => { if (e.target === ov) close({ ok: false }); });

      async function attempt() {
        const pw = pwInput.value || '';
        const codeInput = ov.querySelector('.ud-code');
        const code = (codeInput.value || '').trim();
        if (!pw) { msg.textContent = 'Enter the master password.'; return; }
        if (!code && !trusted) { msg.textContent = pkBtn.hidden ? 'Enter the code from your authenticator app.'
                                                              : 'Use your passkey, or type a code.'; codeInput.focus(); return; }
        go.disabled = true; msg.style.color = 'var(--muted,#6b5b4f)'; msg.textContent = 'Unlocking…';
        try {
          // reload:false — the caller has work in flight (a staged capture) that
          // a reload would restart or lose.
          const ok = await unlockAdmin(pw, function (err) {
            msg.style.color = '#a3382b';
            msg.textContent = err || 'Incorrect password.';
          }, { reload: false, code: code, trust: trustBox.checked && !trusted });
          if (!ok) { codeInput.value = ''; codeInput.focus(); return; }
          try { refreshIdentity(); } catch (e) { /* non-fatal */ }
          close({ ok: true });
        } catch (e) {
          msg.style.color = '#a3382b';
          msg.textContent = 'Could not reach the server: ' + e.message;
        } finally { go.disabled = false; }
      }
      go.addEventListener('click', attempt);
      pwInput.addEventListener('keydown', e => { if (e.key === 'Enter') attempt(); });
      ov.querySelector('.ud-code').addEventListener('keydown', e => { if (e.key === 'Enter') attempt(); });
    });
  }

  // What "signed in" MEANS in the browser: the four localStorage keys the
  // patched fetch reads back on every request. Any page that authenticates has
  // to write exactly this set — self_user_id and the legacy sidebar:user_id in
  // step, the session token, and the master token cleared so a previous curator
  // unlock cannot outlive a normal login.
  //
  // One writer because it was three: signInDialog here, plus a hand-copied block
  // in each home page. A key added or renamed in one copy and not the others is
  // a session that half-exists, which surfaces as a permissions error rather
  // than as a login problem.
  function storeSession(d) {
    try {
      localStorage.setItem('app:self_user_id', String(d.user_id));
      localStorage.setItem('sidebar:user_id', String(d.user_id));
      localStorage.setItem('app:session_token', d.token);
      localStorage.removeItem('app:master_token');
    } catch (e) { /* private mode / no storage */ }
  }

  // Re-read identity and rebuild everything that depends on it.
  //
  // The badge hydrates from /auth/me once at page load and fetchAuth() caches
  // the result, so signing in through the dialog changed localStorage and left
  // the screen saying the opposite — you stayed "not signed in" until you
  // navigated. The nav has the same dependency: signing in as staff should
  // reveal the admin burger without a page load.
  //
  // Clearing the cache is the essential part; re-rendering without it would just
  // redisplay the stale answer.
  function refreshIdentity() {
    _authPromise = null;
    document.querySelectorAll('.identity-badge, .nav-toggle, .nav-menu')
            .forEach(el => el.remove());
    if (_lastNavOpts) initNav(_lastNavOpts);
    else initIdentityBadge();
  }
  function initIdentityBadge() {
    const headerInner = document.querySelector('.app-header .header-inner');
    if (!headerInner) return;
    if (headerInner.querySelector('.identity-badge')) return;  // idempotent

    const badge = document.createElement('div');
    badge.className = 'identity-badge';
    badge.innerHTML = '<span class="identity-name muted">…</span>';

    // Sit to the RIGHT, adjacent to the nav toggle. The .nav-spacer
    // (flex:1) sits between the title and the badge, so the badge
    // floats next to the ⋮ menu rather than next to the page title.
    // Insert AFTER the spacer (i.e. before whatever comes after — the
    // nav-toggle if it's already mounted, otherwise just append).
    const navSpacer = headerInner.querySelector('.nav-spacer');
    if (navSpacer && navSpacer.nextSibling) {
      headerInner.insertBefore(badge, navSpacer.nextSibling);
    } else if (navSpacer) {
      // Spacer exists, nothing after it yet — append (initNav will
      // add the ⋮ toggle after the badge in a moment).
      headerInner.appendChild(badge);
    } else {
      // No spacer yet (initNav hasn't run, or this page doesn't use it).
      // Just append; the spacer will be inserted before us by initNav.
      headerInner.appendChild(badge);
    }

    // Members-only beta: page navigations, pictures and the cook view need the
    // session cookie. A browser signed in before the cookie existed holds only
    // the header token, so trade it for the cookie once per tab.
    try {
      if ((localStorage.getItem('app:session_token') || localStorage.getItem('app:master_token'))
          && !sessionStorage.getItem('bcc_cookie_synced')) {
        sessionStorage.setItem('bcc_cookie_synced', '1');
        window.fetch('/auth/session', { method: 'POST' });
      }
    } catch (e) { /* private mode */ }

    // Hydrate via /auth/me. patchFetch already attaches X-Self-User-Id.
    window.fetch('/auth/me')
      .then(r => r.ok ? r.json() : Promise.reject(r.status))
      .then(data => {
        const u = data && data.user;
        if (!u) {
          // Distinguish "never signed in" from "was signed in, session lapsed".
          // localStorage still naming a user while the server says anonymous is
          // the second case, and it is the one that produced a confusing 403.
          let stale = null;
          try { stale = localStorage.getItem('app:self_user_id'); } catch (e) { /* private mode */ }
          badge.innerHTML = (stale !== null && stale !== '')
            ? '<a class="identity-name" href="/forms/users.html" style="color:#a3382b" ' +
              'title="Your token expired or was cleared — sign in again">session expired</a>'
            : '<a class="identity-name muted" href="/forms/users.html" title="Pick a user">not signed in</a>';
          return;
        }
        const nm = (u.name || u.email || '').trim();
        const uid = u.user_id;
        const role = (data.role || 'member');
        const display = escapeHtml(nm || ('user ' + uid));
        // ONE quiet line (curator, 2026-08-25: the stacked pill was "visually
        // a disaster", especially on mobile). Just the name, ellipsized,
        // linking to the switcher. Email, unlock/lock and sign out live in
        // the ⋮ menu's identity section — the right side IS the area.
        // Elevated staff is the ONE state that gets colour (a mis-click is
        // expensive there) — the signal the recipe form's late persona chip
        // carried before it was removed (2026-08-25).
        const staffCls = data.is_staff ? ' identity-name--staff' : '';
        badge.innerHTML =
          '<a class="identity-name' + staffCls + '" href="/forms/users.html" ' +
          'title="user_id ' + uid + ' · role ' + escapeHtml(role) +
          (data.is_staff ? ' · STAFF ELEVATED' : (data.staff_locked ? ' · staff locked' : '')) +
          ' · click to switch">' + display + '</a>';
      })
      .catch(() => {
        badge.innerHTML = '<span class="identity-name muted">unknown</span>';
      });
  }


  // === Editor state that survives a reload (2026-12-19) =======================
  // Chrome's Memory Saver discards a background tab and reloads it when you come
  // back, and beforeunload never fires for a discard. The curator lost a domain
  // this way: open the SEMrush link in another tab, adjust the query there,
  // return, and the editor was blank — the open record and every unsaved edit
  // lived only in page memory. So: the open record goes in the address bar and
  // this tab's sessionStorage (which a discarded tab keeps), and while the Save
  // button is lit, every field with an id is copied there too and put back after
  // the reload. Saving or discarding (Save button dark again) drops the draft.
  //
  //   const keeper = LibraryShell.keepEditorState({ page: 'domains', param: 'domain',
  //                    getSelected: () => selected, isDirty });
  //   selected = keeper.initial();          // before the first load
  //   loadAll().then(() => keeper.restore());
  //
  // Fields a page builds from JS state without ids are not covered.
  function keepEditorState(opts) {
    const KEY = 'bcc:editor:' + opts.page;
    const PARAM = opts.param || 'sel';
    const rootEl = () => document.querySelector(opts.root || '#page');
    let ready = false, lastSel;

    function readDraft() {
      try { return JSON.parse(sessionStorage.getItem(KEY + ':draft') || 'null'); } catch (e) { return null; }
    }
    function persistSel() {
      const sel = opts.getSelected();
      if (sel === lastSel) return;
      lastSel = sel;
      try {
        const u = new URL(window.location.href);
        if (sel && sel !== '__new__') u.searchParams.set(PARAM, sel); else u.searchParams.delete(PARAM);
        history.replaceState(history.state, '', u);
        sessionStorage.setItem(KEY + ':sel', sel == null ? '' : String(sel));
      } catch (e) { /* private mode */ }
    }
    function snapshot() {
      const vals = {}, r = rootEl();
      if (!r) return vals;
      r.querySelectorAll('input[id],select[id],textarea[id]').forEach(function (el) {
        if (el.type === 'file' || el.type === 'password' || el.type === 'button') return;
        vals[el.id] = (el.type === 'checkbox' || el.type === 'radio') ? { c: el.checked } : { v: el.value };
      });
      return vals;
    }
    function saveDraft() {
      if (!ready) return;
      try {
        if (!opts.isDirty()) { sessionStorage.removeItem(KEY + ':draft'); return; }
        sessionStorage.setItem(KEY + ':draft', JSON.stringify(
          { sel: opts.getSelected(), at: Date.now(), vals: snapshot() }));
      } catch (e) { /* storage full / private mode */ }
    }
    function onEdit(e) { const r = rootEl(); if (r && r.contains(e.target)) setTimeout(saveDraft, 0); }
    document.addEventListener('input', onEdit, true);
    document.addEventListener('change', onEdit, true);
    window.addEventListener('pagehide', saveDraft);
    setInterval(function () { persistSel(); if (ready && !opts.isDirty()) saveDraft(); }, 500);

    function apply(vals) {
      let n = 0;
      Object.keys(vals || {}).forEach(function (id) {
        const el = document.getElementById(id), want = vals[id];
        if (!el || !rootEl() || !rootEl().contains(el)) return;
        if ('c' in want) { if (el.checked === want.c) return; el.checked = want.c; }
        else { if (el.value === want.v) return; el.value = want.v; }
        el.dispatchEvent(new Event('input', { bubbles: true }));
        el.dispatchEvent(new Event('change', { bubbles: true }));
        n++;
      });
      return n;
    }
    return {
      // The record to open first: the address bar, else this tab's last one.
      initial: function () {
        try {
          const fromUrl = new URL(window.location.href).searchParams.get(PARAM);
          if (fromUrl) return fromUrl;
          const d = readDraft();
          if (d && d.sel) return d.sel;
          return sessionStorage.getItem(KEY + ':sel') || null;
        } catch (e) { return null; }
      },
      // After the page has loaded and rendered the record: put an unsaved draft back.
      restore: function () {
        const d = readDraft();
        if (!d || d.sel !== opts.getSelected()) { ready = true; return; }
        let n = apply(d.vals);
        // Some blocks render a beat later (loaded lists, async panels): one more pass.
        setTimeout(function () {
          n += apply(d.vals);
          ready = true;
          if (n) flash('Restored your unsaved changes from before the page reloaded — Save to keep them.');
          saveDraft();
        }, 1200);
      },
      // Call when the user chose to discard (the Save button may stay lit briefly).
      discard: function () { try { sessionStorage.removeItem(KEY + ':draft'); } catch (e) { /* */ } },
    };
  }


  // === Two-factor setup dialog (2026-12-19) ====================================
  // Password -> key for the authenticator app -> first code -> recovery codes.
  function twoFactorDialog() {
    const ov = document.createElement('div');
    ov.style.cssText = 'position:fixed;inset:0;z-index:1300;background:rgba(42,33,27,.45);' +
      'display:flex;align-items:center;justify-content:center;padding:24px';
    const box = document.createElement('div');
    box.style.cssText = 'background:#fff;border-radius:14px;padding:26px 28px;max-width:30rem;width:100%;' +
      'box-shadow:0 12px 36px rgba(60,40,20,.3);font-size:.92rem;line-height:1.5';
    ov.appendChild(box);
    document.body.appendChild(ov);
    const inputCss = 'width:100%;box-sizing:border-box;padding:8px 10px;font:inherit;' +
      'border:1px solid var(--border,#e6dccf);border-radius:8px;margin:4px 0 10px';
    const btnCss = 'padding:9px 18px;font:inherit;font-weight:600;background:var(--accent,#b8602a);' +
      'color:#fff;border:none;border-radius:8px;cursor:pointer';
    const close = function () { ov.remove(); };
    ov.addEventListener('click', function (e) { if (e.target === ov) close(); });
    function frame(title, body) {
      box.innerHTML = '<h2 style="margin:0 0 8px;font-size:1.2rem">' + escapeHtml(title) + '</h2>' + body +
        '<div class="tf-msg" style="min-height:1.2em;color:#a3382b;font-size:.85rem;margin:4px 0 10px"></div>' +
        '<div style="display:flex;gap:8px;justify-content:flex-end">' +
        '<button type="button" class="tf-close" style="padding:9px 16px;font:inherit;background:none;' +
        'border:1px solid var(--border,#e6dccf);border-radius:8px;cursor:pointer">Close</button>' +
        '<button type="button" class="tf-go" style="' + btnCss + '">Next</button></div>';
      box.querySelector('.tf-close').addEventListener('click', close);
      return { msg: box.querySelector('.tf-msg'), go: box.querySelector('.tf-go') };
    }
    async function post(url, body) {
      const r = await window.fetch(url, { method: 'POST', headers: { 'Content-Type': 'application/json' },
                                          body: JSON.stringify(body) });
      const d = await r.json().catch(function () { return {}; });
      if (!r.ok) throw new Error(d.detail || ('HTTP ' + r.status));
      return d;
    }
    window.fetch('/auth/2fa').then(function (r) { return r.ok ? r.json() : {}; }).then(function (st) {
      const f = frame('Two-factor sign-in',
        '<p style="margin:0 0 10px">' + (st.enabled
          ? 'Two-factor is <b>on</b> (' + (st.recovery_left || 0) + ' recovery codes left). Setting it up again ' +
            'replaces the authenticator entry and the recovery codes.'
          : 'Unlocking admin needs a code from an authenticator app on your phone ' +
            '(Google Authenticator, Microsoft Authenticator, 1Password…).') + '</p>' +
        '<label>Your account password</label><input type="password" class="tf-pw" autocomplete="current-password" style="' + inputCss + '">' +
        (st.factor_needed ? '<label>Your current code' + (st.passkeys_here ? ' <span style="color:var(--muted,#6b5b4f)">(or leave it ' +
          'blank and use your passkey)</span>' : '') + '</label><input class="tf-cur" inputmode="numeric" ' +
          'autocomplete="one-time-code" placeholder="123456 or a recovery code" style="' + inputCss + '">' : '') +
        '<div class="tf-pk" style="border-top:1px solid var(--border,#e6dccf);margin:6px 0 0;padding:12px 0 0"></div>');
      const pw = box.querySelector('.tf-pw'); pw.focus();
      f.go.textContent = st.enabled ? 'Set up the app again' : 'Set up the app';
      // Changing a second factor needs the CURRENT one (security review 12-20):
      // the code typed above, else a passkey tap; none on a trusted device.
      async function proof() {
        if (!st.factor_needed) return {};
        const cur = box.querySelector('.tf-cur');
        const code = cur ? cur.value.trim() : '';
        if (code) { cur.value = ''; return { code: code }; }
        if (!st.passkeys_here) throw new Error('Enter your current authenticator code.');
        const ak = await loadAuthkit();
        const r = await window.fetch('/auth/passkey/challenge?purpose=factor', { method: 'POST' });
        const o = await r.json().catch(function () { return {}; });
        if (!r.ok) throw new Error(o.detail || ('HTTP ' + r.status));
        try { return { passkey: await ak.passkeyGet(o) }; } catch (e) { throw new Error(ak.passkeyErrorText(e)); }
      }
      passkeySection(box.querySelector('.tf-pk'), pw, proof);
      async function step1() {
        f.msg.textContent = '';
        try { showKey(await post('/auth/2fa/setup', Object.assign({ password: pw.value }, await proof()))); }
        catch (e) { f.msg.textContent = e.message; pw.value = ''; pw.focus(); }
      }
      f.go.addEventListener('click', step1);
      pw.addEventListener('keydown', function (e) { if (e.key === 'Enter') step1(); });
    });
    // PASSKEYS + TRUSTED DEVICES (2026-12-20). A passkey is the second factor
    // with nothing to type; the mechanism is authkit (loadAuthkit). Adding one
    // takes the account password above, plus a current code when two-factor is
    // already on (unless this device is trusted) - same rule as the app setup.
    function passkeySection(el, pw, proof) {
      function fmt(t) { return t ? new Date(typeof t === 'number' ? t * 1000 : t).toLocaleDateString() : ''; }
      function draw() {
        window.fetch('/auth/passkeys').then(function (r) { return r.ok ? r.json() : {}; }).then(function (d) {
          const keys = d.passkeys || [], devs = d.trusted_devices || [];
          const btn = 'padding:6px 12px;font:inherit;background:none;border:1px solid var(--border,#e6dccf);border-radius:8px;cursor:pointer';
          el.innerHTML = '<b>Passkeys</b> <span style="color:var(--muted,#6b5b4f);font-size:.85rem">— unlock with Face ID, ' +
            'Touch ID, Windows Hello or your phone, nothing to type</span>' +
            '<ul style="list-style:none;padding:0;margin:6px 0">' + (keys.length ? keys.map(function (k) {
              return '<li style="display:flex;gap:8px;align-items:center;padding:3px 0">' +
                '<span style="flex:1">' + escapeHtml(k.label) + ' <span style="color:var(--muted,#6b5b4f);font-size:.82rem">' +
                escapeHtml(k.this_site ? 'added ' + fmt(k.created_at) : 'for ' + k.rp_id) +
                (k.last_used_at ? ' · used ' + escapeHtml(fmt(k.last_used_at)) : '') + '</span></span>' +
                '<button type="button" data-rm="' + k.id + '" style="' + btn + '">Remove</button></li>';
            }).join('') : '<li style="color:var(--muted,#6b5b4f)">None yet.</li>') + '</ul>' +
            '<button type="button" class="tf-pkadd" style="' + btn + '"' + (d.available && window.PublicKeyCredential ? '' : ' disabled') +
            '>Add a passkey on this device</button>' +
            '<div style="margin:14px 0 0"><b>Trusted devices</b> <span style="color:var(--muted,#6b5b4f);font-size:.85rem">— ' +
            'only the password for 30 days</span></div>' +
            '<ul style="list-style:none;padding:0;margin:6px 0">' + (devs.length ? devs.map(function (v) {
              return '<li style="display:flex;gap:8px;align-items:center;padding:3px 0"><span style="flex:1">' +
                escapeHtml(v.label) + (v.this_device ? ' <b>(this one)</b>' : '') +
                ' <span style="color:var(--muted,#6b5b4f);font-size:.82rem">until ' + escapeHtml(fmt(v.expires_at)) + '</span></span>' +
                '<button type="button" data-forget="' + escapeHtml(v.device_id) + '" style="' + btn + '">Forget</button></li>';
            }).join('') : '<li style="color:var(--muted,#6b5b4f)">None.</li>') + '</ul>' +
            (devs.length > 1 ? '<button type="button" class="tf-forgetall" style="' + btn + '">Forget all</button>' : '') +
            '<div class="tf-pkmsg" style="min-height:1.2em;font-size:.85rem;margin-top:4px"></div>';
          const m = el.querySelector('.tf-pkmsg');
          const say = function (t, ok) { m.style.color = ok ? '#2f7a3a' : '#a3382b'; m.textContent = t; };
          el.querySelectorAll('[data-rm]').forEach(function (b) {
            b.addEventListener('click', function () {
              window.fetch('/auth/passkeys/' + encodeURIComponent(b.dataset.rm), { method: 'DELETE' }).then(draw);
            });
          });
          el.querySelectorAll('[data-forget]').forEach(function (b) {
            b.addEventListener('click', function () {
              window.fetch('/auth/trusted?device=' + encodeURIComponent(b.dataset.forget), { method: 'DELETE' }).then(draw);
            });
          });
          const fa = el.querySelector('.tf-forgetall');
          if (fa) fa.addEventListener('click', function () { window.fetch('/auth/trusted', { method: 'DELETE' }).then(draw); });
          el.querySelector('.tf-pkadd').addEventListener('click', async function () {
            if (!pw.value) { say('Type your account password above first.'); pw.focus(); return; }
            say('Waiting for your device…', true);
            try {
              const ak = await loadAuthkit();
              const opts = await post('/auth/passkeys/options', Object.assign({ password: pw.value }, await proof()));
              let cred;
              try { cred = await ak.passkeyCreate(opts); } catch (e) { throw new Error(ak.passkeyErrorText(e)); }
              const r = await post('/auth/passkeys', { credential: cred });
              say('Added: ' + r.label + '.', true);
              setTimeout(draw, 900);
            } catch (e) { say(e.message); }
          });
        });
      }
      draw();
    }
    function showKey(d) {
      const grouped = d.secret.replace(/(.{4})/g, '$1 ').trim();
      // QR first (2026-12-19): the SVG is drawn by our server (authkit.totp.qr_svg),
      // so the secret never goes to a QR service. The typed key stays as the
      // fallback for a phone whose camera won't cooperate, or a server without segno.
      const qr = (d.qr_svg && /^<svg[\s>]/.test(d.qr_svg)) ? d.qr_svg : '';
      const f = frame('Add it to your authenticator app',
        (qr
          ? '<p style="margin:0 0 8px">In the app tap <i>+ → Scan a QR code</i> and point the phone at this:</p>' +
            '<div style="display:flex;justify-content:center;margin:0 0 10px">' + qr + '</div>' +
            '<p style="margin:0 0 6px;font-size:.85rem;color:var(--muted,#6b5b4f)">Can\'t scan? Choose ' +
            '<i>Enter a setup key</i> instead and type this (time-based):</p>'
          : '<p style="margin:0 0 8px">In the app choose <i>Add account → Enter a setup key</i> and type this key ' +
            '(time-based). On a phone with the app installed you can tap the link instead.</p>') +
        '<div style="font:600 1.05rem ui-monospace,Consolas,monospace;letter-spacing:.04em;background:#faf6f1;' +
        'border-radius:8px;padding:10px 12px;user-select:all">' + escapeHtml(grouped) + '</div>' +
        '<p style="margin:8px 0 12px"><a href="' + escapeHtml(d.otpauth_uri) + '">Open in authenticator app</a></p>' +
        '<label>Then type the 6-digit code it shows</label>' +
        '<input class="tf-code" inputmode="numeric" autocomplete="one-time-code" style="' + inputCss + '">');
      const code = box.querySelector('.tf-code'); code.focus();
      async function step2() {
        f.msg.textContent = '';
        try { showRecovery((await post('/auth/2fa/confirm', { code: code.value })).recovery_codes); }
        catch (e) { f.msg.textContent = e.message; code.value = ''; code.focus(); }
      }
      f.go.addEventListener('click', step2);
      code.addEventListener('keydown', function (e) { if (e.key === 'Enter') step2(); });
    }
    function showRecovery(codes) {
      const f = frame('Two-factor is on — save your recovery codes',
        '<p style="margin:0 0 8px">If you lose your phone, each of these unlocks admin <b>once</b>. ' +
        'Keep them somewhere safe (a password manager). <b>They will not be shown again.</b></p>' +
        '<pre style="font:600 .98rem ui-monospace,Consolas,monospace;background:#faf6f1;border-radius:8px;' +
        'padding:10px 14px;columns:2;margin:0 0 8px;user-select:all">' + escapeHtml(codes.join('\n')) + '</pre>' +
        '<button type="button" class="tf-copy" style="padding:6px 12px;font:inherit;background:none;' +
        'border:1px solid var(--border,#e6dccf);border-radius:8px;cursor:pointer">Copy codes</button>');
      box.querySelector('.tf-copy').addEventListener('click', function () {
        try { navigator.clipboard.writeText(codes.join('\n')); f.msg.style.color = '#2f7a3a'; f.msg.textContent = 'Copied.'; }
        catch (e) { f.msg.textContent = 'Select the codes and copy them.'; }
      });
      f.go.textContent = 'Done';
      f.go.addEventListener('click', close);
    }
  }

  const BRAND = 'Best Cooks Club';   // synchronous fallback; /branding is source of truth

  function init(opts) {
    opts = opts || {};
    state.sidebar = document.querySelector(opts.sidebarSelector || '#sidebar');
    state.sidebarToggle = document.querySelector(opts.sidebarToggleSelector || '#sidebarToggle');
    if (!state.sidebar || !state.sidebarToggle) {
      console.warn('[LibraryShell] sidebar or toggle element not found; skipping wiring');
      return;
    }
    state.sidebarToggle.addEventListener('click', toggleSidebar);
    // Click anywhere outside the sidebar (and not the toggle itself)
    // closes it when open. Keeps the open-sidebar surface clean.
    document.addEventListener('click', (e) => {
      if (!state.sidebar.classList.contains('open')) return;
      if (state.sidebar.contains(e.target)) return;
      if (state.sidebarToggle.contains(e.target)) return;
      if (e.target.closest && e.target.closest('.sidebar-opener')) return;
      closeSidebar();
    });

    // The list toggle belongs WITH the list, not the page brand bar:
    // move it into the sidebar's own header (next to the list title), so
    // the header slot it vacated is free for the logo/brand. Inside the
    // sidebar it can only CLOSE the list; the floating opener reopens it.
    const listHeader = state.sidebar.querySelector('h2');
    if (listHeader && state.sidebarToggle.parentElement !== listHeader) {
      state.sidebarToggle.classList.add('in-list-header');
      listHeader.insertBefore(state.sidebarToggle, listHeader.firstChild);
    }
    if (!document.querySelector('.sidebar-opener')) {
      const opener = document.createElement('button');
      opener.type = 'button';
      opener.className = 'sidebar-opener';
      opener.setAttribute('aria-label', 'Open list');
      opener.textContent = '☰';
      opener.addEventListener('click', (e) => { e.stopPropagation(); openSidebar(); });
      document.body.appendChild(opener);
    }
    // Identity badge mounting is handled by initNav() — that's the
    // right-hand chrome and it runs AFTER it inserts the nav-spacer,
    // so the badge lands on the right (next to the ⋮ menu). Mounting
    // here in init() (which runs first on dishes/users/install) would
    // mount BEFORE the spacer exists, parking the badge on the LEFT
    // side of the header — that's the bug the user flagged
    // 2026-05-28 ("user id at top needs to be on the right on all
    // pages, not just recipes"). Idempotent so this isn't a regression
    // for the recipe form (which only calls initNav).

    // Top line is the site brand (config-driven via GET /branding), not
    // the section name (the section lives in the sidebar h2 + active nav
    // row). Universal across template children; override with
    // init({ brand: '…' }).
    applyBranding(document.querySelector('.app-header h1'), opts);

    // Sidebar visible at startup for template children (the list is the
    // landing surface). Opt out with init({ sidebarStartOpen: false }).
    if (opts.sidebarStartOpen !== false) openSidebar();
  }

  // ============================================================
  //  Cross-page nav (right-side ⋮ menu)
  // ============================================================

  // Single source of truth for the admin nav. Adding a new entity page
  // is a one-line addition here — every page that calls initNav() gets
  // the new item automatically. `page` is the identifier callers pass
  // to initNav({currentPage}) to mark this row .active.
  // `comingSoon: true` means clicking the row opens the coming-soon
  // overlay instead of navigating; promote to a real href when the
  // page actually exists.
  // Each item carries a `group`: 'user' or 'admin'. The nav renders TWO
  // hamburgers — a user burger (always shown) and an admin burger (shown
  // only when /auth/me reports an admin role). This separation is deliberate
  // groundwork for the TBOTB (corpus/back-office) vs BCC (personal tool)
  // split: the admin group is the TBOTB-side management surface, the user
  // group is the BCC-side personal cook tool. Reallocate by editing `group`.
  const NAV_ITEMS = [
    // --- user group (the personal cook tool — BCC side) ---
    { page: 'recipes',   label: 'Recipes',   href: '/forms/recipe_form_styled.html', group: 'user' },
    { page: 'menus',     label: 'Menus',     href: '/forms/menus.html', group: 'user' },
    { page: 'cookbooks', label: 'Cookbooks', comingSoon: true, group: 'user' },
    { page: 'equipment', label: 'Equipment', comingSoon: true, group: 'user' },
    { page: 'gourmet',   label: 'Gourmet',   comingSoon: true, group: 'user' },
    { page: 'install',   label: 'Bookmarklet', href: '/forms/install.html', group: 'user' },
    { page: 'paste',     label: 'Paste a link', href: '/forms/importing.html?paste=1', group: 'user' },
    { page: 'shortcut-install', label: 'iPhone Shortcut', href: '/forms/shortcut_install.html', group: 'user' },
    { page: 'privacy',   label: 'Privacy',   href: '/forms/privacy.html', group: 'user' },
    // --- admin group (corpus + system back-office — TBOTB side) ---
    // Ordered by `section`, alphabetical within one; the menu renders a small
    // header whenever `section` changes, so keep each section's rows together.
    // Labels drop the old slash prefixes where the section header now carries
    // that context (Jobs/Monitor -> Monitor under "Jobs"). `action` items run
    // JS instead of navigating (see initNav wiring); `page` ids are the
    // initNav({currentPage}) contract and never change with a relabel.
    // — Corpus: what we hold and how it's organized —
    { page: 'chapters',  label: 'Chapters',  href: '/forms/chapters.html', perm: 'manage_dishes', group: 'admin', section: 'Corpus' },
    { page: 'dishes',    label: 'Dishes',    href: '/forms/dishes_v2.html', perm: 'manage_dishes', group: 'admin', section: 'Corpus' },
    // What the corpus holds that the catalog has no record of, from BOTH sides:
    // demand-side keywords + the corpus-side weakest-link holes (dish_gap_report).
    { page: 'dish-coverage', label: 'Coverage & Holes', href: '/forms/dish_coverage.html', perm: 'admin_ui', group: 'admin', section: 'Corpus' },
    { page: 'domains',   label: 'Domains',   href: '/forms/domains.html', perm: 'edit_master', group: 'admin', section: 'Corpus' },
    // The video-platform counterpart of Domains: a creator's channel record
    // (docs/video-recipes-lane.md §5). Keyed by the platform's own id.
    { page: 'channels',  label: 'Channels',  href: '/forms/channels.html', perm: 'edit_master', group: 'admin', section: 'Corpus' },
    { page: 'acquisition', label: 'Acquisition', href: '/forms/acquisition.html', perm: 'admin_ui', group: 'admin', section: 'Corpus' },
    { page: 'training',  label: 'Labeling', href: '/forms/training.html', perm: 'admin_ui', group: 'admin', section: 'Corpus' },
    { page: 'ingredient-synonyms', label: 'Names', href: '/forms/ingredients.html', perm: 'admin_ui', group: 'admin', section: 'Corpus' },
    // The controlled list of where food comes from (country > region > town) and
    // the dish links to it: input/pipeline/places.py.
    { page: 'places',    label: 'Places',    href: '/forms/places.html', perm: 'manage_dishes', group: 'admin', section: 'Corpus' },
    // The controlled list of cooking traditions (Greek > Cretan), shared by dishes,
    // domains, recipes and authors, with cookbook details drafted from Wikipedia:
    // input/pipeline/cuisines.py.
    { page: 'cuisines',  label: 'Cuisines',  href: '/forms/cuisines.html', perm: 'manage_dishes', group: 'admin', section: 'Corpus' },
    // Standalone, reusable cookbook features between chapters ("A Taste of Crete"),
    // drafted from a cuisine, place or occasion: input/pipeline/interludes.py.
    { page: 'interludes', label: 'Interludes', href: '/forms/interludes.html', perm: 'manage_dishes', group: 'admin', section: 'Corpus' },
    { page: 'chefs',     label: 'Authors',   href: '/forms/chefs.html',  perm: 'manage_dishes', group: 'admin', section: 'Corpus' },
    // The book's dish page (one template, any dish; server-rendered at /book/<slug>),
    // staff preview until the public host serves it; it has a Member/Visitor
    // switch. input/pipeline/book_render.py + book_page.py.
    { page: 'book',      label: 'Book (preview)', href: '/book/moussaka', perm: 'manage_dishes', group: 'admin', section: 'Corpus' },
    { page: 'cook-kb',   label: 'Tips/Checks', href: '/forms/cook_kb.html', perm: 'edit_master', group: 'admin', section: 'Corpus' },
    // — Commerce: products, reviews, money links —
    { page: 'affiliates', label: 'Affiliates', href: '/forms/affiliates.html', perm: 'edit_master', group: 'admin', section: 'Commerce' },
    // The join hub of the commerce chain — every class name that dishes,
    // collections and products meet on. Merge/rename lives here.
    { page: 'classes', label: 'Classes', href: '/forms/classes.html', perm: 'edit_master', group: 'admin', section: 'Commerce' },
    // Two selection techniques, both live: /Search starts from a saved Amazon
    // search URL and screens the cohort on owner ratings; /Curated starts from
    // a class name and the expert reviews. Both end in product records.
    { page: 'curated-collections', label: 'Collections/Curated', href: '/forms/curated_collections.html', perm: 'edit_master', group: 'admin', section: 'Commerce' },
    { page: 'collections', label: 'Collections/Search', href: '/forms/product_collections.html', perm: 'edit_master', group: 'admin', section: 'Commerce' },
    { page: 'product-install', label: 'Product Grabber', href: '/forms/product_install.html', perm: 'edit_master', group: 'admin', section: 'Commerce' },
    { page: 'products',  label: 'Products', href: '/forms/products.html', perm: 'edit_master', group: 'admin', section: 'Commerce' },
    { page: 'review-install', label: 'Review Grabber', href: '/forms/review_install.html', perm: 'edit_master', group: 'admin', section: 'Commerce' },
    { page: 'reviews',   label: 'Reviews', href: '/forms/reviews.html', perm: 'edit_master', group: 'admin', section: 'Commerce' },
    { page: 'ws-taxonomy', label: 'Taxonomy', href: '/forms/ws_taxonomy.html', perm: 'admin_ui', group: 'admin', section: 'Commerce' },
    // — Jobs: the runner, three views —
    { page: 'jobs-monitor', label: 'Monitor', href: '/forms/jobs_monitor.html', perm: 'admin_ui', group: 'admin', section: 'Jobs' },
    { page: 'run-jobs',  label: 'Queued', action: 'runQueuedJobs', perm: 'admin_ui', group: 'admin', section: 'Jobs' },
    { page: 'jobs',      label: 'Scheduled', href: '/forms/jobs_admin.html', perm: 'admin_ui', group: 'admin', section: 'Jobs' },
    // — System: configuration and people —
    { page: 'messages',  label: 'Messages', href: '/forms/admin.html?model=status_messages', perm: 'admin_ui', group: 'admin', section: 'System' },
    { page: 'system',    label: 'Settings', href: '/forms/system.html', perm: 'configure_system', group: 'admin', section: 'System' },
    { page: 'users',     label: 'Users',     href: '/forms/users.html', perm: 'manage_users', group: 'admin', section: 'System' },
  ];

  // Cached one-shot role probe. Resolves to the role string ('admin',
  // 'member', …) or '' when unknown / not signed in. Shared by the admin
  // burger gate (and anything else that needs to know).
  let _authPromise = null;
  // Cache the WHOLE /auth/me payload, not just the role string. The menu now
  // filters per item on the permission list the server already returns, so
  // throwing everything but `role` away meant re-deriving server truth from a
  // hardcoded role table on the client — which is exactly how isAdminRole drifted
  // (see below).
  function fetchAuth() {
    if (_authPromise) return _authPromise;
    _authPromise = window.fetch('/auth/me')
      .then(r => r.ok ? r.json() : Promise.reject(r.status))
      .then(d => d || {})
      .catch(() => ({}));
    return _authPromise;
  }
  function fetchRole() { return fetchAuth().then(d => d.role || ''); }

  // Kept for callers outside this file. NOTE it is wrong as a staff test —
  // 'editor' and 'author' are staff and hold admin_ui, but this returns false for
  // them, so they never saw the admin burger at all. The menu no longer uses it;
  // it asks for the PERMISSION instead.
  function isAdminRole(role) { return role === 'admin' || role === 'owner'; }

  // Does the caller hold every permission a nav item declares? An item with no
  // `perm` is unrestricted. This is an AFFORDANCE, not a control: hiding a menu
  // entry protects nothing by itself — _require_perm on the endpoint is the
  // control, and the public-host gate is the perimeter. The value here is that
  // the menu stops offering actions that will 403.
  function _itemPermitted(item, perms) {
    const need = item.perm ? [item.perm] : (item.perms || []);
    if (!need.length) return true;
    const have = perms || [];
    return need.every(p => have.indexOf(p) !== -1);
  }

  function showComingSoon(label) {
    // Take-over overlay (dimmer + centered card). Backdrop click or
    // OK button dismisses. Esc also dismisses.
    const overlay = document.createElement('div');
    overlay.className = 'coming-soon-overlay';
    overlay.innerHTML =
      '<div class="coming-soon-card">' +
        '<h2>' + escapeHtml(label) + '</h2>' +
        '<p>Coming soon. This page hasn’t been built yet — it’s on the roadmap.</p>' +
        '<button type="button">OK</button>' +
      '</div>';
    const dismiss = () => {
      document.removeEventListener('keydown', onKey);
      overlay.remove();
    };
    const onKey = (e) => { if (e.key === 'Escape') dismiss(); };
    overlay.addEventListener('click', (e) => {
      // Card click stays inside; only backdrop click dismisses.
      if (e.target === overlay) dismiss();
    });
    overlay.querySelector('button').addEventListener('click', dismiss);
    document.addEventListener('keydown', onKey);
    document.body.appendChild(overlay);
  }

  // ============================================================
  //  Info popups — the ⓘ convention (2026-08-30)
  // ============================================================
  //
  // Field explanations live behind a small ⓘ dot, not in paragraphs of
  // inline prose (curator's call: "we should be doing that everywhere
  // from now on"). Markup anywhere in any page:
  //
  //   <button type="button" class="info-dot"
  //           data-info-title="Reserved winner seats"
  //           data-info="Explanation text. Plain text or simple HTML.">i</button>
  //
  // One DELEGATED listener (below) serves every dot ever added — including
  // ones rendered later into innerHTML — so pages add the markup and are
  // done. Programmatic use: LibraryShell.showInfo(title, html).
  // Component CSS injected from JS so BOTH page families (library-shell.css
  // pages and editor-shell.css pages) render the ⓘ identically — the dot was
  // unstyled on editor pages when its rules lived in library-shell.css only.
  (function injectInfoStyles() {
    if (document.getElementById('bcc-info-styles')) return;
    var glyph = "url(\"data:image/svg+xml;utf8,<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24'><path d='M11 7h2v2h-2zm0 4h2v6h-2zm1-9C6.48 2 2 6.48 2 12s4.48 10 10 10 10-4.48 10-10S17.52 2 12 2zm0 18c-4.41 0-8-3.59-8-8s3.59-8 8-8 8 3.59 8 8-3.59 8-8 8z'/></svg>\") center / contain no-repeat";
    var st = document.createElement('style');
    st.id = 'bcc-info-styles';
    st.textContent =
      '.info-dot{display:inline-block;width:16px;height:16px;border:none;padding:0;' +
      'margin-left:6px;vertical-align:middle;position:relative;top:-1px;cursor:pointer;font-size:0;line-height:0;' +
      'color:transparent;background-color:var(--muted,var(--ed-ink-soft,#8a8378));' +
      '-webkit-mask:' + glyph + ';mask:' + glyph + ';}' +
      '.info-dot:hover{background-color:var(--accent,var(--ed-accent,#9c5b34));}' +
      '.info-dot:focus-visible{outline:2px solid var(--accent,#9c5b34);outline-offset:2px;}' +
      '.info-pop-overlay{position:fixed;inset:0;z-index:1300;background:rgba(30,24,18,.45);' +
      'display:grid;place-items:center;padding:20px;}' +
      '.info-pop-card{background:var(--card,#fffdf9);color:var(--ink,#2c2620);' +
      'border:1px solid var(--line,#e2d6c3);border-radius:14px;max-width:460px;width:100%;box-sizing:border-box;max-height:calc(100dvh - 40px);overflow:auto;' +
      'padding:20px 22px;box-shadow:0 12px 40px rgba(40,30,20,.25);text-align:left;}' +
      '.info-pop-card h2{margin:0 0 8px;font-size:1.05rem;}' +
      '.info-pop-body{font-size:.9rem;line-height:1.55;}' +
      '.info-pop-body code{background:var(--accent-soft,#f4ece6);padding:1px 5px;border-radius:4px;}' +
      '.info-pop-card > button{margin-top:14px;font:inherit;font-size:.88rem;padding:7px 16px;' +
      'border-radius:8px;border:1px solid var(--line,#e2d6c3);background:var(--card,#fff);' +
      'cursor:pointer;}' +
      '.info-pop-card > button:hover{border-color:var(--accent,#9c5b34);}';
    document.head.appendChild(st);
  })();

  function showInfo(title, html) {
    const overlay = document.createElement('div');
    overlay.className = 'info-pop-overlay';
    overlay.innerHTML =
      '<div class="info-pop-card">' +
        '<h2>' + escapeHtml(title || 'About this field') + '</h2>' +
        '<div class="info-pop-body">' + (html || '') + '</div>' +
        '<button type="button">Got it</button>' +
      '</div>';
    const dismiss = () => {
      document.removeEventListener('keydown', onKey);
      overlay.remove();
    };
    const onKey = (e) => { if (e.key === 'Escape') dismiss(); };
    overlay.addEventListener('click', (e) => { if (e.target === overlay) dismiss(); });
    overlay.querySelector('button').addEventListener('click', dismiss);
    document.addEventListener('keydown', onKey);
    document.body.appendChild(overlay);
  }
  document.addEventListener('click', (e) => {
    const dot = e.target.closest && e.target.closest('.info-dot');
    if (!dot) return;
    e.preventDefault();
    e.stopPropagation();
    showInfo(dot.getAttribute('data-info-title') || dot.getAttribute('title') || '',
             dot.getAttribute('data-info') || '');
  });

  // ============================================================
  //  Queued-jobs drain (nav action)
  // ============================================================
  //
  // The server's background poll runner is disabled on purpose, so
  // enqueued jobs (dish refreshes, etc.) sit in 'queued' until something
  // dispatches them. POST /jobs/run-queued kicks off a single server-side
  // background drain and returns the ordered job-id list; we watch each
  // job's SSE stream in turn and tail its log into an overlay. Available
  // from every page via the ⋮ menu.

  // How many jobs are currently queued? Drives the count badge on the
  // "Run queued jobs" menu row. Resolves to 0 on any error (badge hides).
  function queuedJobCount() {
    return window.fetch('/jobs?status=queued&limit=100')
      .then(r => r.ok ? r.json() : [])
      .then(rows => Array.isArray(rows) ? rows.length : 0)
      .catch(() => 0);
  }

  // Draggable-window helper: grab `handle`, move `win` via pointer events
  // (works for mouse + touch). On first grab it pins `win` to fixed
  // positioning at its current spot, so it leaves the overlay's flex
  // centering and stays where you drop it. Stays on-screen.
  function _makeDraggable(win, handle) {
    if (!win || !handle) return;
    handle.style.cursor = 'move';
    handle.style.touchAction = 'none';
    handle.title = 'Drag to move';
    let sx = 0, sy = 0, ox = 0, oy = 0, dragging = false;
    handle.addEventListener('pointerdown', (e) => {
      const r = win.getBoundingClientRect();
      win.style.position = 'fixed';
      win.style.margin = '0';
      win.style.left = r.left + 'px';
      win.style.top = r.top + 'px';
      ox = r.left; oy = r.top; sx = e.clientX; sy = e.clientY; dragging = true;
      try { handle.setPointerCapture(e.pointerId); } catch (_) {}
      e.preventDefault();
    });
    handle.addEventListener('pointermove', (e) => {
      if (!dragging) return;
      let nx = ox + (e.clientX - sx), ny = oy + (e.clientY - sy);
      nx = Math.max(0, Math.min(nx, window.innerWidth - 80));   // keep a grab-edge on-screen
      ny = Math.max(0, Math.min(ny, window.innerHeight - 40));
      win.style.left = nx + 'px';
      win.style.top = ny + 'px';
    });
    const end = (e) => { dragging = false; try { handle.releasePointerCapture(e.pointerId); } catch (_) {} };
    handle.addEventListener('pointerup', end);
    handle.addEventListener('pointercancel', end);
  }

  let _jobsOverlay = null;
  function _ensureJobsOverlay() {
    if (_jobsOverlay) return _jobsOverlay;
    const overlay = document.createElement('div');
    overlay.className = 'coming-soon-overlay';  // reuse dimmer + centering
    overlay.innerHTML =
      '<div class="coming-soon-card" style="max-width:640px;width:90vw;text-align:left">' +
        '<h2 style="margin-top:0">Run queued jobs</h2>' +
        '<p class="jobs-runner-status" style="margin:0 0 8px"></p>' +
        '<pre class="jobs-runner-log" style="background:#0e0e0e;color:#cdd6cd;' +
          'font:12px/1.45 ui-monospace,Menlo,monospace;padding:10px 12px;' +
          'border-radius:8px;max-height:48vh;overflow:auto;white-space:pre-wrap;' +
          'margin:0 0 12px;display:none"></pre>' +
        '<div style="text-align:right">' +
          '<button type="button" class="jobs-runner-close">Close</button>' +
        '</div>' +
      '</div>';
    const close = () => { overlay.remove(); _jobsOverlay = null; };
    overlay.addEventListener('click', (e) => { if (e.target === overlay) close(); });
    overlay.querySelector('.jobs-runner-close').addEventListener('click', close);
    document.body.appendChild(overlay);
    _makeDraggable(overlay.querySelector('.coming-soon-card'),
                   overlay.querySelector('.coming-soon-card h2'));
    _jobsOverlay = overlay;
    return overlay;
  }

  function _setJobsStatus(text) {
    if (!_jobsOverlay) return;
    _jobsOverlay.querySelector('.jobs-runner-status').textContent = text;
  }
  function _appendJobsLog(line) {
    if (!_jobsOverlay) return;
    const pre = _jobsOverlay.querySelector('.jobs-runner-log');
    pre.style.display = 'block';
    pre.insertAdjacentHTML('beforeend', (pre.childNodes.length ? '\n' : '') + linkifyLog(line));
    pre.scrollTop = pre.scrollHeight;
  }

  // Watch one job's SSE stream to completion. Resolves with the final
  // status string ('success' | 'error' | 'cancelled').
  function _watchJob(jobId, idx, total) {
    return new Promise((resolve) => {
      const stream = new EventSource('/jobs/' + jobId + '/stream');
      stream.addEventListener('status', (e) => {
        try {
          const d = JSON.parse(e.data);
          _setJobsStatus('Job #' + jobId + ' (' + idx + '/' + total + '): ' + d.status + '…');
        } catch (_) { /* ignore */ }
      });
      stream.addEventListener('log', (e) => {
        try { _appendJobsLog(JSON.parse(e.data).line); } catch (_) { /* ignore */ }
      });
      stream.addEventListener('done', (e) => {
        let status = 'done';
        try { status = JSON.parse(e.data).status; } catch (_) { /* ignore */ }
        stream.close();
        resolve(status);
      });
      stream.addEventListener('error', () => {
        // Transient tunnel/network blip — EventSource auto-reconnects.
        // If the job already finished, the next poll yields `done`.
      });
    });
  }

  // Stream ONE already-spawned job into the jobs overlay (used by the dishes
  // Refresh button, which now spawns the job out-of-process and just watches it).
  function streamJob(jobId) {
    _ensureJobsOverlay();
    _setJobsStatus('Running job #' + jobId + '…');
    return _watchJob(jobId, 1, 1).then((status) => {
      _setJobsStatus('Job #' + jobId + ' ' + status + '.');
      _refreshJobBadges();
      return status;
    });
  }

  let _draining = false;
  function runQueuedJobs() {
    if (_draining) { _ensureJobsOverlay(); return; }
    _draining = true;
    const overlay = _ensureJobsOverlay();
    _setJobsStatus('Starting…');
    window.fetch('/jobs/run-queued', { method: 'POST' })
      .then(async (res) => {
        const data = await res.json().catch(() => ({}));
        if (res.status === 403) {
          _setJobsStatus(data.detail || 'You don’t have permission to run jobs.');
          return;
        }
        if (res.status === 409) {
          _setJobsStatus('A drain is already running' +
            (data.running && data.running.length ? ' (job #' + data.running[0] + ').' : '.'));
          return;
        }
        if (!res.ok) { _setJobsStatus('Failed to start: HTTP ' + res.status); return; }
        const ids = data.job_ids || [];
        if (!ids.length) { _setJobsStatus(data.message || 'No queued jobs.'); return; }
        let ok = 0, bad = 0;
        for (let i = 0; i < ids.length; i++) {
          const status = await _watchJob(ids[i], i + 1, ids.length);
          if (status === 'success') ok++; else bad++;
        }
        _setJobsStatus('Done — ' + ok + ' succeeded' + (bad ? ', ' + bad + ' failed' : '') + '.');
        _refreshJobBadges();  // queued count is now 0
      })
      .catch((err) => { _setJobsStatus('Error: ' + err); })
      .finally(() => { _draining = false; });
  }

  // Action registry — nav items with `action: '<key>'` dispatch here.
  const NAV_ACTIONS = {
    runQueuedJobs: runQueuedJobs,
  };

  // Update every mounted "Run queued jobs" row's count badge.
  function _refreshJobBadges() {
    const rows = document.querySelectorAll('.nav-item[data-page="run-jobs"]');
    if (!rows.length) return;
    queuedJobCount().then(n => {
      rows.forEach(row => {
        let badge = row.querySelector('.badge-count');
        if (n > 0) {
          if (!badge) {
            badge = document.createElement('span');
            badge.className = 'badge-soon badge-count';  // reuse pill styling
            row.appendChild(badge);
          }
          badge.textContent = String(n);
        } else if (badge) {
          badge.remove();
        }
      });
    });
  }

  // Build one hamburger (toggle button + dropdown menu) for a set of items.
  // Returns { toggle, menu }. Both are appended by the caller. The menu is
  // mounted on body and positioned under its own toggle on open (so two
  // burgers don't collide at the fixed right edge the CSS would give them).
  // Append the sign-out row to a burger menu.
  //
  // Styles are INLINE rather than in a stylesheet on purpose: the nav CSS is
  // fragmented across nav.css, library-shell.css, editor-shell.css and three
  // pages' own inline blocks (they define their own palettes), so a new class
  // would have to be added in six places to appear everywhere. The var()
  // fallbacks make these two elements render correctly under any of those
  // palettes without touching one of them.
  function _appendSignOut(burger, auth) {
    if (!burger || !burger.menu) return;
    if (burger.menu.querySelector('.nav-signout')) return;      // idempotent
    const sep = document.createElement('div');
    sep.style.cssText = 'border-top:1px solid var(--border,#e6dccf);margin:6px 4px';
    burger.menu.appendChild(sep);
    const u = auth.user || {};
    const uid = u.user_id;
    // The customer site (bestcooksclub.com) blocks every admin page and admin
    // unlock, so its menu offers none of them: the name is plain text, and
    // there is no unlock, lock or two-factor item.
    const adminSite = !auth.public_host;
    // WHO row: name + email in one place (was the header pill's job — the
    // pill is now a single quiet name and everything else lives here). On the
    // admin site it links to the user editor (switch user).
    const whoRow = document.createElement(adminSite ? 'a' : 'div');
    whoRow.className = adminSite ? 'nav-item' : 'nav-item nav-item-static';
    if (adminSite) {
      whoRow.href = '/forms/users.html';
      whoRow.title = 'user_id ' + uid + ' · role ' + escapeHtml(auth.role || 'member') + ' · switch user';
    }
    whoRow.innerHTML = escapeHtml((u.name || ('user ' + uid)))
      + (u.email ? '<span style="font-size:.72em;color:var(--muted,#6b5b4f);' +
         'margin-left:8px">' + escapeHtml(u.email) + '</span>' : '');
    burger.menu.appendChild(whoRow);
    // Unlock / lock admin — moved from the header pill. Master (uid 0) IS the
    // token: no lock offered, same rule as before.
    if (adminSite && uid !== 0 && auth.staff_locked) {
      const un = document.createElement('button');
      un.type = 'button';
      un.className = 'nav-item nav-unlock';
      un.textContent = 'Unlock admin';
      un.title = 'Enter the curator password to enable ' + escapeHtml(auth.actual_role || 'staff') + ' permissions';
      // One unlock, everywhere (2026-12-20): the dialog that knows about trusted
      // devices and passkeys, not a second pair of tiny boxes in the menu.
      un.addEventListener('click', function (e) {
        e.stopPropagation();
        unlockDialog({ title: 'Unlock admin', message: 'Enter the master password to turn on your ' +
                       (auth.actual_role || 'staff') + ' permissions.' })
          .then(function (r) { if (r && r.ok) window.location.reload(); });
      });
      burger.menu.appendChild(un);
    } else if (adminSite && uid !== 0 && auth.is_staff) {
      const lk = document.createElement('button');
      lk.type = 'button';
      lk.className = 'nav-item nav-lock';
      lk.textContent = 'Lock admin';
      lk.title = 'Drop staff permissions, stay signed in';
      lk.addEventListener('click', function () { clearMasterToken(); window.location.reload(); });
      burger.menu.appendChild(lk);
    }
    if (adminSite && uid && uid !== 0 && (auth.actual_role || auth.role || 'member') !== 'member') {
      const tf = document.createElement('button');
      tf.type = 'button';
      tf.className = 'nav-item nav-2fa';
      tf.textContent = 'Two-factor sign-in';
      tf.title = 'Passkeys, the authenticator app and trusted devices - what unlocking admin asks for';
      tf.addEventListener('click', function () { twoFactorDialog(); });
      burger.menu.appendChild(tf);
    }
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'nav-item nav-signout';
    btn.textContent = 'Sign out';
    btn.title = uid === 0 ? 'End the curator session' : "Clear this browser's identity";
    btn.addEventListener('click', signOut);
    burger.menu.appendChild(btn);
  }

  function _buildBurger(items, currentPage, toggleOpts) {
    const toggle = document.createElement('button');
    toggle.type = 'button';
    toggle.className = 'nav-toggle' + (toggleOpts.cls ? ' ' + toggleOpts.cls : '');
    toggle.setAttribute('aria-label', toggleOpts.ariaLabel || 'Open navigation');
    toggle.title = toggleOpts.title || '';
    toggle.innerHTML = '☰';
    if (toggleOpts.bg) toggle.style.background = toggleOpts.bg;

    const menu = document.createElement('div');
    menu.className = 'nav-menu';
    let _lastSection = null;
    menu.innerHTML = items.map(item => {
      const isActive = item.page === currentPage;
      const cls = 'nav-item' + (isActive ? ' active' : '');
      const isButton = item.comingSoon || item.action;
      const tag = isButton ? 'button' : 'a';
      const attrs = isButton
        ? `type="button" data-page="${escapeHtml(item.page)}"`
        : `href="${escapeHtml(item.href)}" data-page="${escapeHtml(item.page)}"`;
      const badge = item.comingSoon ? '<span class="badge-soon">soon</span>' : '';
      // Non-clickable section header whenever `section` changes (admin menu;
      // user items carry none, so their menu renders headerless as before).
      let head = '';
      if ((item.section || null) !== _lastSection) {
        _lastSection = item.section || null;
        if (item.section) head = `<div class="nav-section">${escapeHtml(item.section)}</div>`;
      }
      return head + `<${tag} class="${cls}" ${attrs}>${escapeHtml(item.label)}${badge}</${tag}>`;
    }).join('');
    document.body.appendChild(menu);

    function closeMenu() { menu.classList.remove('open'); }
    function openMenu() {
      // Anchor the menu under THIS toggle. position:FIXED (not the CSS
      // default absolute) so getBoundingClientRect's viewport coords land it
      // correctly — an absolute menu on a scrolled page opens near the
      // document top, off-screen ("have to scroll up to see it"). Fixed makes
      // it overlay the current viewport under the (fixed/sticky) header toggle.
      const r = toggle.getBoundingClientRect();
      const top = r.bottom + 6;
      menu.style.position = 'fixed';
      menu.style.top = top + 'px';
      menu.style.right = Math.max(8, window.innerWidth - r.right) + 'px';
      // The menu OWNS its scroll box (curator, iPhone, 2026-09-07): the admin
      // list is taller than a phone screen, and pages that inline their own
      // .nav-menu rules (recipe form, editor shell) predate the 09-01 CSS cap
      // — there the menu had no scroll container at all, so a swipe scrolled
      // the form behind it. Sizing here, from the menu's REAL top, beats any
      // stylesheet and stays correct when the toggle sits lower than the header.
      menu.style.maxHeight = Math.max(160, window.innerHeight - top - 12) + 'px';
      menu.style.overflowY = 'auto';
      menu.style.overscrollBehavior = 'contain';
      menu.style.touchAction = 'pan-y';
      menu.style.webkitOverflowScrolling = 'touch';
      menu.classList.add('open');
    }
    // iOS Safari scroll-chaining guard. overscroll-behavior alone is not
    // honoured reliably on iOS: a swipe that starts outside the menu, or one
    // that reaches the menu's end, scrolls the page underneath. While the menu
    // is open, block page touch-scrolling entirely and clamp the menu's own
    // scroll at its boundaries. Registered once; a no-op whenever closed.
    let _touchY = 0;
    document.addEventListener('touchstart', (e) => {
      if (menu.classList.contains('open') && e.touches.length) _touchY = e.touches[0].clientY;
    }, { passive: true });
    document.addEventListener('touchmove', (e) => {
      if (!menu.classList.contains('open')) return;
      if (!menu.contains(e.target)) { e.preventDefault(); return; }
      const dy = (e.touches.length ? e.touches[0].clientY : _touchY) - _touchY;
      const atTop = menu.scrollTop <= 0;
      const atBottom = menu.scrollTop + menu.clientHeight >= menu.scrollHeight - 1;
      const fits = menu.scrollHeight <= menu.clientHeight;
      if (fits || (dy > 0 && atTop) || (dy < 0 && atBottom)) e.preventDefault();
    }, { passive: false });

    toggle.addEventListener('click', (e) => {
      e.stopPropagation();
      // Close any other open burger first.
      document.querySelectorAll('.nav-menu.open').forEach(m => { if (m !== menu) m.classList.remove('open'); });
      if (menu.classList.contains('open')) { closeMenu(); return; }
      _refreshJobBadges();
      openMenu();
    });
    document.addEventListener('click', (e) => {
      if (!menu.classList.contains('open')) return;
      if (menu.contains(e.target)) return;
      if (toggle.contains(e.target)) return;
      closeMenu();
    });

    menu.querySelectorAll('.nav-item').forEach(el => {
      const page = el.getAttribute('data-page');
      const cfg = items.find(it => it.page === page);
      if (cfg && cfg.action) {
        el.addEventListener('click', (e) => { e.preventDefault(); closeMenu();
          const fn = NAV_ACTIONS[cfg.action]; if (fn) fn(); });
      } else if (cfg && cfg.comingSoon) {
        el.addEventListener('click', (e) => { e.preventDefault(); closeMenu(); showComingSoon(cfg.label); });
      } else if (page === currentPage) {
        el.addEventListener('click', (e) => { e.preventDefault(); closeMenu(); });
      }
    });

    return { toggle, menu };
  }

  let _lastNavOpts = null;
  // OPEN PROBLEMS, shown on every page (curator, 2026-11-29: "why aren't you notifying
  // me as soon as i log in"). The server answers only for staff; an empty list draws
  // nothing. A red marker sits over the middle of the header and opens a panel with the
  // problem in plain words; the panel opens BY ITSELF the first time a problem is seen
  // in a browser session. Both are fixed overlays, so no page's layout (sticky headers,
  // drawers, action bars keyed to the header's height) is disturbed. A problem stays
  // until a check clears it or a person hides it.
  function showSystemAlerts() {
    if (document.getElementById('lsAlertPill')) return;
    fetch('/alerts/open', { credentials: 'same-origin' }).then(r => r.ok ? r.json() : { alerts: [] }).then(d => {
      const alerts = (d && d.alerts) || [];
      if (!alerts.length || document.getElementById('lsAlertPill')) return;
      const RED = '#7a1f12';
      const since = (iso) => { const t = new Date(iso); return isNaN(t) ? '' : t.toLocaleString([], { day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit' }); };
      const short = (s) => { const h = String(s || '').split(/[:.]/)[0].trim(); return h.length > 26 ? h.slice(0, 25) + '…' : h; };
      const pill = document.createElement('button');
      pill.id = 'lsAlertPill'; pill.type = 'button';
      pill.setAttribute('aria-expanded', 'false'); pill.setAttribute('aria-controls', 'lsAlertBar');
      pill.style.cssText = 'position:fixed;top:8px;left:50%;transform:translateX(-50%);z-index:10001;min-height:40px;max-width:70vw;'
        + 'padding:0 16px;border:2px solid #fff;border-radius:999px;background:' + RED + ';color:#fff;'
        + 'font:600 15px/1.2 system-ui,sans-serif;cursor:pointer;box-shadow:0 2px 10px rgba(0,0,0,.35);white-space:nowrap;overflow:hidden;text-overflow:ellipsis';
      const bar = document.createElement('div');
      bar.id = 'lsAlertBar';
      bar.setAttribute('role', 'alert');
      bar.style.cssText = 'position:fixed;top:56px;left:50%;transform:translateX(-50%);z-index:10000;width:min(720px,calc(100vw - 16px));'
        + 'max-height:calc(100vh - 72px);overflow:auto;border-radius:16px;background:' + RED + ';color:#fff;'
        + 'font:600 15px/1.45 system-ui,sans-serif;box-shadow:0 8px 30px rgba(0,0,0,.4)';
      const BTN = 'min-height:40px;padding:0 14px;border-radius:10px;font:inherit;cursor:pointer;';
      bar.innerHTML = alerts.map(a =>
        '<div data-key="' + escapeHtml(a.key) + '" data-title="' + escapeHtml(a.title) + '" style="display:flex;gap:10px;align-items:center;flex-wrap:wrap;padding:14px 16px;border-top:1px solid rgba(255,255,255,.25)'
        + (a.level === 'warning' ? ';background:#8a5a00' : '') + '">'
        + '<span style="flex:1 1 100%;min-width:0;overflow-wrap:anywhere">' + escapeHtml(a.title)
        + ' <span style="font-weight:400;opacity:.85">Since ' + escapeHtml(since(a.raised_at))
        + (a.seen_count > 1 ? ', found again ' + (a.seen_count - 1) + ' time' + (a.seen_count > 2 ? 's' : '') : '') + '.</span></span>'
        + (a.body ? '<button type="button" class="ls-alert-more" style="' + BTN + 'border:1px solid #fff;background:transparent;color:#fff">Details</button>' : '')
        + '<button type="button" class="ls-alert-close" style="' + BTN + 'border:1px solid #fff;background:#fff;color:' + RED + '">Close</button>'
        + '<button type="button" class="ls-alert-hide" title="Stop showing this problem until it changes" style="' + BTN + 'border:1px solid rgba(255,255,255,.6);background:transparent;color:#fff;font-weight:400;margin-left:auto">Stop showing</button>'
        + (a.body ? '<pre hidden style="flex:1 1 100%;margin:0;padding:12px;border-radius:10px;background:rgba(0,0,0,.25);font:13px/1.5 ui-monospace,Consolas,monospace;white-space:pre-wrap;overflow-wrap:anywhere;max-height:45vh;overflow:auto">' + escapeHtml(a.body) + '</pre>' : '')
        + '</div>').join('');
      const label = () => { const rows = bar.querySelectorAll('[data-key]');
        pill.textContent = rows.length === 1 ? short(rows[0].dataset.title) : rows.length + ' problems need a look'; };
      const open = (yes) => { bar.hidden = !yes; pill.setAttribute('aria-expanded', yes ? 'true' : 'false'); };
      document.body.appendChild(pill); document.body.appendChild(bar);
      label();
      // Open by itself once per browser session for each wording of a problem.
      const seenKey = 'lsAlertSeen:' + alerts.map(a => a.key + '|' + a.title).join('~');
      let seen = false;
      try { seen = sessionStorage.getItem(seenKey) === '1'; sessionStorage.setItem(seenKey, '1'); } catch (_) {}
      open(!seen);
      pill.addEventListener('click', () => open(bar.hidden));
      bar.addEventListener('click', (e) => {
        const row = e.target.closest('[data-key]');
        if (!row) return;
        if (e.target.closest('.ls-alert-more')) { const pre = row.querySelector('pre'); pre.hidden = !pre.hidden; return; }
        if (e.target.closest('.ls-alert-close')) { open(false); return; }
        const hide = e.target.closest('.ls-alert-hide');
        if (!hide) return;
        // Armed two-click: a failed backup should not vanish on a stray tap.
        if (hide.dataset.armed !== '1') { hide.dataset.armed = '1'; hide.textContent = 'Stop showing it?';
          setTimeout(() => { if (hide.isConnected) { hide.dataset.armed = ''; hide.textContent = 'Stop showing'; } }, 3000); return; }
        hide.disabled = true;
        fetch('/alerts/' + encodeURIComponent(row.dataset.key) + '/dismiss', { method: 'POST', credentials: 'same-origin' })
          .then(r => { if (r.ok) { row.remove(); if (!bar.querySelector('[data-key]')) { bar.remove(); pill.remove(); } else label(); }
                       else { hide.disabled = false; hide.textContent = 'Not hidden'; } })
          .catch(() => { hide.disabled = false; });
      });
    }).catch(() => {});
  }

  function initNav(opts) {
    opts = opts || {};
    _lastNavOpts = opts;
    showSystemAlerts();
    const currentPage = opts.currentPage || '';
    const allItems = opts.items || NAV_ITEMS;
    const userItems = allItems.filter(it => (it.group || 'admin') === 'user');
    const adminItems = allItems.filter(it => it.group === 'admin');

    const headerInner = document.querySelector('.app-header .header-inner');

    // User burger — always present (accent color, the default look).
    const userBurger = _buildBurger(userItems, currentPage, {
      ariaLabel: 'Open menu', title: 'Menu', cls: 'nav-toggle--user',
    });
    // Admin burger — hidden until the role probe confirms admin. Styled as a
    // distinct SOFT-CLAY chip (.nav-toggle--admin in each shell's CSS) so the two
    // burgers read as different surfaces while staying in the warm palette — no
    // more hardcoded dark "system" fill (which read as garish on the light pages).
    const adminBurger = _buildBurger(adminItems, currentPage, {
      ariaLabel: 'Open admin menu', title: 'Admin', cls: 'nav-toggle--admin',
    });
    adminBurger.toggle.style.display = 'none';

    // If the CURRENT page is an admin page, reveal the admin burger
    // immediately (you're already on it) so it never flickers/vanishes.
    const onAdminPage = adminItems.some(it => it.page === currentPage);

    // Per-item permission filtering. Menus are built synchronously so first
    // paint isn't blocked on /auth/me; when it resolves we remove the entries
    // this caller cannot use. Previously the whole admin burger was shown or
    // hidden on a hardcoded role check, so an 'editor' saw Users and System and
    // got a 403 on click, while an 'author' saw no admin burger at all despite
    // holding edit_master.
    fetchAuth().then(auth => {
      const perms = auth.permissions || [];
      let adminVisible = 0;
      [[userBurger, userItems], [adminBurger, adminItems]].forEach(pair => {
        const burger = pair[0], items = pair[1];
        items.forEach(it => {
          if (_itemPermitted(it, perms)) {
            if (burger === adminBurger) adminVisible++;
            return;
          }
          const node = burger.menu && burger.menu.querySelector('[data-page="' + it.page + '"]');
          if (node) node.remove();
        });
      });
      // Show the admin burger when something is actually in it — not on a role
      // name. An empty menu is worse than no menu.
      if (adminVisible > 0 || onAdminPage) adminBurger.toggle.style.display = '';

      // Sign out goes in BOTH burgers, not only the header identity badge.
      // initIdentityBadge() is called only on pages that have a library-shell
      // header, and ten pages do not — including both home pages — so those
      // offered no way out at all. The account you need to leave is precisely the
      // one whose menu you are stuck inside, so it has to be reachable from
      // whichever burger that account can open.
      //
      // It names WHO you are signing out of. Two accounts here are both called
      // "John Landry", and a page that shows the display name alone cannot tell
      // them apart — which is how a wrong-account problem reads as a broken page.
      if (auth && auth.user) {
        [userBurger, adminBurger].forEach(b => _appendSignOut(b, auth));
      }
    });

    if (headerInner) {
      if (!headerInner.querySelector('.nav-spacer')) {
        const spacer = document.createElement('div');
        spacer.className = 'nav-spacer';
        headerInner.appendChild(spacer);
      }
      // Brand the header here, not only in the sidebar init(). That call sits
      // inside the sidebar setup, so it ran only on pages that HAVE a sidebar —
      // every page adopting the shared header without one (both homes, the three
      // install pages, cook_kb, ingredients, jobs_*, system) got an empty brand
      // bar with a burger floating in it. initNav owns the header chrome, so the
      // brand belongs here. applyBranding is idempotent, so sidebar pages that
      // reach both calls are unaffected.
      applyBranding(headerInner.querySelector('h1'), opts);
      initIdentityBadge();
      // Admin burger sits left of the user burger (back-office tucked inside,
      // personal tool outermost/rightmost).
      headerInner.appendChild(adminBurger.toggle);
      headerInner.appendChild(userBurger.toggle);
    } else {
      // No library-shell header — mount both as fixed top-right buttons.
      //
      // Align to the CONTENT COLUMN, not the viewport edge. Pinning to
      // right:16px stranded the burger far outside the page on a wide screen,
      // on every page using this fallback — and their columns run from 560px
      // (install) to 1200px (jobs monitor), so no single constant works.
      // Measuring .wrap adapts to each without per-page configuration, and
      // falls back to the viewport edge where there is no such column.
      userBurger.toggle.style.cssText += ';position:fixed;top:14px;z-index:101;';
      adminBurger.toggle.style.cssText += ';position:fixed;top:14px;z-index:101;';
      document.body.appendChild(userBurger.toggle);
      document.body.appendChild(adminBurger.toggle);

      const placeBurgers = () => {
        const col = document.querySelector('.wrap, .container, main');
        let right = 16;
        if (col) {
          const r = col.getBoundingClientRect();
          // Sit just inside the column's right edge, but never off-screen on a
          // narrow viewport where the column already spans the full width.
          right = Math.min(Math.max(16, window.innerWidth - r.right + 10),
                           window.innerWidth - 52);
        }
        userBurger.toggle.style.right = right + 'px';
        adminBurger.toggle.style.right = (right + 44) + 'px';
      };
      placeBurgers();
      window.addEventListener('resize', placeBurgers);
      // The column can be laid out after this runs (late CSS, web fonts), so
      // re-measure once the frame settles rather than trusting first paint.
      requestAnimationFrame(placeBurgers);
      window.addEventListener('load', placeBurgers);
    }

    _refreshJobBadges();  // initial queued count on page load
  }

  // ============================================================
  //  Master/detail editor nav controller (a/c/d/v editors)
  // ============================================================
  //
  // The MECHANICAL nav for editor-shell.css pages: dock/overlay list,
  // back-convention control, scrim, mobile drawer, listMode + shellWidth.
  // It is deliberately NOT a data-driven renderer — each editor page is a
  // cloned, hand-written template that supplies its own list/detail render
  // (see memory/project_admin_editor_nav.md + feedback_editor_template_not_runtime).
  //
  // Drives body classes consumed by editor-shell.css:
  //   .ed-mode-overlay  .ed-list-collapsed  .ed-drawer-open
  //
  // Usage:
  //   const nav = LibraryShell.initEditorNav({
  //     backButton: '#edBack', scrim: '#edScrim',
  //     listLabel: 'Chapters', listMode: 'docked', shellWidth: 1200,
  //   });
  //   // after the page selects a list row:  nav.afterSelect();
  // Returns { toggle, afterSelect, setMode, open, close, isOverlay }.
  const _EDNAV_ICONS = {
    back: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="15 18 9 12 15 6"></polyline></svg>',
    collapse: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="11 17 6 12 11 7"></polyline><polyline points="18 17 13 12 18 7"></polyline></svg>',
    close: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><line x1="18" y1="6" x2="6" y2="18"></line><line x1="6" y1="6" x2="18" y2="18"></line></svg>',
  };
  function initEditorNav(opts) {
    opts = opts || {};
    const backBtn = document.querySelector(opts.backButton || '#edBack');
    const scrim = document.querySelector(opts.scrim || '#edScrim');
    const label = opts.listLabel || 'List';
    if (opts.shellWidth != null) {
      const w = (typeof opts.shellWidth === 'number') ? opts.shellWidth + 'px' : opts.shellWidth;
      document.documentElement.style.setProperty('--ed-shell-w', w);
    }
    const mq = window.matchMedia('(max-width: 1024px)');   // match editor-shell.css breakpoint
    const ctl = {
      mode: opts.listMode === 'overlay' ? 'overlay' : 'docked',
      open: true,
      isMobile() { return mq.matches; },
      isOverlay() { return this.mode === 'overlay' || this.isMobile(); },
      render() {
        if (!backBtn) return;
        if (this.isOverlay() && this.open) { backBtn.innerHTML = _EDNAV_ICONS.close; backBtn.title = 'Close ' + label; }
        else if (!this.open) { backBtn.innerHTML = _EDNAV_ICONS.back + '<span>' + escapeHtml(label) + '</span>'; backBtn.title = 'Show ' + label; }
        else { backBtn.innerHTML = _EDNAV_ICONS.collapse; backBtn.title = 'Hide ' + label; }
      },
      apply() {
        const b = document.body;
        b.classList.toggle('ed-mode-overlay', this.mode === 'overlay' && !this.isMobile());
        if (this.isOverlay()) { b.classList.toggle('ed-drawer-open', this.open); b.classList.remove('ed-list-collapsed'); }
        else { b.classList.toggle('ed-list-collapsed', !this.open); b.classList.remove('ed-drawer-open'); }
        this.render();
      },
      toggle() { this.open = !this.open; this.apply(); },
      open_() { this.open = true; this.apply(); },
      close() { this.open = false; this.apply(); },
      afterSelect() { if (this.isOverlay()) { this.open = false; this.apply(); } },
      setMode(m) { this.mode = (m === 'overlay') ? 'overlay' : 'docked'; this.open = !this.isOverlay(); this.apply(); },
    };
    if (backBtn) backBtn.addEventListener('click', () => ctl.toggle());
    if (scrim) scrim.addEventListener('click', () => ctl.close());
    // Reset the default open state when crossing the mobile breakpoint.
    (mq.addEventListener ? mq.addEventListener.bind(mq, 'change') : mq.addListener.bind(mq))(
      () => { ctl.open = !ctl.isOverlay(); ctl.apply(); }
    );
    // Open the list on load: two-pane on desktop, drawer OPEN on mobile/overlay
    // (land on the list, drill into a detail) rather than dropping into a
    // detail with the list hidden.
    ctl.open = true;
    ctl.apply();
    return ctl;
  }

  // ---- Shared URL-field control (memory/feedback_url_field_control) ------------------
  // Every URL field renders with two icon affordances: click-to-open (↗) + copy (⧉).
  // Two modes: display (read-only text + open link + copy) and input (buttons that read a
  // linked <input>'s LIVE value). Self-wires one delegated click handler + minimal CSS.
  let _urlWired = false;
  function _ensureUrlCtl() {
    if (_urlWired) return;
    _urlWired = true;
    const st = document.createElement('style');
    st.textContent =
      // The icons sit INSIDE the input, overlaid on its right edge, rather than
      // beside it. Beside-the-input was two 24px buttons in a flex row that
      // carried `flex-wrap:wrap` — so on a narrow screen they wrapped onto
      // separate lines and stacked vertically instead of staying horizontal.
      // Absolutely positioning them inside removes the wrap failure entirely
      // (there is no row left to wrap) and stops the icons stealing width from
      // the field on a phone.
      '.ls-url-wrap{position:relative;display:block;width:100%}' +
      '.ls-url-wrap>input{width:100%;padding-right:104px}' +
      // nowrap is the fix for the stacking. flex:0 0 auto keeps the group from
      // being squeezed when it is used inline (the read-only display variant).
      '.ls-url-ctl{display:inline-flex;align-items:center;gap:3px;flex-wrap:nowrap;flex:0 0 auto}' +
      '.ls-url-ctl.inside{position:absolute;right:5px;top:50%;transform:translateY(-50%)}' +
      // The read-only variant still wraps: it renders the URL as text and a long
      // one has to break somewhere.
      '.ls-url-ctl.display{flex-wrap:wrap}' +
      '.ls-url-text{font-family:ui-monospace,monospace;font-size:.82rem;word-break:break-all}' +
      '.ls-url-btn{display:inline-flex;align-items:center;justify-content:center;min-width:30px;' +
      'height:30px;padding:0 6px;border:1px solid var(--line,#ccc);border-radius:6px;' +
      'background:var(--card,#fff);cursor:pointer;font-size:.95rem;line-height:1;' +
      'text-decoration:none;color:inherit}' +
      '.ls-url-btn:hover{background:var(--accent-soft,#f0e8e0)}' +
      '.ls-url-btn.disabled{opacity:.4;cursor:default;pointer-events:none}' +
      '.ls-url-clear{color:var(--danger,#c0392b)}' +
      // Full-URL reveal. The native `title` tooltip is kept (free, and it is
      // what a power user reaches for) but it cannot be the answer on its own:
      // it needs about a second of stationary hover, and it does not exist on
      // touch — which is where this started. So an overflowing URL also gets a
      // real popover on hover OR focus, which a tap satisfies.
      // Absolutely positioned so revealing it never reflows the form.
      '.ls-url-full{display:none;position:absolute;z-index:5;left:0;right:0;top:calc(100% + 4px);' +
      'padding:7px 9px;border:1px solid var(--line,#ccc);border-radius:7px;background:var(--card,#fff);' +
      'font-family:ui-monospace,monospace;font-size:.76rem;line-height:1.45;word-break:break-all;' +
      'color:var(--ink,#2a211b);box-shadow:0 8px 22px rgba(60,40,20,.14)}' +
      // Flip ABOVE the field when there is no room below. On a phone, tapping
      // the input opens the keyboard, which covers the bottom of the viewport —
      // so a popover anchored below is exactly where it cannot be read, on the
      // device this was reported from.
      '.ls-url-full.above{top:auto;bottom:calc(100% + 4px)}' +
      '.ls-url-wrap.is-overflow:hover .ls-url-full,' +
      '.ls-url-wrap.is-overflow:focus-within .ls-url-full{display:block}' +
      // Phone: bigger hit areas, and the input grows to hold them.
      '@media(max-width:640px){' +
      '.ls-url-btn{min-width:36px;height:36px;font-size:1.05rem}' +
      '.ls-url-wrap>input{padding-right:122px;min-height:44px}}';
    document.head.appendChild(st);
    document.addEventListener('click', function (e) {
      const c = e.target.closest && e.target.closest('.ls-url-copy');
      if (c) {
        e.preventDefault();
        const v = c.dataset.inputId ? ((document.getElementById(c.dataset.inputId) || {}).value || '') : (c.dataset.url || '');
        if (!v) { flash('No URL to copy', true); return; }
        (navigator.clipboard ? navigator.clipboard.writeText(v) : Promise.reject())
          .then(() => flash('URL copied')).catch(() => flash('Copy failed', true));
        return;
      }
      const o = e.target.closest && e.target.closest('.ls-url-open');
      if (o) {
        e.preventDefault();
        const v = (document.getElementById(o.dataset.inputId) || {}).value || '';
        if (/^https?:\/\//i.test(v)) window.open(v, '_blank', 'noopener');
        else flash('Not a valid link', true);
        return;
      }
      // Clear the field. Dispatches `input` so the page's dirty-tracking sees
      // it — every editor here enables Save off an input event, so clearing
      // without one would leave a field that looks empty and saves as-is.
      const x = e.target.closest && e.target.closest('.ls-url-clear');
      if (x) {
        e.preventDefault();
        const el = document.getElementById(x.dataset.inputId);
        if (!el) return;
        if (!el.value) { flash('Already empty'); return; }
        el.value = '';
        el.removeAttribute('title');
        const w = el.parentElement && el.parentElement.querySelector('.ls-url-full');
        if (w) w.remove();
        if (el.parentElement) el.parentElement.classList.remove('is-overflow');
        el.dispatchEvent(new Event('input', { bubbles: true }));
        el.dispatchEvent(new Event('change', { bubbles: true }));
        el.focus();
      }
    });
    // Keep the tooltip + reveal in step with what is actually in the field —
    // otherwise a pasted or edited URL keeps showing the value it replaced,
    // which is worse than showing nothing.
    function _syncUrlReveal(el) {
      const wrap = el && el.parentElement;
      if (!wrap || !wrap.classList || !wrap.classList.contains('ls-url-wrap')) return;
      const v = el.value || '';
      if (v) el.title = v; else el.removeAttribute('title');
      let full = wrap.querySelector('.ls-url-full');
      // Overflow is measured, not guessed: scrollWidth exceeds the visible box
      // only when the value really is clipped, so a short URL never sprouts a
      // popover it does not need.
      const clipped = !!v && el.scrollWidth > el.clientWidth + 2;
      if (clipped) {
        if (!full) {
          full = document.createElement('div');
          full.className = 'ls-url-full';
          wrap.appendChild(full);
        }
        full.textContent = v;
        // Decide the side from the space actually available. Measuring the
        // popover needs it laid out, so make it briefly measurable rather than
        // guessing a height — a long URL wraps to several lines and a fixed
        // guess would flip the wrong way on exactly the URLs that need it.
        full.classList.remove('above');
        const prevDisplay = full.style.display;
        full.style.visibility = 'hidden';
        full.style.display = 'block';
        const box = el.getBoundingClientRect();
        const need = full.getBoundingClientRect().height + 8;
        full.style.display = prevDisplay;
        full.style.visibility = '';
        const roomBelow = (window.innerHeight || 0) - box.bottom;
        // Flip only when below genuinely does not fit AND above does — never
        // trade a bad position for a worse one.
        if (roomBelow < need && box.top > need) full.classList.add('above');
      } else if (full) {
        full.remove();
      }
      wrap.classList.toggle('is-overflow', clipped);
    }
    document.addEventListener('input', function (e) { _syncUrlReveal(e.target); }, true);
    // Measured lazily, at the moment of hover/focus: the field's width is only
    // reliable once it is laid out, and it changes with the viewport.
    document.addEventListener('mouseover', function (e) {
      const w = e.target && e.target.closest && e.target.closest('.ls-url-wrap');
      if (w) _syncUrlReveal(w.querySelector('input'));
    });
    document.addEventListener('focusin', function (e) {
      const w = e.target && e.target.closest && e.target.closest('.ls-url-wrap');
      if (w) _syncUrlReveal(w.querySelector('input'));
    });
  }
  function urlControl(url, opts) {
    opts = opts || {};
    _ensureUrlCtl();
    const u = (url || '').trim(), safe = escapeHtml(u);
    if (opts.inputId) {
      const id = escapeHtml(opts.inputId);
      return '<span class="ls-url-ctl inside">' +
        '<button type="button" class="ls-url-btn ls-url-open" data-input-id="' + id + '" title="Open in new tab" aria-label="Open link">↗</button>' +
        '<button type="button" class="ls-url-btn ls-url-copy" data-input-id="' + id + '" title="Copy URL" aria-label="Copy URL">⧉</button>' +
        '<button type="button" class="ls-url-btn ls-url-clear" data-input-id="' + id + '" title="Clear this URL" aria-label="Clear URL">✕</button></span>';
    }
    const openable = /^https?:\/\//i.test(u);
    const open = openable
      ? '<a class="ls-url-btn" href="' + safe + '" target="_blank" rel="noopener noreferrer" title="Open in new tab" aria-label="Open link">↗</a>'
      : '<span class="ls-url-btn disabled" title="Not a link">↗</span>';
    const copy = u ? '<button type="button" class="ls-url-btn ls-url-copy" data-url="' + safe + '" title="Copy URL" aria-label="Copy URL">⧉</button>' : '';
    const text = (opts.display === false) ? '' : '<span class="ls-url-text">' + (safe || '— none —') + '</span>';
    return '<span class="ls-url-ctl display">' + text + (u ? open + copy : '') + '</span>';
  }

  // Editable URL FIELD (memory/feedback_url_field_control): a labeled <input type=url>
  // with the shared open/copy icons. Uses urlControl's inputId mode, so the ↗/⧉ act on the
  // input's LIVE value via the ONE global delegated handler _ensureUrlCtl wires — no
  // per-form click wiring. One call renders the whole `.ed-field`; the input keeps `id`, so
  // existing save reads (`$('#id').value`) are unchanged. opts: {full, ph}. `label` is
  // inserted as-is (callers may pass small inline markup, matching prior behavior).
  function urlField(id, label, value, opts) {
    opts = opts || {};
    const v = value == null ? '' : String(value);
    const full = opts.full ? ' full' : '';
    const ph = opts.ph ? (opts.ph.endsWith('…') ? opts.ph : 'ex: ' + opts.ph) : '';
    // title = the full URL, so hovering reveals what the field is too narrow to
    // show. The icons occupy ~104px of the input, so a long URL is truncated
    // more than it used to be; the tooltip is what makes it readable without
    // clicking into the field and scrolling.
    return '<div class="ed-field' + full + '"><label for="' + id + '">' + (label == null ? '' : label) + '</label>' +
      '<div class="ls-url-wrap">' +
        '<input id="' + id + '" type="url" value="' + escapeHtml(v) + '" placeholder="' + escapeHtml(ph) + '"' +
          (v ? ' title="' + escapeHtml(v) + '"' : '') + '>' +
        urlControl(v, { inputId: id }) +
      '</div></div>';
  }

  // ---------------------------------------------------------------------------
  // FIELD KIT (curator 2026-12-20; canvas "Field controls and dish sidebar",
  // memory/feedback_field_sizes). ONE dressing for every text box and text area:
  // the agreed size and type, and the icons inside the right edge in a fixed
  // order - launch · copy · clear - hidden while the field is empty.
  //   Mouse:  44 px field, 16 px text, 20 px icons in 36 px buttons.
  //   Finger: 48 px field, 16 px text, 24 px icons in 44 px buttons
  //           (pointer: coarse = phone or tablet, whatever the width).
  // Launch is decided per field: data-launch="url|search|mail|<name>" wins; else
  // type=url (or a value that is a web link) opens it, type=email writes a mail,
  // type=search runs the search. A <name> calls LibraryShell.fieldLaunchers[name]
  // (value, input) - e.g. "dish" opens that dish. Copy: every field with text
  // except search boxes and numbers. Clear: every editable field; it deletes
  // through the browser's editing so Ctrl+Z brings the text back, and it fires
  // input/change like typing (so a form's Save lights up).
  // data-kit="off" on a field leaves it alone; data-copy="off" drops copy (a short field). Icons act on the LIVE value.
  // ---------------------------------------------------------------------------
  const fieldLaunchers = {
    // A record name's arrow opens that record's own editor, in this tab (inside
    // BCC). A page may replace one (the dish editor opens a dish in place).
    dish:    function (v) { window.location.assign('/forms/dishes_v2.html?dish=' + encodeURIComponent(v)); },
    domain:  function (v, el) { window.location.assign('/forms/domains.html?domain=' + encodeURIComponent((el && el.dataset.domain) || v)); },
    channel: function (v, el) { window.location.assign('/forms/channels.html#' + encodeURIComponent((el && el.dataset.channel) || v)); },
  };
  const _FK_SVG = {
    url:    '<path d="M14 4h6v6M20 4l-9 9M18 14v5a1 1 0 0 1-1 1H5a1 1 0 0 1-1-1V7a1 1 0 0 1 1-1h5"/>',
    search: '<circle cx="11" cy="11" r="7"/><path d="M20 20l-4-4"/>',
    mail:   '<rect x="3" y="5" width="18" height="14" rx="2"/><path d="M3 7l9 6 9-6"/>',
    record: '<path d="M5 12h14M13 6l6 6-6 6"/>',
    copy:   '<rect x="9" y="9" width="11" height="11" rx="2"/><path d="M5 15V5a1 1 0 0 1 1-1h10"/>',
    clear:  '<path d="M6 6l12 12M18 6L6 18"/>',
  };
  let _fkWired = false;
  function _fkEnsure() {
    if (_fkWired) return;
    _fkWired = true;
    const st = document.createElement('style');
    st.id = 'ls-fk-css';
    st.textContent =
      '.ls-fk{position:relative;display:block;min-width:0}' +
      'span.ls-fk>input,span.ls-fk>textarea{box-sizing:border-box;width:100%;font-family:var(--font-body,Georgia,serif);font-size:16px;' +
        'color:var(--ink,#2a211b);background:#fff;border:1px solid var(--line,#e2d6c8);border-radius:10px;' +
        'padding-left:14px;padding-right:calc(var(--fk-n,0) * 36px + 10px)}' +
      'span.ls-fk>input{height:44px;padding-top:0;padding-bottom:0}' +
      // the kit's clear replaces the browser's own search ✕
      'span.ls-fk>input::-webkit-search-cancel-button{-webkit-appearance:none;appearance:none}' +
      'span.ls-fk>textarea{min-height:44px;max-height:50vh;overflow-y:auto;padding-top:10px;padding-bottom:10px;line-height:1.45}' +
      'span.ls-fk>input:focus,span.ls-fk>textarea:focus{outline:0;border-color:var(--accent,#9b4a22);box-shadow:0 0 0 3px var(--accent-soft,#ead3c6)}' +
      '.ls-fk-ic{position:absolute;right:4px;top:4px;display:flex}' +
      '.ls-fk-b{width:36px;height:36px;padding:0;border:0;border-radius:8px;background:transparent;color:var(--muted,#74695f);' +
        'display:inline-flex;align-items:center;justify-content:center;cursor:pointer}' +
      '.ls-fk-b svg{width:20px;height:20px;fill:none;stroke:currentColor;stroke-width:1.9;stroke-linecap:round;stroke-linejoin:round}' +
      '.ls-fk-b:hover,.ls-fk-b:focus-visible{background:var(--accent-soft,#ead3c6);color:var(--accent-dark,#7a3a1a);outline:0}' +
      '.ls-fk-b.clear:hover,.ls-fk-b.clear:focus-visible{background:var(--danger-soft,#fdf2f2);color:var(--danger,#c0392b)}' +
      '.ls-fk-b.launch.search{color:var(--accent,#9b4a22)}' +
      // hidden while empty: everything but a search box's own search button
      '.ls-fk:not(.has-v) .ls-fk-b:not(.search){display:none}' +
      'span.ls-fk:not(.has-v)>input,span.ls-fk:not(.has-v)>textarea{padding-right:calc(var(--fk-e,0) * 36px + 10px)}' +
      '@media (pointer:coarse){' +
        'span.ls-fk>input{height:48px}span.ls-fk>textarea{min-height:48px;padding-top:12px;padding-bottom:12px}' +
        'span.ls-fk>input,span.ls-fk>textarea{padding-right:calc(var(--fk-n,0) * 44px + 8px)}' +
        'span.ls-fk:not(.has-v)>input,span.ls-fk:not(.has-v)>textarea{padding-right:calc(var(--fk-e,0) * 44px + 8px)}' +
        '.ls-fk-ic{right:2px;top:2px}.ls-fk-b{width:44px;height:44px}.ls-fk-b svg{width:24px;height:24px}}';
    document.head.appendChild(st);
    // one delegated handler for every kit on the page
    document.addEventListener('click', function (e) {
      const b = e.target.closest && e.target.closest('.ls-fk-b');
      if (!b) return;
      const wrap = b.closest('.ls-fk'), el = wrap && wrap.firstElementChild;
      if (!el) return;
      e.preventDefault();
      const v = (el.value || '').trim();
      if (b.classList.contains('clear')) {
        el.focus();
        el.select();
        // execCommand keeps the edit on the undo stack (Ctrl+Z) and fires input
        if (!document.execCommand('delete')) { el.value = ''; el.dispatchEvent(new Event('input', { bubbles: true })); }
        el.dispatchEvent(new Event('change', { bubbles: true }));
        _fkSync(wrap);
        return;
      }
      if (b.classList.contains('copy')) {
        if (!v) return;
        (navigator.clipboard ? navigator.clipboard.writeText(el.value) : Promise.reject())
          .then(function () { flash('Copied'); }, function () { el.select(); document.execCommand('copy'); flash('Copied'); });
        return;
      }
      const kind = b.dataset.kind;
      if (kind === 'search') {
        el.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true }));
        el.dispatchEvent(new Event('search', { bubbles: true }));
        el.focus();
        return;
      }
      if (!v) return;
      if (kind === 'url') window.open(/^https?:\/\//i.test(v) ? v : 'https://' + v, '_blank', 'noopener');
      else if (kind === 'mail') window.location.href = 'mailto:' + encodeURIComponent(v);
      else if (fieldLaunchers[kind]) fieldLaunchers[kind](v, el);
    });
    document.addEventListener('input', function (e) {
      const w = e.target && e.target.parentElement;
      if (w && w.classList && w.classList.contains('ls-fk')) _fkSync(w);
    }, true);
    // a value set by script fires no event: re-check now and then (cheap)
    setInterval(function () { document.querySelectorAll('.ls-fk').forEach(_fkSync); }, 800);
  }
  function _fkSync(wrap) {
    const el = wrap.firstElementChild;
    wrap.classList.toggle('has-v', !!(el && el.value && el.value.trim()));
  }
  function _fkKind(el) {
    const d = el.dataset.launch;
    if (d) return d === 'none' ? '' : d;
    const t = (el.getAttribute('type') || '').toLowerCase();
    if (t === 'search') return 'search';
    if (t === 'email') return 'mail';
    if (t === 'url' || /^https?:\/\//i.test((el.value || '').trim())) return 'url';
    return '';
  }
  function dressField(el) {
    if (!el || el.dataset.kit === 'off' || el.closest('.ls-fk,.ls-url-wrap')) return null;
    const tag = el.tagName, t = (el.getAttribute('type') || 'text').toLowerCase();
    if (tag !== 'TEXTAREA' && !(tag === 'INPUT' && ['text', 'url', 'search', 'email', 'tel', 'number'].includes(t))) return null;
    _fkEnsure();
    const kind = _fkKind(el), editable = !el.readOnly && !el.disabled;
    const icons = [];
    const btn = function (cls, svg, label, k) {
      return '<button type="button" class="ls-fk-b ' + cls + '"' + (k ? ' data-kind="' + k + '"' : '') +
        ' title="' + label + '" aria-label="' + label + '"><svg viewBox="0 0 24 24" aria-hidden="true">' + _FK_SVG[svg] + '</svg></button>';
    };
    if (kind) {
      const lab = kind === 'url' ? 'Open in a new tab' : kind === 'search' ? 'Search' : kind === 'mail' ? 'Write an email' : 'Open';
      icons.push(btn('launch ' + (kind === 'search' ? 'search' : ''), _FK_SVG[kind] ? kind : 'record', lab, kind));
    }
    if (kind !== 'search' && t !== 'search' && t !== 'number' && el.dataset.copy !== 'off') icons.push(btn('copy', 'copy', 'Copy', ''));
    if (editable) icons.push(btn('clear', 'clear', 'Clear', ''));
    const wrap = document.createElement('span');
    wrap.className = 'ls-fk';
    wrap.style.setProperty('--fk-n', String(icons.length));
    wrap.style.setProperty('--fk-e', kind === 'search' ? '1' : '0');
    // a field that was a flex item keeps its sizing on the wrapper
    const cs = window.getComputedStyle(el);
    if (cs.flexGrow !== '0' || cs.flexBasis !== 'auto') wrap.style.flex = cs.flex;
    el.parentNode.insertBefore(wrap, el);
    wrap.appendChild(el);
    if (icons.length) wrap.insertAdjacentHTML('beforeend', '<span class="ls-fk-ic">' + icons.join('') + '</span>');
    _fkSync(wrap);
    return wrap;
  }
  function dressFields(root) {
    (root || document).querySelectorAll('input,textarea').forEach(dressField);
  }

  // ---- tabs (curator 2026-12-23: the dish form's tabs, on every form) --------
  // Markup: a tablist of buttons, each naming its panel by aria-controls.
  //   <div class="ls-tabs" role="tablist" aria-label="Recipe sections">
  //     <button type="button" role="tab" data-tab="recipe" aria-controls="p_recipe">Recipe</button> …
  //   </div>
  //   <div role="tabpanel" id="p_recipe" class="ls-panel"> … </div>
  // LibraryShell.tabs(list, { storageKey, initial, onShow }) wires it and returns
  // { show(key, focus), current() }. The open tab is kept for the session under
  // storageKey. Hidden panels are hidden="until-found", so find-in-page still
  // reaches them and opens their tab. A tab may carry a small note
  // (<span class="ls-tab-note">) saying what is in it.
  let _tabsCss = false;
  function _tabsEnsure() {
    if (_tabsCss) return;
    _tabsCss = true;
    const st = document.createElement('style');
    st.id = 'ls-tabs-css';
    st.textContent =
      '.ls-tabs{display:flex;gap:4px;margin:18px 0 0;border-bottom:1px solid var(--line,#e9e4dc);overflow-x:auto;' +
        'scrollbar-width:none;scroll-snap-type:inline proximity}' +
      '.ls-tabs [role="tab"]{flex:none;position:relative;min-height:44px;padding:0 16px;border:0;background:none;' +
        'font:inherit;font-size:.92rem;font-weight:600;color:var(--muted,#74695f);cursor:pointer;scroll-snap-align:start;' +
        'border-radius:10px 10px 0 0;display:inline-flex;align-items:center;gap:7px}' +
      '.ls-tabs [role="tab"]:hover{color:var(--ink,#1d1d1f);background:var(--card,#fff)}' +
      '.ls-tabs [aria-selected="true"]{color:var(--accent-dark,#6f4628)}' +
      '.ls-tabs [aria-selected="true"]::after{content:"";position:absolute;inset:auto 8px 0;border-block-end:3px solid var(--accent,#8a5a3b)}' +
      '.ls-tabs [role="tab"]:focus-visible{outline:3px solid var(--accent,#8a5a3b);outline-offset:-3px}' +
      '.ls-tab-note{font-weight:400;font-size:.78rem;color:var(--muted,#74695f)}' +
      '.ls-tab-note:empty{display:none}' +
      '.ls-panel{padding-top:14px}' +
      // hidden="until-found" keeps the box (content-visibility), so drop its spacing
      '[role="tabpanel"][hidden]{padding:0;margin:0;border:0}' +
      '@media (pointer:coarse){.ls-tabs [role="tab"]{min-height:48px}}' +
      '@media (prefers-reduced-motion:no-preference){.ls-tabs [role="tab"]{transition:color .15s,background-color .15s}}';
    document.head.appendChild(st);
  }
  function tabs(list, opts) {
    opts = opts || {};
    _tabsEnsure();
    const btns = () => Array.from(list.querySelectorAll('[role="tab"]')).filter(b => !b.hidden);
    const keys = () => btns().map(b => b.dataset.tab);
    const btn = k => list.querySelector('[role="tab"][data-tab="' + k + '"]');
    const panel = b => b && document.getElementById(b.getAttribute('aria-controls'));
    let cur = null;
    function show(k, focus) {
      const target = btn(k);
      if (!target || target.hidden) return;
      cur = k;
      if (opts.storageKey) { try { sessionStorage.setItem(opts.storageKey, k); } catch (e) {} }
      list.querySelectorAll('[role="tab"]').forEach(b => {
        const on = b === target;
        b.setAttribute('aria-selected', String(on));
        b.tabIndex = on ? 0 : -1;
        const p = panel(b);
        if (p) { if (on) p.removeAttribute('hidden'); else p.hidden = 'until-found'; }
      });
      target.scrollIntoView({ block: 'nearest', inline: 'nearest', container: 'nearest' });
      if (focus) target.focus();
      if (opts.onShow) opts.onShow(k, panel(target));
    }
    list.addEventListener('click', e => { const b = e.target.closest('[role="tab"]'); if (b) show(b.dataset.tab); });
    list.addEventListener('keydown', e => {
      const ks = keys(); let i = ks.indexOf(cur);
      if (e.key === 'ArrowRight') i = (i + 1) % ks.length;
      else if (e.key === 'ArrowLeft') i = (i - 1 + ks.length) % ks.length;
      else if (e.key === 'Home') i = 0;
      else if (e.key === 'End') i = ks.length - 1;
      else return;
      e.preventDefault(); show(ks[i], true);
    });
    list.querySelectorAll('[role="tab"]').forEach(b => {
      b.setAttribute('aria-selected', 'false'); b.tabIndex = -1;
      const p = panel(b);
      if (p) { p.setAttribute('aria-labelledby', b.id || (b.id = 'tab_' + b.dataset.tab)); p.addEventListener('beforematch', () => show(b.dataset.tab)); }
    });
    let start = opts.initial;
    if (opts.storageKey) { try { const s = sessionStorage.getItem(opts.storageKey); if (s && keys().includes(s)) start = s; } catch (e) {} }
    show(keys().includes(start) ? start : keys()[0]);
    return { show, current: () => cur };
  }

  window.LibraryShell = {
    init,
    tabs,
    initNav,
    dressField,
    dressFields,
    fieldLaunchers,
    urlControl,
    urlField,
    passwordField,
    signInDialog,
    unlockDialog,
    twoFactorDialog,
    storeSession,
    // The identity probe itself, not just the things built on it. Callers that
    // need to know WHO is signed in before spending money (the staged-grab flow
    // checks before it pays for an extraction) have to be able to ask, and
    // `refreshIdentity` — which invalidates this cache — was already exported
    // without the reader it invalidates.
    fetchAuth,
    fetchRole,
    refreshIdentity,
    initEditorNav,
    keepEditorState,
    initIdentityBadge,
    hostOf,
    openSidebar,
    closeSidebar,
    toggleSidebar,
    isNarrow,
    closeOnNarrow,
    flash,
    afterSave,
    applyBranding,
    escapeHtml,
    linkifyLog,
    initSearchBlock,
    showSystemAlerts,
    fmtDate,
    runQueuedJobs,
    streamJob,
    queuedJobCount,
    showInfo,
    NAV_ITEMS,
    BRAND,
  };
})();
