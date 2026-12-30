<div align="center">

<img src="assets/banner.svg" alt="PinWall" width="100%">

<br>

[![tests](https://github.com/adtytiw/pinwall/actions/workflows/tests.yml/badge.svg)](https://github.com/adtytiw/pinwall/actions/workflows/tests.yml)
![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-3776AB?logo=python&logoColor=white)
![Arch Linux](https://img.shields.io/badge/Arch-Linux-1793D1?logo=archlinux&logoColor=white)
![Android](https://img.shields.io/badge/Android-via%20Syncthing-3DDC84?logo=android&logoColor=white)
![One dependency](https://img.shields.io/badge/dependencies-just%20Pillow-ff7a8a)

[Quick start](#quick-start) · [Everyday use](#everyday-use) · [How it works](#how-it-works) · [Status](#status)

</div>

---

I kept saving wallpapers to a Pinterest board and never using them. The pins are usually small, cropped or reposted, and then they need sorting for a laptop and a few phones. PinWall does that chore: it reads the board, looks for a better copy of each image, throws out the ones that won't fit, and drops the rest into a folder per device.

It's a small command-line tool for one person: Python, SQLite and a systemd timer. No server, no app.

## What it does

- **Finds better originals** with Google Cloud Vision, preferring Wallhaven, then Unsplash and Pexels
- **Never stretches or upscales.** An image fits a screen's size and aspect ratio or it's skipped
- **Skips duplicates**, including re-encoded copies (perceptual hash)
- **Stays in the free tier** with a monthly cap on Vision calls
- **Filters** NSFW results, stock-photo sites and watermark farms
- **Sets the wallpaper** on awww/swww, hyprpaper, KDE Plasma or the impasto shell

## Quick start

```bash
sudo pacman -S python python-pillow        # or: pip install -r requirements.txt
git clone https://github.com/adtytiw/pinwall
cd pinwall
python3 pinwall.py init
```

`init` walks you through it: it detects your monitor, asks about your phones and other screens, takes your API keys (all skippable), and offers to install the `pinwall` command, schedule a daily sync and fetch your first wallpapers.

```text
1. This computer
Found a 1920x1200 screen. Add it? [Y/n]:
  Name [desktop]:
  Smallest image you'd accept [1920x1200]:
Added desktop (1920x1200)

2. Other devices (phones, tablets, more monitors)
Add a device? [y/N]: y
```

No accounts or keys are needed to try it. Wallhaven fetching works on its own.

## How it works

```mermaid
flowchart LR
    A[Pinterest board<br>or URL list] --> B{Already a<br>Wallhaven link?}
    B -- no --> C[Cloud Vision<br>web detection + safe search]
    B -- yes --> D[Wallhaven API]
    C --> D
    C --> E[Other sources]
    D --> F[Size, ratio and<br>duplicate checks]
    E --> F
    F --> G[wallpapers/device/<br>+ manifest.json]
    G --> H[Laptop]
    G --> I[Phones]
```

If the network drops or an API is having a bad day, the pin stays queued and is tried again next run.

## Everyday use

```bash
pinwall next                      # new wallpaper on this computer
pinwall wallhaven --device phone  # fetch more for one device
pinwall status                    # pin counts and Vision usage
pinwall doctor                    # what's set up and what's missing
```

(Skipped installing the command? Use `python3 pinwall.py` instead.)

### Devices

```bash
pinwall device add phone --size 1080x2400   # or just `device add` to be asked
pinwall device list
pinwall device default desktop              # which one is this computer
pinwall device remove phone --delete-files
```

A new device immediately gets any wallpapers you've already downloaded that fit it. To tune a profile (minimum size, ratio tolerance), edit `config.toml`, where the filters and Vision cap also live.

### Keys

```bash
pinwall keys set PINTEREST_ACCESS_TOKEN     # typed hidden, saved to .env (mode 600)
pinwall keys list
```

| Key | For |
| --- | --- |
| `PINTEREST_ACCESS_TOKEN` | reading your board (`boards:read`, `pins:read`) |
| `PINTEREST_BOARD_ID` | which board |
| `PINTEREST_SECTION_ID` | optional, one section only |
| `GOOGLE_VISION_API_KEY` | finding originals (enable Cloud Vision API) |
| `WALLHAVEN_API_KEY` | optional |

On KDE you can use KWallet instead: a folder named `pinwall` in `kdewallet`, same key names.

No Pinterest API access yet? `pinwall import --url LINK --resolve`, or `--file` with a list ([example](examples/pins_import.json)). Wallhaven links work straight away; other links wait until you add a Vision key.

### Daily sync

```bash
pinwall schedule on              # fetch every day
pinwall schedule on --rotate     # and change the wallpaper too
pinwall schedule status
pinwall schedule off
```

Logs are in `journalctl --user -u pinwall.service`.

### Phones

Share each folder under `wallpapers/` with [Syncthing](https://syncthing.net/) (*Send Only* on the PC, *Receive Only* on the phone), then point your wallpaper app at it.

## Status

| Part | State |
| --- | --- |
| Setup wizard, devices, Wallhaven fetching and import | run against the real API |
| Wallpaper switching | tried on Hyprland with impasto |
| Pinterest and Cloud Vision | covered by mocked tests, **not yet run against the live services** |
| hyprpaper, KDE, Syncthing to Android | written, not tested yet |

Run the tests with `pip install pytest && pytest -q`.

---

<div align="center">
<sub>Images you download belong to their creators. Keep them for your own screens.</sub>
</div>
