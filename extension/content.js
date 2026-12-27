/* X Pistol 2.0 – content script (vanilla JS, no dependencies) */
(function () {
  'use strict';

  if (window.__xPistolLoaded) return;
  window.__xPistolLoaded = true;

  const XP = self.XP;
  // X's new web app dropped data-testid; match the outermost <article> (quotes are nested ones).
  const TWEET_SEL = 'article:not(article article)';
  const TAU = Math.PI * 2;
  const MAX_HIDDEN = 3000;
  const DEBRIS = {
    low:    { rays: 5,  chips: 8 },
    normal: { rays: 7,  chips: 16 },
    high:   { rays: 10, chips: 28 }
  };

  let S = Object.assign({}, XP.DEFAULTS);
  let lang = 'en';
  let curWeapon = null;
  let ammo = 0;
  let reloading = false;
  let reloadTimer = 0;
  let combo = 0;
  let lastKillAt = 0;
  let downBlocked = false;
  let downTimer = 0;
  let shootingTimer = 0;
  let lastX = 0, lastY = 0, movePending = false;
  let msgTimer = 0;
  let onlineHandle = null;

  const hiddenIds = new Set();
  const pendingHidden = new Set();
  const states = new WeakMap();
  const listeners = [];
  let host, shadow, hud, lockBox, fxLayer, styleEl, observer;
  let statsPending = { total: 0, today: 0, best: 0 };
  let statsTimer = 0, hiddenTimer = 0, scanTimer = 0;

  /* ---------------------------------------------------------------- helpers */

  const clamp = (v, a, b) => Math.min(b, Math.max(a, v));
  const rand = (a, b) => a + Math.random() * (b - a);
  const T = (k) => XP.t(k, lang);

  function alive() {
    try { return !!(chrome.runtime && chrome.runtime.id); } catch (e) { return false; }
  }

  function on(target, type, fn, opts) {
    target.addEventListener(type, fn, opts);
    listeners.push([target, type, fn, opts]);
  }

  // Called when the extension was reloaded/updated: leave the page completely clean.
  function cleanup() {
    listeners.forEach(function (l) { l[0].removeEventListener(l[1], l[2], l[3]); });
    listeners.length = 0;
    if (observer) observer.disconnect();
    [host, fxLayer, styleEl].forEach(function (n) { if (n) n.remove(); });
    document.documentElement.classList.remove('xp-on', 'xp-shooting');
    document.querySelectorAll('[data-xp-hidden]').forEach(function (a) { a.removeAttribute('data-xp-hidden'); });
    window.__xPistolLoaded = false;
  }

  function guard() {
    if (alive()) return true;
    cleanup();
    return false;
  }

  function isTyping() {
    const el = document.activeElement;
    if (!el) return false;
    const tag = el.tagName;
    return tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT' || el.isContentEditable ||
      el.getAttribute('role') === 'textbox';
  }

  function tweetFrom(node) {
    return node instanceof Element ? node.closest(TWEET_SEL) : null;
  }

  function isOurs(e) {
    const path = e.composedPath ? e.composedPath() : [];
    return path.indexOf(host) !== -1;
  }

  function parseStatus(url) {
    const m = (url || '').match(/^(?:https?:\/\/(?:www\.)?(?:x|twitter)\.com)?\/([A-Za-z0-9_]{1,15})\/status\/(\d+)/);
    return m && m[1] !== 'i' ? { id: m[2], handle: m[1].toLowerCase() } : null;
  }

  function getInfo(article) {
    // New web app: the post wrapper carries the permalink in data-href.
    const wrap = article.closest('[data-href*="/status/"]');
    const fromWrap = wrap && parseStatus(wrap.getAttribute('data-href'));
    if (fromWrap) return fromWrap;

    let first = null;
    for (const a of article.querySelectorAll('a[href*="/status/"]')) {
      if (a.closest('article') !== article) continue; // skip links of a quoted post
      const info = parseStatus(a.getAttribute('href'));
      if (!info) continue;
      if (a.querySelector('time')) return info;
      if (!first) first = info;
    }
    return first || { id: null, handle: null };
  }

  function ownHandle() {
    const a = document.querySelector('a[data-testid="AppTabBar_Profile_Link"]');
    const h = a && (a.getAttribute('href') || '').replace(/^\//, '').split('/')[0];
    return h ? h.toLowerCase() : null;
  }

  function isProtected(info) {
    if (!info.handle) return false;
    if (S.protectedAccounts.indexOf(info.handle) !== -1) return true;
    return S.protectOwn && info.handle === ownHandle();
  }

  function reducedMotion() {
    return S.reducedEffects || (window.matchMedia && matchMedia('(prefers-reduced-motion: reduce)').matches);
  }

  function findBg(el) {
    for (let n = el; n && n.nodeType === 1; n = n.parentElement) {
      const c = getComputedStyle(n).backgroundColor;
      if (c && c !== 'transparent' && !/rgba\(\s*\d+,\s*\d+,\s*\d+,\s*0\s*\)/.test(c)) return c;
    }
    return '#000';
  }

  /* ---------------------------------------------------------------- sound */

  const Sound = (function () {
    let ctx = null, master = null, noiseBuf = null;

    function init() {
      if (ctx) { if (ctx.state === 'suspended') ctx.resume(); return true; }
      const AC = window.AudioContext || window.webkitAudioContext;
      if (!AC) return false;
      ctx = new AC();
      const comp = ctx.createDynamicsCompressor();
      master = ctx.createGain();
      master.connect(comp);
      comp.connect(ctx.destination);
      const len = ctx.sampleRate;
      noiseBuf = ctx.createBuffer(1, len, ctx.sampleRate);
      const d = noiseBuf.getChannelData(0);
      for (let i = 0; i < len; i++) d[i] = Math.random() * 2 - 1;
      return true;
    }

    function ready(force) {
      if ((!S.sound && !force) || !init()) return false;
      master.gain.value = S.volume * 0.8;
      return true;
    }

    function noise(t, dur, type, f0, f1, vol, dest) {
      const src = ctx.createBufferSource();
      src.buffer = noiseBuf;
      const f = ctx.createBiquadFilter();
      f.type = type;
      f.frequency.setValueAtTime(f0, t);
      f.frequency.exponentialRampToValueAtTime(Math.max(20, f1), t + dur);
      const g = ctx.createGain();
      g.gain.setValueAtTime(vol, t);
      g.gain.exponentialRampToValueAtTime(0.001, t + dur);
      src.connect(f); f.connect(g); g.connect(dest || master);
      src.start(t, Math.random() * 0.5, dur + 0.05);
    }

    function tone(t, dur, type, f0, f1, vol) {
      const o = ctx.createOscillator();
      o.type = type;
      o.frequency.setValueAtTime(f0, t);
      o.frequency.exponentialRampToValueAtTime(Math.max(20, f1), t + dur);
      const g = ctx.createGain();
      g.gain.setValueAtTime(vol, t);
      g.gain.exponentialRampToValueAtTime(0.001, t + dur);
      o.connect(g); g.connect(master);
      o.start(t); o.stop(t + dur + 0.02);
    }

    return {
      shot: function (kind, force) {
        if (!ready(!!force)) return;
        const t = ctx.currentTime;
        if (kind === 'shotgun') {
          noise(t, 0.34, 'lowpass', 5000, 200, 1.0);
          tone(t, 0.28, 'sine', 120, 30, 1.0);
        } else if (kind === 'sniper') {
          noise(t, 0.09, 'highpass', 3000, 6000, 0.7);
          noise(t, 0.55, 'lowpass', 3500, 120, 0.9);
          tone(t, 0.4, 'sine', 90, 28, 0.9);
        } else if (kind === 'hammer') {
          tone(t, 0.2, 'sine', 140, 40, 1.0);
          noise(t, 0.09, 'lowpass', 1400, 300, 0.7);
        } else {
          noise(t, 0.15, 'lowpass', 6000, 300, 0.8);
          tone(t, 0.12, 'sine', 170, 45, 0.8);
        }
      },
      glass: function () {
        if (!ready()) return;
        const t = ctx.currentTime;
        noise(t, 0.3, 'highpass', 4000, 9000, 0.35);
        for (let i = 0; i < 14; i++) {
          tone(t + rand(0, 0.14), rand(0.06, 0.22), 'triangle', rand(2400, 8000), rand(1800, 5000), rand(0.04, 0.12));
        }
      },
      empty: function () {
        if (!ready()) return;
        const t = ctx.currentTime;
        tone(t, 0.04, 'square', 900, 500, 0.15);
      },
      reload: function () {
        if (!ready()) return;
        const t = ctx.currentTime;
        tone(t, 0.05, 'square', 600, 300, 0.2);
        tone(t + 0.3, 0.07, 'square', 450, 200, 0.25);
      },
      deny: function () {
        if (!ready()) return;
        const t = ctx.currentTime;
        tone(t, 0.12, 'sine', 520, 380, 0.18);
        tone(t + 0.1, 0.16, 'sine', 380, 300, 0.18);
      }
    };
  })();

  /* ---------------------------------------------------------------- persistence */

  function today() { return new Date().toLocaleDateString('en-CA'); }

  function queueStats(best) {
    statsPending.total++;
    statsPending.today++;
    statsPending.best = Math.max(statsPending.best, best);
    clearTimeout(statsTimer);
    statsTimer = setTimeout(flushStats, 700);
  }

  async function flushStats() {
    if (!alive()) return;
    const p = statsPending;
    statsPending = { total: 0, today: 0, best: 0 };
    try {
      const d = await chrome.storage.local.get({ xpStats: { total: 0, best: 0, date: '', today: 0 } });
      const s = d.xpStats;
      const day = today();
      if (s.date !== day) { s.date = day; s.today = 0; }
      s.total += p.total;
      s.today += p.today;
      s.best = Math.max(s.best, p.best);
      await chrome.storage.local.set({ xpStats: s });
    } catch (e) { /* extension context gone */ }
  }

  function queueHidden(id) {
    pendingHidden.add(id);
    clearTimeout(hiddenTimer);
    hiddenTimer = setTimeout(flushHidden, 400);
  }

  async function flushHidden() {
    if (!alive() || !pendingHidden.size) return;
    const add = Array.from(pendingHidden);
    pendingHidden.clear();
    try {
      const d = await chrome.storage.local.get({ xpHidden: [] });
      const list = d.xpHidden.filter(function (x) { return add.indexOf(x) === -1; }).concat(add);
      await chrome.storage.local.set({ xpHidden: list.slice(-MAX_HIDDEN) });
    } catch (e) { /* ignore */ }
  }

  async function loadHidden() {
    try {
      const d = await chrome.storage.local.get({ xpHidden: [] });
      hiddenIds.clear();
      d.xpHidden.forEach(function (x) { hiddenIds.add(x); });
    } catch (e) { /* ignore */ }
  }

  /* ---------------------------------------------------------------- hiding shattered tweets */

  function scanHidden() {
    if (!S.keepHidden) {
      document.querySelectorAll('[data-xp-hidden]').forEach(function (a) { a.removeAttribute('data-xp-hidden'); });
      return;
    }
    const arts = document.querySelectorAll(TWEET_SEL);
    for (const art of arts) {
      const cur = art.getAttribute('data-xp-hidden');
      const info = getInfo(art);
      if (cur !== null) {
        // X may recycle DOM nodes for a different tweet: drop a stale mark.
        if (cur !== 'noid' && cur !== info.id) art.removeAttribute('data-xp-hidden');
        continue;
      }
      if (info.id && hiddenIds.has(info.id) && !states.has(art)) art.setAttribute('data-xp-hidden', info.id);
    }
    document.querySelectorAll('[data-xp-hidden]').forEach(function (a) {
      if (!a.matches(TWEET_SEL)) a.removeAttribute('data-xp-hidden');
    });
  }

  function scheduleScan() {
    if (scanTimer) return;
    scanTimer = setTimeout(function () {
      scanTimer = 0;
      if (guard()) scanHidden();
    }, 150);
  }

  /* ---------------------------------------------------------------- UI (HUD, lock box, fx layer) */

  const HUD_CSS = `
    :host { all: initial; }
    * { box-sizing: border-box; }
    .hud { position: fixed; left: 16px; bottom: 16px; display: flex; align-items: center; gap: 10px;
      padding: 8px 14px 8px 8px; background: rgba(15,20,25,.9); color: #e7e9ea;
      border: 1px solid rgba(255,255,255,.14); border-radius: 16px; pointer-events: auto; cursor: default;
      font: 600 13px/1.2 system-ui, "Segoe UI", Tahoma, sans-serif; user-select: none;
      box-shadow: 0 6px 24px rgba(0,0,0,.45); backdrop-filter: blur(8px); transition: opacity .2s; }
    .hud.off { opacity: .6; }
    .hud.rtl { padding: 8px 8px 8px 14px; direction: rtl; }
    .pw { width: 30px; height: 30px; border-radius: 50%; border: 0; background: #f4212e; color: #fff;
      font-size: 15px; cursor: pointer; display: grid; place-items: center; padding: 0; }
    .hud.off .pw { background: #536471; }
    .wi { width: 30px; height: 30px; cursor: pointer; filter: drop-shadow(0 1px 1px rgba(0,0,0,.6)); }
    .col { display: flex; flex-direction: column; gap: 6px; min-width: 92px; }
    .name { font-size: 12px; }
    .pips { display: flex; gap: 3px; min-height: 10px; align-items: center; }
    .pip { width: 5px; height: 11px; border-radius: 1px; background: #ffd60a; }
    .pip.off { background: rgba(255,255,255,.18); }
    .inf { font-size: 15px; line-height: 10px; color: #ffd60a; }
    .msg { font-size: 11px; color: #ffb4b4; min-height: 11px; white-space: nowrap; }
    .lock { position: fixed; display: none; border: 2px solid rgba(244,33,46,.95); border-radius: 12px;
      background: rgba(244,33,46,.07); box-shadow: 0 0 0 1px rgba(0,0,0,.35), 0 0 18px rgba(244,33,46,.35);
      pointer-events: none; }
    .lock.safe { border-color: rgba(0,186,124,.95); background: rgba(0,186,124,.07);
      box-shadow: 0 0 0 1px rgba(0,0,0,.35), 0 0 18px rgba(0,186,124,.35); }
    .combo { position: fixed; top: 84px; left: 50%; transform: translateX(-50%); pointer-events: none;
      font: 900 30px/1 system-ui, "Segoe UI", Tahoma, sans-serif; color: #ffd60a; letter-spacing: 1px;
      text-shadow: 0 2px 0 #b45309, 0 0 18px rgba(255,150,0,.7); opacity: 0; white-space: nowrap; }
  `;

  function build() {
    host = document.createElement('div');
    host.id = 'xp-host';
    host.style.cssText = 'all:initial;position:fixed;inset:0;z-index:2147483646;pointer-events:none;';
    shadow = host.attachShadow({ mode: 'open' });
    shadow.innerHTML =
      '<style>' + HUD_CSS + '</style>' +
      '<div class="lock"></div>' +
      '<div class="combo"></div>' +
      '<div class="hud">' +
        '<button class="pw" type="button">&#9211;</button>' +
        '<img class="wi" alt="">' +
        '<div class="col"><div class="name"></div><div class="pips"></div><div class="msg"></div></div>' +
      '</div>';
    hud = shadow.querySelector('.hud');
    lockBox = shadow.querySelector('.lock');
    document.documentElement.appendChild(host);

    fxLayer = document.createElement('div');
    fxLayer.id = 'xp-fx';
    fxLayer.style.cssText = 'position:fixed;left:0;top:0;width:0;height:0;z-index:2147483645;pointer-events:none;';
    document.documentElement.appendChild(fxLayer);

    styleEl = document.createElement('style');
    styleEl.id = 'xp-style';
    document.head.appendChild(styleEl);

    shadow.querySelector('.pw').addEventListener('click', function () {
      XP.setSettings({ enabled: !S.enabled });
      S.enabled = !S.enabled;
      applySettings();
    });
    shadow.querySelector('.wi').addEventListener('click', nextWeapon);
  }

  function cursorCss() {
    const w = S.weapon;
    const hs = XP.HOTSPOTS[w];
    const norm = chrome.runtime.getURL('cursors/' + XP.cursorFile(w, false));
    const fire = chrome.runtime.getURL('cursors/' + XP.cursorFile(w, true));
    const all = S.cursorOnlyOnTweets
      ? ['html.xp-on ' + TWEET_SEL, 'html.xp-on ' + TWEET_SEL + ' *']
      : ['html.xp-on', 'html.xp-on *'];
    const shoot = S.cursorOnlyOnTweets
      ? ['html.xp-on.xp-shooting ' + TWEET_SEL, 'html.xp-on.xp-shooting ' + TWEET_SEL + ' *']
      : ['html.xp-on.xp-shooting', 'html.xp-on.xp-shooting *'];
    return all.join(',') + '{cursor:url("' + norm + '") ' + hs[0] + ' ' + hs[1] + ', crosshair !important}' +
      shoot.join(',') + '{cursor:url("' + fire + '") ' + hs[0] + ' ' + hs[1] + ', crosshair !important}' +
      '[data-xp-hidden]{display:none !important}';
  }

  function hudRender() {
    if (!hud) return;
    const w = XP.WEAPONS[S.weapon];
    hud.style.display = S.showHud ? 'flex' : 'none';
    hud.classList.toggle('off', !S.enabled);
    hud.classList.toggle('rtl', lang === 'fa');
    hud.querySelector('.wi').src = chrome.runtime.getURL('cursors/' + XP.cursorFile(S.weapon, false));
    hud.querySelector('.wi').title = T('hud_switch');
    hud.querySelector('.pw').title = T('hud_toggle');
    hud.querySelector('.name').textContent = T('w_' + S.weapon);
    const pips = hud.querySelector('.pips');
    if (!isFinite(w.clip) || S.infiniteAmmo) {
      pips.innerHTML = '<span class="inf">&#8734;</span>';
    } else {
      let h = '';
      for (let i = 0; i < w.clip; i++) h += '<i class="pip' + (i < ammo ? '' : ' off') + '"></i>';
      pips.innerHTML = h;
    }
    const msg = hud.querySelector('.msg');
    if (!msgTimer) {
      msg.textContent = !S.enabled ? T('hud_off') : reloading ? T('hud_reloading') : '';
    }
  }

  function toast(text) {
    if (!hud) return;
    const msg = hud.querySelector('.msg');
    msg.textContent = text;
    clearTimeout(msgTimer);
    msgTimer = setTimeout(function () { msgTimer = 0; hudRender(); }, 1400);
  }

  function showCombo(n) {
    const el = shadow && shadow.querySelector('.combo');
    if (!el || n < 2) return;
    el.textContent = T('hud_combo') + ' ×' + n;
    el.getAnimations().forEach(function (a) { a.cancel(); });
    el.animate([
      { opacity: 0, transform: 'translateX(-50%) scale(.6)' },
      { opacity: 1, transform: 'translateX(-50%) scale(1.15)', offset: 0.2 },
      { opacity: 1, transform: 'translateX(-50%) scale(1)', offset: 0.7 },
      { opacity: 0, transform: 'translateX(-50%) scale(1) translateY(-14px)' }
    ], { duration: 1400, easing: 'ease-out' });
  }

  function applySettings() {
    lang = XP.resolveLang(S.lang);
    document.documentElement.classList.toggle('xp-on', S.enabled);
    if (!S.enabled) document.documentElement.classList.remove('xp-shooting');
    if (styleEl) styleEl.textContent = cursorCss();
    if (curWeapon !== S.weapon) {
      curWeapon = S.weapon;
      clearTimeout(reloadTimer);
      reloading = false;
      ammo = XP.WEAPONS[S.weapon].clip;
    }
    if (!S.enabled) hideLock();
    hudRender();
    scanHidden();
  }

  /* ---------------------------------------------------------------- target lock overlay */

  function hideLock() { if (lockBox) lockBox.style.display = 'none'; }

  function updateLock() {
    movePending = false;
    if (!guard()) return;
    if (!S.enabled || !S.targetLock) { hideLock(); return; }
    const art = tweetFrom(document.elementFromPoint(lastX, lastY));
    if (!art) { hideLock(); return; }
    const r = art.getBoundingClientRect();
    const safe = isProtected(getInfo(art));
    lockBox.classList.toggle('safe', safe);
    lockBox.style.cssText = 'display:block;left:' + (r.left + 1) + 'px;top:' + (r.top + 1) + 'px;width:' +
      (r.width - 2) + 'px;height:' + (r.height - 2) + 'px;';
  }

  function scheduleLock() {
    if (movePending) return;
    movePending = true;
    requestAnimationFrame(updateLock);
  }

  /* ---------------------------------------------------------------- cracks */

  function stateFor(article) {
    let st = states.get(article);
    if (!st) {
      st = { hp: S.hitsToBreak, svg: null, group: null };
      states.set(article, st);
    }
    return st;
  }

  function addCracks(article, ix, iy, amount) {
    const st = stateFor(article);
    const rect = article.getBoundingClientRect();
    const w = rect.width, h = rect.height;
    const NS = 'http://www.w3.org/2000/svg';
    if (!st.svg) {
      if (getComputedStyle(article).position === 'static') article.style.position = 'relative';
      st.svg = document.createElementNS(NS, 'svg');
      st.svg.setAttribute('viewBox', '0 0 ' + w + ' ' + h);
      st.svg.setAttribute('preserveAspectRatio', 'none');
      st.svg.style.cssText = 'position:absolute;left:0;top:0;width:100%;height:100%;pointer-events:none;z-index:5;';
      article.appendChild(st.svg);
    }
    const x0 = clamp(ix - rect.left, 0, w), y0 = clamp(iy - rect.top, 0, h);
    let d = '';
    const rays = Math.round(5 + amount * 2 + Math.random() * 3);
    for (let i = 0; i < rays; i++) {
      let ang = rand(0, TAU), x = x0, y = y0;
      const len = rand(70, 240) * (0.7 + amount * 0.25);
      let run = 0;
      d += 'M' + x.toFixed(1) + ' ' + y.toFixed(1);
      while (run < len && x > -10 && y > -10 && x < w + 10 && y < h + 10) {
        const step = rand(12, 28);
        ang += rand(-0.4, 0.4);
        x += Math.cos(ang) * step;
        y += Math.sin(ang) * step;
        run += step;
        d += 'L' + x.toFixed(1) + ' ' + y.toFixed(1);
        if (Math.random() < 0.22) {
          const ba = ang + rand(-1.1, 1.1), bl = rand(10, 30);
          d += 'M' + x.toFixed(1) + ' ' + y.toFixed(1) + 'L' + (x + Math.cos(ba) * bl).toFixed(1) + ' ' +
            (y + Math.sin(ba) * bl).toFixed(1) + 'M' + x.toFixed(1) + ' ' + y.toFixed(1);
        }
      }
    }
    const dark = document.createElementNS(NS, 'path');
    dark.setAttribute('d', d);
    dark.setAttribute('fill', 'none');
    dark.setAttribute('stroke', 'rgba(0,0,0,.45)');
    dark.setAttribute('stroke-width', '3');
    const light = document.createElementNS(NS, 'path');
    light.setAttribute('d', d);
    light.setAttribute('fill', 'none');
    light.setAttribute('stroke', 'rgba(255,255,255,.92)');
    light.setAttribute('stroke-width', '1.2');
    const hole = document.createElementNS(NS, 'circle');
    hole.setAttribute('cx', x0); hole.setAttribute('cy', y0); hole.setAttribute('r', 3.5);
    hole.setAttribute('fill', 'rgba(0,0,0,.75)');
    hole.setAttribute('stroke', 'rgba(255,255,255,.9)');
    st.svg.appendChild(dark); st.svg.appendChild(light); st.svg.appendChild(hole);
  }

  /* ---------------------------------------------------------------- fx: shards, chips, flash */

  const parts = [];
  let rafId = 0, lastT = 0;
  const GRAVITY = 1700;

  function tick(now) {
    const dt = Math.min(0.033, (now - lastT) / 1000);
    lastT = now;
    for (let i = parts.length - 1; i >= 0; i--) {
      const p = parts[i];
      p.t += dt;
      if (p.t < p.delay) continue;
      const age = p.t - p.delay;
      p.vy += GRAVITY * dt;
      p.x += p.vx * dt; p.y += p.vy * dt; p.r += p.vr * dt;
      const fade = age > p.life * 0.65 ? Math.max(0, 1 - (age - p.life * 0.65) / (p.life * 0.35)) : 1;
      p.el.style.transform = 'translate(' + p.x.toFixed(1) + 'px,' + p.y.toFixed(1) + 'px) rotate(' + p.r.toFixed(3) + 'rad)';
      p.el.style.opacity = fade;
      if (age >= p.life) { p.el.remove(); parts.splice(i, 1); }
    }
    rafId = parts.length ? requestAnimationFrame(tick) : 0;
  }

  function addPart(p) {
    p.t = 0; p.x = 0; p.y = 0; p.r = 0;
    parts.push(p);
    fxLayer.appendChild(p.el);
    if (!rafId) { lastT = performance.now(); rafId = requestAnimationFrame(tick); }
  }

  function flash(x, y, power) {
    const el = document.createElement('div');
    const size = 46 * power;
    el.style.cssText = 'position:absolute;left:' + (x - size / 2) + 'px;top:' + (y - size / 2) + 'px;width:' + size +
      'px;height:' + size + 'px;border-radius:50%;background:radial-gradient(circle,#fff 0%,rgba(255,214,10,.85) 35%,rgba(255,120,0,0) 70%);';
    fxLayer.appendChild(el);
    const a = el.animate([{ transform: 'scale(.3)', opacity: 1 }, { transform: 'scale(1.5)', opacity: 0 }],
      { duration: 220, easing: 'ease-out' });
    a.onfinish = function () { el.remove(); };
    const ring = document.createElement('div');
    ring.style.cssText = 'position:absolute;left:' + (x - 20) + 'px;top:' + (y - 20) + 'px;width:40px;height:40px;' +
      'border-radius:50%;border:2px solid rgba(255,255,255,.8);';
    fxLayer.appendChild(ring);
    ring.animate([{ transform: 'scale(.2)', opacity: .9 }, { transform: 'scale(2.6)', opacity: 0 }],
      { duration: 380, easing: 'ease-out' }).onfinish = function () { ring.remove(); };
  }

  function floatText(x, y, text) {
    const el = document.createElement('div');
    el.textContent = text;
    el.style.cssText = 'position:absolute;left:' + x + 'px;top:' + y + 'px;transform:translate(-50%,-50%);' +
      'font:900 22px system-ui,sans-serif;color:#ffd60a;text-shadow:0 2px 0 #b45309,0 0 10px rgba(255,150,0,.8);';
    fxLayer.appendChild(el);
    el.animate([{ opacity: 1, transform: 'translate(-50%,-50%)' }, { opacity: 0, transform: 'translate(-50%,-190%)' }],
      { duration: 800, easing: 'ease-out' }).onfinish = function () { el.remove(); };
  }

  function makeClone(article, w, h) {
    const clone = article.cloneNode(true);
    clone.removeAttribute('data-testid');
    clone.removeAttribute('data-xp-hidden');
    clone.removeAttribute('id');
    clone.querySelectorAll('[data-testid]').forEach(function (n) { n.removeAttribute('data-testid'); });
    clone.querySelectorAll('video, audio, iframe, [id]').forEach(function (n) {
      if (n.tagName === 'VIDEO' || n.tagName === 'AUDIO' || n.tagName === 'IFRAME') n.remove();
      else n.removeAttribute('id');
    });
    clone.style.cssText += ';margin:0;position:relative;width:' + w + 'px;height:' + h + 'px;box-sizing:border-box;visibility:visible;';
    return clone;
  }

  function fadeOut(article, done) {
    article.style.setProperty('visibility', 'hidden', 'important');
    const ghost = makeClone(article, article.offsetWidth, article.offsetHeight);
    const r = article.getBoundingClientRect();
    const wrap = document.createElement('div');
    wrap.style.cssText = 'position:absolute;left:' + r.left + 'px;top:' + r.top + 'px;width:' + r.width + 'px;height:' +
      r.height + 'px;overflow:hidden;background:' + findBg(article) + ';';
    wrap.appendChild(ghost);
    fxLayer.appendChild(wrap);
    wrap.animate([{ opacity: 1, transform: 'scale(1)' }, { opacity: 0, transform: 'scale(.94)' }],
      { duration: 300, easing: 'ease-in' }).onfinish = function () { wrap.remove(); };
    done();
  }

  function shatter(article, ix, iy, power) {
    const rect = article.getBoundingClientRect();
    const w = rect.width, h = rect.height;
    const level = DEBRIS[S.debris];

    // chips fly from the impact point regardless of shard budget
    for (let i = 0; i < level.chips; i++) {
      const el = document.createElement('div');
      const s = rand(5, 13);
      el.style.cssText = 'position:absolute;left:' + (ix - s / 2) + 'px;top:' + (iy - s / 2) + 'px;width:' + s + 'px;height:' + s +
        'px;background:rgba(' + Math.round(rand(190, 235)) + ',' + Math.round(rand(225, 245)) + ',255,' + rand(0.6, 0.95).toFixed(2) +
        ');clip-path:polygon(' + Math.round(rand(0, 40)) + '% 0,100% ' + Math.round(rand(20, 70)) + '%,' + Math.round(rand(10, 60)) + '% 100%);';
      const a = rand(0, TAU), sp = rand(180, 620) * power;
      addPart({ el: el, vx: Math.cos(a) * sp, vy: Math.sin(a) * sp - 220, vr: rand(-12, 12), delay: 0, life: rand(0.7, 1.2) });
    }

    if (reducedMotion() || parts.length > 260 || w < 40 || h < 30) {
      fadeOut(article, function () {});
      return;
    }

    const px = clamp(ix - rect.left, 0, w), py = clamp(iy - rect.top, 0, h);
    const clone = makeClone(article, w, h);
    const cs = getComputedStyle(article);
    const bg = findBg(article);
    const K = level.rays;
    const Rmax = Math.hypot(Math.max(px, w - px), Math.max(py, h - py)) + 24;
    const radii = [0, 0.2 * Rmax, 0.5 * Rmax, 1.15 * Rmax];

    const a0 = rand(0, TAU);
    const angles = [];
    for (let i = 0; i < K; i++) angles.push(a0 + (i + rand(-0.25, 0.25)) * TAU / K);

    const L = radii.map(function (r, j) {
      return angles.map(function (a) {
        if (j === 0) return { x: px, y: py };
        const rr = j === radii.length - 1 ? r : r * (1 + rand(-0.12, 0.12));
        return { x: px + Math.cos(a) * rr, y: py + Math.sin(a) * rr };
      });
    });

    const inherit = 'color:' + cs.color + ';font-family:' + cs.fontFamily + ';font-size:' + cs.fontSize +
      ';font-weight:' + cs.fontWeight + ';line-height:' + cs.lineHeight + ';letter-spacing:' + cs.letterSpacing +
      ';direction:' + cs.direction + ';text-align:' + cs.textAlign + ';';

    article.style.setProperty('visibility', 'hidden', 'important');

    for (let j = 0; j < radii.length - 1; j++) {
      for (let i = 0; i < K; i++) {
        const i2 = (i + 1) % K;
        const pts = [L[j][i], L[j][i2], L[j + 1][i2], L[j + 1][i]];
        if (j === 0) pts.shift();
        let cx = 0, cy = 0;
        pts.forEach(function (p) { cx += clamp(p.x, 0, w); cy += clamp(p.y, 0, h); });
        cx /= pts.length; cy /= pts.length;
        const poly = pts.map(function (p) { return p.x.toFixed(1) + 'px ' + p.y.toFixed(1) + 'px'; }).join(',');
        const svgPts = pts.map(function (p) { return p.x.toFixed(1) + ',' + p.y.toFixed(1); }).join(' ');

        const el = document.createElement('div');
        el.style.cssText = 'position:absolute;left:' + rect.left + 'px;top:' + rect.top + 'px;width:' + w + 'px;height:' + h +
          'px;overflow:hidden;background:' + bg + ';clip-path:polygon(' + poly + ');will-change:transform,opacity;' +
          'transform-origin:' + cx.toFixed(1) + 'px ' + cy.toFixed(1) + 'px;' + inherit;
        el.appendChild(clone.cloneNode(true));
        el.insertAdjacentHTML('beforeend',
          '<div style="position:absolute;inset:0;background:linear-gradient(' + Math.round(rand(0, 360)) +
          'deg,rgba(255,255,255,' + rand(0.18, 0.4).toFixed(2) + '),rgba(255,255,255,0) 55%,rgba(180,220,255,' +
          rand(0.05, 0.2).toFixed(2) + '))"></div>' +
          '<svg width="' + w + '" height="' + h + '" style="position:absolute;left:0;top:0"><polygon points="' + svgPts +
          '" fill="none" stroke="rgba(255,255,255,.8)" stroke-width="1.6" stroke-linejoin="round"/></svg>');

        const dx = cx - px, dy = cy - py;
        const dist = Math.hypot(dx, dy) || 1;
        const speed = rand(260, 560) * power * (1.35 - 0.7 * Math.min(1, dist / Rmax));
        addPart({
          el: el,
          vx: dx / dist * speed + rand(-60, 60),
          vy: dy / dist * speed - rand(60, 260),
          vr: rand(-6, 6),
          delay: Math.min(0.12, dist / Rmax * 0.12),
          life: rand(0.95, 1.3)
        });
      }
    }
  }

  /* ---------------------------------------------------------------- damage / firing */

  function finishKill(article, info) {
    const now = Date.now();
    combo = now - lastKillAt < 2500 ? combo + 1 : 1;
    lastKillAt = now;
    queueStats(combo);
    showCombo(combo);

    if (S.keepHidden) {
      if (info.id) { hiddenIds.add(info.id); queueHidden(info.id); }
      setTimeout(function () {
        if (!article.isConnected) return;
        article.setAttribute('data-xp-hidden', info.id || 'noid');
        article.style.removeProperty('visibility');
        const st = states.get(article);
        if (st && st.svg) st.svg.remove();
        states.delete(article);
      }, 450);
    } else {
      setTimeout(function () {
        if (!article.isConnected) return;
        const st = states.get(article);
        if (st && st.svg) st.svg.remove();
        states.delete(article);
        article.style.removeProperty('visibility');
        article.animate([{ opacity: 0 }, { opacity: 1 }], { duration: 500 });
      }, 1500);
    }
  }

  function damage(article, dmg, ix, iy, power) {
    const st = stateFor(article);
    if (st.dead) return;
    st.hp -= dmg;
    if (st.hp <= 0) {
      st.dead = true;
      const info = getInfo(article);
      Sound.glass();
      shatter(article, ix, iy, power);
      finishKill(article, info);
    } else {
      addCracks(article, ix, iy, dmg);
      if (!reducedMotion()) {
        const k = 3 + dmg * 2;
        article.animate([
          { transform: 'translate(0,0)' }, { transform: 'translate(' + -k + 'px,' + k / 2 + 'px)' },
          { transform: 'translate(' + k + 'px,' + -k / 2 + 'px)' }, { transform: 'translate(0,0)' }
        ], { duration: 150 });
      }
    }
  }

  function splashTargets(x, y, radius, exclude) {
    const out = [];
    document.querySelectorAll(TWEET_SEL).forEach(function (art) {
      if (art === exclude || art.hasAttribute('data-xp-hidden')) return;
      const r = art.getBoundingClientRect();
      if (r.bottom < 0 || r.top > innerHeight || r.width < 10) return;
      const dx = Math.max(r.left - x, 0, x - r.right);
      const dy = Math.max(r.top - y, 0, y - r.bottom);
      const d = Math.hypot(dx, dy);
      if (d <= radius && !isProtected(getInfo(art))) out.push({ art: art, d: d, r: r });
    });
    out.sort(function (a, b) { return a.d - b.d; });
    return out.slice(0, 3);
  }

  function sendOnlineShot(article) {
    if (!alive()) return;
    const info = getInfo(article);
    if (!info || !info.handle || info.handle === ownHandle() || info.handle === onlineHandle) return;
    const shot = {
      target_handle: info.handle,
      weapon: S.weapon,
      tweet_id: info.id || null,
      client_event_id: (crypto.randomUUID ? crypto.randomUUID() : String(Date.now()) + '-' + Math.random().toString(16).slice(2))
    };
    try {
      chrome.runtime.sendMessage({ type: 'xp-shot-send', shot: shot }, function (response) {
        if (!alive()) return;
        if (chrome.runtime.lastError) return;
        if (response && response.error === 'logged_out') {
          toast(lang === 'fa' ? 'برای شلیک آنلاین وارد حساب شو' : 'Sign in for online shots');
        } else if (response && !response.ok && response.status !== 429) {
          toast(lang === 'fa' ? 'ارسال شلیک آنلاین ناموفق بود' : 'Online shot could not be sent');
        }
      });
    } catch (e) { /* extension context may be reloading */ }
  }

  function playIncomingShot(event, prefs) {
    if (!event) return;
    prefs = prefs || { overlay: true, sound: true };
    if (prefs.sound !== false) Sound.shot(event.weapon || 'pistol', true);
    if (prefs.overlay === false) return;
    const count = event.weapon === 'shotgun' ? 42 : event.weapon === 'sniper' ? 14 : event.weapon === 'hammer' ? 32 : 24;
    const layer = document.createElement('div');
    layer.className = 'xp-incoming-shatter';
    for (let i = 0; i < count; i++) {
      const shard = document.createElement('i');
      shard.className = 'xp-incoming-shard';
      shard.style.left = (Math.random() * 100) + '%';
      shard.style.top = (Math.random() * 100) + '%';
      shard.style.setProperty('--dx', ((Math.random() - .5) * 120) + 'vw');
      shard.style.setProperty('--dy', ((Math.random() - .5) * 120) + 'vh');
      shard.style.setProperty('--rot', ((Math.random() - .5) * 900) + 'deg');
      layer.appendChild(shard);
    }
    document.documentElement.appendChild(layer);
    setTimeout(function () { layer.remove(); }, 1450);
    toast((lang === 'fa' ? 'شلیک از طرف @' : 'Incoming shot from @') + event.sender_handle);
  }

  chrome.runtime.onMessage.addListener(function (message) {
    if (!message || message.type !== 'xp-shot') return;
    playIncomingShot(message.event, message.prefs || { overlay: true, sound: true });
    if (message.event && message.event.event_id) {
      chrome.runtime.sendMessage({ type: 'xp-mark-read', up_to_event_id: message.event.event_id });
    }
  });

  function fire(article, x, y) {
    const w = XP.WEAPONS[S.weapon];
    const unlimited = S.infiniteAmmo || !isFinite(w.clip);
    if (reloading) { Sound.empty(); toast(T('hud_reloading')); return; }
    if (!unlimited && ammo <= 0) {
      Sound.empty();
      toast(T('hud_empty'));
      if (S.autoReload) reload();
      return;
    }
    if (!unlimited) ammo--;
    Sound.shot(S.weapon);
    sendOnlineShot(article);
    flash(x, y, w.power);

    const perHit = Math.max(1, Math.round(w.damage));
    damage(article, perHit, x, y, w.power);
    if (w.radius) {
      splashTargets(x, y, w.radius, article).forEach(function (s) {
        damage(s.art, 1, clamp(x, s.r.left, s.r.right), clamp(y, s.r.top, s.r.bottom), w.power * 0.8);
      });
    }

    hudRender();
    if (!unlimited && ammo <= 0 && S.autoReload) setTimeout(reload, 250);
  }

  function reload() {
    const w = XP.WEAPONS[S.weapon];
    if (reloading || S.infiniteAmmo || !isFinite(w.clip) || ammo === w.clip) return;
    reloading = true;
    Sound.reload();
    hudRender();
    clearTimeout(reloadTimer);
    reloadTimer = setTimeout(function () {
      reloading = false;
      ammo = w.clip;
      hudRender();
    }, w.reloadMs);
  }

  function nextWeapon() {
    const order = XP.WEAPON_ORDER;
    const next = order[(order.indexOf(S.weapon) + 1) % order.length];
    S.weapon = next;
    XP.setSettings({ weapon: next });
    applySettings();
  }

  /* ---------------------------------------------------------------- event handlers */

  function block(e) {
    e.preventDefault();
    e.stopImmediatePropagation();
  }

  function setShooting(v) {
    clearTimeout(shootingTimer);
    if (v) {
      document.documentElement.classList.add('xp-shooting');
    } else {
      shootingTimer = setTimeout(function () {
        document.documentElement.classList.remove('xp-shooting');
      }, 90);
    }
  }

  function onPress(e) {
    if (!guard() || !S.enabled || !e.isTrusted || e.button !== 0 || isOurs(e)) return;
    const art = tweetFrom(e.target);
    if (!art) return;
    if (isProtected(getInfo(art))) {
      if (e.type === 'pointerdown') { toast(T('hud_protected')); Sound.deny(); }
      return; // protected: the click works normally
    }
    block(e);
    downBlocked = true;
    clearTimeout(downTimer);
    if (e.type === 'pointerdown') {
      setShooting(true);
      fire(art, e.clientX, e.clientY);
    }
  }

  function onRelease(e) {
    if (!guard() || !S.enabled || !e.isTrusted || e.button !== 0 || isOurs(e)) return;
    const art = tweetFrom(e.target);
    const mustBlock = downBlocked || (art && !isProtected(getInfo(art)));
    if (mustBlock) block(e);
    if (e.type === 'pointerup' || e.type === 'mouseup') {
      setShooting(false);
      clearTimeout(downTimer);
      downTimer = setTimeout(function () { downBlocked = false; }, 300);
    }
    if (e.type === 'click') downBlocked = false;
  }

  function onKey(e) {
    if (!guard()) return;
    if (e.altKey && e.shiftKey && e.code === 'KeyG') {
      block(e);
      S.enabled = !S.enabled;
      XP.setSettings({ enabled: S.enabled });
      applySettings();
      return;
    }
    if (e.altKey && e.shiftKey && e.code === 'KeyW') {
      block(e);
      nextWeapon();
      return;
    }
    if (S.enabled && e.code === 'KeyR' && !e.ctrlKey && !e.metaKey && !e.altKey && !isTyping()) {
      block(e); // also keeps X's own "R = reply" shortcut from firing while armed
      reload();
    }
  }

  function onMove(e) {
    lastX = e.clientX; lastY = e.clientY;
    scheduleLock();
  }

  /* ---------------------------------------------------------------- init */

  async function init() {
    try {
      S = await XP.getSettings();
    } catch (e) { return; }
    await loadHidden();
    try {
      chrome.runtime.sendMessage({ type: 'xp-session' }, function (response) {
        if (response && response.session) onlineHandle = String(response.session.handle || '').toLowerCase();
      });
    } catch (e) { /* offline/single-player mode */ }
    build();
    curWeapon = null;
    applySettings();

    ['pointerdown', 'mousedown'].forEach(function (t) { on(window, t, onPress, true); });
    ['pointerup', 'mouseup', 'click', 'dblclick'].forEach(function (t) { on(window, t, onRelease, true); });
    on(window, 'keydown', onKey, true);
    on(window, 'mousemove', onMove, { passive: true, capture: true });
    on(window, 'scroll', scheduleLock, { passive: true, capture: true });
    on(window, 'blur', function () { setShooting(false); downBlocked = false; });

    observer = new MutationObserver(scheduleScan);
    observer.observe(document.body, { childList: true, subtree: true });

    chrome.storage.onChanged.addListener(function (changes, area) {
      if (!guard()) return;
      if (area === 'sync') {
        const patch = {};
        Object.keys(changes).forEach(function (k) { patch[k] = changes[k].newValue; });
        S = XP.sanitize(Object.assign({}, S, patch));
        applySettings();
      } else if (area === 'local' && changes.xpHidden) {
        hiddenIds.clear();
        (changes.xpHidden.newValue || []).forEach(function (x) { hiddenIds.add(x); });
        pendingHidden.forEach(function (x) { hiddenIds.add(x); });
        if (!(changes.xpHidden.newValue || []).length && !pendingHidden.size) {
          document.querySelectorAll('[data-xp-hidden]').forEach(function (a) { a.removeAttribute('data-xp-hidden'); });
        }
        scanHidden();
      }
    });
  }

  init();
})();
