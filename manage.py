"""Setup and housekeeping commands: init, device, keys, schedule, next, doctor."""

from __future__ import annotations

import argparse
import getpass
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
COMMANDS = ("init", "device", "keys", "schedule", "next", "doctor")
NAME_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,39}")
KEYS = {
    "PINTEREST_ACCESS_TOKEN": "Pinterest access token (boards:read, pins:read)",
    "PINTEREST_BOARD_ID": "Pinterest board ID",
    "PINTEREST_SECTION_ID": "Board section ID (optional)",
    "GOOGLE_VISION_API_KEY": "Google Cloud Vision API key",
    "WALLHAVEN_API_KEY": "Wallhaven API key (optional)",
}
PRESETS = {
    "Phone, Full HD+ 20:9": "1080x2400",
    "Phone, Full HD+ 19.5:9": "1080x2340",
    "Phone, Quad HD+": "1440x3120",
    "Phone, large 19.5:9": "1290x2796",
    "Tablet 16:10": "2560x1600",
    "Monitor 1080p": "1920x1080",
    "Monitor 1440p": "2560x1440",
    "Monitor 4K": "3840x2160",
    "Ultrawide": "3440x1440",
    "Laptop 16:10": "1920x1200",
}


def _app():
    # The running script is `__main__`; reuse it so exception classes match.
    main = sys.modules.get("__main__")
    if main is not None and hasattr(main, "PinWallError"):
        return main
    import pinwall

    return pinwall


def _fail(message: str) -> None:
    raise _app().PinWallError(message)


# --- argument parsing -------------------------------------------------------


def add_commands(sub) -> None:
    sub.add_parser("init", help="Guided first-time setup")

    dev = sub.add_parser("device", help="Add, list, remove or pick devices").add_subparsers(dest="action", required=True)
    dev.add_parser("list", help="Show configured devices")
    add = dev.add_parser("add", help="Add a device (asks for anything you leave out)")
    add.add_argument("name", nargs="?")
    add.add_argument("--size", help="Screen size, e.g. 1080x2400")
    add.add_argument("--min", dest="minimum", help="Smallest image to accept (default: screen size)")
    add.add_argument("--tolerance", type=float, default=0.12, help="Allowed aspect-ratio difference (default 0.12)")
    rm = dev.add_parser("remove", help="Remove a device")
    rm.add_argument("name")
    rm.add_argument("--delete-files", action="store_true", help="Also delete its downloaded wallpapers")
    default = dev.add_parser("default", help="Show or set the device for this computer")
    default.add_argument("name", nargs="?")

    keys = sub.add_parser("keys", help="Manage API keys in .env").add_subparsers(dest="action", required=True)
    keys.add_parser("list", help="Show which keys are set (never their values)")
    for action in ("set", "unset"):
        keys.add_parser(action).add_argument("name", choices=list(KEYS))

    sch = sub.add_parser("schedule", help="Daily sync with a systemd user timer").add_subparsers(dest="action", required=True)
    on = sch.add_parser("on")
    on.add_argument("--rotate", action="store_true", help="Also change the wallpaper after each sync")
    sch.add_parser("off")
    sch.add_parser("status")

    nxt = sub.add_parser("next", help="Change this computer's wallpaper")
    nxt.add_argument("--random", action="store_true")

    sub.add_parser("doctor", help="Check that everything is in place")


def dispatch(args: argparse.Namespace, config: Path, env: Path) -> int:
    if args.command == "init":
        return init(config, env)
    if args.command == "doctor":
        return doctor(config)
    if args.command == "keys":
        return keys_command(args, env)
    if args.command == "schedule":
        return schedule(args.action, config, rotate=getattr(args, "rotate", False))
    if not config.is_file():
        if args.command == "device" and args.action == "add":
            create_config(config)
        else:
            _fail("Not set up yet. Run `pinwall init`.")
    if args.command == "next":
        return next_wallpaper(config, "random" if args.random else "next")
    if args.action == "list":
        return device_list(config)
    if args.action == "add":
        name = args.name or ask("Name for this device (e.g. my-phone)")
        size = args.size or choose_size()
        add_device(config, name, size, args.minimum or size, args.tolerance)
        return 0
    if args.action == "remove":
        remove_device(config, args.name, args.delete_files)
        return 0
    if args.name:
        set_default(config, args.name)
    print(default_device(config) or "No default device set.")
    return 0


# --- prompts ----------------------------------------------------------------


def ask(question: str, default: str = "") -> str:
    hint = f" [{default}]" if default else ""
    return input(f"{question}{hint}: ").strip() or default


def confirm(question: str, default: bool = True) -> bool:
    answer = input(f"{question} [{'Y/n' if default else 'y/N'}]: ").strip().lower()
    return default if not answer else answer in ("y", "yes")


def choose_size() -> str:
    options = list(PRESETS.items())
    for number, (label, size) in enumerate(options, 1):
        print(f"  {number:2}. {label:24} {size}")
    while True:
        answer = ask("Pick a number, or type WIDTHxHEIGHT")
        if answer.isdigit() and 1 <= int(answer) <= len(options):
            return options[int(answer) - 1][1]
        try:
            parse_size(answer)
            return answer
        except _app().PinWallError as exc:
            print(exc)


def parse_size(text: str) -> tuple[int, int]:
    match = re.fullmatch(r"\s*(\d{3,5})\s*[x×]\s*(\d{3,5})\s*", text or "")
    if not match:
        _fail(f"Size must look like 1920x1080, not {text!r}")
    return int(match[1]), int(match[2])


# --- config -----------------------------------------------------------------


def create_config(config: Path) -> None:
    config.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy(ROOT / "config.example.toml", config)


def load(config: Path):
    return _app().load_config(config, require_devices=False)


def add_device(config: Path, name: str, size: str, minimum: str, tolerance: float = 0.12) -> None:
    app = _app()
    if not NAME_RE.fullmatch(name):
        _fail("Device names use lowercase letters, digits, - and _")
    if name in load(config).devices:
        _fail(f"Device '{name}' already exists")
    width, height = parse_size(size)
    min_width, min_height = parse_size(minimum)
    if not 0 < tolerance < 1:
        _fail("Tolerance must be between 0 and 1")
    block = (
        f"\n[devices.{name}]\nwidth = {width}\nheight = {height}\n"
        f"min_width = {min_width}\nmin_height = {min_height}\nmax_ratio_diff = {tolerance}\n"
    )
    config.write_text(config.read_text(encoding="utf-8").rstrip() + "\n" + block, encoding="utf-8")
    cfg = load(config)
    if default_device(config) is None:
        set_default(config, name)

    # Anything already downloaded that fits the new screen is shared with it.
    conn = app.open_db(cfg.db_path, ROOT / "schema.sql")
    try:
        ids = [row["image_id"] for row in conn.execute("SELECT image_id FROM images")]
        linked = sum(bool(app.link_existing(conn, cfg, i, {name: cfg.devices[name]})) for i in ids)
        app.write_manifest(conn, cfg.manifest_path, cfg.output_dir)
    finally:
        conn.close()
    print(f"Added {name} ({width}x{height})" + (f", with {linked} wallpapers you already had" if linked else ""))


def remove_device(config: Path, name: str, delete_files: bool) -> None:
    app = _app()
    cfg = load(config)
    if name not in cfg.devices:
        _fail(f"Unknown device '{name}'")
    text = config.read_text(encoding="utf-8")
    block = re.compile(rf"^\[devices\.{re.escape(name)}\][ \t]*\n.*?(?=^\[|\Z)", re.M | re.S)
    text, count = block.subn("", text)
    if not count:
        _fail(f"Could not find [devices.{name}] in {config}; remove it by hand")
    text = re.sub(rf'^default_device = "{re.escape(name)}"\n', "", text, flags=re.M)
    config.write_text(text.rstrip() + "\n", encoding="utf-8")

    conn = app.open_db(cfg.db_path, ROOT / "schema.sql")
    try:
        if delete_files:
            for row in conn.execute("SELECT path FROM device_files WHERE device = ?", (name,)):
                (cfg.output_dir / row["path"]).unlink(missing_ok=True)
            conn.execute("DELETE FROM device_files WHERE device = ?", (name,))
            # Forget images no device holds, so they can be fetched again.
            conn.execute("DELETE FROM images WHERE image_id NOT IN (SELECT image_id FROM device_files)")
            conn.commit()
        app.write_manifest(conn, cfg.manifest_path, cfg.output_dir)
    finally:
        conn.close()
    print(f"Removed {name}" + ("" if delete_files else "; its wallpapers were left on disk"))


def device_list(config: Path) -> int:
    cfg = load(config)
    if not cfg.devices:
        print("No devices. Add one with `pinwall device add`.")
    current = default_device(config)
    for name, dev in cfg.devices.items():
        folder = cfg.output_dir / name
        count = sum(1 for f in folder.iterdir() if not f.name.startswith(".")) if folder.is_dir() else 0
        mark = "*" if name == current else " "
        print(f"{mark} {name:20} {dev.width}x{dev.height:<6} {count:4} wallpapers")
    return 0


def default_device(config: Path) -> str | None:
    match = re.search(r'^default_device = "([^"]+)"', config.read_text(encoding="utf-8"), re.M)
    devices = load(config).devices
    if match and match[1] in devices:
        return match[1]
    return next(iter(devices), None)


def set_default(config: Path, name: str) -> None:
    if name not in load(config).devices:
        _fail(f"Unknown device '{name}'")
    text = re.sub(r'^default_device = .*\n', "", config.read_text(encoding="utf-8"), flags=re.M)
    line = f'default_device = "{name}"\n'
    if "[pipeline]\n" in text:
        text = text.replace("[pipeline]\n", "[pipeline]\n" + line, 1)
    else:
        text = f"[pipeline]\n{line}\n{text}"
    config.write_text(text, encoding="utf-8")


# --- keys -------------------------------------------------------------------


def read_env(env: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if env.is_file():
        for line in env.read_text(encoding="utf-8").splitlines():
            key, sep, value = line.strip().partition("=")
            if sep and not key.startswith("#"):
                values[key.strip()] = value.strip().strip("\"'")
    return values


def write_key(env: Path, name: str, value: str) -> None:
    if "\n" in value or "\r" in value:
        _fail("Keys cannot contain line breaks")
    lines = env.read_text(encoding="utf-8").splitlines() if env.is_file() else []
    lines = [line for line in lines if not line.startswith(f"{name}=")]
    if value:
        lines.append(f"{name}={value}")
    env.touch(mode=0o600, exist_ok=True)
    env.chmod(0o600)
    env.write_text("\n".join(lines) + "\n", encoding="utf-8")


def keys_command(args: argparse.Namespace, env: Path) -> int:
    if args.action == "list":
        stored = read_env(env)
        for name, label in KEYS.items():
            print(f"{'set  ' if stored.get(name) else 'unset'} {name:24} {label}")
        return 0
    value = getpass.getpass(f"{KEYS[args.name]} (hidden): ").strip() if args.action == "set" else ""
    if args.action == "set" and not value:
        _fail("Nothing entered; key left unchanged")
    write_key(env, args.name, value)
    print(f"{args.name} {'saved to ' + str(env) if value else 'removed'}")
    return 0


# --- schedule, wallpaper, health --------------------------------------------


def unit_dir() -> Path:
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "systemd" / "user"


def systemctl(*args: str) -> int:
    if not shutil.which("systemctl"):
        _fail("systemctl not found; run `bin/pinwall-sync` from cron instead")
    return subprocess.run(["systemctl", "--user", *args], check=False).returncode


def render_service(config: Path, rotate: bool) -> str:
    def quote(value: object) -> str:
        return '"' + str(value).replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%") + '"'

    return f"""[Unit]
Description=PinWall wallpaper sync

[Service]
Type=oneshot
ExecStart={quote(ROOT / "bin" / "pinwall-sync")}
Environment={quote(f"PINWALL_CONFIG={config}")}
Environment=PINWALL_APPLY_WALLPAPER={int(rotate)}
Environment=PYTHONUNBUFFERED=1
NoNewPrivileges=true
PrivateTmp=true
Nice=10
"""


TIMER = """[Unit]
Description=Daily PinWall wallpaper sync

[Timer]
OnCalendar=daily
Persistent=true
RandomizedDelaySec=15m

[Install]
WantedBy=timers.target
"""


def schedule(action: str, config: Path, *, rotate: bool = False) -> int:
    if action == "status":
        return systemctl("list-timers", "pinwall.timer", "--no-pager")
    if action == "off":
        return systemctl("disable", "--now", "pinwall.timer")
    unit_dir().mkdir(parents=True, exist_ok=True)
    (unit_dir() / "pinwall.service").write_text(render_service(config, rotate), encoding="utf-8")
    (unit_dir() / "pinwall.timer").write_text(TIMER, encoding="utf-8")
    systemctl("daemon-reload")
    code = systemctl("enable", "--now", "pinwall.timer")
    if code == 0:
        print("Daily sync is on" + (", rotating the wallpaper" if rotate else ""))
    return code


def next_wallpaper(config: Path, mode: str) -> int:
    name = os.environ.get("PINWALL_DESKTOP_DEVICE") or default_device(config)
    if not name:
        _fail("No device yet. Add one with `pinwall device add`.")
    env = {**os.environ, "PINWALL_WALLPAPERS_DIR": str(load(config).output_dir / name)}
    return subprocess.run([str(ROOT / "bin" / "pinwall-wallpaper"), name, mode], env=env, check=False).returncode


def doctor(config: Path) -> int:
    stored = read_env(config.parent / ".env")
    devices = load(config).devices if config.is_file() else {}
    has = lambda key: bool(os.environ.get(key) or stored.get(key))
    setter = next((c for c in ("awww", "swww", "hyprctl", "plasma-apply-wallpaperimage") if shutil.which(c)), None)
    checks = [
        ("config", config.is_file(), "run `pinwall init`"),
        ("devices", bool(devices), "run `pinwall device add`"),
        ("wallpaper setter", bool(setter), "install awww or hyprpaper, or use KDE"),
        ("Pinterest keys", has("PINTEREST_ACCESS_TOKEN") and has("PINTEREST_BOARD_ID"), "`pinwall keys set` (or KWallet)"),
        ("Vision key", has("GOOGLE_VISION_API_KEY"), "`pinwall keys set GOOGLE_VISION_API_KEY` (or KWallet)"),
        ("daily timer", (unit_dir() / "pinwall.timer").is_file(), "`pinwall schedule on`"),
    ]
    for label, ok, hint in checks:
        print(f"{'ok     ' if ok else 'missing'} {label:18}{'' if ok else hint}")
    return 0 if config.is_file() and devices else 1


# --- wizard -----------------------------------------------------------------


def detect_screens() -> list[str]:
    """Sizes of the attached monitors, from Hyprland or X11."""
    try:
        if shutil.which("hyprctl"):
            out = subprocess.run(["hyprctl", "monitors", "-j"], capture_output=True, text=True, timeout=5).stdout
            return [
                f"{m['height']}x{m['width']}" if m.get("transform", 0) % 2 else f"{m['width']}x{m['height']}"
                for m in json.loads(out)
            ]
        if shutil.which("xrandr"):
            out = subprocess.run(["xrandr", "--current"], capture_output=True, text=True, timeout=5).stdout
            return re.findall(r"\bconnected(?: primary)? (\d+x\d+)\+", out)
    except (OSError, ValueError, KeyError, subprocess.SubprocessError):
        pass
    return []


def free_name(base: str, taken) -> str:
    name, number = base, 2
    while name in taken:
        name, number = f"{base}-{number}", number + 1
    return name


def init(config: Path, env: Path) -> int:
    if not sys.stdin.isatty():
        _fail("`init` is interactive. In scripts use `device add NAME --size WxH`.")
    print("\nPinWall setup. Press Enter to accept the [default].\n")
    if not config.is_file():
        create_config(config)

    def try_add(name: str, size: str) -> None:
        try:
            add_device(config, name, size, ask("  Smallest image you'd accept", size))
        except _app().PinWallError as exc:
            print(f"  {exc}")

    print("1. This computer")
    for size in detect_screens():
        if confirm(f"Found a {size} screen. Add it?", not load(config).devices):
            try_add(ask("  Name", free_name("desktop", load(config).devices)), size)

    print("\n2. Other devices (phones, tablets, more monitors)")
    while confirm("Add a device?", not load(config).devices):
        name = ask("  Name", free_name("phone", load(config).devices))
        try_add(name, choose_size())

    devices = load(config).devices
    if len(devices) > 1:
        set_default(config, ask(f"\nWhich one is this computer? ({', '.join(devices)})", default_device(config)))

    print("\n3. API keys (Enter to skip; Wallhaven fetching works without any)")
    stored = read_env(env)
    for name, label in KEYS.items():
        note = ", Enter keeps the current one" if stored.get(name) else ""
        value = getpass.getpass(f"  {label}{note} (hidden): ").strip()
        if value:
            write_key(env, name, value)

    print("\n4. Finishing up")
    link = Path.home() / ".local" / "bin" / "pinwall"
    if not link.exists() and not link.is_symlink() and confirm(f"Install the `pinwall` command to {link}?"):
        link.parent.mkdir(parents=True, exist_ok=True)
        link.symlink_to(ROOT / "pinwall.py")
        if str(link.parent) not in os.environ.get("PATH", "").split(os.pathsep):
            print(f"  Add {link.parent} to your PATH to use it.")
    if shutil.which("systemctl") and confirm("Sync every day?"):
        schedule("on", config, rotate=confirm("Change the wallpaper after each sync?", False))
    if devices and confirm("Download a few wallpapers now?"):
        for name in devices:
            subprocess.run(
                [sys.executable, str(ROOT / "pinwall.py"), "--config", str(config), "--log-format", "text",
                 "wallhaven", "--device", name, "--max-new", "5"],
                check=False,
            )
    print("\nDone. Try `pinwall doctor`, `pinwall device list` or `pinwall next`.")
    return 0
