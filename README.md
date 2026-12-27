# X Pistol 2.2.1 — Integrated package

This package combines the original X Pistol 2.0.1 game interface and mechanics with the X Pistol online backend. The original bottom-left floating HUD, four weapons, cursor assets, sound, glass effects, ammo/reload, protected accounts, local statistics and settings are retained. The online account flow adds persistent verification attempts, multiplayer shot delivery, incoming live notifications, history, block/mute and online preferences.

## Quick start
- Backend setup and environment variables: see `backend/README.md`.
- Load the Chrome extension by selecting the `extension/` folder at `chrome://extensions` with Developer mode enabled.
- For local development the extension expects the API at `http://localhost:8000` and WebSocket at `ws://localhost:8000`.

## Important
- Local single-player shattering remains available without signing in.
- Online shots require a verified X Pistol account and a reachable backend.
- Registration attempts are saved locally and restored when the popup is reopened, until their server-provided expiry.
- Before public release, configure HTTPS/WSS and update the API/WS URLs and manifest host permissions.
- Syntax checks do not replace end-to-end testing against a live X account and running backend.
