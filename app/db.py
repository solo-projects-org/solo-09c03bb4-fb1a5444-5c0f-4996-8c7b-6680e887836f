"""SQLite 存储层：固定管网 + 归档（每档只存留存读数）。"""

import sqlite3

SCHEMA = """
CREATE TABLE IF NOT EXISTS nodes (
    node_id TEXT PRIMARY KEY,
    kind TEXT NOT NULL CHECK (kind IN ('source', 'sink', 'internal'))
);
CREATE TABLE IF NOT EXISTS meters (
    meter_id TEXT PRIMARY KEY,
    from_node TEXT NOT NULL REFERENCES nodes(node_id),
    to_node TEXT NOT NULL REFERENCES nodes(node_id),
    audit_keep INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS archives (
    archive_id INTEGER PRIMARY KEY AUTOINCREMENT,
    archive_date TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('original', 'correction')),
    parent_id INTEGER REFERENCES archives(archive_id),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);
CREATE TABLE IF NOT EXISTS archive_readings (
    archive_id INTEGER NOT NULL REFERENCES archives(archive_id),
    meter_id TEXT NOT NULL REFERENCES meters(meter_id),
    value INTEGER NOT NULL CHECK (value >= 0),
    PRIMARY KEY (archive_id, meter_id)
);
"""


def connect(db_path):
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_db(conn):
    conn.executescript(SCHEMA)
    conn.commit()


def seed_network(conn, nodes, meters):
    """把固定管网播种进库；已有数据则跳过（幂等）。"""
    if conn.execute("SELECT COUNT(*) FROM nodes").fetchone()[0]:
        return False
    conn.executemany("INSERT INTO nodes(node_id, kind) VALUES (?, ?)", nodes)
    conn.executemany(
        "INSERT INTO meters(meter_id, from_node, to_node, audit_keep) VALUES (?, ?, ?, ?)",
        [(mid, src, dst, int(keep)) for mid, src, dst, keep in meters],
    )
    conn.commit()
    return True
