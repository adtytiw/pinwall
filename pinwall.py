#!/usr/bin/env python3
"""PinWall: minimal single-user wallpaper pipeline.

Polls a Pinterest board (or imports manual JSON/URL lists), resolves saved pins
into high-res wallpapers via Google Cloud Vision Web Detection + Safe Search and
Wallhaven API v1, enforces denylist/SFW/resolution/aspect-ratio/dHash gates, and
outputs device-sorted folders plus an atomic flat manifest.json.

Dependencies: Python 3.12 stdlib + Pillow.
"""

from __future__ import annotations

import argparse
import dataclasses
import datetime as dt
import hashlib
import http.client
import io
import ipaddress
import json
import logging
import os
import random
import re
import shutil
import socket
import sqlite3
import sys
import tempfile
import time
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import Any

from PIL import Image, ImageOps, UnidentifiedImageError

import manage

USER_AGENT = "PinWall/1.0 (+minimal-wallpaper-pipeline)"
SUPPORTED_FORMATS = {"JPEG": ".jpg", "PNG": ".png", "WEBP": ".webp"}
LIKELIHOOD_RANK = {
    "UNKNOWN": 0,
    "VERY_UNLIKELY": 1,
    "UNLIKELY": 2,
    "POSSIBLE": 3,
    "LIKELY": 4,
    "VERY_LIKELY": 5,
}
SAFE_SEARCH_FIELDS = ("adult", "violence", "racy")
WALLHAVEN_ID_PATTERNS = (
    re.compile(r"^https?://(?:www\.)?wallhaven\.cc/w/([a-z0-9]{6})(?:[/?#]|$)", re.IGNORECASE),
    re.compile(r"^https?://whvn\.cc/([a-z0-9]{6})(?:[/?#]|$)", re.IGNORECASE),
    re.compile(
        r"^https?://w\.wallhaven\.cc/full/[a-z0-9]{2}/wallhaven-([a-z0-9]{6})\.", re.IGNORECASE
    ),
    re.compile(r"^https?://th\.wallhaven\.cc/[^/]+/[a-z0-9]{2}/([a-z0-9]{6})\.", re.IGNORECASE),
)


# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------


class JsonLogFormatter(logging.Formatter):
    """Structured JSON-line formatter compatible with systemd journal."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": dt.datetime.fromtimestamp(record.created, tz=dt.UTC).strftime(
                "%Y-%m-%dT%H:%M:%SZ"
            ),
            "level": record.levelname,
            "msg": record.getMessage(),
        }
        extra = getattr(record, "fields", None)
        if isinstance(extra, dict):
            payload.update(extra)
        if record.exc_info:
            payload["exc"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


class TextLogFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        ts = dt.datetime.fromtimestamp(record.created, tz=dt.UTC).strftime(
            "%H:%M:%S"
        )
        base = f"{ts} {record.levelname:<5} {record.getMessage()}"
        extra = getattr(record, "fields", None)
        if isinstance(extra, dict) and extra:
            kv = " ".join(f"{k}={json.dumps(v)}" for k, v in extra.items())
            return f"{base} | {kv}"
        return base


def setup_logging(log_format: str = "json", verbose: bool = False) -> logging.Logger:
    logger = logging.getLogger("pinwall")
    logger.handlers.clear()
    logger.setLevel(logging.DEBUG if verbose else logging.INFO)
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(
        JsonLogFormatter() if log_format == "json" else TextLogFormatter()
    )
    logger.addHandler(handler)
    logger.propagate = False
    return logger


def log_event(
    logger: logging.Logger, level: int, msg: str, **fields: Any
) -> None:
    logger.log(level, msg, extra={"fields": fields})


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


class PinWallError(Exception):
    """Base error for expected pipeline failures."""


class HttpError(PinWallError):
    def __init__(self, message: str, status: int | None = None, retry_after: float | None = None):
        super().__init__(message)
        self.status = status
        self.retry_after = retry_after


class AuthError(HttpError):
    pass


class NotFoundError(HttpError):
    pass


class RateLimitError(HttpError):
    pass


def is_transient(exc: Exception) -> bool:
    """Network trouble, rate limits and server errors: worth retrying next run."""
    return isinstance(exc, HttpError) and (exc.status is None or exc.status == 429 or exc.status >= 500)


class BudgetExceededError(PinWallError):
    pass


class RejectedError(PinWallError):
    pass


# ---------------------------------------------------------------------------
# Config & env loading
# ---------------------------------------------------------------------------


@dataclasses.dataclass(frozen=True)
class DeviceProfile:
    name: str
    width: int
    height: int
    min_width: int
    min_height: int
    min_pixels: int
    max_ratio_diff: float
    wallhaven_atleast: str = ""
    wallhaven_ratios: str = ""

    @property
    def target_ratio(self) -> float:
        return self.width / self.height


@dataclasses.dataclass(frozen=True)
class Config:
    base_dir: Path
    db_path: Path
    output_dir: Path
    manifest_path: Path
    dhash_threshold: int
    sfw_only: bool
    safe_search_block_at: str
    vision_monthly_limit: int
    vision_batch_size: int
    vision_max_results: int
    max_download_bytes: int
    max_vision_request_bytes: int
    request_timeout_sec: int
    max_candidates_per_pin: int
    wallhaven_base_url: str
    wallhaven_categories: str
    wallhaven_purity: str
    wallhaven_sorting: str
    wallhaven_order: str
    wallhaven_top_range: str
    wallhaven_min_interval_sec: float
    denylist: tuple[str, ...]
    preferred_domains: tuple[str, ...]
    devices: dict[str, DeviceProfile]


def load_env_file(env_path: Path) -> None:
    """Safely load KEY=VALUE lines from .env into os.environ without overwriting existing keys."""
    if not env_path.is_file():
        return
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
            continue
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        if key not in os.environ or os.environ[key] == "":
            os.environ[key] = val


def _resolve_path(base_dir: Path, raw: str) -> Path:
    p = Path(raw).expanduser()
    return p if p.is_absolute() else (base_dir / p).resolve()


def load_config(config_path: Path, *, require_devices: bool = True) -> Config:
    raw = tomllib.loads(config_path.read_text(encoding="utf-8"))
    base_dir = config_path.resolve().parent
    paths = raw.get("paths", {})
    pipe = raw.get("pipeline", {})
    wh = raw.get("wallhaven", {})
    filters = raw.get("filters", {})

    devices: dict[str, DeviceProfile] = {}
    for name, spec in raw.get("devices", {}).items():
        w = int(spec["width"])
        h = int(spec["height"])
        min_w = int(spec.get("min_width", w))
        min_h = int(spec.get("min_height", h))
        min_px = int(spec.get("min_pixels", min_w * min_h))
        devices[name] = DeviceProfile(
            name=name,
            width=w,
            height=h,
            min_width=min_w,
            min_height=min_h,
            min_pixels=min_px,
            max_ratio_diff=float(spec.get("max_ratio_diff", 0.12)),
            wallhaven_atleast=str(spec.get("wallhaven_atleast", f"{min_w}x{min_h}")),
            wallhaven_ratios=str(spec.get("wallhaven_ratios", "")),
        )
    if not devices and require_devices:
        raise PinWallError("No devices yet. Run `pinwall init` or `pinwall device add`.")

    block_level = str(pipe.get("safe_search_block_at", "LIKELY")).upper()
    if block_level not in LIKELIHOOD_RANK:
        raise PinWallError(f"Invalid safe_search_block_at value: {block_level}")

    batch_size = max(1, min(16, int(pipe.get("vision_batch_size", 16))))

    return Config(
        base_dir=base_dir,
        db_path=_resolve_path(base_dir, paths.get("db", "data/pinwall.db")),
        output_dir=_resolve_path(base_dir, paths.get("output_dir", "wallpapers")),
        manifest_path=_resolve_path(
            base_dir, paths.get("manifest", "wallpapers/manifest.json")
        ),
        dhash_threshold=int(pipe.get("dhash_threshold", 6)),
        sfw_only=bool(pipe.get("sfw_only", True)),
        safe_search_block_at=block_level,
        vision_monthly_limit=int(pipe.get("vision_monthly_limit", 950)),
        vision_batch_size=batch_size,
        vision_max_results=int(pipe.get("vision_max_results", 20)),
        max_download_bytes=int(pipe.get("max_download_bytes", 20 * 1024 * 1024)),
        max_vision_request_bytes=int(
            pipe.get("max_vision_request_bytes", 10 * 1024 * 1024)
        ),
        request_timeout_sec=int(pipe.get("request_timeout_sec", 20)),
        max_candidates_per_pin=int(pipe.get("max_candidates_per_pin", 10)),
        wallhaven_base_url=str(wh.get("base_url", "https://wallhaven.cc/api/v1")).rstrip(
            "/"
        ),
        wallhaven_categories=str(wh.get("categories", "110")),
        wallhaven_purity=str(wh.get("purity", "100")),
        wallhaven_sorting=str(wh.get("sorting", "toplist")),
        wallhaven_order=str(wh.get("order", "desc")),
        wallhaven_top_range=str(wh.get("top_range", "1M")),
        wallhaven_min_interval_sec=float(wh.get("min_interval_sec", 1.4)),
        denylist=tuple(str(d).lower().strip() for d in filters.get("denylist", ())),
        preferred_domains=tuple(
            str(d).lower().strip() for d in filters.get("preferred_domains", ())
        ),
        devices=devices,
    )


# ---------------------------------------------------------------------------
# URL filtering, SSRF hygiene, and Wallhaven ID extraction
# ---------------------------------------------------------------------------


def extract_host(url: str) -> str:
    parsed = urllib.parse.urlparse(url)
    return (parsed.hostname or "").lower().rstrip(".")


def validate_public_url(url: str, *, allow_private: bool = False) -> str:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise RejectedError(f"Unsupported URL scheme: {parsed.scheme or 'none'}")
    host = (parsed.hostname or "").strip()
    if not host:
        raise RejectedError("URL is missing hostname")
    if allow_private:
        return url
    try:
        ip = ipaddress.ip_address(host)
        if not ip.is_global:
            raise RejectedError(f"Blocked non-public IP address: {host}")
        return url
    except ValueError:
        pass
    if host.lower() in ("localhost", "localhost.localdomain"):
        raise RejectedError("Blocked localhost URL")
    try:
        infos = socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80))
    except socket.gaierror as exc:
        raise HttpError(f"DNS resolution failed for {host}: {exc}") from exc
    for info in infos:
        addr = info[4][0]
        try:
            ip = ipaddress.ip_address(addr)
        except ValueError:
            continue
        if not ip.is_global:
            raise RejectedError(f"Blocked host resolving to non-public IP: {host}")
    return url


def matches_domain_pattern(host: str, pattern: str) -> bool:
    """Match exact host, subdomains, and trailing wildcard TLDs like 'pinterest.*'."""
    host = host.lower().rstrip(".")
    pattern = pattern.lower().strip().rstrip(".")
    if not host or not pattern:
        return False
    if pattern.endswith(".*"):
        prefix = pattern[:-2]  # e.g. "pinterest"
        parts = host.split(".")
        # Matches pinterest.com, www.pinterest.co.uk, in.pinterest.com, etc.
        return any(part == prefix for part in parts[:-1])
    return host == pattern or host.endswith("." + pattern)


def is_denied_url(url: str, denylist: tuple[str, ...]) -> bool:
    host = extract_host(url)
    if not host:
        return True
    return any(matches_domain_pattern(host, pat) for pat in denylist)


def extract_wallhaven_id(url: str) -> str | None:
    for regex in WALLHAVEN_ID_PATTERNS:
        m = regex.match(url)
        if m:
            return m.group(1).lower()
    return None


def score_candidate_url(url: str, preferred_domains: tuple[str, ...]) -> int:
    """Higher score = higher priority."""
    host = extract_host(url)
    path_lower = urllib.parse.urlparse(url).path.lower()
    score = 0
    for idx, pref in enumerate(preferred_domains):
        if matches_domain_pattern(host, pref):
            score += 100 - idx * 5
            break
    if path_lower.endswith(".png"):
        score += 12
    elif path_lower.endswith((".jpg", ".jpeg", ".webp")):
        score += 10
    if any(tok in url.lower() for tok in ("thumb", "small", "_xs", "_sm", "236x", "400x")):
        score -= 25
    return score


# ---------------------------------------------------------------------------
# Defensive HTTP helpers (stdlib urllib, zero external SDKs)
# ---------------------------------------------------------------------------


def _parse_retry_after(header_value: str | None) -> float | None:
    if not header_value:
        return None
    try:
        return max(0.0, min(60.0, float(header_value.strip())))
    except ValueError:
        return None


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    def __init__(self, allow_private: bool = False):
        self.allow_private = allow_private

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        validate_public_url(newurl, allow_private=self.allow_private)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _build_opener(allow_private: bool = False) -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(_SafeRedirectHandler(allow_private=allow_private))


def http_request_json(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    body_bytes: bytes | None = None,
    timeout: int = 20,
    max_retries: int = 3,
    allow_private: bool = False,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    validate_public_url(url, allow_private=allow_private)
    req_headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    if headers:
        req_headers.update(headers)
    if body_bytes is not None and "Content-Type" not in req_headers:
        req_headers["Content-Type"] = "application/json"

    opener = _build_opener(allow_private=allow_private)
    last_err: Exception | None = None

    for attempt in range(max_retries + 1):
        req = urllib.request.Request(
            url, data=body_bytes, headers=req_headers, method=method
        )
        try:
            with opener.open(req, timeout=timeout) as resp:
                raw = resp.read()
                if not raw:
                    return {}
                return json.loads(raw.decode("utf-8"))
        except urllib.error.HTTPError as exc:
            status = exc.code
            retry_after = _parse_retry_after(exc.headers.get("Retry-After") if exc.headers else None)
            try:
                detail = exc.read(512).decode("utf-8", errors="replace").strip()
            except (OSError, ValueError):
                detail = ""
            short_msg = f"HTTP {status} for {extract_host(url)}" + (f": {detail[:180]}" if detail else "")
            if status in (401, 403):
                raise AuthError(short_msg, status=status) from exc
            if status == 404:
                raise NotFoundError(short_msg, status=status) from exc
            if status == 429:
                err = RateLimitError(short_msg, status=status, retry_after=retry_after)
                last_err = err
                if attempt < max_retries:
                    delay = retry_after if retry_after is not None else (2.0 ** attempt) + random.uniform(0.1, 0.5)
                    sleep_fn(delay)
                    continue
                raise err from exc
            if status >= 500:
                last_err = HttpError(short_msg, status=status, retry_after=retry_after)
                if attempt < max_retries:
                    delay = retry_after if retry_after is not None else (1.5 ** attempt) + random.uniform(0.1, 0.4)
                    sleep_fn(delay)
                    continue
                raise last_err from exc
            raise HttpError(short_msg, status=status) from exc
        except (OSError, http.client.HTTPException, ValueError) as exc:
            last_err = HttpError(f"Request error for {extract_host(url)}: {exc}")
            if attempt < max_retries:
                sleep_fn((1.5 ** attempt) + random.uniform(0.1, 0.4))
                continue
            raise last_err from exc

    raise last_err or HttpError(f"Request failed for {extract_host(url)}")


def http_download_bytes(
    url: str,
    *,
    max_bytes: int,
    timeout: int = 20,
    headers: dict[str, str] | None = None,
    allow_private: bool = False,
) -> tuple[bytes, str]:
    validate_public_url(url, allow_private=allow_private)
    req_headers = {"User-Agent": USER_AGENT, "Accept": "image/*,*/*;q=0.8"}
    if headers:
        req_headers.update(headers)
    opener = _build_opener(allow_private=allow_private)
    req = urllib.request.Request(url, headers=req_headers, method="GET")
    try:
        with opener.open(req, timeout=timeout) as resp:
            content_type = (resp.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            cl = resp.headers.get("Content-Length")
            if cl and cl.isdigit() and int(cl) > max_bytes:
                raise RejectedError(f"Image exceeds max_download_bytes ({cl} > {max_bytes})")
            buf = io.BytesIO()
            total = 0
            while True:
                chunk = resp.read(65536)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    raise RejectedError(f"Image stream exceeded max_download_bytes ({max_bytes})")
                buf.write(chunk)
            return buf.getvalue(), content_type
    except urllib.error.HTTPError as exc:
        raise HttpError(f"Download HTTP {exc.code} for {extract_host(url)}", status=exc.code) from exc
    except (OSError, http.client.HTTPException) as exc:
        raise HttpError(f"Download error for {extract_host(url)}: {exc}") from exc


# ---------------------------------------------------------------------------
# Image inspection, dHash, and aspect-ratio matching
# ---------------------------------------------------------------------------


def compute_dhash(img: Image.Image) -> str:
    """Compute 64-bit difference hash as a 16-char lowercase hex string."""
    gray = img.convert("L").resize((9, 8), Image.Resampling.LANCZOS)
    pixels = list(gray.get_flattened_data() if hasattr(gray, "get_flattened_data") else gray.getdata())
    bits = 0
    for row in range(8):
        offset = row * 9
        for col in range(8):
            bits = (bits << 1) | (1 if pixels[offset + col] > pixels[offset + col + 1] else 0)
    return f"{bits:016x}"


def hamming_distance_hex(h1: str, h2: str) -> int:
    return (int(h1, 16) ^ int(h2, 16)).bit_count()


def inspect_image(data: bytes) -> tuple[int, int, str, str]:
    """Validate image bytes and return (width, height, format, dhash_hex)."""
    try:
        with Image.open(io.BytesIO(data)) as raw_img:
            fmt = (raw_img.format or "").upper()
            if fmt not in SUPPORTED_FORMATS:
                raise RejectedError(f"Unsupported image format: {fmt or 'unknown'}")
            raw_img.load()
            img = ImageOps.exif_transpose(raw_img)
            width, height = img.size
            if width <= 0 or height <= 0:
                raise RejectedError("Invalid image dimensions")
            dhash = compute_dhash(img)
            return width, height, fmt, dhash
    except RejectedError:
        raise
    except (UnidentifiedImageError, OSError, ValueError) as exc:
        raise RejectedError(f"Invalid image payload: {exc}") from exc


def match_devices(
    width: int, height: int, devices: dict[str, DeviceProfile]
) -> list[tuple[DeviceProfile, float]]:
    """Return all matching (DeviceProfile, relative_ratio_diff) without stretching."""
    img_ratio = width / height
    pixels = width * height
    matches: list[tuple[DeviceProfile, float]] = []
    for profile in devices.values():
        if width < profile.min_width or height < profile.min_height:
            continue
        if pixels < profile.min_pixels:
            continue
        diff = abs(img_ratio - profile.target_ratio) / profile.target_ratio
        if diff <= profile.max_ratio_diff:
            matches.append((profile, diff))
    matches.sort(key=lambda pair: pair[1])
    return matches


# ---------------------------------------------------------------------------
# SQLite storage
# ---------------------------------------------------------------------------


def utc_now() -> str:
    return dt.datetime.now(tz=dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def utc_month() -> str:
    return dt.datetime.now(tz=dt.UTC).strftime("%Y-%m")


def open_db(db_path: Path, schema_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    conn.executescript(schema_path.read_text(encoding="utf-8"))
    conn.commit()
    return conn


def upsert_pin(
    conn: sqlite3.Connection,
    *,
    pin_id: str,
    source: str,
    pin_image_url: str,
    source_url: str | None = None,
    title: str | None = None,
) -> bool:
    """Insert pin if unseen. Returns True if newly added."""
    cur = conn.execute(
        """
        INSERT OR IGNORE INTO pins (pin_id, source, source_url, pin_image_url, title)
        VALUES (?, ?, ?, ?, ?)
        """,
        (pin_id, source, source_url, pin_image_url, title),
    )
    return cur.rowcount > 0


def set_pin_status(
    conn: sqlite3.Connection, pin_id: str, status: str, error_msg: str | None = None
) -> None:
    conn.execute(
        """
        UPDATE pins SET status = ?, error_msg = ?, updated_at = ?
        WHERE pin_id = ?
        """,
        (status, error_msg, utc_now(), pin_id),
    )


def get_vision_usage(conn: sqlite3.Connection, month: str) -> dict[str, int]:
    rows = conn.execute(
        "SELECT feature, units FROM vision_usage WHERE month = ?", (month,)
    ).fetchall()
    return {row["feature"]: int(row["units"]) for row in rows}


def add_vision_usage(
    conn: sqlite3.Connection, month: str, feature: str, count: int
) -> None:
    conn.execute(
        """
        INSERT INTO vision_usage (month, feature, units)
        VALUES (?, ?, ?)
        ON CONFLICT(month, feature) DO UPDATE SET units = units + excluded.units
        """,
        (month, feature, count),
    )


def find_duplicate_image(
    conn: sqlite3.Connection, sha256: str, dhash: str, threshold: int
) -> str | None:
    row = conn.execute(
        "SELECT image_id FROM images WHERE sha256 = ?", (sha256,)
    ).fetchone()
    if row:
        return str(row["image_id"])
    if threshold < 0:
        return None
    for row in conn.execute("SELECT image_id, dhash FROM images").fetchall():
        if hamming_distance_hex(dhash, str(row["dhash"])) <= threshold:
            return str(row["image_id"])
    return None


def atomic_write_bytes(dest: Path, data: bytes) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".pinwall-", dir=str(dest.parent))
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_name, dest)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def write_manifest(conn: sqlite3.Connection, manifest_path: Path, output_dir: Path) -> int:
    rows = conn.execute(
        """
        SELECT
            i.image_id AS id,
            df.device AS device,
            i.width AS width,
            i.height AS height,
            i.sha256 AS sha256,
            i.source_url AS source_url,
            df.path AS path
        FROM device_files df
        JOIN images i ON i.image_id = df.image_id
        ORDER BY df.device ASC, df.created_at DESC, i.image_id ASC
        """
    ).fetchall()
    entries: list[dict[str, Any]] = []
    for row in rows:
        rel_path = str(row["path"])
        if not (output_dir / rel_path).is_file():
            continue
        entries.append(
            {
                "id": row["id"],
                "device": row["device"],
                "width": row["width"],
                "height": row["height"],
                "sha256": row["sha256"],
                "source_url": row["source_url"],
                "path": rel_path,
            }
        )
    payload = json.dumps(entries, indent=2, ensure_ascii=False) + "\n"
    atomic_write_bytes(manifest_path, payload.encode("utf-8"))
    return len(entries)


# ---------------------------------------------------------------------------
# API Adapters
# ---------------------------------------------------------------------------


def _pick_pinterest_image_url(pin: dict[str, Any]) -> str | None:
    media = pin.get("media") or {}
    images = media.get("images") or {}
    if not isinstance(images, dict):
        return None
    if isinstance(images.get("originals"), dict) and images["originals"].get("url"):
        return str(images["originals"]["url"])
    best_url: str | None = None
    best_area = -1
    for key, val in images.items():
        if not isinstance(val, dict) or not val.get("url"):
            continue
        w = int(val.get("width") or 0)
        h = int(val.get("height") or 0)
        area = w * h
        if area == 0 and key.rstrip("x").isdigit():
            area = int(key.rstrip("x"))
        if area > best_area:
            best_area = area
            best_url = str(val["url"])
    return best_url


class PinterestClient:
    BASE_URL = "https://api.pinterest.com/v5"

    def __init__(self, access_token: str, timeout: int = 20, base_url: str | None = None):
        self.access_token = access_token
        self.timeout = timeout
        self.base_url = (base_url or self.BASE_URL).rstrip("/")

    def fetch_board_pins(
        self,
        board_id: str,
        section_id: str | None = None,
        *,
        page_size: int = 250,
        max_pages: int = 20,
        allow_private: bool = False,
    ) -> list[dict[str, str | None]]:
        page_size = max(1, min(250, page_size))
        if section_id:
            endpoint = f"{self.base_url}/boards/{urllib.parse.quote(board_id)}/sections/{urllib.parse.quote(section_id)}/pins"
        else:
            endpoint = f"{self.base_url}/boards/{urllib.parse.quote(board_id)}/pins"

        headers = {"Authorization": f"Bearer {self.access_token}"}
        results: list[dict[str, str | None]] = []
        bookmark: str | None = None
        seen_bookmarks: set[str] = set()

        for _ in range(max_pages):
            params: dict[str, Any] = {"page_size": page_size}
            if bookmark:
                params["bookmark"] = bookmark
            url = f"{endpoint}?{urllib.parse.urlencode(params)}"
            data = http_request_json(
                url, headers=headers, timeout=self.timeout, allow_private=allow_private
            )
            items = data.get("items") or []
            for pin in items:
                if not isinstance(pin, dict):
                    continue
                pin_id = str(pin.get("id") or "").strip()
                img_url = _pick_pinterest_image_url(pin)
                if not pin_id or not img_url:
                    continue
                results.append(
                    {
                        "pin_id": pin_id,
                        "pin_image_url": img_url,
                        "source_url": str(pin.get("link")) if pin.get("link") else None,
                        "title": str(pin.get("title") or pin.get("description") or "")[:200] or None,
                    }
                )
            next_bookmark = data.get("bookmark")
            if not next_bookmark or not isinstance(next_bookmark, str) or next_bookmark in seen_bookmarks:
                break
            seen_bookmarks.add(next_bookmark)
            bookmark = next_bookmark

        return results


def load_manual_pins(
    file_path: Path | None = None, urls: list[str] | None = None
) -> list[dict[str, str | None]]:
    """Parse manual JSON export or plain URL list into pin records."""
    entries: list[dict[str, str | None]] = []

    def _add_url(raw_url: str, *, pin_id: str | None = None, title: str | None = None, link: str | None = None) -> None:
        cleaned = raw_url.strip()
        if not cleaned:
            return
        digest = hashlib.sha256(cleaned.encode("utf-8")).hexdigest()[:12]
        entries.append(
            {
                "pin_id": (pin_id or f"manual_{digest}").strip(),
                "pin_image_url": cleaned,
                "source_url": link,
                "title": title[:200] if title else None,
            }
        )

    if file_path is not None:
        text = file_path.read_text(encoding="utf-8")
        if file_path.suffix.lower() == ".json":
            parsed = json.loads(text)
            items = parsed.get("items", []) if isinstance(parsed, dict) else parsed
            if not isinstance(items, list):
                raise PinWallError("Manual JSON file must be a list or an object with 'items'")
            for item in items:
                if isinstance(item, str):
                    _add_url(item)
                elif isinstance(item, dict):
                    img_url = item.get("image_url") or _pick_pinterest_image_url(item)
                    if not img_url:
                        continue
                    _add_url(
                        str(img_url),
                        pin_id=str(item["id"]) if item.get("id") else None,
                        title=str(item["title"]) if item.get("title") else None,
                        link=str(item["link"]) if item.get("link") else None,
                    )
        else:
            for line in text.splitlines():
                stripped = line.strip()
                if not stripped or stripped.startswith("#"):
                    continue
                _add_url(stripped)

    for u in urls or []:
        _add_url(u)

    return entries


class VisionClient:
    ENDPOINT = "https://vision.googleapis.com/v1/images:annotate"

    def __init__(
        self,
        api_key: str,
        *,
        timeout: int = 25,
        max_results: int = 20,
        max_request_bytes: int = 10 * 1024 * 1024,
        endpoint: str | None = None,
    ):
        self.api_key = api_key
        self.timeout = timeout
        self.max_results = max_results
        self.max_request_bytes = max_request_bytes
        self.endpoint = endpoint or self.ENDPOINT

    def annotate_urls(
        self, image_urls: list[str], *, allow_private: bool = False
    ) -> list[dict[str, Any]]:
        """Send up to 16 raw public image URIs (never base64) in one synchronous call."""
        if not image_urls:
            return []
        if len(image_urls) > 16:
            raise ValueError("Vision API allows at most 16 images per batch")

        requests_payload = [
            {
                "image": {"source": {"imageUri": url}},
                "features": [
                    {"type": "WEB_DETECTION", "maxResults": self.max_results},
                    {"type": "SAFE_SEARCH_DETECTION"},
                ],
            }
            for url in image_urls
        ]
        body = json.dumps({"requests": requests_payload}).encode("utf-8")
        if len(body) > self.max_request_bytes:
            if len(image_urls) == 1:
                raise PinWallError("Single Vision request exceeds max JSON size limit")
            mid = len(image_urls) // 2
            return self.annotate_urls(image_urls[:mid], allow_private=allow_private) + self.annotate_urls(
                image_urls[mid:], allow_private=allow_private
            )

        data = http_request_json(
            self.endpoint,
            method="POST",
            headers={"X-Goog-Api-Key": self.api_key},
            body_bytes=body,
            timeout=self.timeout,
            allow_private=allow_private,
        )
        responses = data.get("responses")
        if not isinstance(responses, list):
            raise HttpError("Unexpected Vision API response shape (missing 'responses')")
        return responses


def is_safe_search_ok(
    safe_annotation: dict[str, Any] | None, *, sfw_only: bool, block_at: str
) -> tuple[bool, str]:
    if not sfw_only:
        return True, "sfw_disabled"
    if not isinstance(safe_annotation, dict) or not safe_annotation:
        return True, "unrated"
    threshold = LIKELIHOOD_RANK.get(block_at.upper(), LIKELIHOOD_RANK["LIKELY"])
    flagged: list[str] = []
    for field in SAFE_SEARCH_FIELDS:
        rating = str(safe_annotation.get(field) or "UNKNOWN").upper()
        if LIKELIHOOD_RANK.get(rating, 0) >= threshold:
            flagged.append(f"{field}={rating}")
    if flagged:
        return False, "blocked:" + ",".join(flagged)
    return True, "sfw"


def extract_vision_candidates(
    annotation: dict[str, Any],
    *,
    denylist: tuple[str, ...],
    preferred_domains: tuple[str, ...],
    max_candidates: int,
) -> tuple[list[str], list[str]]:
    """Return (direct_candidate_urls, wallhaven_ids) ordered by preference."""
    web = annotation.get("webDetection") or {}
    raw_urls: list[str] = []
    wh_ids: list[str] = []
    seen_wh: set[str] = set()

    for bucket in ("fullMatchingImages", "partialMatchingImages", "visuallySimilarImages"):
        for item in web.get(bucket) or []:
            if isinstance(item, dict) and item.get("url"):
                raw_urls.append(str(item["url"]))

    for page in web.get("pagesWithMatchingImages") or []:
        if not isinstance(page, dict) or not page.get("url"):
            continue
        wh_id = extract_wallhaven_id(str(page["url"]))
        if wh_id and wh_id not in seen_wh:
            seen_wh.add(wh_id)
            wh_ids.append(wh_id)

    seen_urls: set[str] = set()
    kept: list[str] = []
    for url in raw_urls:
        wh_id = extract_wallhaven_id(url)
        if wh_id:
            if wh_id not in seen_wh:
                seen_wh.add(wh_id)
                wh_ids.append(wh_id)
            continue
        if url in seen_urls:
            continue
        seen_urls.add(url)
        if is_denied_url(url, denylist):
            continue
        kept.append(url)

    kept.sort(key=lambda u: score_candidate_url(u, preferred_domains), reverse=True)
    return kept[:max_candidates], wh_ids[:max_candidates]


class WallhavenClient:
    def __init__(
        self,
        *,
        base_url: str = "https://wallhaven.cc/api/v1",
        api_key: str | None = None,
        timeout: int = 20,
        min_interval_sec: float = 1.4,
    ):
        self.base_url = base_url.rstrip("/")
        self.api_key = (api_key or "").strip() or None
        self.timeout = timeout
        self.min_interval_sec = max(0.0, min_interval_sec)
        self._last_call = 0.0

    def _throttle(self) -> None:
        if self.min_interval_sec <= 0:
            return
        elapsed = time.monotonic() - self._last_call
        if elapsed < self.min_interval_sec:
            time.sleep(self.min_interval_sec - elapsed)
        self._last_call = time.monotonic()

    def _headers(self) -> dict[str, str]:
        return {"X-API-Key": self.api_key} if self.api_key else {}

    def get_wallpaper(
        self, wallpaper_id: str, *, allow_private: bool = False
    ) -> dict[str, Any] | None:
        if not re.fullmatch(r"[a-z0-9]{6}", wallpaper_id, re.IGNORECASE):
            return None
        self._throttle()
        url = f"{self.base_url}/w/{wallpaper_id.lower()}"
        try:
            payload = http_request_json(
                url,
                headers=self._headers(),
                timeout=self.timeout,
                allow_private=allow_private,
            )
        except NotFoundError:
            return None
        data = payload.get("data")
        return data if isinstance(data, dict) else None

    def search(
        self,
        *,
        query: str = "",
        categories: str = "110",
        purity: str = "100",
        atleast: str = "",
        ratios: str = "",
        sorting: str = "toplist",
        order: str = "desc",
        top_range: str = "1M",
        page: int = 1,
        allow_private: bool = False,
    ) -> tuple[list[dict[str, Any]], int]:
        # Wallhaven requires an API key for NSFW purity bit
        if len(purity) == 3 and purity[2] == "1" and not self.api_key:
            purity = purity[:2] + "0"

        params: dict[str, Any] = {
            "categories": categories,
            "purity": purity,
            "sorting": sorting,
            "order": order,
            "page": max(1, page),
        }
        if query:
            params["q"] = query
        if atleast:
            params["atleast"] = atleast
        if ratios:
            params["ratios"] = ratios
        if sorting == "toplist" and top_range:
            params["topRange"] = top_range

        self._throttle()
        url = f"{self.base_url}/search?{urllib.parse.urlencode(params)}"
        payload = http_request_json(
            url,
            headers=self._headers(),
            timeout=self.timeout,
            allow_private=allow_private,
        )
        data = payload.get("data")
        if not isinstance(data, list):
            raise HttpError("Unexpected Wallhaven /search response shape")
        meta = payload.get("meta") or {}
        last_page = int(meta.get("last_page") or 1)
        return data, last_page


# ---------------------------------------------------------------------------
# Candidate ingestion & storage
# ---------------------------------------------------------------------------


def store_candidate_image(
    conn: sqlite3.Connection,
    cfg: Config,
    logger: logging.Logger,
    *,
    image_url: str,
    pin_id: str | None,
    safe_status: str,
    preferred_id: str | None = None,
    target_devices: dict[str, DeviceProfile] | None = None,
    dry_run: bool = False,
    allow_private: bool = False,
) -> list[str]:
    """Download, verify, dedupe, gate by device ratio/size, and store image.

    Returns list of device names where the image was accepted/saved.
    """
    if is_denied_url(image_url, cfg.denylist):
        raise RejectedError("Domain on denylist")

    data, content_type = http_download_bytes(
        image_url,
        max_bytes=cfg.max_download_bytes,
        timeout=cfg.request_timeout_sec,
        allow_private=allow_private,
    )
    if content_type and not content_type.startswith("image/") and content_type != "application/octet-stream":
        raise RejectedError(f"Non-image Content-Type: {content_type}")

    width, height, fmt, dhash = inspect_image(data)
    pool = target_devices if target_devices is not None else cfg.devices
    matches = match_devices(width, height, pool)
    if not matches:
        raise RejectedError(f"No device profile matched {width}x{height}")

    sha256 = hashlib.sha256(data).hexdigest()
    dup_id = find_duplicate_image(conn, sha256, dhash, cfg.dhash_threshold)
    if dup_id is not None:
        shared = [] if dry_run else link_existing(conn, cfg, dup_id, {p.name: p for p, _ in matches}, pin_id=pin_id)
        if shared:
            return shared
        log_event(
            logger,
            logging.INFO,
            "duplicate_skipped",
            existing_id=dup_id,
            sha256=sha256[:12],
            url=image_url,
        )
        return []

    ext = SUPPORTED_FORMATS[fmt]
    image_id = preferred_id or f"img_{sha256[:12]}"
    domain = extract_host(image_url)
    saved_devices: list[str] = []

    if dry_run:
        saved_devices = [p.name for p, _ in matches]
        log_event(
            logger,
            logging.INFO,
            "dry_run_accept",
            image_id=image_id,
            width=width,
            height=height,
            devices=saved_devices,
            url=image_url,
        )
        return saved_devices

    conn.execute(
        """
        INSERT INTO images (
            image_id, sha256, dhash, width, height, format, bytes,
            source_url, source_domain, safe_status
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (image_id, sha256, dhash, width, height, fmt, len(data), image_url, domain, safe_status),
    )

    first_dest: Path | None = None
    for profile, ratio_diff in matches:
        rel_path = f"{profile.name}/{image_id}{ext}"
        dest = cfg.output_dir / rel_path
        dest.parent.mkdir(parents=True, exist_ok=True)
        if first_dest is None:
            atomic_write_bytes(dest, data)
            first_dest = dest
        else:
            try:
                if dest.exists():
                    dest.unlink()
                os.link(first_dest, dest)
            except OSError:
                shutil.copy2(first_dest, dest)

        conn.execute(
            """
            INSERT OR IGNORE INTO device_files (image_id, device, pin_id, path, ratio_diff)
            VALUES (?, ?, ?, ?, ?)
            """,
            (image_id, profile.name, pin_id, rel_path, round(ratio_diff, 4)),
        )
        saved_devices.append(profile.name)

    conn.commit()
    log_event(
        logger,
        logging.INFO,
        "image_accepted",
        image_id=image_id,
        width=width,
        height=height,
        bytes=len(data),
        devices=saved_devices,
        domain=domain,
    )
    return saved_devices


def link_existing(
    conn: sqlite3.Connection,
    cfg: Config,
    image_id: str,
    devices: dict[str, DeviceProfile],
    *,
    pin_id: str | None = None,
) -> list[str]:
    """Give an already-downloaded image to any matching device that lacks it."""
    image = conn.execute("SELECT width, height FROM images WHERE image_id = ?", (image_id,)).fetchone()
    rows = conn.execute("SELECT device, path FROM device_files WHERE image_id = ?", (image_id,)).fetchall()
    have = {r["device"] for r in rows}
    source = next((cfg.output_dir / r["path"] for r in rows if (cfg.output_dir / r["path"]).is_file()), None)
    if image is None or source is None:
        return []
    added: list[str] = []
    for profile, ratio_diff in match_devices(image["width"], image["height"], devices):
        if profile.name in have:
            continue
        rel_path = f"{profile.name}/{image_id}{source.suffix}"
        dest = cfg.output_dir / rel_path
        dest.parent.mkdir(parents=True, exist_ok=True)
        if not dest.exists():
            try:
                os.link(source, dest)
            except OSError:
                shutil.copy2(source, dest)
        conn.execute(
            "INSERT OR IGNORE INTO device_files (image_id, device, pin_id, path, ratio_diff) VALUES (?, ?, ?, ?, ?)",
            (image_id, profile.name, pin_id, rel_path, round(ratio_diff, 4)),
        )
        added.append(profile.name)
    conn.commit()
    return added


def _effective_wallhaven_purity(cfg: Config, wh_client: WallhavenClient) -> str:
    if cfg.sfw_only:
        return "100"
    if len(cfg.wallhaven_purity) == 3 and cfg.wallhaven_purity[2] == "1" and not wh_client.api_key:
        return cfg.wallhaven_purity[:2] + "0"
    return cfg.wallhaven_purity


def resolve_pending_pins(
    conn: sqlite3.Connection,
    cfg: Config,
    logger: logging.Logger,
    *,
    vision_client: VisionClient | None,
    wh_client: WallhavenClient,
    limit: int | None = None,
    ignore_budget: bool = False,
    dry_run: bool = False,
    allow_private: bool = False,
) -> dict[str, int]:
    stats = {"processed": 0, "accepted_images": 0, "rejected": 0, "errors": 0, "direct_wallhaven": 0}
    sql = "SELECT pin_id, source, pin_image_url, source_url FROM pins WHERE status = 'pending' ORDER BY created_at ASC"
    params: tuple[Any, ...] = ()
    if limit is not None:
        sql += " LIMIT ?"
        params = (limit,)
    pending = conn.execute(sql, params).fetchall()
    if not pending:
        log_event(logger, logging.INFO, "no_pending_pins")
        return stats

    # Fast path: pins that already point straight to Wallhaven avoid Vision quota entirely.
    vision_queue: list[sqlite3.Row] = []
    for row in pending:
        wh_id = extract_wallhaven_id(str(row["pin_image_url"])) or (
            extract_wallhaven_id(str(row["source_url"])) if row["source_url"] else None
        )
        if wh_id:
            stats["processed"] += 1
            stats["direct_wallhaven"] += 1
            try:
                info = wh_client.get_wallpaper(wh_id, allow_private=allow_private)
                if not info or not info.get("path"):
                    raise RejectedError(f"Wallhaven wallpaper {wh_id} not found")
                purity = str(info.get("purity") or "sfw").lower()
                if cfg.sfw_only and purity != "sfw":
                    raise RejectedError(f"Wallhaven purity={purity} rejected by sfw_only")
                saved = store_candidate_image(
                    conn,
                    cfg,
                    logger,
                    image_url=str(info["path"]),
                    pin_id=str(row["pin_id"]),
                    safe_status=f"wallhaven:{purity}",
                    preferred_id=f"wh_{wh_id}",
                    dry_run=dry_run,
                    allow_private=allow_private,
                )
                if not dry_run:
                    set_pin_status(
                        conn,
                        str(row["pin_id"]),
                        "resolved" if saved else "rejected",
                        None if saved else "duplicate",
                    )
                    conn.commit()
                if saved:
                    stats["accepted_images"] += 1
                else:
                    stats["rejected"] += 1
            except RejectedError as exc:
                stats["rejected"] += 1
                if not dry_run:
                    set_pin_status(conn, str(row["pin_id"]), "rejected", str(exc))
                    conn.commit()
            except PinWallError as exc:
                stats["errors"] += 1
                if not dry_run:
                    status = "pending" if is_transient(exc) else "error"
                    set_pin_status(conn, str(row["pin_id"]), status, str(exc))
                    conn.commit()
                log_event(logger, logging.WARNING, "wallhaven_resolve_error", pin_id=row["pin_id"], error=str(exc))
        else:
            vision_queue.append(row)

    if not vision_queue:
        return stats

    if vision_client is None:
        log_event(
            logger,
            logging.WARNING,
            "vision_skipped_no_key",
            pending_count=len(vision_queue),
        )
        return stats

    month = utc_month()
    batch_size = cfg.vision_batch_size
    for i in range(0, len(vision_queue), batch_size):
        batch = vision_queue[i : i + batch_size]
        usage = get_vision_usage(conn, month)
        web_used = usage.get("WEB_DETECTION", 0)
        safe_used = usage.get("SAFE_SEARCH_DETECTION", 0)
        if not ignore_budget and (
            web_used + len(batch) > cfg.vision_monthly_limit
            or safe_used + len(batch) > cfg.vision_monthly_limit
        ):
            raise BudgetExceededError(
                f"Vision monthly cap reached for {month}: "
                f"WEB_DETECTION={web_used}, SAFE_SEARCH_DETECTION={safe_used}, "
                f"limit={cfg.vision_monthly_limit}. Pass --ignore-budget to override."
            )

        urls = [str(r["pin_image_url"]) for r in batch]
        log_event(logger, logging.INFO, "vision_batch_request", count=len(urls), month=month)
        responses = vision_client.annotate_urls(urls, allow_private=allow_private)
        if not dry_run:
            add_vision_usage(conn, month, "WEB_DETECTION", len(urls))
            add_vision_usage(conn, month, "SAFE_SEARCH_DETECTION", len(urls))
            conn.commit()

        for row, resp in zip(batch, responses):
            pin_id = str(row["pin_id"])
            stats["processed"] += 1
            if isinstance(resp.get("error"), dict):
                err_msg = str(resp["error"].get("message") or "Vision item error")
                stats["errors"] += 1
                if not dry_run:
                    set_pin_status(conn, pin_id, "error", err_msg[:250])
                    conn.commit()
                log_event(logger, logging.WARNING, "vision_item_error", pin_id=pin_id, error=err_msg)
                continue

            safe_ok, safe_status = is_safe_search_ok(
                resp.get("safeSearchAnnotation"),
                sfw_only=cfg.sfw_only,
                block_at=cfg.safe_search_block_at,
            )
            if not safe_ok:
                stats["rejected"] += 1
                if not dry_run:
                    set_pin_status(conn, pin_id, "rejected", safe_status)
                    conn.commit()
                log_event(logger, logging.INFO, "pin_safe_search_blocked", pin_id=pin_id, reason=safe_status)
                continue

            direct_urls, wh_ids = extract_vision_candidates(
                resp,
                denylist=cfg.denylist,
                preferred_domains=cfg.preferred_domains,
                max_candidates=cfg.max_candidates_per_pin,
            )

            accepted = False
            retry_later = False
            last_reason = "no_matching_candidate"

            # Prefer Wallhaven API v1 originals first
            for wh_id in wh_ids:
                try:
                    info = wh_client.get_wallpaper(wh_id, allow_private=allow_private)
                    if not info or not info.get("path"):
                        continue
                    purity = str(info.get("purity") or "sfw").lower()
                    if cfg.sfw_only and purity != "sfw":
                        last_reason = f"wallhaven_purity={purity}"
                        continue
                    saved = store_candidate_image(
                        conn,
                        cfg,
                        logger,
                        image_url=str(info["path"]),
                        pin_id=pin_id,
                        safe_status=safe_status,
                        preferred_id=f"wh_{wh_id}",
                        dry_run=dry_run,
                        allow_private=allow_private,
                    )
                    if saved:
                        accepted = True
                        break
                    last_reason = "duplicate"
                except RejectedError as exc:
                    last_reason = str(exc)
                except PinWallError as exc:
                    last_reason = str(exc)
                    retry_later |= is_transient(exc)
                    log_event(logger, logging.WARNING, "candidate_error", pin_id=pin_id, url=wh_id, error=str(exc))

            # Fallback to ranked direct candidate URLs (Unsplash, Pexels, direct image links)
            if not accepted:
                for cand_url in direct_urls:
                    try:
                        saved = store_candidate_image(
                            conn,
                            cfg,
                            logger,
                            image_url=cand_url,
                            pin_id=pin_id,
                            safe_status=safe_status,
                            dry_run=dry_run,
                            allow_private=allow_private,
                        )
                        if saved:
                            accepted = True
                            break
                        last_reason = "duplicate"
                    except RejectedError as exc:
                        last_reason = str(exc)
                    except PinWallError as exc:
                        last_reason = str(exc)
                        retry_later |= is_transient(exc)
                        log_event(logger, logging.WARNING, "candidate_error", pin_id=pin_id, url=cand_url, error=str(exc))

            if accepted:
                stats["accepted_images"] += 1
                if not dry_run:
                    set_pin_status(conn, pin_id, "resolved", None)
                    conn.commit()
            elif retry_later:
                stats["errors"] += 1
                log_event(logger, logging.INFO, "pin_retry_later", pin_id=pin_id, reason=last_reason)
            else:
                stats["rejected"] += 1
                if not dry_run:
                    set_pin_status(conn, pin_id, "rejected", last_reason[:250])
                    conn.commit()
                log_event(logger, logging.INFO, "pin_rejected", pin_id=pin_id, reason=last_reason)

    return stats


# ---------------------------------------------------------------------------
# Subcommand handlers
# ---------------------------------------------------------------------------


def cmd_run(args: argparse.Namespace, cfg: Config, conn: sqlite3.Connection, logger: logging.Logger) -> int:
    new_pins = 0
    if not args.skip_pinterest:
        pin_token = os.environ.get("PINTEREST_ACCESS_TOKEN", "").strip()
        board_id = os.environ.get("PINTEREST_BOARD_ID", "").strip()
        section_id = os.environ.get("PINTEREST_SECTION_ID", "").strip() or None
        if pin_token and board_id:
            pclient = PinterestClient(pin_token, timeout=cfg.request_timeout_sec)
            try:
                pins = pclient.fetch_board_pins(board_id, section_id=section_id)
                for p in pins:
                    if upsert_pin(
                        conn,
                        pin_id=str(p["pin_id"]),
                        source="pinterest",
                        pin_image_url=str(p["pin_image_url"]),
                        source_url=p["source_url"],
                        title=p["title"],
                    ):
                        new_pins += 1
                conn.commit()
                conn.execute(
                    "INSERT INTO state (key, value, updated_at) VALUES ('last_pinterest_poll', ?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
                    (utc_now(), utc_now()),
                )
                conn.commit()
                log_event(logger, logging.INFO, "pinterest_polled", fetched=len(pins), new_pins=new_pins)
            except AuthError as exc:
                log_event(logger, logging.ERROR, "pinterest_auth_failed", status=exc.status, error=str(exc))
                return 2
            except NotFoundError as exc:
                log_event(logger, logging.ERROR, "pinterest_board_not_found", status=exc.status, error=str(exc))
                return 2
            except PinWallError as exc:
                log_event(logger, logging.WARNING, "pinterest_poll_failed", error=str(exc))
        else:
            log_event(logger, logging.INFO, "pinterest_skipped_missing_creds")

    vision_key = os.environ.get("GOOGLE_VISION_API_KEY", "").strip()
    vision_client = (
        None
        if (args.skip_vision or not vision_key)
        else VisionClient(
            vision_key,
            timeout=cfg.request_timeout_sec,
            max_results=cfg.vision_max_results,
            max_request_bytes=cfg.max_vision_request_bytes,
        )
    )
    wh_client = WallhavenClient(
        base_url=cfg.wallhaven_base_url,
        api_key=os.environ.get("WALLHAVEN_API_KEY"),
        timeout=cfg.request_timeout_sec,
        min_interval_sec=cfg.wallhaven_min_interval_sec,
    )

    try:
        stats = resolve_pending_pins(
            conn,
            cfg,
            logger,
            vision_client=vision_client,
            wh_client=wh_client,
            limit=args.limit,
            ignore_budget=args.ignore_budget,
            dry_run=args.dry_run,
        )
    except BudgetExceededError as exc:
        log_event(logger, logging.ERROR, "vision_budget_exceeded", error=str(exc))
        if not args.dry_run:
            write_manifest(conn, cfg.manifest_path, cfg.output_dir)
        return 3

    manifest_count = 0
    if not args.dry_run:
        manifest_count = write_manifest(conn, cfg.manifest_path, cfg.output_dir)

    log_event(
        logger,
        logging.INFO,
        "run_complete",
        new_pins=new_pins,
        manifest_entries=manifest_count,
        dry_run=args.dry_run,
        **stats,
    )
    return 0


def cmd_import(args: argparse.Namespace, cfg: Config, conn: sqlite3.Connection, logger: logging.Logger) -> int:
    file_path = Path(args.file).expanduser() if args.file else None
    pins = load_manual_pins(file_path=file_path, urls=args.url)
    if not pins:
        log_event(logger, logging.WARNING, "import_empty")
        return 1
    added = 0
    for p in pins:
        if upsert_pin(
            conn,
            pin_id=str(p["pin_id"]),
            source="manual",
            pin_image_url=str(p["pin_image_url"]),
            source_url=p["source_url"],
            title=p["title"],
        ):
            added += 1
    conn.commit()
    log_event(logger, logging.INFO, "manual_import_complete", parsed=len(pins), added=added)

    if args.resolve:
        vision_key = os.environ.get("GOOGLE_VISION_API_KEY", "").strip()
        vision_client = (
            VisionClient(
                vision_key,
                timeout=cfg.request_timeout_sec,
                max_results=cfg.vision_max_results,
                max_request_bytes=cfg.max_vision_request_bytes,
            )
            if vision_key
            else None
        )
        wh_client = WallhavenClient(
            base_url=cfg.wallhaven_base_url,
            api_key=os.environ.get("WALLHAVEN_API_KEY"),
            timeout=cfg.request_timeout_sec,
            min_interval_sec=cfg.wallhaven_min_interval_sec,
        )
        stats = resolve_pending_pins(
            conn,
            cfg,
            logger,
            vision_client=vision_client,
            wh_client=wh_client,
            ignore_budget=args.ignore_budget,
            dry_run=args.dry_run,
        )
        if not args.dry_run:
            write_manifest(conn, cfg.manifest_path, cfg.output_dir)
        log_event(logger, logging.INFO, "import_resolve_complete", **stats)
    return 0


def cmd_wallhaven(args: argparse.Namespace, cfg: Config, conn: sqlite3.Connection, logger: logging.Logger) -> int:
    if args.device not in cfg.devices:
        raise PinWallError(f"Unknown device '{args.device}'. Valid: {', '.join(cfg.devices)}")
    profile = cfg.devices[args.device]
    wh_client = WallhavenClient(
        base_url=cfg.wallhaven_base_url,
        api_key=os.environ.get("WALLHAVEN_API_KEY"),
        timeout=cfg.request_timeout_sec,
        min_interval_sec=cfg.wallhaven_min_interval_sec,
    )
    purity = _effective_wallhaven_purity(cfg, wh_client)
    accepted = 0
    seen = 0

    for page in range(1, max(1, args.pages) + 1):
        items, last_page = wh_client.search(
            query=args.query or "",
            categories=cfg.wallhaven_categories,
            purity=purity,
            atleast=profile.wallhaven_atleast,
            ratios=profile.wallhaven_ratios or ("portrait" if profile.height > profile.width else "landscape"),
            sorting=cfg.wallhaven_sorting,
            order=cfg.wallhaven_order,
            top_range=cfg.wallhaven_top_range,
            page=page,
        )
        for item in items:
            if args.max_new and accepted >= args.max_new:
                break
            wh_id = str(item.get("id") or "").lower()
            img_url = str(item.get("path") or "")
            if not wh_id or not img_url:
                continue
            seen += 1
            width, height = int(item.get("dimension_x") or 0), int(item.get("dimension_y") or 0)
            if width and height and not match_devices(width, height, {profile.name: profile}):
                continue
            if cfg.sfw_only and str(item.get("purity") or "sfw").lower() != "sfw":
                continue
            try:
                saved = store_candidate_image(
                    conn,
                    cfg,
                    logger,
                    image_url=img_url,
                    pin_id=None,
                    safe_status=f"wallhaven:{item.get('purity', 'sfw')}",
                    preferred_id=f"wh_{wh_id}",
                    target_devices={profile.name: profile},
                    dry_run=args.dry_run,
                )
                if saved:
                    accepted += 1
            except RejectedError as exc:
                log_event(logger, logging.DEBUG, "wallhaven_skipped", id=wh_id, reason=str(exc))
            except PinWallError as exc:
                log_event(logger, logging.WARNING, "wallhaven_error", id=wh_id, error=str(exc))

        if (args.max_new and accepted >= args.max_new) or page >= last_page:
            break

    manifest_count = 0
    if not args.dry_run:
        manifest_count = write_manifest(conn, cfg.manifest_path, cfg.output_dir)
    log_event(
        logger,
        logging.INFO,
        "wallhaven_sync_complete",
        device=profile.name,
        seen=seen,
        accepted=accepted,
        manifest_entries=manifest_count,
    )
    return 0


def cmd_manifest(args: argparse.Namespace, cfg: Config, conn: sqlite3.Connection, logger: logging.Logger) -> int:
    count = write_manifest(conn, cfg.manifest_path, cfg.output_dir)
    log_event(logger, logging.INFO, "manifest_written", path=str(cfg.manifest_path), entries=count)
    return 0


def cmd_status(args: argparse.Namespace, cfg: Config, conn: sqlite3.Connection, logger: logging.Logger) -> int:
    pin_counts = {
        row["status"]: row["cnt"]
        for row in conn.execute("SELECT status, COUNT(*) AS cnt FROM pins GROUP BY status").fetchall()
    }
    device_counts = {
        row["device"]: row["cnt"]
        for row in conn.execute("SELECT device, COUNT(*) AS cnt FROM device_files GROUP BY device").fetchall()
    }
    month = utc_month()
    vision_usage = get_vision_usage(conn, month)
    report = {
        "pins": pin_counts,
        "devices": device_counts,
        "vision_month": month,
        "vision_usage": vision_usage,
        "vision_monthly_limit": cfg.vision_monthly_limit,
        "db": str(cfg.db_path),
        "manifest": str(cfg.manifest_path),
    }
    print(json.dumps(report, indent=2))
    return 0


def build_parser() -> argparse.ArgumentParser:
    default_config = Path(os.environ.get("PINWALL_CONFIG") or (Path(__file__).resolve().parent / "config.toml"))
    parser = argparse.ArgumentParser(
        prog="pinwall",
        description="Minimal Pinterest -> Vision -> Wallhaven wallpaper pipeline.",
    )
    parser.add_argument("--config", type=Path, default=default_config, help="Path to config.toml")
    parser.add_argument("--env-file", type=Path, default=None, help="Optional .env file to load")
    parser.add_argument("--log-format", choices=("json", "text"), default="json")
    parser.add_argument("--verbose", action="store_true")

    sub = parser.add_subparsers(dest="command")

    p_run = sub.add_parser("run", help="Poll Pinterest board and resolve pending pins")
    p_run.add_argument("--dry-run", action="store_true", help="Do not write files or update DB statuses")
    p_run.add_argument("--ignore-budget", action="store_true", help="Bypass monthly Vision free-tier cap")
    p_run.add_argument("--limit", type=int, default=None, help="Max pending pins to process")
    p_run.add_argument("--skip-pinterest", action="store_true")
    p_run.add_argument("--skip-vision", action="store_true")

    p_imp = sub.add_parser("import", help="Manual JSON/URL fallback import mode")
    p_imp.add_argument("--file", type=str, default=None, help="Path to JSON export or newline URL list")
    p_imp.add_argument("--url", action="append", default=[], help="Direct image or Wallhaven URL (repeatable)")
    p_imp.add_argument("--resolve", action="store_true", help="Immediately resolve imported pins")
    p_imp.add_argument("--ignore-budget", action="store_true")
    p_imp.add_argument("--dry-run", action="store_true")

    p_wh = sub.add_parser("wallhaven", help="Fetch matching wallpapers directly from Wallhaven API v1")
    p_wh.add_argument("--device", required=True, help="Device profile name from config.toml")
    p_wh.add_argument("--query", default="", help="Optional Wallhaven search query")
    p_wh.add_argument("--pages", type=int, default=5, help="Number of result pages to scan")
    p_wh.add_argument("--max-new", type=int, default=5, help="Stop after accepting N new images")
    p_wh.add_argument("--dry-run", action="store_true")

    sub.add_parser("manifest", help="Rebuild wallpapers/manifest.json atomically from SQLite")
    sub.add_parser("status", help="Show SQLite counts and monthly Vision quota usage")

    manage.add_commands(sub)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    logger = setup_logging(args.log_format, args.verbose)

    config_path = args.config.expanduser().resolve()
    env_path = args.env_file.expanduser().resolve() if args.env_file else (config_path.parent / ".env")
    load_env_file(env_path)

    try:
        if args.command in manage.COMMANDS:
            return manage.dispatch(args, config_path, env_path)
    except PinWallError as exc:
        log_event(logger, logging.ERROR, "command_failed", error=str(exc))
        return 1
    except (KeyboardInterrupt, EOFError):
        print("\nCancelled.")
        return 130

    try:
        if not config_path.is_file():
            raise PinWallError(f"No config at {config_path}. Run `pinwall init` first.")
        cfg = load_config(config_path)
        schema_path = Path(__file__).resolve().parent / "schema.sql"
        conn = open_db(cfg.db_path, schema_path)
    except (OSError, ValueError, sqlite3.Error, PinWallError, KeyError, tomllib.TOMLDecodeError) as exc:
        log_event(logger, logging.ERROR, "startup_failed", error=str(exc))
        return 1

    command = args.command or "run"
    if args.command is None:
        args.dry_run = False
        args.ignore_budget = False
        args.limit = None
        args.skip_pinterest = False
        args.skip_vision = False

    try:
        if command == "run":
            return cmd_run(args, cfg, conn, logger)
        if command == "import":
            return cmd_import(args, cfg, conn, logger)
        if command == "wallhaven":
            return cmd_wallhaven(args, cfg, conn, logger)
        if command == "manifest":
            return cmd_manifest(args, cfg, conn, logger)
        if command == "status":
            return cmd_status(args, cfg, conn, logger)
        parser.print_help()
        return 1
    except PinWallError as exc:
        log_event(logger, logging.ERROR, "pipeline_error", command=command, error=str(exc))
        return 1
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
