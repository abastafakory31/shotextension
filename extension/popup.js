(function () {
  'use strict';
  const XP = self.XP;
  const $ = (id) => document.getElementById(id);
  const BOOLS = ['enabled', 'sound', 'keepHidden', 'infiniteAmmo', 'autoReload', 'showHud', 'targetLock',
    'cursorOnlyOnTweets', 'reducedEffects', 'protectOwn'];

  let S = Object.assign({}, XP.DEFAULTS);
  let lang = 'en';
  let textTimer = 0;

  const T = (k) => XP.t(k, lang);

  function save(patch) {
    Object.assign(S, patch);
    XP.setSettings(patch);
  }

  function renderText() {
    lang = XP.resolveLang(S.lang);
    document.documentElement.lang = lang;
    document.body.classList.toggle('rtl', lang === 'fa');
    document.documentElement.dir = lang === 'fa' ? 'rtl' : 'ltr';
    document.querySelectorAll('[data-i18n]').forEach(function (el) { el.textContent = T(el.dataset.i18n); });
    $('protectedAccounts').placeholder = T('protected_ph');
    renderWeapons();
  }

  function renderWeapons() {
    const box = $('weapons');
    box.innerHTML = '';
    XP.WEAPON_ORDER.forEach(function (id) {
      const b = document.createElement('button');
      b.type = 'button';
      b.className = 'wbtn' + (id === S.weapon ? ' active' : '');
      b.innerHTML = '<img alt="" src="cursors/' + XP.cursorFile(id, false) + '"><span>' + T('w_' + id) + '</span>';
      b.addEventListener('click', function () { save({ weapon: id }); renderWeapons(); });
      box.appendChild(b);
    });
    $('weaponDesc').textContent = T('wd_' + S.weapon);
  }

  function renderValues() {
    BOOLS.forEach(function (k) { $(k).checked = !!S[k]; });
    $('volume').value = Math.round(S.volume * 100);
    $('debris').value = S.debris;
    $('lang').value = S.lang;
    document.querySelectorAll('#hitsToBreak button').forEach(function (b) {
      b.classList.toggle('active', Number(b.dataset.v) === S.hitsToBreak);
    });
    if (document.activeElement !== $('protectedAccounts') && !textTimer) {
      $('protectedAccounts').value = S.protectedAccounts.map(function (h) { return '@' + h; }).join('\n');
    }
    renderText();
  }

  function renderStats(stats, hidden) {
    const s = stats || { total: 0, best: 0, today: 0, date: '' };
    const day = new Date().toLocaleDateString('en-CA');
    const nf = new Intl.NumberFormat(lang === 'fa' ? 'fa-IR' : 'en-US');
    $('stTotal').textContent = nf.format(s.total || 0);
    $('stToday').textContent = nf.format(s.date === day ? s.today : 0);
    $('stBest').textContent = nf.format(s.best || 0);
    $('stHidden').textContent = nf.format((hidden || []).length);
  }

  async function loadStats() {
    const d = await chrome.storage.local.get({ xpStats: null, xpHidden: [] });
    renderStats(d.xpStats, d.xpHidden);
  }

  async function init() {
    S = await XP.getSettings();
    renderValues();
    loadStats();

    BOOLS.forEach(function (k) {
      $(k).addEventListener('change', function () { save({ [k]: $(k).checked }); });
    });
    $('volume').addEventListener('input', function () { save({ volume: $('volume').value / 100 }); });
    $('debris').addEventListener('change', function () { save({ debris: $('debris').value }); });
    $('lang').addEventListener('change', function () {
      save({ lang: $('lang').value });
      renderText();
      loadStats();
    });
    document.querySelectorAll('#hitsToBreak button').forEach(function (b) {
      b.addEventListener('click', function () {
        save({ hitsToBreak: Number(b.dataset.v) });
        renderValues();
      });
    });
    function saveProtected() {
      clearTimeout(textTimer);
      textTimer = 0;
      save({ protectedAccounts: XP.normalizeHandles($('protectedAccounts').value).slice(0, 300) });
    }
    $('protectedAccounts').addEventListener('input', function () {
      clearTimeout(textTimer);
      textTimer = setTimeout(saveProtected, 400);
    });
    $('protectedAccounts').addEventListener('blur', function () {
      saveProtected(); // flush first so a quick click elsewhere never loses what was typed
      $('protectedAccounts').value = S.protectedAccounts.map(function (h) { return '@' + h; }).join('\n');
    });

    $('restore').addEventListener('click', async function () {
      await chrome.storage.local.set({ xpHidden: [] });
      loadStats();
    });
    $('resetStats').addEventListener('click', async function () {
      if (!confirm(T('confirm_reset'))) return;
      await chrome.storage.local.remove('xpStats');
      loadStats();
    });

    chrome.storage.onChanged.addListener(function (changes, area) {
      if (area === 'local') loadStats();
      if (area === 'sync') {
        const patch = {};
        Object.keys(changes).forEach(function (k) { patch[k] = changes[k].newValue; });
        S = XP.sanitize(Object.assign({}, S, patch));
        renderValues();
      }
    });
  }

  

  // -------------------------- Online multiplayer account --------------------------
  const API_BASE = "http://localhost:8000/v1";
  let registrationAttempt = null;

  const onlineMsg = (text, kind) => {
    const el = $('online-msg');
    if (!el) return;
    el.textContent = text || '';
    el.className = 'online-msg ' + (kind || '');
  };

  async function onlineApi(path, body) {
    try {
      const res = await fetch(API_BASE + path, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body || {})
      });
      const data = await res.json().catch(() => ({}));
      return { ok: res.ok, status: res.status, data };
    } catch (err) {
      return { ok: false, status: 0, data: { error: 'network_error' } };
    }
  }

  const onlineSend = (message) => new Promise((resolve) => {
    try {
      chrome.runtime.sendMessage(message, (response) => {
        if (chrome.runtime.lastError) resolve({ ok: false, error: chrome.runtime.lastError.message });
        else resolve(response || { ok: false });
      });
    } catch (e) { resolve({ ok: false, error: String(e) }); }
  });

  async function onlineLoadSession() {
    const data = await chrome.storage.local.get(['session']);
    return data.session || null;
  }
  async function onlineSaveSession(session) { await chrome.storage.local.set({ session }); }
  async function onlineClearSession() { await chrome.storage.local.remove('session'); }

  async function onlineGetAccess() {
    const session = await onlineLoadSession();
    if (!session) return null;
    const age = Date.now() - (session.access_issued_at || 0);
    if (session.access_token && age < 15 * 60_000 - 30_000) return session.access_token;
    const refreshed = await onlineApi('/auth/refresh', { refresh_token: session.refresh_token });
    if (!refreshed.ok) { await onlineClearSession(); return null; }
    await onlineSaveSession({
      handle: refreshed.data.handle,
      access_token: refreshed.data.access_token,
      refresh_token: refreshed.data.refresh_token,
      access_issued_at: Date.now()
    });
    return refreshed.data.access_token;
  }

  async function saveRegistrationAttempt(data) {
    registrationAttempt = data;
    await chrome.storage.local.set({ xpRegistrationAttempt: data });
  }

  async function clearRegistrationAttempt() {
    registrationAttempt = null;
    await chrome.storage.local.remove('xpRegistrationAttempt');
  }

  function showRegistrationAttempt(data) {
    registrationAttempt = data;
    $('handle').value = data.handle || '';
    $('code-display').textContent = data.code || '';
    $('instr-display').textContent = data.instructions ? '“' + data.instructions + '”' : '';
    $('form-start').hidden = true;
    $('form-verify').hidden = false;
    $('tweet-url').value = '';
    onlineMsg('Your verification code is saved on this device. You can close this popup and return later.', 'ok');
  }

  async function restoreRegistrationAttempt() {
    const stored = await chrome.storage.local.get(['xpRegistrationAttempt']);
    const data = stored.xpRegistrationAttempt;
    if (!data) return false;
    const expires = Date.parse(data.expires_at || '');
    if (!data.attempt_id || !data.code || !Number.isFinite(expires) || expires <= Date.now()) {
      await clearRegistrationAttempt();
      return false;
    }
    showRegistrationAttempt(data);
    return true;
  }

  $('form-start').addEventListener('submit', async (e) => {
    e.preventDefault();
    const handle = $('handle').value.trim().replace(/^@+/, '');
    if (!/^[A-Za-z0-9_]{1,15}$/.test(handle)) { onlineMsg('Enter a valid X username.', 'error'); return; }
    $('btn-start').disabled = true;
    onlineMsg('Requesting verification code…');
    const result = await onlineApi('/register/start', { handle });
    $('btn-start').disabled = false;
    if (!result.ok) {
      onlineMsg(result.status === 429 ? 'Too many attempts. Try again later.' :
        result.status === 0 ? 'Cannot reach the backend. Check that the server is running.' :
        'Could not create a verification code: ' + (result.data.error || 'unknown error'), 'error');
      return;
    }
    await saveRegistrationAttempt(result.data);
    showRegistrationAttempt(result.data);
  });

  $('form-verify').addEventListener('submit', async (e) => {
    e.preventDefault();
    if (!registrationAttempt) { onlineMsg('No active verification code. Request a new one.', 'error'); return; }
    const tweetUrl = $('tweet-url').value.trim();
    $('btn-verify').disabled = true;
    onlineMsg('Checking the public tweet…');
    const result = await onlineApi('/register/verify', {
      attempt_id: registrationAttempt.attempt_id,
      tweet_url: tweetUrl
    });
    $('btn-verify').disabled = false;
    if (!result.ok) {
      const error = result.data.error || 'verification_failed';
      if (error === 'code_expired' || error === 'invalid_attempt') {
        await clearRegistrationAttempt();
        $('form-start').hidden = false;
        $('form-verify').hidden = true;
      }
      onlineMsg('Verification failed: ' + error, 'error');
      return;
    }
    await onlineSaveSession({
      handle: result.data.handle,
      access_token: result.data.access_token,
      refresh_token: result.data.refresh_token,
      access_issued_at: Date.now()
    });
    await clearRegistrationAttempt();
    await onlineSend({ type: 'xp-login' });
    showOnlineAccount(result.data.handle);
    onlineMsg('Your account is verified. Online multiplayer is ready.', 'ok');
  });

  $('btn-cancel-attempt').addEventListener('click', async () => {
    await clearRegistrationAttempt();
    $('form-start').hidden = false;
    $('form-verify').hidden = true;
    $('tweet-url').value = '';
    onlineMsg('You can request a new verification code.');
  });

  $('btn-logout').addEventListener('click', async () => {
    const session = await onlineLoadSession();
    if (session) {
      void onlineApi('/auth/logout', { refresh_token: session.refresh_token });
    }
    await onlineSend({ type: 'xp-logout' });
    await onlineClearSession();
    $('online-account').hidden = true;
    $('online-register').hidden = false;
    $('form-start').hidden = false;
    $('form-verify').hidden = true;
    await clearRegistrationAttempt();
    onlineMsg('Signed out. The local single-player game remains available.');
  });

  function showOnlineAccount(handle) {
    $('online-register').hidden = true;
    $('online-account').hidden = false;
    $('who').textContent = '@' + handle;
    loadOnlineHistory();
    loadOnlinePrefs();
    loadOnlineRelations();
  }

  document.querySelectorAll('.online-tab').forEach((tab) => {
    tab.addEventListener('click', () => {
      document.querySelectorAll('.online-tab').forEach((t) => t.classList.toggle('active', t === tab));
      $('online-history-tab').hidden = tab.dataset.tab !== 'history';
      $('online-settings-tab').hidden = tab.dataset.tab !== 'settings';
    });
  });

  async function loadOnlineHistory() {
    const response = await onlineSend({ type: 'xp-notifications', limit: 50 });
    if (!response || !response.ok || !response.data) return;
    const events = response.data.events || [];
    const list = $('history');
    list.textContent = '';
    $('history-empty').hidden = events.length > 0;
    for (const event of events) {
      const li = document.createElement('li');
      li.className = 'shot' + (event.read ? '' : ' unread');
      const main = document.createElement('span');
      const icon = event.weapon === 'hammer' ? '🔨' : event.weapon === 'sniper' ? '🎯' : event.weapon === 'shotgun' ? '💥' : '🔫';
      main.textContent = icon + ' @' + event.sender_handle;
      const meta = document.createElement('small');
      const date = new Date(event.created_at);
      meta.textContent = Number.isNaN(date.getTime()) ? '' : date.toLocaleString();
      li.append(main, meta);
      list.appendChild(li);
    }
    if (response.data.unread > 0 && events.length) {
      const cutoff = Math.max(...events.map((event) => event.event_id));
      const marked = await onlineSend({ type: 'xp-mark-read', up_to_event_id: cutoff });
      if (marked && marked.ok) for (const li of list.children) li.classList.remove('unread');
    }
  }

  async function loadOnlinePrefs() {
    const response = await onlineSend({ type: 'xp-settings-get' });
    if (!response || !response.ok || !response.data) return;
    const prefs = response.data;
    $('pref-receiving').checked = prefs.receiving_enabled !== false;
    $('pref-notify').checked = prefs.notify !== false;
    $('pref-overlay').checked = prefs.overlay !== false;
    $('pref-sound').checked = prefs.sound !== false;
  }

  for (const [id, key] of [
    ['pref-receiving', 'receiving_enabled'], ['pref-notify', 'notify'],
    ['pref-overlay', 'overlay'], ['pref-sound', 'sound']
  ]) {
    $(id).addEventListener('change', async (e) => {
      const response = await onlineSend({ type: 'xp-settings-put', prefs: { [key]: e.target.checked } });
      if (!response || !response.ok) onlineMsg('Could not save online settings.', 'error');
    });
  }

  async function loadOnlineRelations() {
    const [blocks, mutes] = await Promise.all([
      onlineSend({ type: 'xp-blocks-get' }), onlineSend({ type: 'xp-mutes-get' })
    ]);
    renderOnlineRelations($('block-list'), blocks && blocks.data && blocks.data.handles || [], 'block');
    renderOnlineRelations($('mute-list'), mutes && mutes.data && mutes.data.handles || [], 'mute');
  }

  function renderOnlineRelations(list, handles, kind) {
    list.textContent = '';
    if (!handles.length) {
      const li = document.createElement('li'); li.className = 'empty-row';
      li.textContent = kind === 'block' ? 'No blocked accounts.' : 'No muted accounts.';
      list.appendChild(li); return;
    }
    for (const handle of handles) {
      const li = document.createElement('li');
      const label = document.createElement('span'); label.textContent = '@' + handle;
      const button = document.createElement('button'); button.className = 'small';
      button.type = 'button'; button.textContent = kind === 'block' ? 'Unblock' : 'Unmute';
      button.addEventListener('click', async () => {
        await onlineSend({ type: 'xp-' + kind + '-remove', handle });
        loadOnlineRelations();
      });
      li.append(label, button); list.appendChild(li);
    }
  }

  function addOnlineRelation(formId, inputId, kind) {
    $(formId).addEventListener('submit', async (e) => {
      e.preventDefault();
      const handle = $(inputId).value.trim().replace(/^@+/, '');
      if (!/^[A-Za-z0-9_]{1,15}$/.test(handle)) { onlineMsg('Enter a valid X username.', 'error'); return; }
      const response = await onlineSend({ type: 'xp-' + kind + '-add', handle });
      if (!response || !response.ok) onlineMsg('Could not ' + kind + ' @' + handle + '.', 'error');
      $(inputId).value = '';
      loadOnlineRelations();
    });
  }
  addOnlineRelation('form-block', 'block-handle', 'block');
  addOnlineRelation('form-mute', 'mute-handle', 'mute');

  async function initOnlineAccount() {
    const session = await onlineLoadSession();
    if (session) {
      const access = await onlineGetAccess();
      if (access) { showOnlineAccount(session.handle); return; }
    }
    $('online-register').hidden = false;
    $('online-account').hidden = true;
    const restored = await restoreRegistrationAttempt();
    if (!restored) {
      $('form-start').hidden = false;
      $('form-verify').hidden = true;
    }
  }

  initOnlineAccount();


  init();
})();
