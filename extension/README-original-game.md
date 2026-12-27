# X Pistol 2.0

Turn your cursor into a weapon on x.com and shatter tweets like glass.

## Install (developer mode)
1. Open `chrome://extensions` and enable **Developer mode**.
2. Click **Load unpacked** and pick this folder.
3. Open x.com — the cursor becomes a weapon. Click the toolbar icon for settings.

## What's new in 2.0
- **Clicks never reach the tweet.** While armed, press / release / click on a tweet are swallowed (capture phase), so nothing opens, likes or navigates. Clicks anywhere else on the page work normally.
- **Only the tweet is affected** — the page, sidebar, and menus are untouched.
- **Real glass shattering**: radial shards of the actual tweet fly off with physics; cracks appear first when a tweet needs several hits.
- **4 weapons**: Pistol, Shotgun (splash on nearby tweets), Sniper, Hammer — each with ammo, reload, damage.
- **Synthesized sound** (no audio files): shots, glass, reload, empty click. Volume control.
- **Shattered tweets stay hidden** (even after scrolling/refresh) and can be restored in one click.
- **Protected accounts** (and your own tweets by default) — clicks on them work normally.
- Ammo/weapon panel, target highlight, combo counter, stats.
- English + Persian (فارسی) UI, RTL aware. Reduced-motion friendly.
- Works on x.com and twitter.com. No network requests; data stays in your browser.

## Hotkeys
- `Alt+Shift+G` arm / disarm
- `Alt+Shift+W` next weapon
- `R` reload (while armed; also blocks X's own "R = reply" shortcut)

## Using your own cursor images
Replace the SVGs in `cursors/` (32×32 recommended, max 128×128) or edit `HOTSPOTS` / `cursorFile()` in `shared.js`.

## Privacy
Permission used: `storage` only. No remote code, no analytics.


## X Pistol Online integration (2.2.1)

This package keeps the original 2.0.1 single-player game engine, floating ammo HUD, weapon cursors, glass effects, sound, ammo/reload logic, protected accounts and local statistics. It adds the Django online account flow and multiplayer shot notifications.

### Extension installation
1. Start the backend using the instructions in `backend/README.md`.
2. Open `chrome://extensions`, enable Developer mode, and choose **Load unpacked**.
3. Select the `extension` folder from this package.
4. Open X (`https://x.com`) and use the original floating game HUD as before.
5. For multiplayer shots, register in the **Online account** section of the extension popup. The verification attempt is saved in `chrome.storage.local`, so closing the popup does not issue a new code.

The multiplayer API URL is currently `http://localhost:8000/v1` and the WebSocket URL is `ws://localhost:8000/ws/v1/events` in `extension/background.js` and `extension/popup.js`. For public deployment, configure HTTPS/WSS and update both files plus `host_permissions` in `extension/manifest.json`.
