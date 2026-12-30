-- PinWall minimal SQLite schema
PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;

-- Seen Pinterest pins (or manually imported URLs)
CREATE TABLE IF NOT EXISTS pins (
    pin_id        TEXT PRIMARY KEY,
    source        TEXT NOT NULL CHECK (source IN ('pinterest', 'manual', 'wallhaven')),
    source_url    TEXT,
    pin_image_url TEXT NOT NULL,
    title         TEXT,
    status        TEXT NOT NULL DEFAULT 'pending'
                  CHECK (status IN ('pending', 'resolved', 'rejected', 'error')),
    error_msg     TEXT,
    created_at    TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    updated_at    TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);

-- Canonical accepted images (deduped by SHA-256 and perceptual dHash)
CREATE TABLE IF NOT EXISTS images (
    image_id      TEXT PRIMARY KEY,
    sha256        TEXT NOT NULL UNIQUE,
    dhash         TEXT NOT NULL,
    width         INTEGER NOT NULL,
    height        INTEGER NOT NULL,
    format        TEXT NOT NULL,
    bytes         INTEGER NOT NULL,
    source_url    TEXT NOT NULL,
    source_domain TEXT NOT NULL,
    safe_status   TEXT NOT NULL DEFAULT 'unknown',
    created_at    TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);

-- Mapping of accepted images into device-specific folders
CREATE TABLE IF NOT EXISTS device_files (
    image_id      TEXT NOT NULL REFERENCES images(image_id) ON DELETE CASCADE,
    device        TEXT NOT NULL,
    pin_id        TEXT REFERENCES pins(pin_id) ON DELETE SET NULL,
    path          TEXT NOT NULL,
    ratio_diff    REAL NOT NULL,
    created_at    TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    PRIMARY KEY (image_id, device)
);

-- Monthly Google Cloud Vision API quota tracking (UTC YYYY-MM)
CREATE TABLE IF NOT EXISTS vision_usage (
    month         TEXT NOT NULL,
    feature       TEXT NOT NULL,
    units         INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (month, feature)
);

-- Small key-value state table (last poll time, cached bookmarks, etc.)
CREATE TABLE IF NOT EXISTS state (
    key           TEXT PRIMARY KEY,
    value         TEXT NOT NULL,
    updated_at    TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);

CREATE INDEX IF NOT EXISTS idx_pins_status ON pins(status);
CREATE INDEX IF NOT EXISTS idx_images_dhash ON images(dhash);
CREATE INDEX IF NOT EXISTS idx_device_files_device ON device_files(device);
