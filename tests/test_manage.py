from __future__ import annotations

import io
import os
import subprocess
import sys
from pathlib import Path

from PIL import Image

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import manage
import pinwall


def cli(config: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(ROOT / "pinwall.py"), "--config", str(config), *args],
        capture_output=True, text=True, stdin=subprocess.DEVNULL,
    )


def test_device_add_list_default_remove(tmp_path):
    config = tmp_path / "config.toml"
    assert cli(config, "device", "add", "laptop", "--size", "1920x1200").returncode == 0
    assert cli(config, "device", "add", "phone", "--size", "1080x2400").returncode == 0
    assert list(pinwall.load_config(config).devices) == ["laptop", "phone"]
    assert cli(config, "device", "default").stdout.strip() == "laptop"
    assert cli(config, "device", "default", "phone").stdout.strip() == "phone"
    assert "1080x2400" in cli(config, "device", "list").stdout
    assert cli(config, "device", "remove", "phone").returncode == 0
    assert list(pinwall.load_config(config).devices) == ["laptop"]
    assert cli(config, "device", "default").stdout.strip() == "laptop"


def test_bad_input_is_refused(tmp_path):
    config = tmp_path / "config.toml"
    for args in (["a b", "--size", "1920x1080"], ["ok", "--size", "huge"]):
        assert cli(config, "device", "add", *args).returncode == 1
    assert cli(config, "run").returncode == 1


def test_new_device_gets_existing_images_and_remove_deletes_them(tmp_path):
    config = tmp_path / "config.toml"
    cli(config, "device", "add", "laptop", "--size", "1920x1200")
    cfg = pinwall.load_config(config)
    conn = pinwall.open_db(cfg.db_path, ROOT / "schema.sql")
    (cfg.output_dir / "laptop").mkdir(parents=True)
    Image.new("RGB", (1920, 1200)).save(cfg.output_dir / "laptop" / "x.png")
    conn.execute(
        "INSERT INTO images (image_id, sha256, dhash, width, height, format, bytes, source_url, source_domain)"
        " VALUES ('x', 's', '0', 1920, 1200, 'PNG', 1, 'u', 'd')"
    )
    conn.execute("INSERT INTO device_files (image_id, device, path, ratio_diff) VALUES ('x','laptop','laptop/x.png',0)")
    conn.commit()
    cli(config, "device", "add", "second", "--size", "1920x1200")
    assert (cfg.output_dir / "second" / "x.png").is_file()
    cli(config, "device", "remove", "second", "--delete-files")
    assert not (cfg.output_dir / "second" / "x.png").exists()
    assert (cfg.output_dir / "laptop" / "x.png").is_file()
    conn.close()


def test_keys_are_private(tmp_path):
    env = tmp_path / ".env"
    manage.write_key(env, "WALLHAVEN_API_KEY", "abc")
    manage.write_key(env, "WALLHAVEN_API_KEY", "def")
    assert manage.read_env(env) == {"WALLHAVEN_API_KEY": "def"}
    assert env.stat().st_mode & 0o777 == 0o600
