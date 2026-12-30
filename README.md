# PinWall

Minimal, single-user wallpaper pipeline: **Pinterest v5** (or manual JSON/URL import) → **Google Cloud Vision** (Web Detection + Safe Search) → **Wallhaven API v1** → resolution/aspect-ratio/dHash gate → device folders + atomic `manifest.json` → **Arch Linux** (`swww`/`hyprpaper`/KDE) & **Android** (Syncthing).

## Repo Tree

```text
pinwall/
├── pinwall.py              # Single-file core pipeline & CLI (stdlib + Pillow only)
├── config.toml             # Device profiles, denylist, preferred domains, Vision quota cap
├── schema.sql              # Minimal SQLite schema (pins, images, device_files, vision_usage, state)
├── .env.example            # Secret & board ID template
├── requirements.txt        # Pillow>=10.0.0
├── bin/
│   ├── pinwall-sync        # Reads kwallet (fallback .env), runs pinwall.py, applies wallpaper
│   └── pinwall-wallpaper   # swww -> hyprpaper -> plasma-apply-wallpaperimage hook
├── systemd/
│   ├── pinwall.service     # systemd --user oneshot unit
│   └── pinwall.timer       # Daily timer (Persistent=true, RandomizedDelaySec=15m)
├── examples/
│   └── pins_import.json    # Sample fallback import payload
└── tests/
    └── test_pinwall.py     # Unit + end-to-end mocked-server tests
```

## Setup Checklist

### 1. Dependencies (Arch Linux)
```bash
sudo pacman -S python python-pillow
# Optional: wallpaper setter & secret store
sudo pacman -S swww kwallet-cli   # or hyprpaper; kwallet-query ships with kwallet/kf6
```

### 2. Secrets (`kwallet` preferred, `.env` fallback)
- **Option A — `kwallet`:** Create folder `pinwall` in `kdewallet` with keys:
  - `PINTEREST_ACCESS_TOKEN` (OAuth 2.0 scopes: `boards:read`, `pins:read`)
  - `PINTEREST_BOARD_ID`
  - `PINTEREST_SECTION_ID` (optional)
  - `GOOGLE_VISION_API_KEY` (Cloud Vision API enabled)
  - `WALLHAVEN_API_KEY` (optional; needed only for NSFW purity / collections / higher rate limits)
- **Option B — `.env`:**
  ```bash
  cp .env.example .env && chmod 600 .env
  $EDITOR .env
  ```

### 3. Smoke Test (Manual & Direct Wallhaven)
```bash
# Inspect DB/quota state
python3 pinwall.py status

# Manual fallback import (when Pinterest API access is pending/throttled)
python3 pinwall.py import --file examples/pins_import.json --resolve --dry-run

# Direct Wallhaven top-up for a specific device profile
python3 pinwall.py wallhaven --device ideapad-16x10 --query "minimal landscape" --max-new 5
```

### 4. Daily Sync on Arch (`systemd --user`)
```bash
mkdir -p ~/.config/systemd/user
cp systemd/pinwall.service systemd/pinwall.timer ~/.config/systemd/user/
# Edit WorkingDirectory/ExecStart if not cloned at ~/pinwall
systemctl --user daemon-reload
systemctl --user enable --now pinwall.timer

# Manual run + inspect structured journal logs
systemctl --user start pinwall.service
journalctl --user -u pinwall.service -n 30 --no-pager
```

### 5. Wallpaper Hook (`swww` / `hyprpaper` / KDE)
- In Hyprland (`hyprland.conf`), ensure `swww-daemon` is running: `exec-once = swww-daemon`
- Run `~/pinwall/bin/pinwall-wallpaper ideapad-16x10 next` (or `random`) on demand or via keybind.
- Falls back automatically to `hyprpaper` or `plasma-apply-wallpaperimage` when on KDE Plasma.

### 6. Android Sync (No Custom App Needed)
Share each device folder via **Syncthing** (Send Only on Arch → Receive Only on Android):
- `~/pinwall/wallpapers/pixel-8/` → Google Pixel 8 (`1080x2400`, 20:9)
- `~/pinwall/wallpapers/vivo-x300/` → Vivo X300 (`1216x2640`, ~19.5:9)
- `~/pinwall/wallpapers/galaxy-note-10/` → Samsung Galaxy Note 10 (`1080x2280`, 19:9)

*(Alternative: push `wallpapers/` with `rclone sync wallpapers/ r2:bucket/pinwall/` and pull on Android.)*

### 7. Verify Tests Locally
```bash
pytest -v
```
