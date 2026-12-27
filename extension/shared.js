/* X Pistol 2.0 – shared constants, defaults and translations (content script + popup) */
(function (root) {
  'use strict';

  const WEAPON_ORDER = ['pistol', 'shotgun', 'sniper', 'hammer'];

  // clip: rounds per magazine (Infinity = unlimited), radius: extra splash radius in px,
  // power: how violently the glass flies.
  // damage: how many "hits" one shot deals (a tweet breaks when its hits run out,
  // see the "Hits to shatter" setting).
  const WEAPONS = {
    pistol:  { id: 'pistol',  clip: 12,       reloadMs: 900,  radius: 0,   power: 1.0, damage: 1 },
    shotgun: { id: 'shotgun', clip: 2,        reloadMs: 1500, radius: 260, power: 1.3, damage: 2 },
    sniper:  { id: 'sniper',  clip: 5,        reloadMs: 1900, radius: 0,   power: 1.7, damage: 3 },
    hammer:  { id: 'hammer',  clip: Infinity, reloadMs: 0,    radius: 0,   power: 1.5, damage: 2 }
  };

  // Cursor hotspots (x, y) inside the 32x32 cursor images.
  const HOTSPOTS = {
    pistol: [5, 10],
    shotgun: [4, 9],
    sniper: [3, 12],
    hammer: [3, 6]
  };

  // To use your own cursor images (for example .cur files) drop them into /cursors
  // and change the extension / naming here.
  function cursorFile(weapon, firing) {
    return weapon + (firing ? '_fire' : '') + '.svg';
  }

  const DEFAULTS = {
    enabled: true,
    weapon: 'pistol',
    sound: true,
    volume: 0.6,
    hitsToBreak: 1,
    debris: 'normal',
    keepHidden: true,
    infiniteAmmo: false,
    autoReload: true,
    showHud: true,
    targetLock: true,
    reducedEffects: false,
    cursorOnlyOnTweets: false,
    protectOwn: true,
    protectedAccounts: [],
    lang: 'auto'
  };

  const I18N = {
    en: {
      title: 'X Pistol',
      subtitle: 'Shatter tweets like glass',
      armed: 'Armed',
      sec_weapon: 'Weapon',
      sec_options: 'Options',
      sec_protect: 'Protected accounts',
      sec_stats: 'Stats',
      w_pistol: 'Pistol',
      w_shotgun: 'Shotgun',
      w_sniper: 'Sniper',
      w_hammer: 'Hammer',
      wd_pistol: '12 rounds · precise',
      wd_shotgun: '2 shells · splash on nearby tweets',
      wd_sniper: '5 rounds · extra power',
      wd_hammer: 'Unlimited · heavy smash',
      sound: 'Sound effects',
      volume: 'Volume',
      hits: 'Hits to shatter',
      debris: 'Glass pieces',
      debris_low: 'Few (fastest)',
      debris_normal: 'Normal',
      debris_high: 'Lots',
      keepHidden: 'Keep shattered tweets hidden',
      infiniteAmmo: 'Infinite ammo',
      autoReload: 'Auto-reload',
      showHud: 'Show ammo panel',
      targetLock: 'Highlight tweet under cursor',
      reducedEffects: 'Reduced effects (fade instead of shatter)',
      tweetsOnly: 'Weapon cursor only over tweets',
      protectOwn: 'Never shoot my own tweets',
      protected_ph: '@username — one per line',
      protected_hint: 'Clicks on tweets from these accounts work normally.',
      stat_total: 'Shattered',
      stat_today: 'Today',
      stat_best: 'Best combo',
      stat_hidden: 'Hidden',
      restore: 'Restore hidden tweets',
      resetStats: 'Reset stats',
      confirm_reset: 'Reset all statistics?',
      language: 'Language',
      lang_auto: 'Auto',
      hotkeys: 'Hotkeys',
      hotkeys_body: 'Alt+Shift+G arm / disarm · R reload · Alt+Shift+W next weapon',
      footer: 'Nothing ever leaves your browser.',
      hud_reload: 'Reload (R)',
      hud_reloading: 'Reloading…',
      hud_empty: 'Out of ammo!',
      hud_shattered: 'Shattered!',
      hud_combo: 'COMBO',
      hud_off: 'Disarmed',
      hud_toggle: 'Arm / disarm (Alt+Shift+G)',
      hud_protected: 'Protected account',
      hud_switch: 'Switch weapon (Alt+Shift+W)'
    },
    fa: {
      title: 'X Pistol',
      subtitle: 'توییت‌ها را مثل شیشه بشکن',
      armed: 'مسلح',
      sec_weapon: 'سلاح',
      sec_options: 'تنظیمات',
      sec_protect: 'حساب‌های محافظت‌شده',
      sec_stats: 'آمار',
      w_pistol: 'تپانچه',
      w_shotgun: 'شاتگان',
      w_sniper: 'اسنایپر',
      w_hammer: 'چکش',
      wd_pistol: '۱۲ گلوله · دقیق',
      wd_shotgun: '۲ فشنگ · توییت‌های اطراف را هم می‌شکند',
      wd_sniper: '۵ گلوله · قدرت بالا',
      wd_hammer: 'نامحدود · ضربهٔ سنگین',
      sound: 'جلوه‌های صوتی',
      volume: 'بلندی صدا',
      hits: 'تعداد ضربه تا شکستن',
      debris: 'تعداد تکه‌های شیشه',
      debris_low: 'کم (سریع‌ترین)',
      debris_normal: 'معمولی',
      debris_high: 'زیاد',
      keepHidden: 'توییت‌های شکسته پنهان بمانند',
      infiniteAmmo: 'مهمات نامحدود',
      autoReload: 'پر کردن خودکار خشاب',
      showHud: 'نمایش پنل مهمات',
      targetLock: 'هایلایت توییت زیر نشانگر',
      reducedEffects: 'جلوه‌های کمتر (محو شدن به‌جای شکستن)',
      tweetsOnly: 'نشانگر سلاح فقط روی توییت‌ها',
      protectOwn: 'توییت‌های خودم هرگز شکسته نشوند',
      protected_ph: '@username — هر خط یک حساب',
      protected_hint: 'کلیک روی توییت‌های این حساب‌ها عادی کار می‌کند.',
      stat_total: 'شکسته‌شده',
      stat_today: 'امروز',
      stat_best: 'بهترین کامبو',
      stat_hidden: 'پنهان',
      restore: 'بازگرداندن توییت‌های پنهان',
      resetStats: 'ریست آمار',
      confirm_reset: 'همهٔ آمار پاک شود؟',
      language: 'زبان',
      lang_auto: 'خودکار',
      hotkeys: 'کلیدهای میان‌بر',
      hotkeys_body: 'Alt+Shift+G مسلح / خلع سلاح · R پر کردن خشاب · Alt+Shift+W سلاح بعدی',
      footer: 'هیچ داده‌ای از مرورگر شما خارج نمی‌شود.',
      hud_reload: 'پر کردن (R)',
      hud_reloading: 'در حال پر کردن…',
      hud_empty: 'خشاب خالی!',
      hud_shattered: 'شکست!',
      hud_combo: 'کامبو',
      hud_off: 'غیرفعال',
      hud_toggle: 'مسلح / خلع سلاح (Alt+Shift+G)',
      hud_protected: 'حساب محافظت‌شده',
      hud_switch: 'تعویض سلاح (Alt+Shift+W)'
    }
  };

  function resolveLang(pref) {
    if (pref === 'en' || pref === 'fa') return pref;
    const nav = (typeof navigator !== 'undefined' && navigator.language) || 'en';
    return nav.toLowerCase().startsWith('fa') ? 'fa' : 'en';
  }

  function t(key, lang) {
    const table = I18N[lang] || I18N.en;
    return table[key] !== undefined ? table[key] : (I18N.en[key] !== undefined ? I18N.en[key] : key);
  }

  // Accepts an array or a multi-line string; returns clean lowercase handles without "@".
  function normalizeHandles(input) {
    const list = Array.isArray(input) ? input : String(input || '').split(/[\s,;]+/);
    const out = [];
    for (let raw of list) {
      raw = String(raw || '').trim().toLowerCase();
      raw = raw.replace(/^https?:\/\/(www\.)?(x|twitter)\.com\//, '').replace(/^@/, '').split(/[/?#]/)[0];
      if (/^[a-z0-9_]{1,15}$/.test(raw) && !out.includes(raw)) out.push(raw);
    }
    return out;
  }


  function sanitize(raw) {
    const o = Object.assign({}, DEFAULTS, raw || {});
    if (!WEAPONS[o.weapon]) o.weapon = DEFAULTS.weapon;
    o.volume = Math.min(1, Math.max(0, Number(o.volume)));
    if (!isFinite(o.volume)) o.volume = DEFAULTS.volume;
    o.hitsToBreak = Math.min(3, Math.max(1, Math.round(Number(o.hitsToBreak)) || 1));
    if (!['low', 'normal', 'high'].includes(o.debris)) o.debris = 'normal';
    if (!['auto', 'en', 'fa'].includes(o.lang)) o.lang = 'auto';
    o.protectedAccounts = normalizeHandles(o.protectedAccounts).slice(0, 300);
    ['enabled', 'sound', 'keepHidden', 'infiniteAmmo', 'autoReload', 'showHud', 'targetLock',
     'reducedEffects', 'cursorOnlyOnTweets', 'protectOwn'].forEach(function (k) { o[k] = !!o[k]; });
    return o;
  }

  async function getSettings() {
    const data = await chrome.storage.sync.get(DEFAULTS);
    return sanitize(data);
  }

  function setSettings(patch) {
    return chrome.storage.sync.set(patch);
  }

  root.XP = { sanitize, getSettings, setSettings, WEAPONS, WEAPON_ORDER, HOTSPOTS, DEFAULTS, I18N, t, resolveLang, normalizeHandles, cursorFile };
})(typeof self !== 'undefined' ? self : this);
