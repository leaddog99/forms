/* query-rows.js — the SEARCH-LINE row editor, shared.
 *
 * Lifted verbatim from forms/dishes_v2.html (2026-09-09) so the product-pool
 * editor looks and acts like the dish form instead of drifting into its own
 * widget. A dish's lines are {q, n, gl, hl, keep}; an Amazon pool's are
 * {q, n, keep} — same rows, same add/remove/Enter/dirty behaviour, same
 * Reserve semantics (a floor of winner seats for that line's own
 * candidates, never a cap). Columns are configured per caller:
 *
 *   QueryRows.init(boxId, rows, opts)      render + wire (opts stored on the box)
 *   QueryRows.blockHtml(boxId, opts)       the markup (header + list + add button)
 *   QueryRows.collect(boxId)               -> {rows} | {error}
 *   QueryRows.paintFetchTotal(boxId, dfltInputId, hintId)
 *
 * opts: { langs: [[code,label],…] | null   // null = no Language/Country columns
 *         nLabel, nPlaceholder, nTitle,     // the count column (Results / Pages)
 *         queryPlaceholder, queryInfoTitle, queryInfo, reserveInfo,
 *         reserve,                          // false = no Reserve column (a dish's YouTube lines)
 *         nMax }
 * Requires escapeHtml (library-shell.js) and the .info-dot styling the shell provides.
 */
(function (global) {
  // No language->country map here any more (2026-10-17). The editor used to
  // derive gl from hl at SAVE with its own copy of the server's table, which
  // lacked Hindi, so Butter Chicken's line was stored with gl=hi - a language
  // code the SERP provider rejects, and a refresh that found nothing. A blank
  // country is STORED blank ("auto") and input/pipeline/dishes.py
  // resolve_query_locales derives it at run time from one table.
  const QIN = 'padding:9px 11px;border:1px solid var(--line,#e2d6c3);border-radius:8px;font:inherit;box-sizing:border-box';
  const _opts = {};   // boxId -> opts
  const esc = (s) => (global.escapeHtml ? global.escapeHtml(s) : String(s ?? '')
    .replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;'));

  const DEFAULTS = {
    langs: null,
    nLabel: 'Results', nPlaceholder: 'dflt', nMax: null,
    nTitle: 'Candidates fetched for THIS line (blank = the default)',
    queryPlaceholder: 'verbatim query — "…" exact, -word / -site:… exclude',
    queryInfoTitle: 'Search lines',
    queryInfo: 'Each line is its own search; results merge and dedupe.',
    reserve: true,
    reserveInfo: 'Reserve holds this many winner seats for THIS line&#39;s own candidates, ranked among themselves. The remaining seats stay open to everyone (a reserved line&#39;s candidates can win those too — the reserve is a floor, not a cap). Unfilled reserves return to the open pool. Blank = no reservation.',
  };

  function rowHtml(r = {}, o = DEFAULTS){
    let locale = '';
    if (o.langs){
      const langOpts = [['', '— dish default —'], ...o.langs.slice(1)]
        .map(([c, l]) => `<option value="${c}" ${(r.hl || '') === c ? 'selected' : ''}>${l}</option>`).join('');
      locale = `
        <select class="qr-hl" title="Search language for this line (dish default = follow 'Sources in')" style="width:${HL_W}px;${QIN}">${langOpts}</select>
        <input type="text" class="qr-gl" maxlength="2" placeholder="auto" list="qr-countries" title="Country whose results to favour (two-letter code; type or pick from the list). Blank = derived from the language. Override for e.g. English-language results ranking in Greece: language English + country gr. The language matters most: where the search service does not cover a country it searches by language alone." value="${esc(r.gl || '')}" style="width:56px;text-transform:lowercase;${QIN}">`;
    }
    // 🌐 (2026-10-10): translate the line's English into its search language —
    // Pizza Sauce on an it/it line fetched English blogs + Italian jars of
    // Mutti, because Google Italy answered the ENGLISH words; Italian recipe
    // pages are titled 'salsa per pizza'. The button shows on a non-English
    // line and fires by itself the first time a language is picked. What it
    // writes lands in the box for the curator to read and edit; the English
    // it came from stays on the row (q_src) for the form and the refresh log.
    const xl = o.langs ? `<button type="button" class="qr-xl d-fbtn sm" title="Translate this query into the line's language (what a native speaker would type into a search engine). Nothing is saved until you Save." style="width:${XL_W}px;margin-top:4px;${isForeign(r.hl) ? '' : 'visibility:hidden'}">Translate</button>` : '';
    const src = o.langs ? `<div class="qr-src" style="flex-basis:100%;font-size:.75rem;color:var(--muted,#6b5b4f);margin:-4px 0 2px 2px;${r.q_src ? '' : 'display:none'}">${r.q_src ? `translated from “${esc(r.q_src)}” — edit freely` : ''}</div>` : '';
    return `<div class="qrow" data-qsrc="${esc(r.q_src || '')}" data-qxl="${esc(r.q_src ? (r.q || '') : '')}" style="display:flex;flex-wrap:wrap;gap:8px;margin-bottom:8px;align-items:flex-start">
      <textarea rows="1" class="qr-q" placeholder='${esc(o.queryPlaceholder)}' style="flex:1;min-width:0;${QIN}">${esc(r.q || '')}</textarea>
      <input type="number" class="qr-n" min="1" ${o.nMax ? `max="${o.nMax}"` : ''} placeholder="${esc(o.nPlaceholder)}" title="${esc(o.nTitle)}" value="${r.n ?? ''}" style="width:70px;${QIN}">
      ${locale}${xl}
      ${o.reserve === false ? '' : `<input type="number" class="qr-keep" min="1" placeholder="—" title="Reserved winner seats for this line (ⓘ in the header explains)" value="${r.keep ?? ''}" style="width:56px;${QIN}">`}
      <button type="button" class="qr-del d-fbtn sm danger" title="Remove this search line (on the only line: clear it). Nothing is saved until you Save." style="width:${DEL_W}px;margin-top:4px">Remove</button>
      ${src}
    </div>`;
  }

  // Widths of the two row buttons; the column header leaves the same gaps.
  const XL_W = 78, DEL_W = 70, HL_W = 124;

  const isForeign = (hl) => !!hl && hl.toLowerCase().slice(0, 2) !== 'en';

  // Ask the server for the line language's form of the query and put it in
  // the box. Nothing is saved here — the curator reads it, edits if the model
  // picked an odd phrasing, then Saves like any other edit.
  async function translateRow(row, o, dirty){
    const qEl = row.querySelector('.qr-q'), hlEl = row.querySelector('.qr-hl');
    const q = qEl.value.trim(), hl = hlEl ? hlEl.value : '';
    const note = row.querySelector('.qr-src');
    const say = (msg, show = true) => { if (note){ note.textContent = msg; note.style.display = show ? '' : 'none'; } };
    if (!q || !isForeign(hl)) return;
    const btn = row.querySelector('.qr-xl');
    if (btn) btn.disabled = true;
    say('translating…');
    try {
      const resp = await fetch(o.translateUrl || '/dishes/translate-query', {
        method: 'POST', headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({q, hl}),
      });
      const data = await resp.json().catch(() => ({}));
      if (!resp.ok) throw new Error(data.detail || `HTTP ${resp.status}`);
      // The reply is for the text that was SENT. If the curator kept typing
      // while it was on its way, their text stands (2026-11-21: a late reply
      // overwrote the edit, and the change looked ignored).
      if (qEl.value.trim() !== q){ say('query changed while translating — left as typed (Translate translates it)'); return; }
      if (data.changed && data.q){
        qEl.value = data.q;
        row.dataset.qxl = data.q;
        qEl.style.height = 'auto'; qEl.style.height = qEl.scrollHeight + 'px';
        row.dataset.qsrc = data.q_src || q;
        say(`translated from “${row.dataset.qsrc}” — edit freely`);
        if (dirty) dirty();
      } else {
        say(`already in ${data.language || hl} — left as typed`);
      }
    } catch (e) {
      say(`translation failed: ${e.message || e} — type the ${hl} query by hand`);
    } finally {
      if (btn) btn.disabled = false;
    }
  }

  function blockHtml(boxId, opts){
    const o = Object.assign({}, DEFAULTS, opts || {});
    _opts[boxId] = o;
    const localeHead = o.langs ? `<span style="width:${HL_W}px">Language</span><span style="width:56px">Country</span><span style="width:${XL_W}px"></span>` : '';
    return `
      <div id="${boxId}">
        <div style="display:flex;gap:8px;margin-bottom:4px;font-size:.72rem;letter-spacing:.04em;text-transform:uppercase;color:var(--muted,#6b5b4f)">
          <span style="flex:1">Query (verbatim)<button type="button" class="info-dot" data-info-title="${esc(o.queryInfoTitle)}" data-info="${o.queryInfo}">i</button></span><span style="width:70px">${esc(o.nLabel)}</span>${localeHead}${o.reserve === false ? '' : `<span style="width:56px">Reserve<button type="button" class="info-dot" data-info-title="Reserved winner seats" data-info="${o.reserveInfo}">i</button></span>`}<span style="width:${DEL_W}px"></span>
        </div>
        <div class="qrows-list"></div>
        ${o.addButton === false ? '' : `<button type="button" class="d-fbtn qrows-add" data-qrows-add="${esc(boxId)}">Add line</button>`}
      </div>`;
  }

  // Country suggestions (2026-12-20): the Country box took a bare two-letter code with
  // nothing to pick from. One shared <datalist>, the codes named in the viewer's
  // language by the browser (Intl.DisplayNames), so 'bg' reads 'bg — Bulgaria'.
  const COUNTRY_CODES = ('ad ae af al am ar at au az ba bd be bg bh bo br by ca ch cl cn co cr cu cy cz de dk do dz ec ee eg es et ' +
    'fi fr gb ge gh gr gt hk hn hr ht hu id ie il in iq ir is it jm jo jp ke kg kh kr kw kz la lb lk lt lu lv ly ma md me mk mm mn mt mx my ' +
    'ng ni nl no np nz om pa pe ph pk pl pr ps pt py qa ro rs ru sa se sg si sk sn sv sy th tn tr tw tz ua ug us uy uz ve vn ye za zw').split(' ');
  function ensureCountryList(){
    if (document.getElementById('qr-countries')) return;
    let names = null;
    try { names = new Intl.DisplayNames([navigator.language || 'en'], {type: 'region'}); } catch (_) {}
    const dl = document.createElement('datalist');
    dl.id = 'qr-countries';
    dl.innerHTML = COUNTRY_CODES.map(c => {
      let n = ''; try { n = names ? names.of(c.toUpperCase()) : ''; } catch (_) {}
      return `<option value="${c}">${esc(n ? c + ' — ' + n : c)}</option>`;
    }).join('');
    document.body.appendChild(dl);
  }

  function init(boxId, rows, opts){
    ensureCountryList();
    const box = document.getElementById(boxId);
    const o = _opts[boxId] = Object.assign({}, DEFAULTS, _opts[boxId] || {}, opts || {});
    const list = box.querySelector('.qrows-list');
    list.innerHTML = (rows && rows.length ? rows : [{}]).map(r => rowHtml(r, o)).join('');
    // Query boxes grow to fit their content — a long multi-operator query
    // wraps into view instead of scrolling out of sight.
    const autosize = (el) => { el.style.height = 'auto'; el.style.height = el.scrollHeight + 'px'; };
    list.querySelectorAll('.qr-q').forEach(autosize);
    // What the rows rendered with, the change detector's baseline (below). Reset
    // on EVERY init: a re-init with new rows ("Use the web lines") kept the old
    // baseline, so a mere click afterwards counted as an edit (12-23).
    const _vals = () => JSON.stringify([...box.querySelectorAll('input,textarea,select')].map(i => i.value));
    box._qrBase = _vals();
    // Listeners bind ONCE per box element. init() is re-run on the SAME box whenever
    // the rows are rewritten (the new-dish form re-fills the lines on every name
    // keystroke), and each run used to stack another click + Enter handler - so one
    // "+ Add line" tap inserted a row per run, and Enter a row per run SQUARED
    // (2026-10-13: "about 100 lines instead of 1"). Handlers read the live options.
    if (box.dataset.qrBound) return;
    box.dataset.qrBound = '1';
    const dirty = () => box.dispatchEvent(new Event('input', {bubbles: true}));
    box.addEventListener('click', (e) => {
      const del = e.target.closest('.qr-del'); if (!del) return;
      const row = del.closest('.qrow');
      if (list.children.length > 1) row.remove();
      else {
        // Last line: ✕ means "start over" — clear EVERY field, not just the
        // text (leftover n/locale on an empty line would block the save).
        row.querySelector('.qr-q').value = ''; autosize(row.querySelector('.qr-q'));
        row.querySelector('.qr-n').value = '';
        const hl = row.querySelector('.qr-hl'); if (hl) hl.value = '';
        const gl = row.querySelector('.qr-gl'); if (gl) gl.value = '';
        const keepEl = row.querySelector('.qr-keep'); if (keepEl) keepEl.value = '';
        row.dataset.qsrc = ''; row.dataset.qxl = '';
        const xl = row.querySelector('.qr-xl'); if (xl) xl.style.visibility = 'hidden';
        const src = row.querySelector('.qr-src'); if (src){ src.textContent = ''; src.style.display = 'none'; }
      }
      dirty();
    });
    // 🌐 on demand — re-run after editing, or translate a line saved in English.
    box.addEventListener('click', (e) => {
      const xl = e.target.closest('.qr-xl'); if (!xl) return;
      translateRow(xl.closest('.qrow'), _opts[boxId], dirty);
    });
    // Remember what the language select held before a change, so a FIRST pick
    // of a foreign language on English text translates by itself, while a
    // switch between two foreign languages (or a re-pick) does not rewrite a
    // query the curator already wrote natively — 🌐 is there for that.
    box.addEventListener('focusin', (e) => {
      const sel = e.target.closest('.qr-hl'); if (sel) sel.dataset.prev = sel.value;
    });
    box.addEventListener('input', (e) => {
      const q = e.target.closest('.qr-q'); if (q) autosize(q);
    });
    // A query is ONE search — Enter doesn't make newlines, it adds a line row.
    box.addEventListener('keydown', (e) => {
      if (e.key === 'Enter' && e.target.closest('.qr-q')){
        e.preventDefault();
        box.querySelector('.qrows-add')?.click();   // a list without an add button only refuses the newline
      }
    });
    // Picking a language clears the country back to "auto": the server derives
    // the country from the language at run time (one table, server-side), and
    // a typed country is an explicit override that must stay explicit.
    box.addEventListener('change', (e) => {
      const sel = e.target.closest('.qr-hl'); if (!sel) return;
      const row = sel.closest('.qrow');
      row.querySelector('.qr-gl').value = '';
      const xl = row.querySelector('.qr-xl');
      if (xl) xl.style.visibility = isForeign(sel.value) ? '' : 'hidden';
      const prev = sel.dataset.prev ?? '';
      sel.dataset.prev = sel.value;
      const qEl = row.querySelector('.qr-q');
      if (isForeign(sel.value) && qEl.value.trim()){
        if (!isForeign(prev)){
          translateRow(row, _opts[boxId], dirty);                 // first pick on English text
        } else if ((row.dataset.qsrc || '').trim() && qEl.value.trim() === (row.dataset.qxl || '').trim()){
          // Greek → Italian on a line the editor translated: go back to the
          // English it came from and translate THAT, so the box never holds
          // Greek under an Italian flag (curator, 2026-10-10). A line typed
          // natively has no origin and is left alone — 🌐 is there for it.
          // So is a translated line the curator has since EDITED: going back
          // to the old English would throw their change away.
          qEl.value = row.dataset.qsrc;
          translateRow(row, _opts[boxId], dirty);
        }
      }
      if (!isForeign(sel.value)){
        // Back to English / dish default: the provenance no longer applies.
        row.dataset.qsrc = '';
        const src = row.querySelector('.qr-src'); if (src){ src.textContent = ''; src.style.display = 'none'; }
      }
    });
    // Belt-and-braces dirty signal (2026-08-30): the Reserve spinner edit
    // reached the value without tripping the #page input/change tracker for
    // the curator. Any key or mouse release on a line input IS an edit —
    // dispatch the same bubbling 'input' the add/del buttons use, but only
    // when a value actually differs from what the row rendered with, so
    // mere clicking around never lights Save falsely.
    box.addEventListener('keyup', () => { if (_vals() !== box._qrBase) { box._qrBase = _vals(); dirty(); } });
    box.addEventListener('mouseup', () => setTimeout(() => {
      if (_vals() !== box._qrBase) { box._qrBase = _vals(); dirty(); } }, 0));
  }

  // "120 recs" almost bit twice (curator, 2026-08-28): "Default results per
  // line" reads as a RUN total, but three lines at 120 fetch 360. Say the
  // arithmetic where the number is typed. Sums per-line overrides where set.
  function paintFetchTotal(boxId, dfltId, hintId, unit){
    const hint = document.getElementById(hintId);
    const box = document.getElementById(boxId);
    if (!hint || !box) return;
    const dflt = parseInt(document.getElementById(dfltId)?.value, 10) || 0;
    const ns = [...box.querySelectorAll('.qr-n')].map(i => parseInt(i.value, 10) || dflt);
    const total = ns.reduce((a, b) => a + b, 0);
    const hasOverride = [...box.querySelectorAll('.qr-n')].some(i => i.value.trim());
    hint.textContent = ns.length
      ? `${ns.length} line${ns.length === 1 ? '' : 's'}${hasOverride ? ' (with per-line overrides)' : ` × ${dflt}`} ≈ ${total} ${unit || 'candidates fetched'} per run`
      : '';
  }

  function collect(boxId){
    const o = _opts[boxId] || DEFAULTS;
    const out = [];
    for (const el of document.getElementById(boxId).querySelectorAll('.qrow')){
      const q = el.querySelector('.qr-q').value.trim();
      const nRaw = el.querySelector('.qr-n').value.trim();
      const hlEl = el.querySelector('.qr-hl'), glEl = el.querySelector('.qr-gl');
      const hl = hlEl ? (hlEl.value || null) : null;
      const glRaw = glEl ? glEl.value.trim().toLowerCase() : '';
      const keepRaw = (el.querySelector('.qr-keep')?.value ?? '').trim();
      if (!q){
        // A line with settings but no query would silently vanish on save —
        // say so instead of quietly dropping the curator's work.
        if (nRaw !== '' || hl || glRaw || keepRaw !== '')
          return {error: 'A search line has settings but no query text — type the query, or remove the line with ✕'};
        continue;
      }
      const n = nRaw === '' ? null : parseInt(nRaw, 10);
      if (nRaw !== '' && !(n > 0)) return {error: `${o.nLabel} for “${q}” must be a positive number`};
      if (o.nMax && n > o.nMax) return {error: `${o.nLabel} for “${q}” must be at most ${o.nMax}`};
      if (glRaw && !/^[a-z]{2}$/.test(glRaw)) return {error: `Country for “${q}” must be a two-letter code`};
      const keep = keepRaw === '' ? null : parseInt(keepRaw, 10);
      if (keepRaw !== '' && !(keep > 0)) return {error: `Reserve for “${q}” must be a positive number (or blank)`};
      const row = o.reserve === false ? {q, n} : {q, n, keep};
      if (o.langs){
        row.gl = glRaw || null; row.hl = hl;   // blank = resolved server-side at run time
        // The English a translated line came from — provenance for the form +
        // the refresh log; only meaningful while the line is non-English.
        const qsrc = (el.dataset.qsrc || '').trim();
        row.q_src = (qsrc && isForeign(hl) && qsrc.toLowerCase() !== q.toLowerCase()) ? qsrc : null;
      }
      out.push(row);
    }
    if (!out.length) return {error: 'At least one search query is required'};
    return {rows: out};
  }

  // ADD LINE (2026-12-18): any button with data-qrows-add="<boxId>" adds an
  // empty line to that block, so a page can put "Add line" on its own field
  // heading (blockHtml with addButton:false) instead of under the list. One
  // document listener; the block's own bottom button uses the same attribute.
  function addEmpty(boxId){
    const box = document.getElementById(boxId); if (!box) return;
    const list = box.querySelector('.qrows-list');
    list.insertAdjacentHTML('beforeend', rowHtml({}, _opts[boxId] || DEFAULTS));
    const q = list.lastElementChild.querySelector('.qr-q');
    q.style.height = 'auto'; q.style.height = q.scrollHeight + 'px'; q.focus();
    box.dispatchEvent(new Event('input', {bubbles: true}));
  }
  document.addEventListener('click', (e) => {
    const b = e.target.closest('[data-qrows-add]'); if (b) addEmpty(b.dataset.qrowsAdd);
  });

  // Add one search line from outside the block (the dish editor's per-alias
  // "Search this too"). Reuses an empty line when there is one, and fires the
  // same bubbling 'input' the + Add line button does, so Save lights.
  function addLine(boxId, q){
    const box = document.getElementById(boxId);
    if (!box || !(q || '').trim()) return null;
    const list = box.querySelector('.qrows-list');
    let row = [...list.children].find(r => !r.querySelector('.qr-q').value.trim());
    if (!row){
      list.insertAdjacentHTML('beforeend', rowHtml({}, _opts[boxId] || DEFAULTS));
      row = list.lastElementChild;
    }
    const el = row.querySelector('.qr-q');
    el.value = q.trim();
    el.style.height = 'auto'; el.style.height = el.scrollHeight + 'px';
    box.dispatchEvent(new Event('input', {bubbles: true}));
    return row;
  }

  global.QueryRows = { rowHtml, blockHtml, init, collect, paintFetchTotal, addLine };
})(window);
