<div align="center">

<img src="https://raw.githubusercontent.com/adtytiw/pinwall/main/assets/hero.jpg" alt="PinWall: pin it once, wake up to it everywhere" width="100%">

**Built with Claude.** Your Pinterest board, turned into properly sized wallpapers for every screen you own.

[![tests](https://img.shields.io/github/actions/workflow/status/adtytiw/pinwall/tests.yml?style=for-the-badge&label=tests&labelColor=0F0D17&color=2EC4B6)](https://github.com/adtytiw/pinwall/actions/workflows/tests.yml)
![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-FF6B7A?style=for-the-badge&logo=python&logoColor=white&labelColor=0F0D17)
![Linux](https://img.shields.io/badge/made%20for-Linux-FFB38A?style=for-the-badge&logo=linux&logoColor=white&labelColor=0F0D17)
![Built with Claude](https://img.shields.io/badge/built%20with-Claude-D97757?style=for-the-badge&logo=claude&logoColor=white&labelColor=0F0D17)

[**Quick start**](#quick-start) &nbsp;·&nbsp; [**How it works**](#how-it-works) &nbsp;·&nbsp; [**Everyday use**](#everyday-use) &nbsp;·&nbsp; [**Status**](#status)

</div>

## Why

You save wallpapers to a board and never use them. The pins are small, cropped or reposted, and your laptop and phone want different shapes anyway. PinWall does the chore for you.

| | |
| --- | --- |
| 🔍 **Hunts for originals** | Google Cloud Vision finds better copies; Wallhaven, Unsplash and Pexels come first |
| 📐 **Never stretches** | An image fits your screen's size and shape, or it's skipped |
| 🧹 **No repeats, no junk** | Re-encoded duplicates, stock sites and NSFW results are filtered out |
| 🖥️ **Every screen** | One folder per device: laptop, phone, tablet, second monitor |
| 🌅 **Hands off** | A daily timer, with a cap that keeps Vision inside its free tier |

It's a small command-line tool: Python, SQLite, a systemd timer and one dependency. No server, no app.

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

<img src="https://raw.githubusercontent.com/adtytiw/pinwall/main/assets/how.jpg" alt="Pin it, PinWall hunts for a bigger copy, sifts it, and you wake up to it" width="100%">

Already a Wallhaven link? It skips Vision and costs no quota. If the network drops or an API is having a bad day, the pin stays queued for the next run.

It sets wallpapers through awww/swww, hyprpaper, KDE Plasma or the impasto shell.

## Everyday use

```bash
pinwall next                      # new wallpaper on this computer
pinwall wallhaven --device phone  # fetch more for one device
pinwall status                    # pin counts and Vision usage
pinwall doctor                    # what's set up and what's missing
```

(Skipped installing the command? Use `python3 pinwall.py` instead.)

<details>
<summary><b>Add, remove and tune devices</b></summary>

```bash
pinwall device add phone --size 1080x2400   # or just `device add` to be asked
pinwall device list
pinwall device default desktop              # which one is this computer
pinwall device remove phone --delete-files
```

A new device immediately gets any wallpapers you've already downloaded that fit it. To tune a profile (minimum size, ratio tolerance), edit `config.toml`, where the filters and Vision cap also live.

</details>

<details>
<summary><b>API keys and manual import</b></summary>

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

</details>

<details>
<summary><b>Daily sync</b></summary>

```bash
pinwall schedule on              # fetch every day
pinwall schedule on --rotate     # and change the wallpaper too
pinwall schedule status
pinwall schedule off
```

Logs are in `journalctl --user -u pinwall.service`.

</details>

<details>
<summary><b>Get them onto your phone</b></summary>

Share each folder under `wallpapers/` with [Syncthing](https://syncthing.net/) (*Send Only* on the PC, *Receive Only* on the phone), then point your wallpaper app at it.

</details>

## Status

| Part | State |
| --- | --- |
| Setup wizard, devices, Wallhaven fetching and import | run against the real API |
| Wallpaper switching | tried on Hyprland with impasto |
| Pinterest and Cloud Vision | covered by mocked tests, **not yet run against the live services** |
| hyprpaper, KDE, Syncthing to Android | written, not tested yet |

Run the tests with `pip install pytest && pytest -q`.

<div align="center">

<img src="https://raw.githubusercontent.com/adtytiw/pinwall/main/assets/logo.png" alt="PinWall logo" width="56">

**PinWall** · Pin it once. Wake up to it everywhere.

<sub>Built with Claude. Images you download belong to their creators, so keep them for your own screens. <a href="assets/CREDITS.md">Photo credits</a>.</sub>
</div>
