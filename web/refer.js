/* Refer a friend (Glenn's pick, Dec 2 2026): concept B's progress pill on the viewer home, concept A's ladder page.
   GET /api/referrals/me (app/referrals.py) gives the member's personal link (/r/<code>), their friends and where they
   stand. A friend counts after keeping their subscription 60 days; 2 = half price, 5 = free. Nothing here changes a
   price: Glenn applies rewards by hand. The page is a viewer-home view (#/refer, home.js), with the Home button.
     window.gsRefer.pill(where)  the pill, filled in when the numbers arrive ('door' under Search, 'hub' under the hero)
     window.gsRefer.render()     draw the page into #vrefer */
(function () {
  'use strict';
  var box = document.getElementById('vrefer');
  if (!box || !window.gsUI) return;
  var el = window.gsUI.el;
  var cache = null;
  var TINTS = ['#fcccd4', '#cfe6f5', '#e3d8f6', '#f6e3c4', '#d7f0dc'];

  function load(fresh) {
    if (!fresh && cache && cache.until > Date.now()) return cache.p;
    var p = fetch('/api/referrals/me', { credentials: 'same-origin', headers: { Accept: 'application/json' } }).then(function (r) {
      if (!r.ok) throw new Error('HTTP ' + r.status);
      return r.json();
    });
    cache = { p: p, until: Date.now() + 60000 };
    p.catch(function () { cache = null; });
    return p;
  }
  function svg(paths, size, width) {
    var ns = 'http://www.w3.org/2000/svg', s = document.createElementNS(ns, 'svg');
    [['width', size || 16], ['height', size || 16], ['viewBox', '0 0 24 24'], ['fill', 'none'], ['stroke', 'currentColor'], ['stroke-width', width || 2],
      ['stroke-linecap', 'round'], ['stroke-linejoin', 'round'], ['aria-hidden', 'true']].forEach(function (a) { s.setAttribute(a[0], a[1]); });
    paths.forEach(function (d) {
      var p = d.charAt(0) === 'c' ? document.createElementNS(ns, 'circle') : document.createElementNS(ns, 'path');
      if (d.charAt(0) === 'c') { var b = d.slice(1).split(','); p.setAttribute('cx', b[0]); p.setAttribute('cy', b[1]); p.setAttribute('r', b[2]); } else p.setAttribute('d', d);
      s.appendChild(p);
    });
    return s;
  }
  var ICON = {
    person: function () { return svg(['c9,8,4', 'M2 21c0-3.9 3.1-7 7-7s7 3.1 7 7', 'M19 8v6M16 11h6'], 15); },
    share: function () { return svg(['M12 3v13M7 8l5-5 5 5', 'M5 13v6h14v-6'], 16, 1.8); }
  };
  function plural(n, one, many) { return n + ' ' + (n === 1 ? one : many); }
  function day(ts) { return new Date(ts * 1000).toLocaleDateString(undefined, { month: 'short', day: 'numeric' }); }
  function money(cents, cur) { var n = (cents / 100).toFixed(2); return (cur || 'usd') === 'usd' ? '$' + n : n + ' ' + String(cur).toUpperCase(); }
  function level(d, lv) { return (d.levels || []).filter(function (x) { return x.level === lv; })[0] || {}; }
  function soonest(d) {
    var w = (d.friends || []).filter(function (f) { return f.state === 'waiting'; });
    w.sort(function (a, b) { return a.counts_on - b.counts_on; });
    return w[0] || null;
  }
  function halfText(d) {
    if (!d.price) return 'half price';
    return 'half price: ' + money(d.price.amount, d.price.currency) + ' \u2192 ' + money(Math.round(d.price.amount / 2), d.price.currency) + ' a ' + (d.price.interval || 'month');
  }

  // ---------- the pill ----------
  function pillWords(d) {
    var n = d.counted || 0;
    if (n >= 5) return level(d, 5).applied ? 'Free for life' : 'Free: being set up';
    if (n >= 2) return (level(d, 2).applied ? 'Half price' : 'Half price earned') + ' \u00b7 ' + (5 - n) + ' more for free';
    if (!n && !d.waiting) return 'Get your link';
    return (2 - n) + ' more for half price';
  }
  function segs(d) {
    var n = d.counted || 0, w = d.waiting || 0;
    return el('span', { class: 'rf-pill__segs', 'aria-hidden': 'true' }, [1, 2, 3, 4, 5].map(function (i) {
      var c = i <= n ? 'on' : i <= n + w ? 'half' : '';
      if (i === 2 || i === 5) c += ' goal';
      return el('i', { class: c.trim() || null });
    }));
  }
  function pill(where) {
    var a = el('a', { class: 'rf-pill' + (where === 'hub' ? ' rf-pill--hub' : ''), href: '#/refer' },
      el('span', { class: 'rf-pill__i' }, ICON.person()), 'Refer a friend');
    a.addEventListener('click', function (e) { e.stopPropagation(); });   // the door around it opens Requests
    load().then(function (d) {
      a.append(el('span', { class: 'rf-pill__sep', 'aria-hidden': 'true' }), segs(d), el('span', { class: 'rf-pill__sub', text: pillWords(d) }));
      a.setAttribute('aria-label', 'Refer a friend: ' + pillWords(d) + '. ' + plural(d.counted || 0, 'friend counts', 'friends count') + '.');
    }).catch(function () {});
    return a;
  }

  // ---------- the page ----------
  function ladder(d) {
    var counted = (d.friends || []).filter(function (f) { return f.state === 'counted'; }).sort(function (a, b) { return (a.counted_at || 0) - (b.counted_at || 0); });
    var waiting = (d.friends || []).filter(function (f) { return f.state === 'waiting'; }).sort(function (a, b) { return a.counts_on - b.counts_on; });
    var people = counted.concat(waiting), n = counted.length;
    var stops = [1, 2, 3, 4, 5].map(function (i) {
      var f = people[i - 1], cls = 'rf-dot';
      if (i <= n) cls += ' rf-dot--done'; else if (f) cls += ' rf-dot--wait';
      if (i === 2 || i === 5) cls += ' rf-dot--goal';
      var lbl = i === 2 ? el('span', { class: 'rf-flag', text: 'Half price' }) : i === 5 ? el('span', { class: 'rf-flag rf-flag--ink', text: 'Free' }) : null;
      return el('div', { class: 'rf-stop' }, el('span', { class: cls, text: String(i) }),
        lbl || el('span', { class: 'rf-stop__lbl', text: f ? f.name : '\u00a0' }),
        el('span', { class: 'rf-stop__sub', text: f ? (i <= n ? (lbl ? f.name + ' \u00b7 counts' : 'counts') : (lbl ? f.name + ' \u00b7 ' : '') + 'day ' + f.day) : '' }));
    });
    var next = waiting[0];
    var fill = n ? 20 * (Math.min(n, 5) - 1) + (next && n < 5 ? 20 * next.day / d.count_days : 0) : 0;
    return el('div', { class: 'rf-ladder', role: 'img', 'aria-label': plural(n, 'friend counts', 'friends count') + ' of 5. Half price at 2, free at 5.' },
      el('span', { class: 'rf-ladder__fill', style: 'width:' + Math.min(80, fill).toFixed(1) + '%' }), stops);
  }
  function status(d) {
    var n = d.counted || 0, next = soonest(d), out = [];
    if (n >= 5) {
      out.push(el('b', { text: plural(n, 'friend counts', 'friends count') + '. ' }), 'Your subscription is free for the life of the server. ');
      out.push(level(d, 5).applied ? 'It is set on your subscription.' : 'We are setting it up on your subscription now.');
    } else if (n >= 2) {
      out.push(el('b', { text: 'Half price is yours. ' }), level(d, 2).applied ? 'It is set on your subscription. ' : 'We are setting it up on your subscription now. ');
      out.push((5 - n) + ' more for free' + (next ? ': ' + next.name + ' counts on ' + day(next.counts_on) + '.' : '.'));
    } else {
      out.push(el('b', { text: plural(n, 'friend counts', 'friends count') + '. ' }));
      if (next) {
        out.push(next.name + ' counts on ', el('b', { text: day(next.counts_on) }));
        out.push(n + 1 >= 2 ? [', and then you\u2019re at ', el('b', { text: halfText(d) }), '.'] : '.');
      } else {
        out.push('Share your link: ' + (2 - n) + ' more and you\u2019re at ', el('b', { text: halfText(d) }), '.');
      }
    }
    return el('p', { class: 'rf-status' }, out);
  }
  function linkCard(d) {
    var card = el('section', { class: 'rf-card rf-card--yellow', 'aria-labelledby': 'rf-link-h' },
      el('span', { class: 'rf-eyebrow', text: 'Your link' }), el('h2', { class: 'rf-h2', id: 'rf-link-h', text: 'Send this to a friend' }));
    if (!d.eligible) {
      card.append(el('p', { class: 'rf-off' }, el('b', { text: 'Your link turns on while you have an active subscription. ' }),
        'Friends who sign up while it is off are not counted.'));
      return card;
    }
    var field = el('input', { type: 'text', readonly: true, value: d.link, 'aria-label': 'Your sign-up link', onfocus: function () { field.select(); } });
    var copy = el('button', { type: 'button', class: 'rf-btn rf-btn--soft', text: 'Copy' });
    copy.addEventListener('click', function () {
      var done = function () { copy.textContent = 'Copied'; setTimeout(function () { copy.textContent = 'Copy'; }, 1800); };
      if (navigator.clipboard && navigator.clipboard.writeText) navigator.clipboard.writeText(d.link).then(done, function () { field.select(); document.execCommand('copy'); done(); });
      else { field.select(); document.execCommand('copy'); done(); }
    });
    card.append(el('div', { class: 'rf-link' }, field, copy));
    if (navigator.share) {
      card.append(el('div', { class: 'rf-btns' }, el('button', { type: 'button', class: 'rf-btn', onclick: function () {
        navigator.share({ title: 'Join me on Greystar', text: 'Movies and shows through Plex. Sign up with my link:', url: d.link }).catch(function () {});
      } }, ICON.share(), 'Share link')));
    }
    card.append(el('p', { class: 'rf-small rf-muted', text: 'It opens the sign-up page. They sign in with Plex, pay, and get access right away. We never email them.' }));
    return card;
  }
  function friendRow(f, i) {
    var tag = f.state === 'counted' ? 'Counts' : f.state === 'lost' ? 'Didn\u2019t stay'
      : Math.max(0, Math.ceil((f.counts_on - Date.now() / 1000) / 86400)) + ' days to go';
    var line = f.state === 'counted' ? 'Signed up ' + day(f.started) + ' \u00b7 stayed past 60 days'
      : f.state === 'lost' ? 'Stopped on day ' + (f.lost_day || 0)
      : 'Signed up ' + day(f.started) + ' \u00b7 day ' + f.day + ' of 60';
    return el('li', { class: 'rf-row' },
      el('span', { class: 'rf-av', style: 'background:' + TINTS[i % TINTS.length], 'aria-hidden': 'true', text: (f.name.replace(/[^A-Za-z0-9]/g, '')[0] || '?').toUpperCase() }),
      el('span', { class: 'rf-who' }, el('b', null, f.name, f.email ? el('small', { text: ' \u00b7 ' + f.email }) : null), el('span', { text: line }),
        f.state === 'waiting' ? el('span', { class: 'rf-bar', 'aria-hidden': 'true' }, el('i', { style: 'width:' + Math.round(100 * f.day / 60) + '%' })) : null),
      el('span', { class: 'rf-tag rf-tag--' + f.state, text: tag }));
  }
  function friendsCard(d) {
    var list = d.friends || [];
    var head = el('div', { class: 'rf-head2' }, el('h2', { class: 'rf-h2', text: 'Your friends' }),
      list.length ? el('span', { class: 'rf-small rf-muted', text: plural(d.counted || 0, 'friend counts', 'friends count') + ' \u00b7 ' + (d.waiting || 0) + ' on the way' }) : null);
    return el('section', { class: 'rf-card', 'aria-label': 'Your friends' }, head,
      list.length ? el('ul', { class: 'rf-list' }, list.map(friendRow)) : el('p', { class: 'rf-empty', text: 'Nobody yet. Friends show up here once they sign up with your link.' }),
      list.length ? el('p', { class: 'rf-small rf-muted', text: 'Friends show up here once they sign up with your link.' }) : null);
  }
  function rules() {
    var items = [
      'Send a friend your link. They sign up and pay through it, and they\u2019re matched to you.',
      ['They count once they\u2019ve kept their subscription for ', el('b', { text: '60 days' }), '. After that they always count.'],
      [el('b', { text: '2 friends' }), ': your subscription is half price for as long as you keep it.'],
      [el('b', { text: '5 friends' }), ': your subscription is free for the life of the server. You need an active subscription to refer.']
    ];
    return el('section', { class: 'rf-card', 'aria-label': 'How it counts' }, el('span', { class: 'rf-eyebrow', text: 'How it counts' }),
      el('ol', { class: 'rf-rules' }, items.map(function (t, i) { return el('li', null, el('i', { text: String(i + 1) }), el('span', null, t)); })));
  }
  function render() {
    box.replaceChildren(el('p', { class: 'rf-muted', text: 'Loading\u2026' }));
    load(true).then(function (d) {
      box.replaceChildren(
        el('div', { style: 'display:flex;flex-direction:column;gap:10px' },
          el('h1', { class: 'rf-h1', text: 'Bring 2 friends, pay half. Bring 5, pay nothing.' }),
          el('p', { class: 'rf-lead', text: 'Share your link. A friend counts once they sign up with it and keep their subscription for 60 days. Discounts last as long as your subscription does.' })),
        el('section', { class: 'rf-card', 'aria-label': 'Your progress' }, el('span', { class: 'rf-cut', 'aria-hidden': 'true' }),
          el('span', { class: 'rf-eyebrow', text: 'Your progress' }), ladder(d), status(d)),
        el('div', { class: 'rf-grid' }, linkCard(d), friendsCard(d)),
        rules());
    }).catch(function () {
      box.replaceChildren(el('p', { class: 'rf-empty', text: 'Your referrals could not be loaded right now. Try again in a minute.' }));
    });
  }
  window.gsRefer = { pill: pill, render: render, load: load };
})();
