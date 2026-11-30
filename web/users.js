/* Greystar Telemetry: Users page (admins only, #/users and #/users/<id>; Glenn's pick 2 "Three panes", Nov 29 2026).
   Left: every server with how many people are on it. Middle: the people on the chosen server, newest player first,
   with search and billing filters. Right: everything about the chosen person: who they are, their Stripe
   subscription and charges (with the paid-by-hand control from people.js), viewing habits, play history, what they
   requested and what they did on this site. Phones: one pane at a time, with a way back.
   Data: GET /api/users (list), /api/users/{id}/profile (one person), /api/users/{id}/history (paging). */
(function () {
  'use strict';

  if (!window.gsUI) return;
  var root = document.getElementById('streams-app');
  var page = document.getElementById('users-page');
  if (!root || !page) return;
  var el = window.gsUI.el;
  var api = function (m, p) { return window.gsUI.api(m, p, null, { cache: 'no-store' }); };
  var icon = function (n, s) { return window.sdIcon ? window.sdIcon(n, s) : document.createTextNode(''); };

  var ALL = '', NONE = '\u0000none';
  var state = { rows: [], servers: [], server: ALL, q: '', filter: 'all', sel: null, loadedAt: 0, limit: 150 };
  try { state.server = localStorage.getItem('ur-server') || ALL; } catch (e) { /* private mode */ }
  var built = false, srvEl, listEl, listHead, countEl, searchEl, chipsEl, profEl;
  var profSeq = 0;

  // ---------- words ----------
  function plural(n, one, many) { return n.toLocaleString() + ' ' + (n === 1 ? one : many); }
  function day(t) { return t ? new Date(t * 1000).toLocaleDateString(undefined, { month: 'short', day: 'numeric', year: 'numeric' }) : '—'; }
  function stamp(t) {
    if (!t) return '—';
    var d = new Date(t * 1000), now = new Date();
    return d.toLocaleDateString(undefined, { month: 'short', day: 'numeric', year: d.getFullYear() === now.getFullYear() ? undefined : 'numeric' }) +
      ' · ' + d.toLocaleTimeString(undefined, { hour: 'numeric', minute: '2-digit' });
  }
  function ago(t) { return t ? window.gsUI.ago(t) : 'never played'; }
  function hm(min) { min = Math.round(min || 0); return min >= 60 ? Math.floor(min / 60) + 'h ' + ('0' + (min % 60)).slice(-2) + 'm' : min + 'm'; }
  var ZERO = ['jpy', 'krw', 'vnd', 'clp'];
  function money(a, cur) {
    cur = (cur || 'usd').toLowerCase();
    var v = ZERO.indexOf(cur) >= 0 ? a : a / 100;
    try { return new Intl.NumberFormat(undefined, { style: 'currency', currency: cur.toUpperCase() }).format(v); } catch (e) { return v.toFixed(2); }
  }
  function avatar(name, size) {
    var s = String(name || '?');
    var h = Array.from(s).reduce(function (a, c) { return a + c.charCodeAt(0); }, 0) % 4;
    var a = el('span', { class: 'sd-avatar sd-avatar--' + h + ' ur-av', 'aria-hidden': 'true', text: (s.replace(/[^A-Za-z0-9]/g, '')[0] || '?').toUpperCase() });
    if (size) a.style.cssText = 'width:' + size + 'px;height:' + size + 'px;font-size:' + Math.round(size * 0.4) + 'px';
    return a;
  }

  // Billing word for a person (from /api/users billing_status and manual_paid_until).
  var BILL = {
    active: ['Paying', 'ok'], trialing: ['Trial', 'ok'], past_due: ['Past due', 'warn'], unpaid: ['Unpaid', 'warn'],
    incomplete: ['Incomplete', 'warn'], paused: ['Paused', 'off'], canceled: ['Canceled', 'off'], none: ['No billing', 'none']
  };
  function billOf(u) {
    if (u.manual_paid_until && u.manual_paid_until > Date.now() / 1000 && !(u.billing_status === 'active' || u.billing_status === 'trialing')) return ['Paid by hand', 'ok'];
    return BILL[u.billing_status] || [String(u.billing_status || 'none'), 'none'];
  }
  function billTag(u) { var b = billOf(u); return el('span', { class: 'ur-tag ur-tag--' + b[1] }, b[0]); }
  var FILTERS = [
    ['all', 'Everyone', function () { return true; }],
    ['paying', 'Paying', function (u) { return billOf(u)[1] === 'ok'; }],
    ['behind', 'Behind', function (u) { return billOf(u)[1] === 'warn'; }],
    ['canceled', 'Canceled', function (u) { return billOf(u)[1] === 'off'; }],
    ['none', 'No billing', function (u) { return billOf(u)[1] === 'none'; }],
    ['quiet', 'Quiet 30 days', function (u) { return !u.plays_30d; }]
  ];

  // ---------- page on and off (like activity.js) ----------
  function show(on) {
    var was = root.dataset.page === 'users';
    if (on) root.dataset.page = 'users';
    else if (was) delete root.dataset.page;
    page.hidden = !on;
    if (was !== on && window.sdNavChanged) window.sdNavChanged();
  }
  function here() { return /^#\/?users(\/|\?|$)/.test(location.hash); }
  function idInHash() { var m = location.hash.match(/^#\/?users\/([^/?#]+)/); return m ? decodeURIComponent(m[1]) : null; }
  function route() {
    if (!here()) { if (root.dataset.page === 'users' || !page.hidden) show(false); return; }
    var me = window.dash && window.dash.me && window.dash.me();
    if (me && !(window.dash.isAdmin && window.dash.isAdmin())) {
      show(false); window.gsUI.replace('#/history'); window.dispatchEvent(new HashChangeEvent('hashchange')); return;
    }
    build();
    show(true);
    var id = idInHash();
    page.classList.toggle('has-sel', !!id);
    if (Date.now() - state.loadedAt > 60000) loadList();
    if (id !== state.sel) { state.sel = id; paintList(); openProfile(id); }
    else if (!id) document.title = 'Users · Greystar Telemetry';
    var y = window.gsUI.scroll.enter();
    if (y != null) window.gsUI.scroll.restore(y); else if (window.gsUI.isPhone() || !id) window.scrollTo({ top: 0 });
  }
  window.addEventListener('hashchange', route);
  document.addEventListener('gs:ready', route);
  document.addEventListener('gs:me', function () { setTimeout(route, 0); });
  if (document.readyState !== 'loading') setTimeout(route, 0); else document.addEventListener('DOMContentLoaded', route);

  // ---------- frame ----------
  function build() {
    if (built) return;
    built = true;
    srvEl = el('div', { class: 'ur-srvs', role: 'list', 'aria-label': 'Servers' });
    searchEl = el('input', { type: 'search', class: 'ur-search__input', placeholder: 'Search name, username or email', 'aria-label': 'Search people', autocomplete: 'off', maxlength: '80' });
    var t;
    searchEl.addEventListener('input', function () { clearTimeout(t); t = setTimeout(function () { state.q = searchEl.value.trim().toLowerCase(); state.limit = 150; paintList(); }, 150); });
    chipsEl = el('div', { class: 'ur-chips', role: 'group', 'aria-label': 'Billing filter' });
    countEl = el('p', { class: 'ur-pane__note' });
    listHead = el('h2', { class: 'ur-pane__title', text: 'Everyone' });
    listEl = el('div', { class: 'ur-list', role: 'list', 'aria-label': 'People' });
    profEl = el('section', { class: 'ur-prof', 'aria-live': 'polite', 'aria-label': 'Person' });
    page.replaceChildren(
      el('header', { class: 'ur-top' },
        el('div', { class: 'rq-titles' }, el('span', { class: 'rq-eyebrow', text: 'Admin' }),
          el('h1', { class: 'rq-title', id: 'ur-title', tabindex: '-1', text: 'Users' }),
          el('p', { class: 'ur-lead', id: 'ur-lead', text: 'Loading people…' }))),
      el('div', { class: 'ur-grid' },
        el('aside', { class: 'ur-pane ur-pane--srv' }, el('p', { class: 'ur-eyebrow', text: 'Servers' }), srvEl,
          el('p', { class: 'ur-eyebrow ur-eyebrow--gap', text: 'Billing' }), chipsEl),
        el('section', { class: 'ur-pane ur-pane--list', 'aria-labelledby': 'ur-list-title' },
          el('div', { class: 'ur-pane__head' }, listHead, countEl),
          el('label', { class: 'ur-search' }, el('span', { class: 'ur-search__icon', 'aria-hidden': 'true' }, icon('search', 18)), searchEl),
          listEl),
        profEl));
    listHead.id = 'ur-list-title';
    paintChips();
    profEl.replaceChildren(emptyProfile());
  }
  function emptyProfile() {
    return el('div', { class: 'ur-card ur-empty' }, el('span', { class: 'ur-empty__icon', 'aria-hidden': 'true' }, icon('users', 28)),
      el('b', { text: 'Pick someone' }),
      el('span', { text: 'Choose a server on the left, then a person, to see their play history, billing, requests and what they did on this site.' }));
  }
  function paintChips() {
    chipsEl.replaceChildren.apply(chipsEl, FILTERS.map(function (f) {
      return el('button', { type: 'button', class: 'ur-chip', 'aria-pressed': String(state.filter === f[0]),
        onclick: function () { state.filter = f[0]; state.limit = 150; paintChips(); paintList(); } }, f[1]);
    }));
  }

  // ---------- servers and people ----------
  function loadList() {
    state.loadedAt = Date.now();
    return api('GET', '/api/users?limit=5000').then(function (r) {
      state.rows = r.rows || [];
      var names = (r.servers || []).slice();
      state.rows.forEach(function (u) { (u.servers || []).forEach(function (s) { if (names.indexOf(s) < 0) names.push(s); }); });
      state.servers = names;
      if (state.server && state.server !== NONE && names.indexOf(state.server) < 0) state.server = ALL;
      var paying = state.rows.filter(function (u) { return billOf(u)[1] === 'ok'; }).length;
      var lead = document.getElementById('ur-lead');
      if (lead) lead.textContent = plural(state.rows.length, 'person', 'people') + ' on ' + plural(names.length, 'server', 'servers') + ', ' +
        paying.toLocaleString() + ' paying. Someone on more than one server is listed under each.';
      paintServers(); paintList();
    }).catch(function (e) {
      listEl.replaceChildren(el('p', { class: 'st-msg st-msg--error', role: 'alert', text: 'Could not load people: ' + e.message }));
    });
  }
  function onServer(u, s) { return s === ALL ? true : s === NONE ? !(u.servers || []).length : (u.servers || []).indexOf(s) >= 0; }
  function paintServers() {
    var items = [[ALL, 'All servers']].concat(state.servers.map(function (s) { return [s, s]; }));
    if (state.rows.some(function (u) { return !(u.servers || []).length; })) items.push([NONE, 'No server']);
    srvEl.replaceChildren.apply(srvEl, items.map(function (it) {
      var mine = state.rows.filter(function (u) { return onServer(u, it[0]); });
      var paying = mine.filter(function (u) { return billOf(u)[1] === 'ok'; }).length;
      return el('button', { type: 'button', role: 'listitem', class: 'ur-srv' + (it[0] === ALL ? ' ur-srv--all' : ''), 'aria-pressed': String(state.server === it[0]),
        onclick: function () {
          state.server = it[0]; state.limit = 150;
          try { localStorage.setItem('ur-server', it[0]); } catch (e) { /* ignore */ }
          paintServers(); paintList();
          if (window.gsUI.isPhone()) listEl.scrollIntoView({ behavior: 'smooth', block: 'start' });
        } },
        it[0] === ALL ? el('span', { class: 'ur-srv__ico', 'aria-hidden': 'true' }, icon('users', 16)) : el('span', { class: 'ur-srv__dot', 'aria-hidden': 'true' }),
        el('span', { class: 'ur-srv__name' }, el('b', { text: it[1] }), el('small', { text: paying + ' paying' })),
        el('span', { class: 'ur-srv__n', text: mine.length.toLocaleString() }));
    }));
  }
  function paintList() {
    if (!built) return;
    var f = FILTERS.filter(function (x) { return x[0] === state.filter; })[0] || FILTERS[0];
    var q = state.q;
    var rows = state.rows.filter(function (u) {
      return onServer(u, state.server) && f[2](u) && (!q || [u.name, u.username, u.email].some(function (v) { return String(v || '').toLowerCase().indexOf(q) >= 0; }));
    }).sort(function (a, b) { return (b.last_play || 0) - (a.last_play || 0) || String(a.name).localeCompare(String(b.name)); });
    listHead.textContent = state.server === ALL ? 'Everyone' : state.server === NONE ? 'No server' : state.server;
    countEl.textContent = plural(rows.length, 'person', 'people') + (f[0] !== 'all' ? ' · ' + f[1].toLowerCase() : '') + ' · newest player first';
    if (!state.loadedAt || (!state.rows.length && !rows.length && Date.now() - state.loadedAt < 15000 && !q)) {
      listEl.replaceChildren(el('div', { class: 'rq-loading', role: 'status' }, el('span', { class: 'rq-spin', 'aria-hidden': 'true' }), 'Loading people'));
      return;
    }
    if (!rows.length) { listEl.replaceChildren(el('p', { class: 'ur-none', text: q ? 'Nobody matches “' + searchEl.value.trim() + '”.' : 'Nobody here with that filter.' })); return; }
    var kids = rows.slice(0, state.limit).map(function (u) {
      var on = String(u.id) === String(state.sel);
      return el('button', { type: 'button', role: 'listitem', class: 'ur-person', 'aria-current': on ? 'true' : 'false',
        onclick: function () { window.gsUI.go('#/users/' + encodeURIComponent(u.id)); } },
        avatar(u.name, 36),
        el('span', { class: 'ur-person__name' }, el('b', { text: u.name || u.username || 'Plex user' }),
          el('small', { text: (u.last_play ? ago(u.last_play) : 'never played') + ' · ' + plural(u.plays || 0, 'play', 'plays') })),
        billTag(u));
    });
    if (rows.length > state.limit) {
      kids.push(el('button', { type: 'button', class: 'rq-btn ur-more', onclick: function () { state.limit += 300; paintList(); } },
        'Show ' + Math.min(300, rows.length - state.limit) + ' more of ' + rows.length.toLocaleString()));
    }
    listEl.replaceChildren.apply(listEl, kids);
  }

  // ---------- one person ----------
  function card(title, note, body, extra) {
    return el('div', { class: 'ur-card' + (extra ? ' ' + extra : '') },
      el('div', { class: 'ur-card__head' }, el('h3', { class: 'ur-card__title', text: title }), note ? el('p', { class: 'ur-card__note' }, note) : null),
      body);
  }
  function openProfile(id) {
    var mine = ++profSeq;
    if (!id) { profEl.replaceChildren(emptyProfile()); return; }
    profEl.replaceChildren(el('div', { class: 'ur-card' }, el('div', { class: 'rq-loading', role: 'status' }, el('span', { class: 'rq-spin', 'aria-hidden': 'true' }), 'Loading')));
    api('GET', '/api/users/' + encodeURIComponent(id) + '/profile?tz=' + (-new Date().getTimezoneOffset())).then(function (p) {
      if (mine !== profSeq) return;
      paintProfile(p);
    }).catch(function (e) {
      if (mine !== profSeq) return;
      profEl.replaceChildren(el('div', { class: 'ur-card' }, el('p', { class: 'st-msg st-msg--error', role: 'alert', text: 'Could not load this person: ' + e.message })));
    });
  }
  function paintProfile(p) {
    var u = p.user || {}, w = p.watch || {}, b = p.billing || {};
    document.title = (u.name || 'User') + ' · Users · Greystar Telemetry';
    var back = el('button', { type: 'button', class: 'rq-btn ur-back', onclick: function () { if (history.length > 1) history.back(); else window.gsUI.go('#/users'); } },
      icon('left', 16), 'All users');
    var chips = el('div', { class: 'ur-ids' });
    if (u.username && u.username !== u.name) chips.appendChild(el('span', { class: 'ur-id', text: '@' + u.username }));
    if (u.email) chips.appendChild(el('span', { class: 'ur-id', text: u.email }));
    chips.appendChild(el('span', { class: 'ur-id', text: (u.emby ? 'Member ID ' : 'Plex ID ') + u.id }));
    (u.servers || []).forEach(function (s) { chips.appendChild(el('span', { class: 'ur-id ur-id--srv', text: s })); });
    if (u.admin) chips.appendChild(el('span', { class: 'ur-tag ur-tag--ok', text: 'Administrator' }));
    if (u.owner) chips.appendChild(el('span', { class: 'ur-tag ur-tag--none', text: 'Server owner' }));
    if (u.emby) chips.appendChild(el('span', { class: 'ur-tag ur-tag--none', text: 'Emby member' }));
    if (u.disabled) chips.appendChild(el('span', { class: 'ur-tag ur-tag--off', text: 'Access off' }));
    var since = [u.first_seen ? 'First seen ' + day(u.first_seen) : null, u.last_login ? 'last signed in ' + stamp(u.last_login) : 'never signed in to this site'].filter(Boolean).join(' · ');
    var sub = (b.subscriptions || [])[0];
    var money1 = sub ? money(sub.amount, sub.currency) : null;
    var per = sub && sub.interval ? (sub.interval_count > 1 ? 'every ' + sub.interval_count + ' ' + sub.interval + 's' : 'a ' + sub.interval) : '';
    var pill = function (n, l) { return el('div', { class: 'ur-pill' }, el('b', { text: n }), el('span', { text: l })); };
    var head = el('div', { class: 'ur-card ur-head' },
      el('div', { class: 'ur-head__top' }, back,
        el('div', { class: 'ur-head__acts' },
          el('a', { class: 'rq-btn', href: '#/activity' }, icon('history', 16), 'Activity log'),
          el('button', { type: 'button', class: 'rq-btn', onclick: function () {
            if (window.stFocusUser) window.stFocusUser(u.id);
            if (window.stOpenTab) window.stOpenTab('access');
            if (window.sdOpenSettings) window.sdOpenSettings(true);
          } }, icon('sliders', 16), 'Change access'))),
      el('div', { class: 'ur-who' }, avatar(u.name, 84),
        el('div', { class: 'ur-who__text' }, el('p', { class: 'ur-eyebrow', text: since }),
          el('h2', { class: 'ur-who__name', id: 'ur-name', tabindex: '-1', text: u.name || u.username || 'Plex user' }), chips)),
      el('div', { class: 'ur-pills' },
        pill((w.plays || 0).toLocaleString(), 'Plays'),
        pill(Math.round(w.hours || 0).toLocaleString() + 'h', 'Watched'),
        pill(money1 || billOf({ billing_status: b.status || 'none', manual_paid_until: b.manual_paid && b.manual_paid.until })[0], money1 ? (per ? per.replace(/^a /, 'per ') : 'plan') : 'Billing'),
        pill(String(p.requests_total || 0), p.requests_total === 1 ? 'Request' : 'Requests')));

    // Billing: the same card as the old drawer (with Paid by hand), then the charges.
    var billBody = el('div', { class: 'ur-bill' });
    if (window.gsPeople && window.gsPeople.adminSubscriptionCard) billBody.appendChild(window.gsPeople.adminSubscriptionCard(b, u.id));
    var ch = p.charges || [];
    if (ch.length) {
      var chList = el('ul', { class: 'ur-charges', 'aria-label': 'Recent charges' }, ch.map(function (c, i) {
        var tone = c.status === 'succeeded' ? 'ok' : c.status === 'failed' ? 'off' : 'warn';
        var word = { succeeded: 'Paid', failed: 'Failed', pending: 'Pending', refunded: 'Refunded' }[c.status] || c.status;
        return el('li', null, el('span', { class: 'ur-mono', text: day(c.created) }), el('span', { class: 'ur-charges__what', text: c.description || 'Charge' }),
          el('b', { text: money(c.amount, c.currency) }), el('span', { class: 'ur-tag ur-tag--' + tone, text: word }));
      }));
      billBody.appendChild(chList);
      if (ch.length > 5) {   // the newest five; the rest on request, so Billing stays about as tall as Viewing habits
        chList.classList.add('is-short');
        billBody.appendChild(el('button', { type: 'button', class: 'rq-btn ur-more', onclick: function () { chList.classList.remove('is-short'); this.remove(); } },
          'Show all ' + ch.length + ' charges'));
      }
    }
    var billCard = card('Billing', (b.linked ? 'Linked by hand' : 'Matched by email') + ' in Stripe' + (ch.length ? ' · last ' + plural(ch.length, 'charge', 'charges') : ''), billBody);

    // Viewing habits
    var days = w.days || [];
    var max = Math.max.apply(null, days.map(function (d) { return d.hours; }).concat([0.01]));
    var bars = el('div', { class: 'ur-bars', role: 'img', 'aria-label': 'Hours watched per day, last 30 days' }, days.map(function (d) {
      var dt = new Date(d.date + 'T12:00:00');
      return el('i', { style: 'height:' + Math.max(3, Math.round(d.hours / max * 100)) + '%', class: d.hours ? '' : 'is-zero',
        title: dt.toLocaleDateString(undefined, { weekday: 'short', month: 'short', day: 'numeric' }) + ': ' + d.hours + ' h' });
    }));
    var topMax = Math.max.apply(null, (w.top || []).map(function (t) { return t.hours; }).concat([0.01]));
    var habits = el('div', null, bars,
      el('div', { class: 'ur-habits' },
        el('div', null, el('p', { class: 'ur-eyebrow', text: 'Most watched' }),
          (w.top || []).length ? el('ul', { class: 'ur-toplist' }, w.top.map(function (t) {
            return el('li', null, el('span', { class: 'ur-toplist__t', text: t.title }), el('span', { class: 'ur-toplist__bar' }, el('i', { style: 'width:' + Math.round(t.hours / topMax * 100) + '%' })),
              el('b', { text: t.hours + 'h' }));
          })) : el('p', { class: 'ur-none', text: 'Nothing in the last 30 days.' })),
        el('div', null, el('p', { class: 'ur-eyebrow', text: 'Devices' }),
          (w.devices || []).length ? el('ul', { class: 'ur-devs' }, w.devices.map(function (d) {
            return el('li', null, icon('image', 16), el('span', null, el('b', { text: d.device }), d.platform ? el('small', { text: d.platform }) : null), el('span', { class: 'ur-devs__n', text: d.plays }));
          })) : el('p', { class: 'ur-none', text: '—' }))));
    var habitsCard = card('Viewing habits', [el('b', { text: (w.hours_window || 0) + 'h' }), ' in the last 30 days' +
      (w.transcode_pct != null ? ' · ' : ''), w.transcode_pct != null ? el('b', { text: w.transcode_pct + '%' }) : null, w.transcode_pct != null ? ' of all plays transcoded' : ''], habits);

    // Play history
    var tbody = el('tbody');
    var more = el('button', { type: 'button', class: 'rq-btn ur-more', hidden: true }, 'Show older plays');
    var histNote = el('p', { class: 'ur-none', hidden: true });
    var oldest = null;
    function page_() {
      more.disabled = true; more.textContent = 'Loading…';
      return api('GET', '/api/users/' + encodeURIComponent(u.id) + '/history?limit=15' + (oldest ? '&before=' + oldest : '')).then(function (r) {
        var rows = r.rows || [];
        rows.forEach(function (x) { tbody.appendChild(playRow(x)); });
        if (rows.length) oldest = rows[rows.length - 1].started_at;
        more.hidden = rows.length < 15;
        if (!tbody.childNodes.length) { histNote.hidden = false; histNote.textContent = 'No plays recorded yet.'; }
      }).catch(function (e) { histNote.hidden = false; histNote.textContent = 'Could not load plays: ' + e.message; })
        .finally(function () { more.disabled = false; more.textContent = 'Show older plays'; });
    }
    more.addEventListener('click', page_);
    var table = el('div', { class: 'ur-tablewrap' }, el('table', { class: 'ur-table' },
      el('thead', null, el('tr', null, ['Started', 'Title', 'Server', 'Device', 'Stream', 'Watched'].map(function (h) { return el('th', { scope: 'col', text: h }); }))), tbody));
    var histCard = card('Play history', [el('b', { text: (w.plays || 0).toLocaleString() }), ' plays' + (w.first_play ? ' since ' + day(w.first_play) : '') + '. Newest first.'],
      el('div', null, table, histNote, more), 'ur-card--wide');

    // Requests
    var reqs = p.requests || [];
    var reqCard = card('Requests', reqs.length ? [el('b', { text: String(p.requests_total) }), ' made through this site'] : 'Nothing requested through this site',
      reqs.length ? el('ul', { class: 'ur-reqs' }, reqs.map(function (r) {
        var what = (r.media_type === 'tv' ? 'Series' : 'Movie') + (r.year ? ' · ' + r.year : '') +
          (r.seasons && r.seasons.length ? ' · Season' + (r.seasons.length > 1 ? 's ' : ' ') + r.seasons.join(', ') : '') + (r.is4k ? ' · 4K' : '');
        var st = r.ended ? ['Ended', 'off'] : r.status === 'completed' ? ['Completed', 'ok'] : r.status === 'approved' ? ['Approved', 'info'] :
          r.status === 'pending' ? ['Waiting', 'warn'] : r.status === 'declined' ? ['Declined', 'off'] : [r.status || '—', 'none'];
        var pic = el('span', { class: 'ur-reqs__pic', 'aria-hidden': 'true' });
        if (r.poster) pic.appendChild(el('img', { src: r.poster, alt: '', loading: 'lazy', onerror: function () { this.remove(); } }));
        var go = r.tmdb_id ? '#/requests/' + (r.media_type === 'tv' ? 'tv' : 'movie') + '/' + r.tmdb_id : null;
        return el('li', null, pic,
          el('span', { class: 'ur-reqs__t' }, go ? el('a', { href: go, text: r.title || 'Untitled' }) : el('b', { text: r.title || 'Untitled' }), el('small', { text: what })),
          el('span', { class: 'ur-mono', text: stamp(r.at) }), el('span', { class: 'ur-tag ur-tag--' + st[1], text: st[0] }));
      })) : el('p', { class: 'ur-none', text: 'Requests made on the Requests page show up here.' }));

    // Site activity
    var acts = p.activity || [];
    var ICON = { login: 'check', logout: 'logout', search: 'search', page: 'right', request: 'plus', denied: 'close', admin: 'sliders' };
    var actCard = card('On this site', acts.length ? [el('b', { text: String(p.activity_total) }), ' things recorded · sign-ins, searches and pages'] : 'Nothing recorded yet',
      acts.length ? el('ul', { class: 'ur-acts' }, acts.map(function (a) {
        return el('li', { class: 'ur-acts--' + a.type }, el('span', { class: 'ur-acts__ico', 'aria-hidden': 'true' }, icon(ICON[a.type] || 'dots', 15)),
          el('span', { class: 'ur-acts__t' }, el('b', { text: a.label }), a.detail ? el('small', { text: a.detail }) : null),
          el('span', { class: 'ur-acts__dev', text: a.device || (a.source === 'recovered' ? 'From the sign-in record' : '') }),
          el('span', { class: 'ur-mono', text: stamp(a.at) }));
      })) : el('p', { class: 'ur-none', text: 'Sign-ins, searches and the pages they open on this site show up here.' }));

    profEl.replaceChildren(head, el('div', { class: 'ur-two' }, billCard, habitsCard), histCard, el('div', { class: 'ur-two' }, reqCard, actCard));
    page_();
    if (window.gsUI.isPhone()) { window.scrollTo({ top: 0 }); }
  }
  var MTONE = { 'Direct play': 'ok', 'Direct stream': 'info', Transcode: 'warn' };
  function playRow(r) {
    var thumb = el('span', { class: 'ur-thumb', 'aria-hidden': 'true' });
    if (r.poster) { var im = new Image(); im.onload = function () { thumb.style.backgroundImage = 'url("' + r.poster + '")'; }; im.src = r.poster; }
    var watched = r.live ? 'Watching now' : hm(r.watched_min);
    return el('tr', { class: r.live ? 'is-live' : '' },
      el('td', { class: 'ur-mono', text: stamp(r.started_at) }),
      el('td', null, el('span', { class: 'ur-play' }, thumb, el('span', null, el('b', { text: r.title || 'Unknown' }), r.subtitle ? el('small', { text: r.subtitle }) : null))),
      el('td', { class: 'ur-nowrap', text: r.server || '' }),
      el('td', null, el('span', { class: 'ur-stack' }, el('span', { text: r.device || r.player || '—' }), el('small', { text: [r.resolution, r.location].filter(Boolean).join(' · ') }))),
      el('td', null, r.method ? el('span', { class: 'ur-tag ur-tag--' + (MTONE[r.method] || 'none'), text: r.method }) : '—'),
      el('td', null, el('span', { class: 'ur-stack' }, el('span', { text: watched }),
        r.progress_pct != null ? el('span', { class: 'ur-prog' }, el('i', { style: 'width:' + Math.max(0, Math.min(100, Math.round(r.progress_pct))) + '%' })) : null)));
  }

  // Keep the list fresh while the page is open.
  setInterval(function () { if (!document.hidden && root.dataset.page === 'users' && Date.now() - state.loadedAt > 5 * 60000) loadList(); }, 60000);
  window.gsUsersPage = { reload: loadList };
})();
