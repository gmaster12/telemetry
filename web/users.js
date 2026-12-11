/* Greystar Telemetry: Users page (admins only, #/users and #/users/<id>; Glenn's pick 2 "Three panes", Nov 29 2026).
   Left: every server with how many people are on it. Middle: the people on the chosen server, newest player first,
   with search and billing filters. Right: everything about the chosen person in two cards (Glenn's pick 03, Dec 11
   2026): a rail with who they are, Stripe billing and charges (paid-by-hand control from people.js), devices and site
   activity; and a Watching card with totals, the 30-day chart, most watched, play history and requests. Phones: one pane at a time, with a way back.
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
  // Glenn's pick 03 "Person rail + activity feed", Dec 11 2026: six cards became two. The narrow left rail is the
  // person (who they are, Stripe billing and charges, devices, what they did on this site, the buttons); the wide
  // right card is everything they watch (totals, 30-day chart, most watched, play history, requests).
  // The paid-by-hand form hides behind "Record manual payment" while Stripe says they are paying.
  function paintProfile(p) {
    var u = p.user || {}, w = p.watch || {}, b = p.billing || {};
    document.title = (u.name || 'User') + ' · Users · Greystar Telemetry';
    var back = el('button', { type: 'button', class: 'rq-btn ur-back', onclick: function () { if (history.length > 1) history.back(); else window.gsUI.go('#/users'); } },
      icon('left', 16), 'All users');
    var sec = function (title, note, body, extra) {
      return el('section', { class: 'ur-sec' + (extra ? ' ' + extra : '') },
        el('div', { class: 'ur-sec__head' }, el('h3', { class: 'ur-eyebrow', text: title }), note ? el('span', { class: 'ur-sec__note' }, note) : null), body);
    };
    var fact = function (k, v) { return v == null || v === '' ? null : [el('dt', { text: k }), el('dd', null, v)]; };
    var flat = function (a) { return a.filter(Boolean).reduce(function (x, y) { return x.concat(y); }, []); };

    // ----- the rail: who -----
    var sub = (b.subscriptions || [])[0];
    var bill = billOf({ billing_status: b.status || (sub && sub.status) || 'none', manual_paid_until: b.manual_paid && b.manual_paid.until });
    var paying = sub && (sub.status === 'active' || sub.status === 'trialing') && !sub.cancel_at_period_end && !sub.cancel_at;
    var through = paying && sub.current_period_end ? ' · paid through ' + new Date(sub.current_period_end * 1000).toLocaleDateString(undefined, { month: 'short', day: 'numeric' }) : '';
    var tags = el('div', { class: 'ur-ids' }, el('span', { class: 'ur-tag ur-tag--' + bill[1], text: (bill[0] === 'Paying' ? 'Active' : bill[0]) + through }));
    if (u.admin) tags.appendChild(el('span', { class: 'ur-tag ur-tag--info', text: 'Administrator' }));
    if (u.owner) tags.appendChild(el('span', { class: 'ur-tag ur-tag--none', text: 'Server owner' }));
    if (u.emby) tags.appendChild(el('span', { class: 'ur-tag ur-tag--none', text: 'Emby member' }));
    if (u.disabled) tags.appendChild(el('span', { class: 'ur-tag ur-tag--off', text: 'Access off' }));
    var srvs = (u.servers || []).length ? el('span', { class: 'ur-srvchips' }, u.servers.map(function (s) { return el('span', { class: 'ur-id ur-id--srv', text: s }); })) : el('span', { class: 'ur-muted', text: 'None listed' });
    var facts = el('dl', { class: 'ur-kv' }, flat([
      fact('Email', u.email || null),
      u.username && u.username !== u.name ? fact('Username', '@' + u.username) : null,
      fact(u.emby ? 'Member ID' : 'Plex ID', String(u.id)),
      fact(u.servers && u.servers.length > 1 ? 'Servers' : 'Server', srvs),
      fact('First seen', u.first_seen ? day(u.first_seen) : '—'),
      fact('Last played', w.last_play ? stamp(w.last_play) : 'Never'),
      fact('Site sign-in', u.last_login ? stamp(u.last_login) : el('span', { class: 'ur-muted', text: 'Never' })),
      fact('Requests', String(p.requests_total || 0))
    ]));
    var who = el('div', { class: 'ur-rail__who' },
      el('div', { class: 'ur-rail__top' }, back, avatar(u.name, 72)),
      el('h2', { class: 'ur-who__name', id: 'ur-name', tabindex: '-1', text: u.name || u.username || 'Plex user' }),
      tags, facts);

    // ----- the rail: billing -----
    var billBody = el('div', { class: 'ur-bill' });
    var subWrap = window.gsPeople && window.gsPeople.adminSubscriptionCard ? window.gsPeople.adminSubscriptionCard(b, u.id) : null;
    var manualOpen = !paying || !!(b.manual_paid && b.manual_paid.until);   // behind, canceled, no billing, or already marked: show it
    if (subWrap) { if (!manualOpen) subWrap.classList.add('ur-paid-hidden'); billBody.appendChild(subWrap); }
    var ch = p.charges || [];
    if (ch.length) {
      var failed = ch.filter(function (c) { return c.status === 'failed'; }).length;
      var chList = el('ul', { class: 'ur-charges', 'aria-label': 'Recent charges' }, ch.map(function (c, i) {
        var older = ch.slice(i + 1).filter(function (x) { return x.status === 'succeeded'; })[0];
        var changed = c.status === 'succeeded' && older && older.amount !== c.amount && older.currency === c.currency;
        var word = { succeeded: 'Paid', failed: 'Failed', pending: 'Pending', refunded: 'Refunded' }[c.status] || c.status;
        var tone = c.status === 'succeeded' ? '' : c.status === 'failed' ? 'off' : 'warn';
        return el('li', null, el('span', { class: 'ur-num', text: day(c.created) }),
          el('span', { class: 'ur-charges__what' }, changed ? el('span', { class: 'ur-tag ur-tag--warn ur-tag--sm', text: 'was ' + money(older.amount, older.currency) }) : null),
          el('b', { text: money(c.amount, c.currency) }),
          tone ? el('span', { class: 'ur-tag ur-tag--sm ur-tag--' + tone, text: word }) : el('span', { class: 'ur-charges__ok', title: word, 'aria-label': word, text: '✓' }));
      }));
      billBody.appendChild(chList);
      if (ch.length > 5) {
        chList.classList.add('is-short');
        billBody.appendChild(el('button', { type: 'button', class: 'ur-link', onclick: function () { chList.classList.remove('is-short'); this.remove(); } },
          'Show all ' + ch.length + ' charges' + (failed ? ' · ' + failed + ' failed' : '')));
      }
    }
    var manualBtn = null;
    if (subWrap && !manualOpen) {
      manualBtn = el('button', { type: 'button', class: 'rq-btn ur-btn-sm', 'aria-expanded': 'false', onclick: function () {
        var on = subWrap.classList.toggle('ur-paid-hidden');
        this.setAttribute('aria-expanded', String(!on));
        this.lastChild.textContent = on ? 'Record manual payment' : 'Hide manual payment';
        if (!on) { var f = subWrap.querySelector('.gp-paid input'); if (f) f.focus(); }
      } }, icon('plus', 14), el('span', { text: 'Record manual payment' }));
    }
    var billSec = sec('Billing', (b.linked ? 'Stripe · linked by hand' : 'Stripe · matched by email'), el('div', null, billBody, manualBtn), 'ur-sec--bill');

    // ----- the rail: devices (the profile API counts the last 30 days) -----
    var devs = w.devices || [];
    var devSec = sec('Devices', 'last 30 days', devs.length ? el('ul', { class: 'ur-devs' }, devs.map(function (d) {
      return el('li', null, el('span', null, el('b', { text: d.device }), d.platform ? el('small', { text: d.platform }) : null),
        el('span', { class: 'ur-devs__n' }, el('b', { text: d.plays.toLocaleString() }), ' ' + (d.plays === 1 ? 'play' : 'plays')));
    })) : el('p', { class: 'ur-none', text: 'Nothing played in the last 30 days.' }));

    // ----- the rail: on this site -----
    var acts = p.activity || [];
    var ICON = { login: 'check', logout: 'logout', search: 'search', page: 'right', request: 'plus', denied: 'close', admin: 'sliders' };
    var actSec = sec('On this site', acts.length ? String(p.activity_total) + ' recorded' : null,
      acts.length ? el('ul', { class: 'ur-acts' }, acts.map(function (a) {
        return el('li', { class: 'ur-acts--' + a.type }, el('span', { class: 'ur-acts__ico', 'aria-hidden': 'true' }, icon(ICON[a.type] || 'dots', 14)),
          el('span', { class: 'ur-acts__t' }, el('b', { text: a.label }), el('small', { text: [stamp(a.at), a.detail, a.device || (a.source === 'recovered' ? 'From the sign-in record' : '')].filter(Boolean).join(' · ') })));
      })) : el('p', { class: 'ur-none', text: 'Never signed in to this site.' }));

    var acts2 = el('div', { class: 'ur-rail__acts' },
      el('a', { class: 'rq-btn ur-btn-sm', href: '#/activity' }, icon('history', 14), 'Activity log'),
      el('button', { type: 'button', class: 'rq-btn ur-btn-sm', onclick: function () {
        if (window.stFocusUser) window.stFocusUser(u.id);
        if (window.stOpenTab) window.stOpenTab('access');
        if (window.sdOpenSettings) window.sdOpenSettings(true);
      } }, icon('sliders', 14), 'Change access'));
    var rail = el('aside', { class: 'ur-card ur-rail', 'aria-label': 'Who they are' }, who, acts2, billSec, devSec, actSec);

    // ----- the main card: watching -----
    var stat = function (n, l) { return el('div', { class: 'ur-stat' }, el('b', { text: n }), el('span', { text: l })); };
    var stats = el('div', { class: 'ur-stats' },
      stat((w.plays || 0).toLocaleString(), w.plays === 1 ? 'play' : 'plays'),
      stat(Math.round(w.hours || 0).toLocaleString() + 'h', 'watched'),
      stat((w.hours_window || 0) + 'h', 'last 30 days'),
      w.transcode_pct != null ? stat(w.transcode_pct + '%', 'transcoded') : null);
    var days = w.days || [];
    var max = Math.max.apply(null, days.map(function (d) { return d.hours; }).concat([0.01]));
    var dLabel = function (d) { return new Date(d.date + 'T12:00:00').toLocaleDateString(undefined, { month: 'short', day: 'numeric' }); };
    var bars = el('div', { class: 'ur-bars', role: 'img', 'aria-label': 'Hours watched per day, last 30 days' }, days.map(function (d) {
      return el('i', { style: 'height:' + Math.max(3, Math.round(d.hours / max * 100)) + '%', class: d.hours ? '' : 'is-zero',
        title: new Date(d.date + 'T12:00:00').toLocaleDateString(undefined, { weekday: 'short', month: 'short', day: 'numeric' }) + ': ' + d.hours + ' h' });
    }));
    var ticks = days.length ? el('div', { class: 'ur-ticks', 'aria-hidden': 'true' },
      [0, Math.floor(days.length / 3), Math.floor(2 * days.length / 3), days.length - 1].map(function (i) { return el('span', { text: i === days.length - 1 ? 'Today' : dLabel(days[i]) }); })) : null;
    var chart = el('div', { class: 'ur-chart' }, el('span', { class: 'ur-chart__max', 'aria-hidden': 'true', text: (Math.round(max * 10) / 10) + 'h' }), bars, ticks);
    var topMax = Math.max.apply(null, (w.top || []).map(function (t) { return t.hours; }).concat([0.01]));
    var tops = (w.top || []).length ? el('ul', { class: 'ur-toplist' }, w.top.map(function (t) {
      return el('li', null, el('span', { class: 'ur-toplist__t', text: t.title, title: t.title }), el('span', { class: 'ur-toplist__bar' }, el('i', { style: 'width:' + Math.round(t.hours / topMax * 100) + '%' })),
        el('b', { text: t.hours + 'h' }));
    })) : el('p', { class: 'ur-none', text: 'Nothing in the last 30 days.' });
    var habits = el('div', { class: 'ur-habits' },
      el('div', null, el('p', { class: 'ur-eyebrow', text: 'Hours per day · last 30 days' }), chart),
      el('div', null, el('p', { class: 'ur-eyebrow', text: 'Most watched · last 30 days' }), tops));

    // Play history (pages through /history)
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
    var histSec = sec('Play history', (w.first_play ? 'since ' + day(w.first_play) + ' · ' : '') + 'newest first', el('div', null, table, histNote, more), 'ur-sec--wide');

    // Requests
    var reqs = p.requests || [];
    var reqSec = sec('Requests', reqs.length ? String(p.requests_total) + ' made through this site' : null,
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
          el('span', { class: 'ur-num ur-muted', text: stamp(r.at) }), el('span', { class: 'ur-tag ur-tag--' + st[1], text: st[0] }));
      })) : el('p', { class: 'ur-none', text: 'Nothing requested through this site yet.' }));

    var main = el('section', { class: 'ur-card ur-main', 'aria-label': 'What they watch' },
      el('div', { class: 'ur-main__head' }, el('div', null, el('h3', { class: 'ur-card__title', text: 'Watching' }),
        el('p', { class: 'ur-card__note', text: (w.first_play ? 'Since ' + day(w.first_play) : 'No plays yet') })), stats),
      habits, histSec, reqSec);

    profEl.replaceChildren(el('div', { class: 'ur-p3' }, rail, main));
    page_();
    if (window.gsUI.isPhone()) { window.scrollTo({ top: 0 }); }
  }
  var MTONE = { 'Direct play': 'ok', 'Direct stream': 'info', Transcode: 'warn' };
  function playRow(r) {
    var thumb = el('span', { class: 'ur-thumb', 'aria-hidden': 'true' });
    if (r.poster) { var im = new Image(); im.onload = function () { thumb.style.backgroundImage = 'url("' + r.poster + '")'; }; im.src = r.poster; }
    var watched = r.live ? 'Watching now' : hm(r.watched_min);
    return el('tr', { class: r.live ? 'is-live' : '' },
      el('td', { class: 'ur-num ur-nowrap ur-muted', text: stamp(r.started_at) }),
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
