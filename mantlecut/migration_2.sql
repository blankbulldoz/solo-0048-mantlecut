-- 从版本 1 增量迁移：维护授权与扩大证据，不改动既有表。
CREATE TABLE IF NOT EXISTS waivers (
    id INTEGER PRIMARY KEY,
    release INTEGER NOT NULL REFERENCES releases(id),
    slug TEXT NOT NULL,
    node TEXT NOT NULL,
    granted_by TEXT NOT NULL,
    reason TEXT NOT NULL,
    granted_ms INTEGER NOT NULL,
    expires_ms INTEGER,
    revoked_ms INTEGER,
    revoke_reason TEXT,
    consumed_ms INTEGER,
    FOREIGN KEY (slug, node) REFERENCES subscribers(slug, node)
);
CREATE INDEX IF NOT EXISTS waivers_by_release ON waivers(release, id);
CREATE TABLE IF NOT EXISTS widenings (
    release INTEGER PRIMARY KEY REFERENCES releases(id),
    slug TEXT NOT NULL,
    widened_ms INTEGER NOT NULL,
    evidence TEXT NOT NULL
);
