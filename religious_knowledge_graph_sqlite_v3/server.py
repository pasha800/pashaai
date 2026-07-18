#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Quran-centered religious knowledge graph with a durable SQLite database.

No third-party Python packages are required.  The server binds to localhost only,
serves the web UI, writes every change to data/religious_knowledge.db, keeps WAL
journaling enabled, and creates rotating SQLite backups.
"""
from __future__ import annotations

import argparse
import json
import mimetypes
import os
import re
import shutil
import signal
import sqlite3
import sys
import threading
import time
import uuid
import webbrowser
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

APP_VERSION = "3.0.0"
ROOT = Path(__file__).resolve().parent
WEB_DIR = ROOT / "web"
DATA_DIR = ROOT / "data"
BACKUP_DIR = DATA_DIR / "backups"
DB_PATH = DATA_DIR / "religious_knowledge.db"
QURAN_JSON = DATA_DIR / "quran-uthmani-hafs.json"
MAX_BODY = 100 * 1024 * 1024
ALLOWED_SOURCE_TYPES = {
    "hadith", "tafsir", "fiqh", "bible", "torah",
    "religious_book", "article", "other",
}
ALLOWED_RELATION_TYPES = {
    "quran_anchor", "same_topic", "parallel", "explains", "supports",
    "contrasts", "quotes", "historical", "linguistic",
    "jurisprudential", "other",
}
WRITE_LOCK = threading.RLock()
WRITE_COUNTER = 0


def now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def json_text(value, fallback):
    if value is None:
        value = fallback
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def parse_json_text(value, fallback):
    try:
        return json.loads(value) if value else fallback
    except (TypeError, ValueError):
        return fallback


def connect() -> sqlite3.Connection:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=FULL")
    conn.execute("PRAGMA busy_timeout=30000")
    conn.execute("PRAGMA wal_autocheckpoint=250")
    return conn


def init_schema() -> None:
    with WRITE_LOCK, connect() as db:
        db.executescript(
            """
            BEGIN IMMEDIATE;
            CREATE TABLE IF NOT EXISTS meta(
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS quran(
                id TEXT PRIMARY KEY,
                surah INTEGER NOT NULL CHECK(surah BETWEEN 1 AND 114),
                ayah INTEGER NOT NULL CHECK(ayah > 0),
                surah_name TEXT NOT NULL DEFAULT '',
                text TEXT NOT NULL,
                juz INTEGER,
                page INTEGER,
                UNIQUE(surah, ayah)
            );
            CREATE INDEX IF NOT EXISTS idx_quran_surah_ayah ON quran(surah, ayah);
            CREATE INDEX IF NOT EXISTS idx_quran_text ON quran(text);

            CREATE TABLE IF NOT EXISTS items(
                id TEXT PRIMARY KEY,
                source_type TEXT NOT NULL,
                source_name TEXT NOT NULL,
                book TEXT NOT NULL DEFAULT '',
                chapter TEXT NOT NULL DEFAULT '',
                verse TEXT NOT NULL DEFAULT '',
                title TEXT NOT NULL,
                text TEXT NOT NULL,
                language TEXT NOT NULL DEFAULT 'ckb',
                translation TEXT NOT NULL DEFAULT '',
                anchor_explanation TEXT NOT NULL DEFAULT '',
                commentary TEXT NOT NULL DEFAULT '',
                topics_json TEXT NOT NULL DEFAULT '[]',
                keywords_json TEXT NOT NULL DEFAULT '[]',
                reference_code TEXT NOT NULL DEFAULT '',
                source_url TEXT NOT NULL DEFAULT '',
                verification_status TEXT NOT NULL DEFAULT 'draft',
                reviewer TEXT NOT NULL DEFAULT '',
                notes TEXT NOT NULL DEFAULT '',
                extra_json TEXT NOT NULL DEFAULT '{}',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_items_type ON items(source_type);
            CREATE INDEX IF NOT EXISTS idx_items_source ON items(source_name);
            CREATE INDEX IF NOT EXISTS idx_items_updated ON items(updated_at DESC);

            CREATE TABLE IF NOT EXISTS item_quran(
                item_id TEXT NOT NULL REFERENCES items(id) ON DELETE CASCADE,
                quran_id TEXT NOT NULL REFERENCES quran(id) ON DELETE RESTRICT,
                PRIMARY KEY(item_id, quran_id)
            );
            CREATE INDEX IF NOT EXISTS idx_item_quran_quran ON item_quran(quran_id);

            CREATE TABLE IF NOT EXISTS relations(
                id TEXT PRIMARY KEY,
                from_id TEXT NOT NULL,
                to_id TEXT NOT NULL,
                type TEXT NOT NULL,
                title TEXT NOT NULL DEFAULT '',
                note TEXT NOT NULL DEFAULT '',
                strength INTEGER NOT NULL DEFAULT 2 CHECK(strength BETWEEN 1 AND 3),
                bidirectional INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                CHECK(from_id <> to_id)
            );
            CREATE INDEX IF NOT EXISTS idx_relations_from ON relations(from_id);
            CREATE INDEX IF NOT EXISTS idx_relations_to ON relations(to_id);
            CREATE INDEX IF NOT EXISTS idx_relations_type ON relations(type);

            CREATE TABLE IF NOT EXISTS import_batches(
                id TEXT PRIMARY KEY,
                file_name TEXT NOT NULL DEFAULT '',
                item_count INTEGER NOT NULL DEFAULT 0,
                relation_count INTEGER NOT NULL DEFAULT 0,
                imported_at TEXT NOT NULL,
                details_json TEXT NOT NULL DEFAULT '{}'
            );
            CREATE TABLE IF NOT EXISTS audit_log(
                seq INTEGER PRIMARY KEY AUTOINCREMENT,
                entity_type TEXT NOT NULL,
                entity_id TEXT NOT NULL,
                action TEXT NOT NULL,
                at TEXT NOT NULL,
                snapshot_json TEXT NOT NULL DEFAULT '{}'
            );
            CREATE INDEX IF NOT EXISTS idx_audit_entity ON audit_log(entity_type, entity_id, seq DESC);
            COMMIT;
            """
        )
        set_meta(db, "appVersion", APP_VERSION)
        set_meta(db, "databasePath", str(DB_PATH))


def set_meta(db: sqlite3.Connection, key: str, value) -> None:
    db.execute(
        "INSERT INTO meta(key,value,updated_at) VALUES(?,?,?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
        (key, json_text(value, None), now_iso()),
    )


def get_meta(db: sqlite3.Connection, key: str, default=None):
    row = db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return parse_json_text(row["value"], default) if row else default


def normalize_anchor(value) -> str | None:
    if isinstance(value, str):
        m = re.fullmatch(r"quran-(\d{1,3})-(\d{1,3})", value.strip())
        if m:
            return f"quran-{int(m.group(1))}-{int(m.group(2))}"
    if isinstance(value, dict):
        try:
            return f"quran-{int(value['surah'])}-{int(value['ayah'])}"
        except (KeyError, TypeError, ValueError):
            return None
    return None


def normalize_item(raw: dict, require_anchor: bool = True) -> dict:
    if not isinstance(raw, dict):
        raise ValueError("هەر تۆمارێک دەبێت Object بێت.")
    item = dict(raw)
    item_id = str(item.get("id") or f"item-{uuid.uuid4().hex}").strip()
    source_type = str(item.get("sourceType") or item.get("source_type") or "other").strip()
    if source_type not in ALLOWED_SOURCE_TYPES:
        raise ValueError(f"sourceType ڕێگەپێنەدراوە: {source_type}")
    source_name = str(item.get("sourceName") or item.get("source_name") or "").strip()
    title = str(item.get("title") or "").strip()
    text = str(item.get("text") or "").strip()
    if not item_id or not source_name or not title or not text:
        raise ValueError("id، sourceName، title و text پێویستن.")
    anchors = []
    for value in item.get("quranAnchors") or []:
        anchor = normalize_anchor(value)
        if anchor and anchor not in anchors:
            anchors.append(anchor)
    for value in item.get("quranRefs") or []:
        anchor = normalize_anchor(value)
        if anchor and anchor not in anchors:
            anchors.append(anchor)
    if require_anchor and not anchors:
        raise ValueError(f"تۆماری {item_id} هیچ ڕەگی قورئانی نییە.")
    known = {
        "id", "sourceType", "source_type", "sourceName", "source_name", "book", "chapter",
        "verse", "title", "text", "language", "translation", "anchorExplanation",
        "anchor_explanation", "commentary", "topics", "keywords", "referenceCode",
        "reference_code", "sourceUrl", "source_url", "verificationStatus",
        "verification_status", "reviewer", "notes", "quranAnchors", "quranRefs", "links",
        "createdAt", "created_at", "updatedAt", "updated_at",
    }
    return {
        "id": item_id,
        "sourceType": source_type,
        "sourceName": source_name,
        "book": str(item.get("book") or ""),
        "chapter": str(item.get("chapter") or ""),
        "verse": str(item.get("verse") or ""),
        "title": title,
        "text": text,
        "language": str(item.get("language") or "ckb"),
        "translation": str(item.get("translation") or ""),
        "anchorExplanation": str(item.get("anchorExplanation") or item.get("anchor_explanation") or ""),
        "commentary": str(item.get("commentary") or ""),
        "topics": item.get("topics") if isinstance(item.get("topics"), list) else [],
        "keywords": item.get("keywords") if isinstance(item.get("keywords"), list) else [],
        "referenceCode": str(item.get("referenceCode") or item.get("reference_code") or ""),
        "sourceUrl": str(item.get("sourceUrl") or item.get("source_url") or ""),
        "verificationStatus": str(item.get("verificationStatus") or item.get("verification_status") or "draft"),
        "reviewer": str(item.get("reviewer") or ""),
        "notes": str(item.get("notes") or ""),
        "quranAnchors": anchors,
        "links": item.get("links") if isinstance(item.get("links"), list) else [],
        "createdAt": str(item.get("createdAt") or item.get("created_at") or now_iso()),
        "updatedAt": now_iso(),
        "extra": {k: v for k, v in item.items() if k not in known},
    }


def normalize_relation(raw: dict) -> dict:
    if not isinstance(raw, dict):
        raise ValueError("پەیوەندی دەبێت Object بێت.")
    rel_id = str(raw.get("id") or f"rel-{uuid.uuid4().hex}").strip()
    from_id = str(raw.get("fromId") or raw.get("from_id") or "").strip()
    to_id = str(raw.get("toId") or raw.get("to_id") or "").strip()
    rel_type = str(raw.get("type") or "other").strip()
    if not rel_id or not from_id or not to_id or from_id == to_id:
        raise ValueError("id، fromId و toId ـی دروست پێویستن.")
    if rel_type not in ALLOWED_RELATION_TYPES:
        raise ValueError(f"جۆری پەیوەندی ڕێگەپێنەدراوە: {rel_type}")
    try:
        strength = max(1, min(3, int(raw.get("strength", 2))))
    except (TypeError, ValueError):
        strength = 2
    return {
        "id": rel_id,
        "fromId": from_id,
        "toId": to_id,
        "type": rel_type,
        "title": str(raw.get("title") or ""),
        "note": str(raw.get("note") or ""),
        "strength": strength,
        "bidirectional": bool(raw.get("bidirectional", True)),
        "createdAt": str(raw.get("createdAt") or raw.get("created_at") or now_iso()),
        "updatedAt": now_iso(),
    }


def quran_id_exists(db: sqlite3.Connection, quran_id: str) -> bool:
    return db.execute("SELECT 1 FROM quran WHERE id=?", (quran_id,)).fetchone() is not None


def node_exists(db: sqlite3.Connection, node_id: str) -> bool:
    if node_id.startswith("quran-"):
        return quran_id_exists(db, node_id)
    return db.execute("SELECT 1 FROM items WHERE id=?", (node_id,)).fetchone() is not None


def upsert_item(db: sqlite3.Connection, item: dict, policy: str = "upsert") -> str:
    existing = db.execute("SELECT created_at FROM items WHERE id=?", (item["id"],)).fetchone()
    if existing and policy == "skip":
        return "skipped"
    if existing and policy == "reject":
        raise ValueError(f"ناسنامە دووبارەیە: {item['id']}")
    for anchor in item["quranAnchors"]:
        if not quran_id_exists(db, anchor):
            raise ValueError(f"ئایەتی بوونی نییە: {anchor}")
    created_at = existing["created_at"] if existing else item["createdAt"]
    db.execute(
        """INSERT INTO items(
        id,source_type,source_name,book,chapter,verse,title,text,language,translation,
        anchor_explanation,commentary,topics_json,keywords_json,reference_code,source_url,
        verification_status,reviewer,notes,extra_json,created_at,updated_at)
        VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT(id) DO UPDATE SET
        source_type=excluded.source_type,source_name=excluded.source_name,book=excluded.book,
        chapter=excluded.chapter,verse=excluded.verse,title=excluded.title,text=excluded.text,
        language=excluded.language,translation=excluded.translation,
        anchor_explanation=excluded.anchor_explanation,commentary=excluded.commentary,
        topics_json=excluded.topics_json,keywords_json=excluded.keywords_json,
        reference_code=excluded.reference_code,source_url=excluded.source_url,
        verification_status=excluded.verification_status,reviewer=excluded.reviewer,
        notes=excluded.notes,extra_json=excluded.extra_json,updated_at=excluded.updated_at""",
        (
            item["id"], item["sourceType"], item["sourceName"], item["book"], item["chapter"],
            item["verse"], item["title"], item["text"], item["language"], item["translation"],
            item["anchorExplanation"], item["commentary"], json_text(item["topics"], []),
            json_text(item["keywords"], []), item["referenceCode"], item["sourceUrl"],
            item["verificationStatus"], item["reviewer"], item["notes"],
            json_text(item["extra"], {}), created_at, item["updatedAt"],
        ),
    )
    db.execute("DELETE FROM item_quran WHERE item_id=?", (item["id"],))
    db.executemany(
        "INSERT INTO item_quran(item_id,quran_id) VALUES(?,?)",
        [(item["id"], anchor) for anchor in item["quranAnchors"]],
    )
    db.execute(
        "INSERT INTO audit_log(entity_type,entity_id,action,at,snapshot_json) VALUES('item',?,?,?,?)",
        (item["id"], "update" if existing else "create", now_iso(), json_text(item, {})),
    )
    return "updated" if existing else "created"


def upsert_relation(db: sqlite3.Connection, rel: dict, policy: str = "upsert") -> str:
    existing = db.execute("SELECT created_at FROM relations WHERE id=?", (rel["id"],)).fetchone()
    if existing and policy == "skip":
        return "skipped"
    if existing and policy == "reject":
        raise ValueError(f"ناسنامەی پەیوەندی دووبارەیە: {rel['id']}")
    if not node_exists(db, rel["fromId"]) or not node_exists(db, rel["toId"]):
        raise ValueError(f"سەرچاوەی پەیوەندی بوونی نییە: {rel['id']}")
    created_at = existing["created_at"] if existing else rel["createdAt"]
    db.execute(
        """INSERT INTO relations(id,from_id,to_id,type,title,note,strength,bidirectional,created_at,updated_at)
        VALUES(?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT(id) DO UPDATE SET from_id=excluded.from_id,to_id=excluded.to_id,
        type=excluded.type,title=excluded.title,note=excluded.note,strength=excluded.strength,
        bidirectional=excluded.bidirectional,updated_at=excluded.updated_at""",
        (rel["id"], rel["fromId"], rel["toId"], rel["type"], rel["title"], rel["note"],
         rel["strength"], 1 if rel["bidirectional"] else 0, created_at, rel["updatedAt"]),
    )
    db.execute(
        "INSERT INTO audit_log(entity_type,entity_id,action,at,snapshot_json) VALUES('relation',?,?,?,?)",
        (rel["id"], "update" if existing else "create", now_iso(), json_text(rel, {})),
    )
    return "updated" if existing else "created"


def relation_from_anchor(item_id: str, anchor: str) -> dict:
    return {
        "id": f"anchor-{item_id}-{anchor}", "fromId": item_id, "toId": anchor,
        "type": "quran_anchor", "title": "ڕەگی قورئانی",
        "note": "ئەم تۆمارە ڕاستەوخۆ بەو ئایەتەوە بەستراوەتەوە.",
        "strength": 3, "bidirectional": True,
    }


def row_to_item(db: sqlite3.Connection, row: sqlite3.Row) -> dict:
    anchors = [r[0] for r in db.execute(
        "SELECT quran_id FROM item_quran WHERE item_id=? ORDER BY quran_id", (row["id"],)
    )]
    data = {
        "id": row["id"], "sourceType": row["source_type"], "sourceName": row["source_name"],
        "book": row["book"], "chapter": row["chapter"], "verse": row["verse"],
        "title": row["title"], "text": row["text"], "language": row["language"],
        "translation": row["translation"], "anchorExplanation": row["anchor_explanation"],
        "commentary": row["commentary"], "topics": parse_json_text(row["topics_json"], []),
        "keywords": parse_json_text(row["keywords_json"], []), "referenceCode": row["reference_code"],
        "sourceUrl": row["source_url"], "verificationStatus": row["verification_status"],
        "reviewer": row["reviewer"], "notes": row["notes"], "quranAnchors": anchors,
        "quranRefs": [
            {"surah": int(a.split("-")[1]), "ayah": int(a.split("-")[2])} for a in anchors
        ],
        "createdAt": row["created_at"], "updatedAt": row["updated_at"],
    }
    data.update(parse_json_text(row["extra_json"], {}))
    return data


def row_to_relation(row: sqlite3.Row) -> dict:
    return {
        "id": row["id"], "fromId": row["from_id"], "toId": row["to_id"],
        "type": row["type"], "title": row["title"], "note": row["note"],
        "strength": row["strength"], "bidirectional": bool(row["bidirectional"]),
        "createdAt": row["created_at"], "updatedAt": row["updated_at"],
    }


def seed_quran() -> None:
    with connect() as db:
        count = db.execute("SELECT COUNT(*) FROM quran").fetchone()[0]
    if count == 6236:
        return
    if not QURAN_JSON.exists():
        raise RuntimeError(f"فایلی قورئان نەدۆزرایەوە: {QURAN_JSON}")
    payload = json.loads(QURAN_JSON.read_text(encoding="utf-8-sig"))
    verses = payload.get("verses", payload) if isinstance(payload, dict) else payload
    if not isinstance(verses, list):
        raise RuntimeError("پێکهاتەی فایلی قورئان دروست نییە.")
    rows = []
    for raw in verses:
        surah = int(raw.get("surah") or raw.get("surahNumber") or raw.get("chapter"))
        ayah = int(raw.get("ayah") or raw.get("ayahNumber") or raw.get("verse"))
        text = str(raw.get("text") or raw.get("text_ar") or raw.get("arabic") or "").strip()
        if not text:
            raise RuntimeError(f"دەقی ئایەت بەتاڵە: {surah}:{ayah}")
        rows.append((
            f"quran-{surah}-{ayah}", surah, ayah,
            str(raw.get("surahName") or raw.get("surah_name") or raw.get("name") or ""),
            text, raw.get("juz"), raw.get("page"),
        ))
    if len(rows) != 6236:
        raise RuntimeError(f"ژمارەی ئایەتەکان 6236 نییە: {len(rows)}")
    with WRITE_LOCK, connect() as db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("DELETE FROM quran")
        db.executemany(
            "INSERT INTO quran(id,surah,ayah,surah_name,text,juz,page) VALUES(?,?,?,?,?,?,?)", rows
        )
        set_meta(db, "quranCount", len(rows))
        set_meta(db, "quranSeededAt", now_iso())
        db.execute("COMMIT")


def create_backup(reason: str = "auto", force: bool = False) -> Path | None:
    if not DB_PATH.exists():
        return None
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    target = BACKUP_DIR / f"religious_knowledge_{stamp}_{reason}.db"
    if not force:
        existing = sorted(BACKUP_DIR.glob("religious_knowledge_*_auto.db"), reverse=True)
        if existing and time.time() - existing[0].stat().st_mtime < 3600:
            return existing[0]
    with WRITE_LOCK, connect() as src, sqlite3.connect(target) as dst:
        src.execute("PRAGMA wal_checkpoint(FULL)")
        src.backup(dst)
    backups = sorted(BACKUP_DIR.glob("religious_knowledge_*.db"), key=lambda p: p.stat().st_mtime, reverse=True)
    for old in backups[30:]:
        try:
            old.unlink()
        except OSError:
            pass
    return target


def after_write() -> None:
    global WRITE_COUNTER
    WRITE_COUNTER += 1
    if WRITE_COUNTER % 10 == 0:
        create_backup("auto")


def stats(db: sqlite3.Connection) -> dict:
    return {
        "version": APP_VERSION,
        "database": str(DB_PATH),
        "quran": db.execute("SELECT COUNT(*) FROM quran").fetchone()[0],
        "surahs": db.execute("SELECT COUNT(DISTINCT surah) FROM quran").fetchone()[0],
        "items": db.execute("SELECT COUNT(*) FROM items").fetchone()[0],
        "relations": db.execute("SELECT COUNT(*) FROM relations").fetchone()[0],
        "anchors": db.execute("SELECT COUNT(*) FROM item_quran").fetchone()[0],
        "lastBackup": get_meta(db, "lastBackup"),
        "indexedDbMigration": get_meta(db, "indexedDbMigration"),
    }


def import_payload(payload, file_name="", policy="upsert", auto_anchor_relations=True) -> dict:
    if isinstance(payload, list):
        items_raw, relations_raw = payload, []
    elif isinstance(payload, dict) and "items" not in payload and "relations" not in payload and "sourceType" in payload:
        items_raw, relations_raw = [payload], []
    elif isinstance(payload, dict):
        items_raw = payload.get("items") or []
        relations_raw = payload.get("relations") or []
    else:
        raise ValueError("فۆرماتی JSON ناسراو نییە.")
    if not isinstance(items_raw, list) or not isinstance(relations_raw, list):
        raise ValueError("items و relations دەبێت Array بن.")
    normalized_items = [normalize_item(x) for x in items_raw]
    normalized_relations = [normalize_relation(x) for x in relations_raw]
    link_relations = []
    for item in normalized_items:
        for link in item.get("links", []):
            raw = dict(link)
            raw.setdefault("id", f"link-{item['id']}-{uuid.uuid4().hex[:12]}")
            raw.setdefault("fromId", item["id"])
            if "quranRef" in raw and not raw.get("toId"):
                raw["toId"] = normalize_anchor(raw["quranRef"])
            raw.setdefault("toId", raw.get("targetId"))
            link_relations.append(normalize_relation(raw))
        if auto_anchor_relations:
            link_relations.extend(normalize_relation(relation_from_anchor(item["id"], a)) for a in item["quranAnchors"])
    normalized_relations.extend(link_relations)
    result = {"created": 0, "updated": 0, "skipped": 0, "relations": 0}
    batch_id = f"import-{uuid.uuid4().hex}"
    with WRITE_LOCK, connect() as db:
        db.execute("BEGIN IMMEDIATE")
        try:
            for item in normalized_items:
                state = upsert_item(db, item, policy)
                result[state] += 1
            for rel in normalized_relations:
                state = upsert_relation(db, rel, policy)
                if state != "skipped":
                    result["relations"] += 1
            db.execute(
                "INSERT INTO import_batches(id,file_name,item_count,relation_count,imported_at,details_json) VALUES(?,?,?,?,?,?)",
                (batch_id, file_name, len(normalized_items), len(normalized_relations), now_iso(), json_text(result, {})),
            )
            db.execute("COMMIT")
        except Exception:
            db.execute("ROLLBACK")
            raise
    after_write()
    result["batchId"] = batch_id
    return result


class ApiHandler(SimpleHTTPRequestHandler):
    server_version = f"QuranKnowledgeSQLite/{APP_VERSION}"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(WEB_DIR), **kwargs)

    def log_message(self, fmt, *args):
        sys.stdout.write("[%s] %s\n" % (self.log_date_time_string(), fmt % args))

    def end_headers(self):
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        super().end_headers()

    def json_response(self, value, status=200):
        body = json.dumps(value, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def error_json(self, message, status=400):
        self.json_response({"ok": False, "error": str(message)}, status)

    def read_json(self):
        length = int(self.headers.get("Content-Length", "0"))
        if length <= 0 or length > MAX_BODY:
            raise ValueError("قەبارەی داواکاری ڕێگەپێنەدراوە.")
        return json.loads(self.rfile.read(length).decode("utf-8-sig"))

    def do_GET(self):
        parsed = urlparse(self.path)
        if not parsed.path.startswith("/api/"):
            if parsed.path == "/":
                self.path = "/index.html"
            return super().do_GET()
        try:
            self.handle_api_get(parsed.path, parse_qs(parsed.query))
        except Exception as exc:
            self.error_json(exc, 500)

    def do_POST(self):
        parsed = urlparse(self.path)
        try:
            payload = self.read_json()
            self.handle_api_write("POST", parsed.path, payload)
        except ValueError as exc:
            self.error_json(exc, 400)
        except Exception as exc:
            self.error_json(exc, 500)

    def do_PUT(self):
        parsed = urlparse(self.path)
        try:
            payload = self.read_json()
            self.handle_api_write("PUT", parsed.path, payload)
        except ValueError as exc:
            self.error_json(exc, 400)
        except Exception as exc:
            self.error_json(exc, 500)

    def do_DELETE(self):
        parsed = urlparse(self.path)
        try:
            self.handle_api_write("DELETE", parsed.path, None)
        except ValueError as exc:
            self.error_json(exc, 400)
        except Exception as exc:
            self.error_json(exc, 500)

    def handle_api_get(self, path, query):
        with connect() as db:
            if path == "/api/health" or path == "/api/stats":
                return self.json_response({"ok": True, **stats(db)})
            if path == "/api/meta":
                rows = db.execute("SELECT key,value,updated_at FROM meta ORDER BY key").fetchall()
                return self.json_response({r["key"]: parse_json_text(r["value"], r["value"]) for r in rows})
            if path == "/api/quran":
                page = max(1, int((query.get("page") or [1])[0]))
                page_size = min(200, max(1, int((query.get("page_size") or [30])[0])))
                clauses, params = [], []
                if query.get("surah") and query["surah"][0]:
                    clauses.append("surah=?"); params.append(int(query["surah"][0]))
                if query.get("ayah") and query["ayah"][0]:
                    clauses.append("ayah=?"); params.append(int(query["ayah"][0]))
                if query.get("search") and query["search"][0].strip():
                    clauses.append("(text LIKE ? OR surah_name LIKE ?)")
                    term = f"%{query['search'][0].strip()}%"; params.extend([term, term])
                where = " WHERE " + " AND ".join(clauses) if clauses else ""
                total = db.execute("SELECT COUNT(*) FROM quran" + where, params).fetchone()[0]
                rows = db.execute(
                    "SELECT id,surah,ayah,surah_name,text,juz,page FROM quran" + where +
                    " ORDER BY surah,ayah LIMIT ? OFFSET ?", params + [page_size, (page-1)*page_size]
                ).fetchall()
                return self.json_response({"items": [dict(r) for r in rows], "total": total, "page": page, "pageSize": page_size})
            if path.startswith("/api/quran/"):
                qid = unquote(path.split("/", 3)[3])
                row = db.execute("SELECT * FROM quran WHERE id=?", (qid,)).fetchone()
                if not row: return self.error_json("ئایەت نەدۆزرایەوە.", 404)
                linked = db.execute(
                    "SELECT i.* FROM items i JOIN item_quran iq ON iq.item_id=i.id WHERE iq.quran_id=? ORDER BY i.updated_at DESC", (qid,)
                ).fetchall()
                return self.json_response({"ayah": dict(row), "items": [row_to_item(db, x) for x in linked]})
            if path == "/api/items":
                page = max(1, int((query.get("page") or [1])[0])); page_size = min(200, max(1, int((query.get("page_size") or [30])[0])))
                clauses, params = [], []
                if query.get("source_type") and query["source_type"][0]:
                    clauses.append("source_type=?"); params.append(query["source_type"][0])
                if query.get("search") and query["search"][0].strip():
                    term = f"%{query['search'][0].strip()}%"
                    clauses.append("(title LIKE ? OR text LIKE ? OR source_name LIKE ? OR translation LIKE ?)")
                    params.extend([term, term, term, term])
                if query.get("quran_id") and query["quran_id"][0]:
                    clauses.append("id IN (SELECT item_id FROM item_quran WHERE quran_id=?)"); params.append(query["quran_id"][0])
                where = " WHERE " + " AND ".join(clauses) if clauses else ""
                total = db.execute("SELECT COUNT(*) FROM items" + where, params).fetchone()[0]
                rows = db.execute("SELECT * FROM items" + where + " ORDER BY updated_at DESC LIMIT ? OFFSET ?", params + [page_size, (page-1)*page_size]).fetchall()
                return self.json_response({"items": [row_to_item(db, r) for r in rows], "total": total, "page": page, "pageSize": page_size})
            if path.startswith("/api/items/"):
                item_id = unquote(path.split("/", 3)[3])
                row = db.execute("SELECT * FROM items WHERE id=?", (item_id,)).fetchone()
                if not row: return self.error_json("تۆمار نەدۆزرایەوە.", 404)
                rels = db.execute("SELECT * FROM relations WHERE from_id=? OR to_id=? ORDER BY updated_at DESC", (item_id,item_id)).fetchall()
                return self.json_response({"item": row_to_item(db,row), "relations": [row_to_relation(r) for r in rels]})
            if path == "/api/relations":
                rows = db.execute("SELECT * FROM relations ORDER BY updated_at DESC").fetchall()
                return self.json_response({"items": [row_to_relation(r) for r in rows], "total": len(rows)})
            if path == "/api/export":
                items = [row_to_item(db, r) for r in db.execute("SELECT * FROM items ORDER BY created_at")]
                relations = [row_to_relation(r) for r in db.execute("SELECT * FROM relations ORDER BY created_at")]
                payload = {"schemaVersion":"2.1","kind":"quran-centered-direct-import","project":"Quran-Centered Religious Knowledge Graph","exportedAt":now_iso(),"items":items,"relations":relations}
                if (query.get("full") or ["0"])[0] == "1":
                    payload["quran"] = [dict(r) for r in db.execute("SELECT * FROM quran ORDER BY surah,ayah")]
                return self.json_response(payload)
            if path == "/api/backups":
                backups = [{"name":p.name,"size":p.stat().st_size,"modified":datetime.fromtimestamp(p.stat().st_mtime).isoformat()} for p in sorted(BACKUP_DIR.glob("*.db"), reverse=True)]
                return self.json_response({"items": backups})
        self.error_json("API نەدۆزرایەوە.", 404)

    def handle_api_write(self, method, path, payload):
        if method in {"POST","PUT"} and path == "/api/items":
            item = normalize_item(payload)
            with WRITE_LOCK, connect() as db:
                db.execute("BEGIN IMMEDIATE")
                try:
                    state = upsert_item(db, item, "upsert")
                    for anchor in item["quranAnchors"]:
                        upsert_relation(db, normalize_relation(relation_from_anchor(item["id"], anchor)), "upsert")
                    db.execute("COMMIT")
                except Exception:
                    db.execute("ROLLBACK"); raise
            after_write(); return self.json_response({"ok":True,"state":state,"item":item})
        if method == "PUT" and path.startswith("/api/items/"):
            payload["id"] = unquote(path.split("/",3)[3])
            return self.handle_api_write("PUT", "/api/items", payload)
        if method == "DELETE" and path.startswith("/api/items/"):
            item_id = unquote(path.split("/",3)[3])
            with WRITE_LOCK, connect() as db:
                db.execute("BEGIN IMMEDIATE")
                db.execute("DELETE FROM relations WHERE from_id=? OR to_id=?", (item_id,item_id))
                changed = db.execute("DELETE FROM items WHERE id=?", (item_id,)).rowcount
                db.execute("INSERT INTO audit_log(entity_type,entity_id,action,at) VALUES('item',?,'delete',?)", (item_id,now_iso()))
                db.execute("COMMIT")
            after_write(); return self.json_response({"ok":True,"deleted":bool(changed)})
        if method in {"POST","PUT"} and path == "/api/relations":
            rel = normalize_relation(payload)
            with WRITE_LOCK, connect() as db:
                db.execute("BEGIN IMMEDIATE")
                try:
                    state = upsert_relation(db, rel, "upsert"); db.execute("COMMIT")
                except Exception:
                    db.execute("ROLLBACK"); raise
            after_write(); return self.json_response({"ok":True,"state":state,"relation":rel})
        if method == "PUT" and path.startswith("/api/relations/"):
            payload["id"] = unquote(path.split("/",3)[3]); return self.handle_api_write("PUT","/api/relations",payload)
        if method == "DELETE" and path.startswith("/api/relations/"):
            rel_id = unquote(path.split("/",3)[3])
            with WRITE_LOCK, connect() as db:
                changed = db.execute("DELETE FROM relations WHERE id=?", (rel_id,)).rowcount
                db.execute("INSERT INTO audit_log(entity_type,entity_id,action,at) VALUES('relation',?,'delete',?)", (rel_id,now_iso()))
            after_write(); return self.json_response({"ok":True,"deleted":bool(changed)})
        if method == "POST" and path == "/api/import":
            data = payload.get("data", payload)
            result = import_payload(data, str(payload.get("fileName") or ""), str(payload.get("policy") or "upsert"), bool(payload.get("autoAnchorRelations", True)))
            return self.json_response({"ok":True,**result})
        if method == "POST" and path == "/api/migrate/indexeddb":
            items = payload.get("items") or []; relations = payload.get("relations") or []
            before = create_backup("before_indexeddb_migration", True)
            result = import_payload({"items":items,"relations":relations}, "IndexedDB automatic recovery", "upsert", True)
            with WRITE_LOCK, connect() as db:
                set_meta(db, "indexedDbMigration", {"at":now_iso(),"items":len(items),"relations":len(relations),"sourceDatabases":payload.get("sourceDatabases",[])})
            after = create_backup("after_indexeddb_migration", True)
            return self.json_response({"ok":True,"beforeBackup":before.name if before else None,"afterBackup":after.name if after else None,**result})
        if method == "POST" and path == "/api/backup":
            target = create_backup("manual", True)
            with WRITE_LOCK, connect() as db: set_meta(db,"lastBackup", target.name if target else None)
            return self.json_response({"ok":True,"name":target.name if target else None})
        if method == "POST" and path == "/api/checkpoint":
            with WRITE_LOCK, connect() as db: db.execute("PRAGMA wal_checkpoint(FULL)")
            return self.json_response({"ok":True})
        self.error_json("API نەدۆزرایەوە.", 404)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--no-browser", action="store_true")
    args = parser.parse_args()
    if args.host not in {"127.0.0.1", "localhost", "::1"}:
        print("For safety this application only binds to localhost.", file=sys.stderr)
        return 2
    init_schema()
    seed_quran()
    create_backup("startup")
    server = ThreadingHTTPServer((args.host, args.port), ApiHandler)
    server.daemon_threads = True
    url = f"http://127.0.0.1:{args.port}/"
    print("="*68)
    print(f"Quran-Centered Religious Knowledge Graph v{APP_VERSION}")
    print(f"SQLite database: {DB_PATH}")
    print(f"Open: {url}")
    print("Keep this window open. Press Ctrl+C to stop safely.")
    print("="*68)
    if not args.no_browser:
        threading.Timer(1.0, lambda: webbrowser.open(url)).start()
    stop = threading.Event()
    def shutdown(*_):
        if stop.is_set(): return
        stop.set()
        try:
            with connect() as db: db.execute("PRAGMA wal_checkpoint(FULL)")
            create_backup("shutdown", True)
        finally:
            threading.Thread(target=server.shutdown, daemon=True).start()
    signal.signal(signal.SIGINT, shutdown)
    if hasattr(signal, "SIGTERM"): signal.signal(signal.SIGTERM, shutdown)
    try:
        server.serve_forever(poll_interval=0.5)
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
