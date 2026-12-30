from __future__ import annotations

import io
import json
import sys
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest
from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import pinwall


def _make_image_bytes(
    width: int, height: int, fmt: str = "PNG", *, variant: int = 0
) -> bytes:
    """Create a synthetic image with a distinct gradient/pattern for stable dHash testing."""
    img = Image.new("RGB", (width, height), (20, 30, 50))
    draw = ImageDraw.Draw(img)
    if variant == 0:
        draw.rectangle([0, 0, width // 2, height], fill=(240, 200, 80))
        draw.ellipse([width // 4, height // 4, 3 * width // 4, 3 * height // 4], fill=(40, 120, 220))
    elif variant == 1:
        # Completely different visual structure
        draw.rectangle([0, 0, width, height // 2], fill=(20, 220, 140))
        draw.polygon([(0, height), (width // 2, height // 5), (width, height)], fill=(230, 50, 90))
    buf = io.BytesIO()
    if fmt == "JPEG":
        img.save(buf, format="JPEG", quality=85)
    else:
        img.save(buf, format=fmt)
    return buf.getvalue()


@pytest.fixture()
def tmp_env(tmp_path: Path):
    cfg_text = (ROOT / "tests" / "fixture_config.toml").read_text(encoding="utf-8")
    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text(cfg_text, encoding="utf-8")
    cfg = pinwall.load_config(cfg_path)
    conn = pinwall.open_db(cfg.db_path, ROOT / "schema.sql")
    logger = pinwall.setup_logging("json", verbose=False)
    try:
        yield cfg, conn, logger
    finally:
        conn.close()


class _MockServer:
    def __init__(self, handler_fn):
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                outer.requests.append(("GET", self.path, dict(self.headers), b""))
                handler_fn(self, "GET", self.path, b"")

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                body = self.rfile.read(length) if length else b""
                outer.requests.append(("POST", self.path, dict(self.headers), body))
                handler_fn(self, "POST", self.path, body)

            def log_message(self, format, *args):
                return

        self.requests: list[tuple[str, str, dict[str, str], bytes]] = []
        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_port
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *args):
        self.server.shutdown()
        self.server.server_close()


def test_denylist_and_wallhaven_id_extraction(tmp_env):
    cfg, _, _ = tmp_env
    denied = [
        "https://www.pinterest.com/pin/123/",
        "https://in.pinterest.co.uk/pin/123/",
        "https://i.pinimg.com/originals/ab/cd/ef.jpg",
        "https://www.threads.net/@foo/post/bar",
        "https://instagram.com/p/xyz",
        "https://scontent.cdninstagram.com/v/1.jpg",
        "https://www.shutterstock.com/image-photo/abc",
        "https://media.gettyimages.co.uk/id/123",
        "https://stock.adobe.com/images/123",
    ]
    for url in denied:
        assert pinwall.is_denied_url(url, cfg.denylist), f"Expected denied: {url}"

    allowed = [
        "https://wallhaven.cc/w/zyxvyg",
        "https://w.wallhaven.cc/full/zy/wallhaven-zyxvyg.jpg",
        "https://images.unsplash.com/photo-123.jpg",
        "https://images.pexels.com/photos/123.png",
    ]
    for url in allowed:
        assert not pinwall.is_denied_url(url, cfg.denylist), f"Expected allowed: {url}"

    assert pinwall.extract_wallhaven_id("https://wallhaven.cc/w/Ab12Cd") == "ab12cd"
    assert pinwall.extract_wallhaven_id("https://whvn.cc/9x8y7z") == "9x8y7z"
    assert pinwall.extract_wallhaven_id("https://w.wallhaven.cc/full/ab/wallhaven-ab12cd.png") == "ab12cd"
    assert pinwall.extract_wallhaven_id("https://th.wallhaven.cc/lg/ab/ab12cd.jpg") == "ab12cd"
    assert pinwall.extract_wallhaven_id("https://example.com/ab12cd.jpg") is None


def test_candidate_ranking_prefers_wallhaven_unsplash_pexels(tmp_env):
    cfg, _, _ = tmp_env
    urls = [
        "https://random.example.org/pic_thumb.jpg",
        "https://random.example.org/pic.jpg",
        "https://images.pexels.com/photos/1/pic.jpg",
        "https://images.unsplash.com/photo-1.png",
        "https://w.wallhaven.cc/full/ab/wallhaven-abcdef.png",
    ]
    ranked = sorted(
        urls, key=lambda u: pinwall.score_candidate_url(u, cfg.preferred_domains), reverse=True
    )
    assert "wallhaven" in ranked[0]
    assert "unsplash" in ranked[1]
    assert "pexels" in ranked[2]
    assert ranked[-1].endswith("pic_thumb.jpg")


def test_device_resolution_and_aspect_ratio_gate(tmp_env):
    cfg, _, _ = tmp_env
    # IdeaPad Slim 5 16:10 accepts 1920x1200 and 2560x1600, rejects small & ultrawide
    assert [p.name for p, _ in pinwall.match_devices(1920, 1200, cfg.devices)] == ["ideapad-16x10"]
    assert [p.name for p, _ in pinwall.match_devices(2560, 1600, cfg.devices)] == ["ideapad-16x10"]
    assert pinwall.match_devices(1280, 800, cfg.devices) == []  # too small
    assert pinwall.match_devices(3440, 1440, cfg.devices) == []  # ultrawide off-ratio

    # Tall phone wallpaper matches all 3 Android profiles without stretching
    phone_matches = {p.name for p, _ in pinwall.match_devices(1216, 2640, cfg.devices)}
    assert phone_matches == {"pixel-8", "vivo-x300", "galaxy-note-10"}

    # 9:16 (1080x1920) is too short & off-ratio for 20:9 Pixel 8 / Vivo X300 / Note 10
    assert pinwall.match_devices(1080, 1920, cfg.devices) == []


def test_dhash_perceptual_dedupe():
    png = _make_image_bytes(640, 400, "PNG", variant=0)
    jpg = _make_image_bytes(640, 400, "JPEG", variant=0)
    other = _make_image_bytes(640, 400, "PNG", variant=1)

    _, _, _, h_png = pinwall.inspect_image(png)
    _, _, _, h_jpg = pinwall.inspect_image(jpg)
    _, _, _, h_other = pinwall.inspect_image(other)

    assert pinwall.hamming_distance_hex(h_png, h_jpg) <= 6
    assert pinwall.hamming_distance_hex(h_png, h_other) > 10


def test_ssrf_blocks_local_and_file_schemes():
    with pytest.raises(pinwall.RejectedError):
        pinwall.validate_public_url("file:///etc/passwd")
    with pytest.raises(pinwall.RejectedError):
        pinwall.validate_public_url("http://127.0.0.1:8080/secret")
    with pytest.raises(pinwall.RejectedError):
        pinwall.validate_public_url("http://169.254.169.254/latest/meta-data/")


def test_manual_import_modes_idempotent(tmp_env, tmp_path: Path):
    _, conn, _ = tmp_env
    json_file = tmp_path / "pins.json"
    json_file.write_text(
        json.dumps(
            {
                "items": [
                    {
                        "id": "p1",
                        "media": {"images": {"originals": {"url": "https://i.pinimg.com/originals/1.jpg"}}},
                        "title": "Board Export Pin",
                    },
                    "https://wallhaven.cc/w/abcdef",
                ]
            }
        ),
        encoding="utf-8",
    )
    txt_file = tmp_path / "urls.txt"
    txt_file.write_text("# comment\nhttps://images.unsplash.com/photo-1\n\n", encoding="utf-8")

    p_json = pinwall.load_manual_pins(file_path=json_file)
    p_txt = pinwall.load_manual_pins(file_path=txt_file, urls=["https://wallhaven.cc/w/abcdef"])
    added_first = sum(
        pinwall.upsert_pin(conn, pin_id=p["pin_id"], source="manual", pin_image_url=p["pin_image_url"], title=p["title"])
        for p in p_json + p_txt
    )
    added_second = sum(
        pinwall.upsert_pin(conn, pin_id=p["pin_id"], source="manual", pin_image_url=p["pin_image_url"], title=p["title"])
        for p in p_json + p_txt
    )
    conn.commit()
    assert added_first == 3  # p1, wallhaven abcdef (deduped), unsplash photo-1
    assert added_second == 0


def test_pinterest_pagination_and_error_handling():
    def handler(req, method, path, body):
        parsed = urllib.parse.urlparse(path)
        qs = urllib.parse.parse_qs(parsed.query)
        assert req.headers.get("Authorization") == "Bearer tok-secret"
        if parsed.path == "/v5/boards/b1/pins":
            assert qs.get("page_size") == ["250"]
            if "bookmark" not in qs:
                resp = {
                    "items": [
                        {
                            "id": "101",
                            "title": "First",
                            "media": {"images": {"600x": {"url": "https://i.pinimg.com/600x/1.jpg", "width": 600, "height": 400}, "originals": {"url": "https://i.pinimg.com/originals/1.jpg"}}},
                        }
                    ],
                    "bookmark": "cur-2",
                }
            else:
                assert qs["bookmark"] == ["cur-2"]
                resp = {
                    "items": [
                        {
                            "id": "102",
                            "media": {"images": {"1200x": {"url": "https://i.pinimg.com/1200x/2.jpg", "width": 1200, "height": 800}}},
                        }
                    ],
                    "bookmark": None,
                }
            raw = json.dumps(resp).encode()
            req.send_response(200)
            req.send_header("Content-Type", "application/json")
            req.end_headers()
            req.wfile.write(raw)
        elif parsed.path == "/v5/boards/authfail/pins":
            req.send_response(401)
            req.end_headers()
            req.wfile.write(b'{"message":"Unauthorized"}')
        elif parsed.path == "/v5/boards/missing/pins":
            req.send_response(404)
            req.end_headers()
            req.wfile.write(b'{"message":"Not found"}')
        else:
            req.send_response(404)
            req.end_headers()

    with _MockServer(handler) as srv:
        client = pinwall.PinterestClient("tok-secret", base_url=f"{srv.base_url}/v5")
        pins = client.fetch_board_pins("b1", allow_private=True)
        assert [p["pin_id"] for p in pins] == ["101", "102"]
        assert pins[0]["pin_image_url"] == "https://i.pinimg.com/originals/1.jpg"
        assert pins[1]["pin_image_url"] == "https://i.pinimg.com/1200x/2.jpg"

        with pytest.raises(pinwall.AuthError):
            client.fetch_board_pins("authfail", allow_private=True)
        with pytest.raises(pinwall.NotFoundError):
            client.fetch_board_pins("missing", allow_private=True)


def test_end_to_end_vision_wallhaven_dedupe_and_manifest(tmp_env):
    cfg, conn, logger = tmp_env
    desktop_png = _make_image_bytes(1920, 1200, "PNG", variant=0)
    desktop_jpg = _make_image_bytes(1920, 1200, "JPEG", variant=0)  # perceptual dupe
    phone_png = _make_image_bytes(1216, 2640, "PNG", variant=1)
    tiny_png = _make_image_bytes(400, 250, "PNG", variant=1)

    def handler(req, method, path, body):
        if path == "/vision":
            assert req.headers.get("X-Goog-Api-Key") == "vis-key"
            payload = json.loads(body.decode("utf-8"))
            assert len(payload["requests"]) == 3
            # Verify raw imageUri only — NEVER base64 "content"
            for r in payload["requests"]:
                assert "imageUri" in r["image"]["source"]
                assert "content" not in r["image"]
            resp = {
                "responses": [
                    {
                        "safeSearchAnnotation": {"adult": "VERY_UNLIKELY", "violence": "VERY_UNLIKELY", "racy": "UNLIKELY"},
                        "webDetection": {
                            "fullMatchingImages": [
                                {"url": "https://i.pinimg.com/originals/blocked.jpg"},
                                {"url": "https://www.shutterstock.com/watermarked.jpg"},
                                {"url": f"{srv.base_url}/img/tiny.png"},
                                {"url": f"{srv.base_url}/img/desktop.png"},
                            ]
                        },
                    },
                    {
                        "safeSearchAnnotation": {"adult": "VERY_LIKELY", "violence": "VERY_UNLIKELY", "racy": "LIKELY"},
                        "webDetection": {
                            "fullMatchingImages": [{"url": f"{srv.base_url}/img/phone.png"}]
                        },
                    },
                    {
                        "safeSearchAnnotation": {"adult": "VERY_UNLIKELY", "violence": "VERY_UNLIKELY", "racy": "VERY_UNLIKELY"},
                        "webDetection": {
                            "fullMatchingImages": [{"url": f"{srv.base_url}/img/desktop_dup.jpg"}]
                        },
                    },
                ]
            }
            raw = json.dumps(resp).encode()
            req.send_response(200)
            req.send_header("Content-Type", "application/json")
            req.end_headers()
            req.wfile.write(raw)
        elif path.startswith("/wh/search"):
            assert "purity=110" in path  # NSFW bit stripped without API key
            raw = json.dumps({"data": [], "meta": {"last_page": 1}}).encode()
            req.send_response(200)
            req.send_header("Content-Type", "application/json")
            req.end_headers()
            req.wfile.write(raw)
        elif path == "/wh/w/ab12cd":
            raw = json.dumps(
                {
                    "data": {
                        "id": "ab12cd",
                        "purity": "sfw",
                        "path": f"{srv.base_url}/img/phone.png",
                    }
                }
            ).encode()
            req.send_response(200)
            req.send_header("Content-Type", "application/json")
            req.end_headers()
            req.wfile.write(raw)
        elif path == "/img/desktop.png":
            req.send_response(200)
            req.send_header("Content-Type", "image/png")
            req.end_headers()
            req.wfile.write(desktop_png)
        elif path == "/img/desktop_dup.jpg":
            req.send_response(200)
            req.send_header("Content-Type", "image/jpeg")
            req.end_headers()
            req.wfile.write(desktop_jpg)
        elif path == "/img/phone.png":
            req.send_response(200)
            req.send_header("Content-Type", "image/png")
            req.end_headers()
            req.wfile.write(phone_png)
        elif path == "/img/tiny.png":
            req.send_response(200)
            req.send_header("Content-Type", "image/png")
            req.end_headers()
            req.wfile.write(tiny_png)
        else:
            req.send_response(404)
            req.end_headers()

    with _MockServer(handler) as srv:
        # 1 direct Wallhaven pin (skips Vision quota!) + 3 pins going through Vision
        pinwall.upsert_pin(conn, pin_id="p_wh", source="manual", pin_image_url="https://wallhaven.cc/w/ab12cd")
        pinwall.upsert_pin(conn, pin_id="p_ok", source="pinterest", pin_image_url="https://i.pinimg.com/originals/ok.jpg")
        pinwall.upsert_pin(conn, pin_id="p_nsfw", source="pinterest", pin_image_url="https://i.pinimg.com/originals/nsfw.jpg")
        pinwall.upsert_pin(conn, pin_id="p_dup", source="pinterest", pin_image_url="https://i.pinimg.com/originals/dup.jpg")
        conn.commit()

        vis = pinwall.VisionClient("vis-key", endpoint=f"{srv.base_url}/vision")
        wh = pinwall.WallhavenClient(base_url=f"{srv.base_url}/wh", min_interval_sec=0.0)
        assert pinwall._effective_wallhaven_purity(cfg, wh) == "100"
        # Ensure Wallhaven strips NSFW bit when no API key is configured
        wh.search(purity="111", allow_private=True)

        stats = pinwall.resolve_pending_pins(
            conn, cfg, logger, vision_client=vis, wh_client=wh, allow_private=True
        )
        assert stats["direct_wallhaven"] == 1
        assert stats["accepted_images"] == 2  # phone via wallhaven + desktop via vision
        assert stats["rejected"] == 2  # nsfw + perceptual duplicate
        assert stats["errors"] == 0

        # Verify Vision usage recorded only the 3 non-Wallhaven pins
        usage = pinwall.get_vision_usage(conn, pinwall.utc_month())
        assert usage == {"WEB_DETECTION": 3, "SAFE_SEARCH_DETECTION": 3}

        # Verify manifest output
        count = pinwall.write_manifest(conn, cfg.manifest_path, cfg.output_dir)
        assert count == 4  # 1 desktop + 3 Android profiles (hardlinked/copied)
        manifest = json.loads(cfg.manifest_path.read_text(encoding="utf-8"))
        for item in manifest:
            assert {"id", "device", "width", "height", "sha256", "source_url", "path"} <= set(item.keys())
            assert (cfg.output_dir / item["path"]).is_file()

        devices_in_manifest = {m["device"] for m in manifest}
        assert devices_in_manifest == {"ideapad-16x10", "pixel-8", "vivo-x300", "galaxy-note-10"}

        # Verify monthly budget cap trips cleanly
        pinwall.upsert_pin(conn, pin_id="p_over", source="pinterest", pin_image_url="https://i.pinimg.com/originals/over.jpg")
        conn.commit()
        capped_cfg = pinwall.dataclasses.replace(cfg, vision_monthly_limit=3)
        with pytest.raises(pinwall.BudgetExceededError):
            pinwall.resolve_pending_pins(
                conn, capped_cfg, logger, vision_client=vis, wh_client=wh, allow_private=True
            )


def test_network_failure_leaves_pin_pending(tmp_env, monkeypatch):
    cfg, conn, logger = tmp_env

    def offline(*args, **kwargs):
        raise pinwall.socket.gaierror("offline")

    monkeypatch.setattr(pinwall.socket, "getaddrinfo", offline)
    pinwall.upsert_pin(conn, pin_id="p", source="manual", pin_image_url="https://wallhaven.cc/w/ab12cd")
    stats = pinwall.resolve_pending_pins(
        conn, cfg, logger, vision_client=None,
        wh_client=pinwall.WallhavenClient(min_interval_sec=0),
    )
    assert stats["errors"] == 1
    assert conn.execute("SELECT status FROM pins").fetchone()[0] == "pending"
