/* Greystar Telemetry: signed-in user, roles, Users search, playback history and
   the loading splash. Works with dash-shim.js (window.dash, window.gsMe). */
(function () {
  'use strict';

  var root = document.getElementById('streams-app');
  var me = null;

  // ---------- helpers ----------
  var el = window.gsUI.el;   // shared helpers (ui.js)
  function icon(name, size) {
    return window.sdIcon ? window.sdIcon(name, size) : document.createTextNode('');
  }
  function api(method, path, body) { return window.gsUI.api(method, path, body, { cache: 'no-store' }); }
  function avatar(name, size) {
    var s = String(name || '?');
    var hash = Array.from(s).reduce(function (h, c) { return h + c.charCodeAt(0); }, 0) % 4;
    var letter = (s.replace(/[^A-Za-z0-9]/g, '')[0] || '?').toUpperCase();
    return el('span', { class: 'sd-avatar sd-avatar--' + hash + (size ? ' sd-avatar--' + size : ''), 'aria-hidden': 'true', text: letter });
  }
  var DAY = 86400000;
  function dayLabel(ts) {
    var d = new Date(ts * 1000);
    var today = new Date(); today.setHours(0, 0, 0, 0);
    var that = new Date(d); that.setHours(0, 0, 0, 0);
    var diff = Math.round((today - that) / DAY);
    if (diff === 0) return 'Today';
    if (diff === 1) return 'Yesterday';
    if (diff < 7) return d.toLocaleDateString(undefined, { weekday: 'long' });
    return d.toLocaleDateString(undefined, { weekday: 'short', month: 'short', day: 'numeric', year: d.getFullYear() === today.getFullYear() ? undefined : 'numeric' });
  }
  function timeLabel(ts) {
    return new Date(ts * 1000).toLocaleTimeString(undefined, { hour: 'numeric', minute: '2-digit' });
  }
  function ago(ts) { var w = window.gsUI.ago(ts); return w.charAt(0).toUpperCase() + w.slice(1); }   // at the start of a line
  function plural(n, one, many) { return n + ' ' + (n === 1 ? one : many); }
  var SECTION_LABEL = { streams: 'Live streams', mystreams: 'My streams', requests: 'Requests', servers: 'Servers', bandwidth: 'Bandwidth', viewing: 'When people watch', history: 'My history' };

  // ---------- loading splash ----------
  var splash = document.getElementById('splash');
  function hideSplash() {
    if (!splash || splash.hidden) return;
    splash.classList.add('is-done');
    document.dispatchEvent(new CustomEvent('gs:ready'));  // index.html plays the page-load build
    setTimeout(function () { splash.hidden = true; }, 350);
  }
  setTimeout(hideSplash, 8000);

  // ---------- roles ----------
  var ALL = ['streams', 'servers', 'bandwidth', 'viewing', 'history'];
  function applyRole() {
    root.classList.toggle('gs-admin', me.role === 'admin');
    root.classList.toggle('gs-viewer', me.role !== 'admin');
    ALL.forEach(function (s) { root.classList.toggle('gs-no-' + s, !window.dash.can(s)); });
    var dashSections = ['streams', 'servers', 'bandwidth', 'viewing'].filter(window.dash.can);
    root.classList.toggle('gs-only-history', dashSections.length === 0);
    var own = !!(window.dash.ownStreams && window.dash.ownStreams());
    root.classList.toggle('gs-own-streams', own);
    var t = document.getElementById('title');
    if (t) t.textContent = own ? 'Your streams' : 'Active streams';
    var gear = document.getElementById('gear');
    // Everyone gets Settings, Display (Appearance and the home layout); the stream card choices need streams (ui.css).
    if (gear) gear.hidden = false;
  }

  // ---------- user pill and menu ----------
  var menuOpen = false;
  var menuDetach = null;
  function renderUser() {
    var box = document.getElementById('user');
    if (!box || !me) return;
    if (menuDetach) { menuDetach(); menuDetach = null; }
    box.replaceChildren();
    var a = avatar(me.name, null);
    a.appendChild(el('span', { class: 'sd-avatar__on' }));
    var btn = el('button', { type: 'button', class: 'sd-user__btn', 'aria-haspopup': 'menu', 'aria-expanded': menuOpen ? 'true' : 'false', 'aria-controls': 'user-menu',
      'aria-label': me.name + ', account menu', onclick: function () { menuOpen = !menuOpen; renderUser(); if (menuOpen) { var f = document.querySelector('#user-menu [role="menuitem"]'); if (f) f.focus(); } } },
      a, el('span', { class: 'sd-user__text' },
        el('span', { class: 'sd-user__name', text: me.name }), el('br'),
        el('span', { class: 'sd-user__org', text: me.role === 'admin' ? (me.kind === 'local' ? 'Administrator' : 'Administrator · Plex') : 'Greystar Networks' })));
    box.appendChild(btn);
    if (!menuOpen) return;
    var items = [];
    if (me.kind !== 'local' && (me.role === 'admin' || window.dash.can('history'))) {
      items.push(el('button', { type: 'button', role: 'menuitem', class: 'gp-menu__item', onclick: function () { closeMenu(true); openHistory('me', me.name); } }, icon('history', 18), 'My playback history'));
    }
    if (me.role !== 'admin' && me.kind !== 'local' && mySub && mySub.configured && window.gsHome) {
      items.push(el('button', { type: 'button', role: 'menuitem', class: 'gp-menu__item', onclick: function () { closeMenu(); window.gsHome.show('subscription'); } }, icon('bookmark', 18), 'My subscription'));
    }
    if (window.gsPush) {   // push.js: turn alerts on for this phone or computer
      items.push(el('button', { type: 'button', role: 'menuitem', class: 'gp-menu__item', onclick: function () { closeMenu(); window.gsPush.open(); } }, icon('bookmark', 18), 'Phone & computer alerts'));
    }
    // Phones: Settings is here instead of the gear in the top bar (Glenn's pick 3A), which leaves room for the bell.
    if (window.gsUI.isPhone() && window.sdOpenSettings) {
      items.push(el('button', { type: 'button', role: 'menuitem', class: 'gp-menu__item', onclick: function () { closeMenu(); window.sdOpenSettings(true, true); } }, icon('sliders', 18), 'Settings'));
    }
    if (me.role === 'admin') {
      if (!(window.gsCards && window.gsCards.off('users'))) items.push(el('button', { type: 'button', role: 'menuitem', class: 'gp-menu__item', onclick: function () { closeMenu(); focusUsers(); } }, icon('users', 18), 'Users'));
      items.push(el('button', { type: 'button', role: 'menuitem', class: 'gp-menu__item', onclick: function () { closeMenu(); openSettingsTab('access'); } }, icon('sliders', 18), 'Access and logins'));
    }
    items.push(el('button', { type: 'button', role: 'menuitem', class: 'gp-menu__item', onclick: signOut }, icon('logout', 18), 'Sign out'));
    var menu = el('div', { class: 'gp-menu', id: 'user-menu', role: 'menu', 'aria-label': 'Account' },
      el('div', { class: 'gp-menu__who' }, el('b', { text: me.name }), me.email ? el('span', { text: me.email }) : null), items);
    menu.addEventListener('keydown', function (e) {
      var list = Array.prototype.slice.call(menu.querySelectorAll('[role="menuitem"]'));
      var i = list.indexOf(document.activeElement);
      if (e.key === 'Escape') { closeMenu(true); }
      else if (e.key === 'ArrowDown') { e.preventDefault(); list[(i + 1) % list.length].focus(); }
      else if (e.key === 'ArrowUp') { e.preventDefault(); list[(i - 1 + list.length) % list.length].focus(); }
    });
    // Phones: the shared bottom sheet over a dimmed page (the scrim only shows there, ui.css).
    var scrim = el('div', { class: 'gp-menu-scrim' });
    box.append(scrim, menu);
    menuDetach = window.gsUI.sheet(menu, { onClose: closeMenu, scrim: scrim, desktop: 'menu' });
  }
  // focus: put focus back on the account button (closing redraws it, so the old one is gone).
  function closeMenu(focus) {
    if (!menuOpen) return;
    menuOpen = false; renderUser();
    if (focus) accountButton().focus();
  }
  function accountButton() { return document.querySelector('#user .sd-user__btn') || document.body; }
  document.addEventListener('click', function (e) {
    var box = document.getElementById('user');
    // The click that opened the menu redrew the button, so its old target is detached: not an outside click.
    if (menuOpen && box && e.target.isConnected && !box.contains(e.target)) closeMenu();
  });
  function signOut() {
    api('POST', '/api/auth/logout').catch(function () {}).then(function () { window.location.replace('/login.html'); });
  }
  function openSettingsTab(t) {
    if (window.stOpenTab) window.stOpenTab(t);
    if (window.sdOpenSettings) window.sdOpenSettings(true);
    var dock = document.getElementById('settings-dock');
    if (dock) dock.scrollIntoView({ behavior: 'smooth', block: 'start' });
  }

  // ---------- history list (drawer and the viewer's own section) ----------
  function playItem(r, who) {   // who: a title's history, where each row is led by the person, not the title
    // The play icon always shows; the cover replaces it only once it has loaded, so a cover that cannot load
    // (server offline, item re-added) leaves the icon, not an empty dark box.
    var thumb = el('span', { class: 'gp-play__thumb', 'aria-hidden': 'true' });
    thumb.appendChild(icon('play', 18));
    if (r.poster) {
      var pic = new Image();
      pic.onload = function () { thumb.style.backgroundImage = 'url("' + r.poster + '")'; thumb.classList.add('has-art'); };
      pic.src = r.poster;
    }
    var meta = [r.server, r.player || r.device, timeLabel(r.started_at)];
    if (r.source === 'live') meta.push(r.live ? 'watching now' : (r.watched_min ? plural(r.watched_min, 'min', 'min') : 'under a minute'));
    if (r.method) meta.push(r.method);
    var tags = el('span', { class: 'gp-play__tags' });
    if (r.live) tags.appendChild(el('span', { class: 'gp-tag gp-tag--live' }, el('i', { 'aria-hidden': 'true' }), 'Live'));
    if (r.source === 'plex') tags.appendChild(el('span', { class: 'gp-tag', text: 'From Plex history' }));
    if (r.source === 'emby') tags.appendChild(el('span', { class: 'gp-tag', text: 'From Emby history' }));
    if (r.source === 'live' && r.progress_pct != null && !r.live) tags.appendChild(el('span', { class: 'gp-tag', text: Math.round(r.progress_pct) + '% watched' }));
    return el('li', { class: 'gp-play' + (r.live ? ' is-live' : '') }, thumb,
      el('span', { class: 'gp-play__main' },
        el('b', { class: 'gp-play__title', text: who ? (r.user || 'Unknown viewer') : (r.title || 'Unknown title') }),
        r.subtitle ? el('span', { class: 'gp-play__sub', text: r.subtitle }) : null,
        el('span', { class: 'gp-play__meta', text: meta.filter(Boolean).join(' · ') })),
      tags.childNodes.length ? tags : null);
  }
  function historyList(rows, into, who) {
    var lastDay = into.dataset.lastDay || '';
    var list = into.querySelector('ol:last-of-type');
    rows.forEach(function (r) {
      var d = dayLabel(r.started_at);
      if (d !== lastDay) {
        into.appendChild(el('h4', { class: 'gp-day', text: d }));
        list = el('ol', { class: 'gp-plays' });
        into.appendChild(list);
        lastDay = d;
      }
      list.appendChild(playItem(r, who));
    });
    into.dataset.lastDay = lastDay;
  }
  function statsBlock(stats) {
    if (!stats) return null;
    var tile = function (v, l) { return el('div', { class: 'gp-stat' }, el('b', { text: v }), el('span', { text: l })); };
    var block = el('div', { class: 'gp-stats' },
      tile(String(stats.plays_30d), 'Plays, 30 days'), tile(String(stats.hours_30d), 'Hours, 30 days'), tile(String(stats.plays_total), 'All plays'));
    var extra = el('div', { class: 'gp-extra' });
    if (stats.top_titles && stats.top_titles.length) {
      extra.appendChild(el('div', { class: 'gp-top' }, el('span', { class: 'gp-label', text: 'Most watched, 30 days' }),
        el('ol', null, stats.top_titles.map(function (t) { return el('li', null, el('span', { text: t.title }), el('small', { text: plural(t.plays, 'play', 'plays') })); }))));
    }
    if (stats.servers && stats.servers.length) {
      extra.appendChild(el('p', { class: 'gp-servers' }, el('span', { class: 'gp-label', text: 'Watches on' }), ' ' + stats.servers.join(', ')));
    }
    return el('div', null, block, extra.childNodes.length ? extra : null);
  }
  function emptyHistory(isSelf) {
    return el('div', { class: 'gp-empty' }, el('b', { text: 'No playback history yet' }),
      el('span', { text: isSelf ? 'Anything you play on a Greystar server shows up here.' : 'Plays are recorded from now on. Import Plex watch history in Settings, Access, to fill in the past.' }));
  }

  // A history view with paging: fetchPage(before) returns {rows}
  function pagedHistory(container, fetchPage, isSelf, opts) {
    opts = opts || {};
    var box = el('div', { class: 'gp-history' });
    var more = el('button', { type: 'button', class: 'st-btn gp-more', text: 'Show older plays', hidden: true });
    var status = el('p', { class: 'st-note', role: 'status' });
    var oldest = null;
    var total = 0;
    function page() {
      more.disabled = true; more.textContent = 'Loading…';
      return fetchPage(oldest).then(function (rows) {
        total += rows.length;
        if (!total) { box.replaceChildren(opts.empty ? opts.empty() : emptyHistory(isSelf)); more.hidden = true; return; }
        historyList(rows, box, opts.who);
        if (rows.length) oldest = rows[rows.length - 1].started_at;
        more.hidden = rows.length < 50;
        status.textContent = '';
      }).catch(function (e) {
        status.textContent = 'Could not load history: ' + e.message;
      }).finally(function () { more.disabled = false; more.textContent = 'Show older plays'; });
    }
    more.addEventListener('click', page);
    container.append(box, status, more);
    return page();
  }

  // ---------- subscription (Stripe) ----------
  var ZERO_DECIMAL = ['bif', 'clp', 'djf', 'gnf', 'jpy', 'kmf', 'krw', 'mga', 'pyg', 'rwf', 'ugx', 'vnd', 'vuv', 'xaf', 'xof', 'xpf'];
  function money(amount, currency) {
    var cur = (currency || 'usd').toUpperCase();
    var v = ZERO_DECIMAL.indexOf((currency || '').toLowerCase()) >= 0 ? amount : amount / 100;
    try { return new Intl.NumberFormat(undefined, { style: 'currency', currency: cur }).format(v); } catch (e) { return v.toFixed(2) + ' ' + cur; }
  }
  function day(ts) { return ts ? new Date(ts * 1000).toLocaleDateString(undefined, { month: 'short', day: 'numeric', year: 'numeric' }) : null; }
  var SUB_STATUS = {
    active: ['Active', 'ok'], trialing: ['Trial', 'ok'], past_due: ['Past due', 'warn'], unpaid: ['Unpaid', 'warn'],
    incomplete: ['Payment incomplete', 'warn'], paused: ['Paused', 'off'], canceled: ['Canceled', 'off'], incomplete_expired: ['Expired', 'off']
  };
  function subBadge(status) {
    var st = SUB_STATUS[status] || [status, 'off'];
    return el('span', { class: 'gp-subbadge gp-subbadge--' + st[1] }, el('i', { 'aria-hidden': 'true' }), st[0]);
  }
  function period(sub) {
    var every = sub.interval_count > 1 ? 'every ' + sub.interval_count + ' ' + sub.interval + 's' : sub.interval ? 'a ' + sub.interval : '';
    return money(sub.amount, sub.currency) + (every ? ' ' + every : '');
  }
  function whenLine(sub) {
    if (sub.status === 'canceled') return 'Ended ' + (day(sub.ended_at || sub.canceled_at) || '');
    if (sub.cancel_at_period_end || sub.cancel_at) return 'Ends ' + day(sub.cancel_at || sub.current_period_end) + ', will not renew';
    if (sub.status === 'trialing' && sub.trial_end) return 'Trial ends ' + day(sub.trial_end);
    if (sub.status === 'past_due' || sub.status === 'unpaid') return 'Payment is overdue' + (sub.current_period_end ? ' since ' + day(sub.current_period_end) : '');
    if (sub.current_period_end) return 'Renews ' + day(sub.current_period_end);
    return null;
  }
  function paymentLine(p) {
    if (!p) return null;
    var what = { succeeded: 'Paid', failed: 'Failed', pending: 'Pending', refunded: 'Refunded' }[p.status] || p.status;
    return el('p', { class: 'gp-sub__pay' + (p.status === 'failed' ? ' is-failed' : '') },
      el('span', { class: 'gp-label', text: 'Last payment' }), ' ' + money(p.amount, p.currency) + ' on ' + day(p.created) + ' · ', el('b', { text: what }));
  }
  // ---------- marked as paid by hand (admin: "I gave them a free month") ----------
  var DAYS30 = 30 * 86400;
  function dateValue(ts) {
    var d = new Date(ts * 1000);
    var pad = function (n) { return (n < 10 ? '0' : '') + n; };
    return d.getFullYear() + '-' + pad(d.getMonth() + 1) + '-' + pad(d.getDate());
  }
  function endOfDay(value) {      // the whole chosen day counts as paid, in the admin's own time
    var p = String(value || '').split('-');
    if (p.length !== 3) return 0;
    return Math.floor(new Date(+p[0], +p[1] - 1, +p[2], 23, 59, 59).getTime() / 1000);
  }
  // Defaults to the next payment date when Stripe knows one, else a month out.
  function defaultUntil(summary) {
    var mp = summary && summary.manual_paid;
    if (mp && mp.until) return mp.until;
    var next = summary && summary.next_payment;
    var now = Date.now() / 1000;
    return next && next > now ? next : now + DAYS30;
  }
  // The admin control on a person's card. ctx: { id, onChange }.
  function manualPaidBlock(summary, ctx) {
    var mp = summary && summary.manual_paid;
    var box = el('div', { class: 'gp-paid' + (mp ? ' is-on' : '') });
    var msg = el('p', { class: 'gp-paid__msg', hidden: true, role: 'status' });
    var date = el('input', { class: 'st-input gp-paid__date', type: 'date', value: dateValue(defaultUntil(summary)),
      'aria-label': 'Paid up to' });
    var note = el('input', { class: 'st-input gp-paid__note', type: 'text', maxlength: '200', autocomplete: 'off',
      value: (mp && mp.note) || '', placeholder: 'Why (optional), e.g. free month', 'aria-label': 'Why' });
    var save = el('button', { type: 'button', class: 'st-btn st-btn--primary', text: mp ? 'Change date' : 'Mark as paid' });
    var clear = mp ? el('button', { type: 'button', class: 'st-btn st-btn--quiet', text: 'Remove' }) : null;
    function busy(on, what) {
      save.disabled = on; if (clear) clear.disabled = on;
      save.textContent = on && what === 'save' ? 'Saving…' : mp ? 'Change date' : 'Mark as paid';
      if (clear) clear.textContent = on && what === 'clear' ? 'Removing…' : 'Remove';
    }
    function fail(e) {
      busy(false); msg.hidden = false; msg.className = 'gp-paid__msg st-msg st-msg--error'; msg.textContent = e.message;
    }
    save.addEventListener('click', function () {
      var until = endOfDay(date.value);
      if (!until) { fail(new Error('Pick a date first.')); return; }
      busy(true, 'save');
      api('POST', '/api/users/' + encodeURIComponent(ctx.id) + '/manual-paid', { until: until, note: note.value.trim() })
        .then(function (r) {
          if (window.gsUI.toast) window.gsUI.toast('Marked as paid until ' + day(until) + '.');
          ctx.onChange(r.billing);
        }).catch(fail);
    });
    if (clear) clear.addEventListener('click', function () {
      busy(true, 'clear');
      api('DELETE', '/api/users/' + encodeURIComponent(ctx.id) + '/manual-paid').then(function (r) {
        if (window.gsUI.toast) window.gsUI.toast('Payment checks apply again.');
        ctx.onChange(r.billing);
      }).catch(fail);
    });
    box.append(
      el('p', { class: 'gp-paid__eyebrow', text: 'Paid by hand' }),
      mp ? el('p', { class: 'gp-paid__state' },
        el('b', { text: 'Paid up to ' + day(mp.until) + '.' }),
        ' Nothing will chase this payment or pause their libraries until then.' + (mp.note ? ' (' + mp.note + ')' : ''))
        : el('p', { class: 'gp-paid__state', text: 'Giving them a free month? Set the date they are paid up to. '
          + 'Until then nothing asks them for payment and their libraries are never paused for an unpaid bill.' }),
      el('div', { class: 'gp-paid__row' }, el('label', { class: 'gp-paid__lbl', text: 'Paid up to' }), date, note, save, clear),
      msg);
    return box;
  }
  // The person's own card: tell them they are covered, with no admin controls.
  function manualPaidNote(summary) {
    var mp = summary && summary.manual_paid;
    if (!mp) return null;
    return el('p', { class: 'gp-sub__note', text: 'Your account is paid up to ' + day(mp.until)
      + '. Nothing is due before then, whatever the payment status above says.' });
  }

  // summary: from /api/me/subscription or /api/users/{id}. who: 'self' or 'admin'.
  // ctx (admin only): { id, onChange } for the "mark as paid by hand" control.
  function subscriptionCard(summary, who, ctx) {
    var self = who === 'self';
    var card = el('div', { class: 'gp-sub' + (self ? '' : ' gp-sub--light') });
    card.appendChild(el('p', { class: 'gp-eyebrow gp-sub__eyebrow', text: self ? 'Your subscription' : 'Subscription' }));
    var subs = (summary && summary.subscriptions) || [];
    if (!subs.length) {
      card.append(el('b', { class: 'gp-sub__plan', text: 'No subscription found' }),
        el('p', { class: 'gp-sub__note', text: self
          ? 'We could not find a subscription for ' + ((summary && summary.emails && summary.emails[0]) || 'your Plex email') + '. If you pay with a different email address, ask the administrator to link it.'
          : 'No Stripe customer matched ' + ((summary && summary.emails && summary.emails.join(', ')) || 'this person (no email on file)') + '. Link their Stripe email in Settings, Billing.' }));
      var pay0 = paymentLine(summary && summary.last_payment);
      if (pay0) card.appendChild(pay0);
      if (self) { var n0 = manualPaidNote(summary); if (n0) card.appendChild(n0); }
      if (ctx) card.appendChild(manualPaidBlock(summary, ctx));
      return card;
    }
    var main = subs[0];
    card.append(
      el('div', { class: 'gp-sub__top' }, el('b', { class: 'gp-sub__plan', text: main.plan }), subBadge(main.status)),
      el('p', { class: 'gp-sub__price', text: period(main) }));
    if (whenLine(main)) card.appendChild(el('p', { class: 'gp-sub__when', text: whenLine(main) }));
    subs.slice(1).forEach(function (sub) {
      card.appendChild(el('div', { class: 'gp-sub__more' }, el('span', { text: sub.plan + ' · ' + period(sub) }), subBadge(sub.status)));
    });
    var pay = paymentLine(summary.last_payment);
    if (pay) card.appendChild(pay);
    if (!self) {
      card.appendChild(el('p', { class: 'gp-sub__note', text: (summary.linked ? 'Linked by hand to ' : 'Matched by email ') + (summary.emails || []).join(', ') }));
    } else {
      var note = manualPaidNote(summary);
      if (note) card.appendChild(note);
    }
    if (ctx) card.appendChild(manualPaidBlock(summary, ctx));
    return card;
  }
  // Admin view of someone's subscription: redraws itself after the paid-by-hand control is used.
  function adminSubscriptionCard(summary, userId) {
    var wrap = el('div', { class: 'gp-subwrap' });
    function paint(s) { wrap.replaceChildren(subscriptionCard(s, 'admin', { id: userId, onChange: paint })); }
    paint(summary);
    return wrap;
  }
  var mySub = null;
  function loadMySubscription() {
    startServers();
    if (!me || me.kind === 'local') return;
    api('GET', '/api/me/subscription').then(function (r) { mySub = r; renderMySub(); if (window.gsHome) window.gsHome.refresh(); }).catch(function () {});
  }
  // For the viewer home (home.js): the subscription door reuses these.
  window.gsMySub = function () { return mySub; };
  window.gsSubBits = { period: function (x) { return period(x); }, when: function (x) { return whenLine(x); }, badge: function (x) { return subBadge(x); } };
  function renderMySub() {
    var box = document.getElementById('sub-card');
    if (!box) return;
    box.replaceChildren();
    // Admin without a subscription: nothing to show. A member always gets the card, so My subscription is never a
    // blank page; before Stripe is connected it says so.
    var show = mySub && (me.role === 'admin' ? mySub.configured && mySub.status !== 'none' : true);
    box.hidden = !show;
    if (!show) return;
    if (!mySub.configured) {
      box.appendChild(el('div', { class: 'gp-sub' }, el('p', { class: 'gp-eyebrow gp-sub__eyebrow', text: 'Your subscription' }),
        el('b', { class: 'gp-sub__plan', text: 'Nothing to show yet' }),
        el('p', { class: 'gp-sub__note', text: 'Subscription details are not connected to this site yet. Ask the administrator if you have a question about your plan.' })));
      return;
    }
    box.appendChild(subscriptionCard(mySub, 'self'));
  }

  // ---------- your servers (viewers): Online or Offline, and for how long ----------
  var srvData = null, srvSkew = 0, srvBoxes = [], srvTimer = null;
  function ago2(sec) { return window.gsUI.duration(sec); }
  function serverTile(s) {
    var nowSec = (Date.now() + srvSkew) / 1000;
    var down = s.online === false, known = s.online != null;
    var shape = down ? el('span', { class: 'gp-srv__sq', 'aria-hidden': 'true' }) : el('span', { class: 'gp-srv__dot' + (known ? '' : ' is-unknown'), 'aria-hidden': 'true' });
    var tile = el('li', { class: 'gp-srv' + (down ? ' is-down' : '') },
      el('span', { class: 'gp-srv__name', text: s.name }),
      el('span', { class: 'gp-srv__state' }, shape, down ? 'Offline' : known ? 'Online' : 'Checking'));
    if (s.since && known) {
      tile.appendChild(el('span', { class: 'gp-srv__for', text: (down ? 'Down for ' : 'Up for ') + ago2(nowSec - s.since) }));
      if (down) {
        var at = new Date(s.since * 1000);
        var sameDay = new Date().toDateString() === at.toDateString();
        tile.appendChild(el('span', { class: 'gp-srv__note', text: 'Since ' + (sameDay ? '' : at.toLocaleDateString(undefined, { month: 'short', day: 'numeric' }) + ', ')
          + at.toLocaleTimeString(undefined, { hour: 'numeric', minute: '2-digit' }) + '. Titles on ' + s.name + ' will not play until it is back.' }));
      }
    }
    return tile;
  }
  function serversCard(compact) {
    var box = el('div', { class: 'gp-srvcard' + (compact ? ' gp-srvcard--compact' : '') });
    srvBoxes.push(box);
    paintServers(box);
    loadServers();
    return box;
  }
  function paintServers(box) {
    var list = (srvData && srvData.servers) || [];
    box.hidden = !list.length;
    box.replaceChildren(el('p', { class: 'gp-eyebrow', text: list.length === 1 ? 'Your server' : 'Your servers' }),
      el('ul', { class: 'gp-srvlist' }, list.map(serverTile)),
      el('p', { class: 'gp-srvcard__foot', text: 'Only the servers shared with you.' }));
  }
  function loadServers() {
    if (!me || me.role === 'admin') return Promise.resolve();
    return api('GET', '/api/me/servers').then(function (r) {
      srvData = r;
      srvSkew = r.now ? r.now * 1000 - Date.now() : 0;
      paintSeg();
      if (window.sdRedrawNewest) window.sdRedrawNewest();
    }).catch(function () {});
  }
  // Glenn's pick B: viewers see their servers at the end of the lime Live now bar, not in a card.
  // All up: a quiet "Your servers ● ATLAS ● ORION-3 All up". Any down: the end turns red and says which, for how
  // long and since when. app.js puts this element at the end of the bar on every redraw (gsServerSeg).
  var srvSeg = null;
  function paintSeg() {
    var list = (srvData && srvData.servers) || [];
    if (!srvSeg) return;
    srvSeg.hidden = !list.length;
    var root = document.querySelector('.gs-app');
    if (root) root.classList.toggle('has-srvseg', !!list.length);
    if (!list.length) return;
    var nowSec = (Date.now() + srvSkew) / 1000;
    var down = list.filter(function (x) { return x.online === false; });
    var up = list.filter(function (x) { return x.online !== false; });
    srvSeg.classList.toggle('is-down', down.length > 0);
    var dot = function (cls) { return el('span', { class: cls, 'aria-hidden': 'true' }); };
    var put = function () {  // replaceChildren with lists flattened and empty parts left out
      var kids = [];
      Array.prototype.slice.call(arguments).forEach(function (k) { (Array.isArray(k) ? k : [k]).forEach(function (x) { if (x) kids.push(x); }); });
      srvSeg.replaceChildren.apply(srvSeg, kids);
    };
    if (down.length) {
      var first = down[0];
      var since = first.since ? new Date(first.since * 1000) : null;
      var long = first.since ? ago2(nowSec - first.since) : '';
      var what = down.length === 1 ? first.name + ' is down' : down.length + ' servers are down';
      put(dot('sd-srvseg__sq'),
        el('b', { class: 'sd-srvseg__what', text: what }),
        down.length === 1 && long ? el('span', { class: 'sd-srvseg__long', text: 'for ' + long }) : null,
        down.length === 1 && since ? el('span', { class: 'sd-srvseg__since', text: 'since ' + since.toLocaleTimeString(undefined, { hour: 'numeric', minute: '2-digit' }) }) : null,
        down.length > 1 ? el('span', { class: 'sd-srvseg__long', text: down.map(function (x) { return x.name + (x.since ? ' ' + ago2(nowSec - x.since) : ''); }).join(', ') }) : null,
        up.length ? el('span', { class: 'sd-srvseg__rest', text: up.length === 1 ? up[0].name + ' up' : up.length + ' others up' }) : null,
        el('span', { class: 'sd-srvseg__short', text: down.length === 1 ? first.name + ' down' + (long ? ' ' + long : '') : down.length + ' down' }));
      srvSeg.setAttribute('aria-label', what + (long ? ' for ' + long : '') + '.');
    } else {
      put(el('span', { class: 'sd-srvseg__lbl', text: list.length === 1 ? 'Your server' : 'Your servers' }),
        list.map(function (x) {
          return el('span', { class: 'sd-srvseg__srv', title: x.name + ': online' + (x.since ? ', up for ' + ago2(nowSec - x.since) : '') }, dot('sd-srvseg__dot'), el('span', { class: 'sd-srvseg__name', text: x.name }));
        }),
        el('span', { class: 'sd-srvseg__all', text: list.length === 1 ? 'Up' : 'All up' }),
        el('span', { class: 'sd-srvseg__short', text: list.length === 1 ? list[0].name + ' up' : list.length + ' servers up' }));
      srvSeg.setAttribute('aria-label', (list.length === 1 ? 'Your server is' : 'Your ' + list.length + ' servers are') + ' up.');
    }
  }
  function startServers() {
    if (!me || me.role === 'admin' || me.kind !== 'plex' || srvSeg) return;
    srvSeg = el('div', { class: 'sd-srvseg', role: 'status', hidden: true });
    loadServers();
    if (!srvTimer) srvTimer = setInterval(function () { loadServers(); }, 60000);
    setInterval(paintSeg, 30000);
  }
  window.gsServerSeg = function () { return srvSeg && !srvSeg.hidden ? srvSeg : null; };
  window.gsServersCard = function () { return null; };

  // ---------- history drawer ----------
  var drawer = document.getElementById('hist');
  var lastFocus = null;
  var drawerDetach = null;
  function closeHistory() {
    if (!drawer || drawer.hidden) return;
    drawer.hidden = true;
    if (drawerDetach) { drawerDetach(); drawerDetach = null; }
    // Opened from the account menu, whose items are gone now: back to the account button.
    var to = fromMenu ? accountButton() : lastFocus && lastFocus.isConnected ? lastFocus : null;
    fromMenu = false;
    if (to && to.focus) to.focus();
  }
  var fromMenu = false;
  function openHistory(id, name) {
    if (!drawer) return;
    lastFocus = document.activeElement;
    fromMenu = !!(lastFocus && lastFocus.closest && lastFocus.closest('#user-menu'));
    closeMenu();
    var panel = drawer.querySelector('.gp-drawer__panel');
    panel.replaceChildren();
    var close = el('button', { type: 'button', class: 'gp-drawer__close', 'aria-label': 'Close history', onclick: closeHistory }, icon('close', 18));
    var head = el('div', { class: 'gp-drawer__head' }, avatar(name, 'lg'),
      el('div', { class: 'gp-drawer__who' }, el('p', { class: 'gp-eyebrow', text: 'Playback history' }), el('h2', { id: 'hist-title', text: name || 'Viewer' })));
    var body = el('div', { class: 'gp-drawer__body' });
    panel.append(close, head, body);
    drawer.hidden = false;
    if (!drawerDetach) drawerDetach = window.gsUI.sheet(panel, { onClose: closeHistory });   // page held still; phones: swipe down
    close.focus();
    var isSelf = id === 'me';
    var info = isSelf ? api('GET', '/api/me/history?limit=50') : api('GET', '/api/users/' + encodeURIComponent(id));
    info.then(function (r) {
      var u = r.user || {};
      var sub = [];
      if (u.username && u.username !== u.name) sub.push('@' + u.username);
      if (u.email && me.role === 'admin') sub.push(u.email);
      var who = head.querySelector('.gp-drawer__who');
      if (u.name) who.querySelector('h2').textContent = u.name;
      if (sub.length) who.appendChild(el('p', { class: 'gp-drawer__sub', text: sub.join(' · ') }));
      var tags = el('div', { class: 'gp-tags' });
      if (u.admin) tags.appendChild(el('span', { class: 'gp-tag gp-tag--admin', text: 'Administrator' }));
      if (u.owner) tags.appendChild(el('span', { class: 'gp-tag', text: 'Server owner' }));
      if (u.shared && !u.owner) tags.appendChild(el('span', { class: 'gp-tag', text: 'Shared user' }));
      if (u.emby) tags.appendChild(el('span', { class: 'gp-tag', text: 'Emby member' }));
      if (u.disabled) tags.appendChild(el('span', { class: 'gp-tag gp-tag--off', text: 'Access off' }));
      if (tags.childNodes.length) who.appendChild(tags);
      var s = statsBlock(r.stats);
      if (s) body.appendChild(s);
      if (!isSelf && me.role === 'admin' && r.billing) {
        body.appendChild(adminSubscriptionCard(r.billing, u.id));
      }
      if (!isSelf && me.role === 'admin' && !u.admin) {
        var access = (u.sections || []).map(function (k) { return SECTION_LABEL[k] || k; });
        body.appendChild(el('div', { class: 'gp-access' },
          el('span', null, el('span', { class: 'gp-label', text: 'Can see' }), ' ' + (u.disabled ? 'Nothing, access is off' : access.length ? access.join(', ') : 'Nothing yet')),
          el('button', { type: 'button', class: 'st-btn st-btn--quiet', text: 'Change access', onclick: function () {
            closeHistory(); if (window.stFocusUser) window.stFocusUser(u.id); openSettingsTab('access');
          } })));
      }
      var first = isSelf ? r.rows : null;
      return pagedHistory(body, function (before) {
        if (first && before == null) { var f = first; first = null; return Promise.resolve(f); }
        var q = '?limit=50' + (before ? '&before=' + before : '');
        return api('GET', (isSelf ? '/api/me/history' : '/api/users/' + encodeURIComponent(id) + '/history') + q).then(function (x) { return x.rows; });
      }, isSelf);
    }).catch(function (e) {
      body.appendChild(el('p', { class: 'st-msg st-msg--error', role: 'alert' }, el('b', { text: 'Error: ' }), e.message));
    });
  }
  // ---------- one title's history: the show or movie name on a stream card opens this ----------
  function openTitle(r) {
    if (!drawer || !r || !r.title) return;
    lastFocus = document.activeElement;
    fromMenu = false;
    closeMenu();
    var isMovie = r.kind === 'Movie';
    var hasEpisode = !isMovie && !!r.subtitle;
    var everyone = me && me.role === 'admin';
    var panel = drawer.querySelector('.gp-drawer__panel');
    panel.replaceChildren();
    var close = el('button', { type: 'button', class: 'gp-drawer__close', 'aria-label': 'Close history', onclick: closeHistory }, icon('close', 18));
    var badge = el('span', { class: 'gp-titleicon', 'aria-hidden': 'true' }, icon('play', 22));
    var sub = el('p', { class: 'gp-drawer__sub' });
    var head = el('div', { class: 'gp-drawer__head' }, badge,
      el('div', { class: 'gp-drawer__who' }, el('p', { class: 'gp-eyebrow', text: everyone ? 'Play history' : 'Your play history' }), el('h2', { id: 'hist-title', text: r.title }), sub));
    var seg = hasEpisode ? el('div', { class: 'gp-seg', role: 'group', 'aria-label': 'Which plays to show' }) : null;
    var body = el('div', { class: 'gp-drawer__body' });
    panel.append(close, head);
    if (seg) panel.appendChild(seg);
    panel.appendChild(body);
    drawer.hidden = false;
    if (!drawerDetach) drawerDetach = window.gsUI.sheet(panel, { onClose: closeHistory });
    close.focus();
    var turn = 0;
    function show(episode) {
      var mine = ++turn;
      if (seg) Array.prototype.forEach.call(seg.children, function (b) { b.setAttribute('aria-pressed', String((b.dataset.ep === '1') === !!episode)); });
      sub.textContent = isMovie ? (r.subtitle ? 'Movie · ' + r.subtitle : 'Movie') : episode ? r.subtitle : 'Every episode';
      body.replaceChildren(el('p', { class: 'st-note', role: 'status', text: 'Loading…' }));
      var q = '?title=' + encodeURIComponent(r.title) + (r.kind ? '&kind=' + encodeURIComponent(r.kind) : '') +
        (isMovie && /^\d{4}$/.test(r.subtitle || '') ? '&year=' + r.subtitle : '') + (episode ? '&episode=' + encodeURIComponent(r.subtitle) : '');
      api('GET', '/api/titles/history' + q + '&limit=50').then(function (x) {
        if (mine !== turn) return;
        body.replaceChildren();
        var st = x.stats || {};
        if (st.plays) {
          var tile = function (v, l) { return el('div', { class: 'gp-stat' }, el('b', { text: String(v) }), el('span', { text: l })); };
          body.appendChild(el('div', { class: 'gp-stats' }, tile(st.plays, st.plays === 1 ? 'Play' : 'Plays'),
            everyone ? tile(st.people, st.people === 1 ? 'Person' : 'People') : st.episodes != null ? tile(st.episodes, st.episodes === 1 ? 'Episode' : 'Episodes') : null,
            tile(st.hours, 'Hours watched')));
          if (st.first_play) body.appendChild(el('p', { class: 'gp-servers' }, el('span', { class: 'gp-label', text: 'First played' }), ' ' + day(st.first_play),
            everyone && st.episodes != null ? ' · ' + plural(st.episodes, 'episode', 'episodes') + ' played' : ''));
        }
        var first = x.rows;
        return pagedHistory(body, function (before) {
          if (first && before == null) { var f = first; first = null; return Promise.resolve(f); }
          return api('GET', '/api/titles/history' + q + '&limit=50&before=' + before).then(function (y) { return y.rows; });
        }, !everyone, { who: everyone, empty: function () {
          return el('div', { class: 'gp-empty' }, el('b', { text: 'No plays recorded yet' }),
            el('span', { text: (everyone ? 'Nobody has' : 'You have not') + ' played ' + (episode ? 'this episode' : 'this') + ' before. A stream that is playing now shows up here within a minute.' }));
        } });
      }).catch(function (e) {
        if (mine !== turn) return;
        body.replaceChildren(el('p', { class: 'st-msg st-msg--error', role: 'alert' }, el('b', { text: 'Error: ' }), e.message));
      });
    }
    if (seg) {
      seg.append(el('button', { type: 'button', class: 'gp-seg__btn', 'data-ep': '0', text: 'Whole show', onclick: function () { show(false); } }),
        el('button', { type: 'button', class: 'gp-seg__btn', 'data-ep': '1', text: 'This episode', onclick: function () { show(true); } }));
    }
    show(false);
  }
  function canOpenTitle(r) {
    return !!(me && r && r.title && (me.role === 'admin' || (me.kind !== 'local' && (window.dash.can('history') || window.dash.can('mystreams') || window.dash.can('streams')))));
  }

  if (drawer) {
    drawer.addEventListener('click', function (e) { if (e.target === drawer) closeHistory(); });
    drawer.addEventListener('keydown', function (e) {
      if (e.key === 'Escape') { closeHistory(); return; }
      if (e.key !== 'Tab') return;
      var f = Array.prototype.slice.call(drawer.querySelectorAll('button, [href], input, [tabindex]:not([tabindex="-1"])')).filter(function (x) { return !x.disabled && x.offsetParent; });
      if (!f.length) return;
      if (e.shiftKey && document.activeElement === f[0]) { e.preventDefault(); f[f.length - 1].focus(); }
      else if (!e.shiftKey && document.activeElement === f[f.length - 1]) { e.preventDefault(); f[0].focus(); }
    });
  }

  // ---------- people section: Users (admin) or My history (viewer) ----------
  function focusUsers() {
    var card = document.getElementById('people-card');
    // Admins have the Users page (users.js) now; the old search card stays for anyone without it.
    if (document.getElementById('users-page')) { window.gsUI.go('#/users'); return; }
    if (window.sdGoTab) window.sdGoTab('people');
    if (card) card.scrollIntoView({ behavior: 'smooth', block: 'start' });
    if (picker) setTimeout(function () { picker.focus(); }, 300);
  }
  function renderPeople() {
    var card = document.getElementById('people-card');
    if (!card || !me) return;
    card.replaceChildren();
    // Admins: the Users page (#/users, users.js) replaces the search card at the foot of the dashboard.
    if (me.role === 'admin') { if (document.getElementById('users-page')) { card.hidden = true; return; } return renderUsers(card); }
    if (!window.dash.can('history')) { card.hidden = true; return; }
    card.hidden = false;
    card.append(el('div', { class: 'sd-sec-head' }, el('h2', { class: 'sd-sec-title', id: 'people-title', text: 'My history' })));
    if (me.kind === 'local') return;
    api('GET', '/api/me/history?limit=50').then(function (r) {
      var s = statsBlock(r.stats);
      var wrap = el('div', { class: 'gp-mine' });
      if (s) wrap.appendChild(s);
      card.appendChild(wrap);
      var first = r.rows;
      pagedHistory(wrap, function (before) {
        if (first && before == null) { var f = first; first = null; return Promise.resolve(f); }
        return api('GET', '/api/me/history?limit=50' + (before ? '&before=' + before : '')).then(function (x) { return x.rows; });
      }, true);
    }).catch(function (e) {
      card.appendChild(el('p', { class: 'st-msg st-msg--error', role: 'alert' }, el('b', { text: 'Error: ' }), e.message));
    });
  }
  let picker = null;
  let usersLoadedAt = 0;
  function renderUsers(card) {
    card.hidden = false;
    if (!picker) {
      picker = window.gsUserPicker({ idPrefix: 'people', icon: icon, onPick: function (p) { openHistory(p.key, p.name); } });
      // Opening the search with a list older than a minute fetches a fresh one.
      picker.el.addEventListener('focusin', function () { if (Date.now() - usersLoadedAt > 60000) loadUsers(); });
    }
    var sub = el('span', { class: 'gp-finder__sub', id: 'people-sub' });
    card.replaceChildren(el('div', { class: 'gp-finder', 'aria-labelledby': 'people-title' },
      el('div', { class: 'gp-finder__head' }, el('h2', { class: 'sd-sec-title', id: 'people-title', text: 'Users' }), sub),
      picker.el,
      el('p', { class: 'sd-hint', text: 'Pick someone to open their playback history. The list groups people by the Plex server they are on.' })));
    loadUsers();
  }
  function loadUsers() {
    usersLoadedAt = Date.now();
    api('GET', '/api/users?limit=5000').then(function (r) {
      picker.setData({
        servers: r.servers || [],
        people: (r.rows || []).map(function (u) {
          return { key: u.id, name: u.name || u.username || 'Plex user', username: u.username, email: u.email, servers: u.servers || [],
            plays_30d: u.plays_30d, admin: u.admin, disabled: u.disabled, owner: u.owner, billing: u.billing_status, manualPaid: u.manual_paid_until };
        })
      });
      var sub = document.getElementById('people-sub');
      if (sub) sub.textContent = plural(picker.count(), 'person', 'people') + ' on ' + plural(picker.serverCount(), 'server', 'servers');
    }).catch(function (e) {
      var sub = document.getElementById('people-sub');
      if (sub) sub.textContent = 'Could not load people: ' + e.message;
    });
  }
  // Pick up new people now and then (sync runs every 6 hours, new viewers appear as they stream).
  setInterval(function () { if (picker && Date.now() - usersLoadedAt > 5 * 60000 && !document.hidden) loadUsers(); }, 60000);

  // ---------- public API for the page ----------
  window.gsPeople = {
    canOpen: function (r) { return !!(me && me.role === 'admin' && r && r.user_id); },
    openHistory: openHistory,
    openTitle: openTitle,
    adminSubscriptionCard: adminSubscriptionCard,   // the Users page's Billing card (users.js)
    // The title on a stream card, as a button that opens that show or movie's play history.
    titleButton: function (r) {
      if (!canOpenTitle(r)) return null;
      var b = document.createElement('button');
      b.type = 'button';
      b.className = 'gp-namebtn gp-titlebtn';
      b.textContent = r.title;
      b.setAttribute('aria-label', r.title + ', see play history');
      b.addEventListener('click', function (e) { e.stopPropagation(); openTitle(r); });
      b.addEventListener('keydown', function (e) { e.stopPropagation(); });
      return b;
    },
    nameButton: function (r, cls, tag) {
      if (!window.gsPeople.canOpen(r)) return null;
      var b = document.createElement('button');
      b.type = 'button';
      b.className = 'gp-namebtn ' + (cls || '');
      b.textContent = r.user;
      var page = !!document.getElementById('users-page');   // admins: the person's page on Users (users.js)
      b.title = page ? 'See everything about ' + r.user : 'See ' + r.user + '’s playback history';
      b.setAttribute('aria-label', r.user + (page ? ', open their user page' : ', see playback history'));
      b.addEventListener('click', function (e) {
        e.stopPropagation();
        if (page) window.gsUI.go('#/users/' + encodeURIComponent(r.user_id)); else openHistory(r.user_id, r.user);
      });
      b.addEventListener('keydown', function (e) { e.stopPropagation(); });
      return b;
    }
  };

  function start(detail) {
    me = detail;
    applyRole();
    renderUser();
    renderPeople();
    loadMySubscription();
    setInterval(function () { if (!document.hidden) loadMySubscription(); }, 5 * 60000);
  }
  if (window.gsMe) start(window.gsMe);
  else document.addEventListener('gs:me', function (e) { start(e.detail); }, { once: true });
  if (window.dash) window.dash.onData(function () { if (window.dash.loaded && window.dash.loaded()) hideSplash(); });
})();
