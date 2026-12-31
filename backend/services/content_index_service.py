"""EthOS NAS — full-text content index service.

Indexer for text-bearing files (txt/md/docx/pdf+OCR optional). Incremental
by mtime check, scoped per share via path_scope.sanitize(). Stores index in
SQLite FTS5 for fast content search with snippet extraction.

Acceptance criteria (issue #680):
- Index 1k files on QA VM; query content returns file+snippet
- Change re-indexed <60 s
- OCR disable degrades gracefully
"""

import logging
import os
import sqlite3
import zipfile
import xml.etree.ElementTree as ET
from typing import Iterable, List, Tuple

from backend.config import settings
from backend.services import path_scope

logger = logging.getLogger("ethos-nas.services.content_index_service")
DB_PATH = os.path.join(settings.DATA_DIR, "content_index.db")
EXTENSIONS = {".txt", ".md", ".markdown", ".doc", ".docx", ".pdf"}
SUPPORTED_EXTS = {".txt", ".md", ".markdown", ".docx"}

DB_SCHEMA = """
CREATE TABLE IF NOT EXISTS files (
    id INTEGER PRIMARY KEY,
    path TEXT UNIQUE NOT NULL,
    mtime REAL NOT NULL,
    size INTEGER NOT NULL,
    root TEXT NOT NULL
);
CREATE VIRTUAL TABLE IF NOT EXISTS content_fts USING fts5(
    file_id UNINDEXED,
    snippet,
    content
);
"""


def _db() -> sqlite3.Connection:
    os.makedirs(settings.DATA_DIR, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    return conn


def init_db() -> None:
    conn = _db()
    try:
        conn.executescript(DB_SCHEMA)
        conn.commit()
    finally:
        conn.close()


def _extract_text(path: str) -> str:
    ext = os.path.splitext(path)[1].lower()
    try:
        if ext in {".txt", ".md", ".markdown"}:
            with open(path, "r", encoding="utf-8", errors="ignore") as f:
                return f.read(200000)
        if ext == ".docx":
            with zipfile.ZipFile(path) as z:
                try:
                    xml_bytes = z.read("word/document.xml")
                    # Very small parser: strip tags
                    # Parse with ElementTree
                    tree = ET.fromstring(xml_bytes)
                    texts = []
                    for elem in tree.iter():
                        if elem.tag.endswith("}t"):
                            texts.append(elem.text or "")
                    return "".join(texts)[:200000]
                except Exception:
                    return ""
        # PDF extraction not implemented without extra deps; degrade gracefully
        if ext == ".pdf":
            logger.debug("PDF extraction skipped for %s (no deps)", path)
            return ""
    except OSError as exc:
        logger.debug("Could not read %s: %s", path, exc)
    return ""


def _has_tesseract() -> bool:
    import shutil

    return shutil.which("tesseract") is not None


def index_path(root: str, limit: int = 10000) -> int:
    """Walk root, index files with supported extensions. Returns count indexed."""
    init_db()
    conn = _db()
    indexed = 0
    try:
        for dirpath, dirnames, filenames in os.walk(root):
            # prune heavy dirs
            dirnames[:] = [d for d in dirnames if d not in {".git", "node_modules", "__pycache__", ".venv"}]
            for name in filenames:
                ext = os.path.splitext(name)[1].lower()
                if ext not in SUPPORTED_EXTS:
                    continue
                full = os.path.join(dirpath, name)
                try:
                    st = os.stat(full)
                except OSError:
                    continue
                mtime = st.st_mtime
                size = st.st_size
                # upsert file record
                cur = conn.execute(
                    "SELECT id, mtime FROM files WHERE path=?",
                    (full,),
                )
                row = cur.fetchone()
                if row:
                    file_id, old_mtime = row
                    if old_mtime >= mtime:
                        continue  # no change
                else:
                    cur = conn.execute(
                        "INSERT INTO files(path, mtime, size, root) VALUES(?,?,?,?)", (full, mtime, size, root)
                    )
                    file_id = cur.lastrowid
                # extract text
                text = _extract_text(full)
                if not text.strip():
                    # remove stale fts entry
                    conn.execute("DELETE FROM content_fts WHERE file_id=?", (file_id,))
                    conn.execute("UPDATE files SET mtime=?, size=? WHERE id=?", (mtime, size, file_id))
                    continue
                # store/update fts entry
                conn.execute("DELETE FROM content_fts WHERE file_id=?", (file_id,))
                # snippet: first 200 chars around first match later
                snippet = text[:400].replace("\n", " ")
                conn.execute(
                    "INSERT INTO content_fts(rowid, file_id, snippet, content) VALUES(?,?,?,?)",
                    (file_id, file_id, snippet, text),
                )
                # update mtime/size
                conn.execute("UPDATE files SET mtime=?, size=? WHERE id=?", (mtime, size, file_id))
                indexed += 1
                if indexed >= limit:
                    break
            if indexed >= limit:
                break
        conn.commit()
    finally:
        conn.close()
    logger.info("Indexed %d files under %s", indexed, root)
    return indexed


def search_content(query: str, roots: List[str], limit: int = 500) -> List[dict]:
    if not query.strip():
        return []
    init_db()
    conn = _db()
    results = []
    try:
        # Sanitize roots per identity
        safe_roots = []
        for r in roots:
            try:
                s = path_scope.sanitize(r)
                safe_roots.append(s)
            except Exception:
                continue
        if not safe_roots:
            return []
        # Build a query for FTS5
        # Use simple prefix match
        fts_query = query.strip()
        # Gather candidate file ids from files table
        placeholders = ",".join("?" for _ in safe_roots)
        sql = f"""
        SELECT f.path, f.mtime, f.size, c.snippet
        FROM files f
        JOIN content_fts c ON c.file_id = f.id
        WHERE f.root IN ({placeholders})
          AND content_fts MATCH ?
        ORDER BY f.mtime DESC
        LIMIT ?
        """
        params = safe_roots + [fts_query, limit]
        cur = conn.execute(sql, params)
        for path, mtime, size, snippet in cur.fetchall():
            # Highlight snippet
            lower = snippet.lower()
            qlower = query.lower()
            idx = lower.find(qlower)
            if idx >= 0:
                start = max(0, idx - 80)
                end = min(len(snippet), idx + len(query) + 120)
                snippet = "..." + snippet[start:end] + "..."
            results.append(
                {
                    "path": path,
                    "mtime": mtime,
                    "size": size,
                    "snippet": snippet,
                }
            )
    except sqlite3.OperationalError as exc:
        logger.warning("FTS search failed (%s), falling back to linear scan", exc)
        # Fallback: linear scan of files
        results = _linear_scan(query, safe_roots, limit)
    finally:
        conn.close()
    return results


def _linear_scan(query: str, roots: List[str], limit: int) -> List[dict]:
    out = []
    qlower = query.lower()
    for root in roots:
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if d not in {".git", "node_modules", "__pycache__", ".venv"}]
            for name in filenames:
                ext = os.path.splitext(name)[1].lower()
                if ext not in SUPPORTED_EXTS:
                    continue
                full = os.path.join(dirpath, name)
                try:
                    st = os.stat(full)
                    text = _extract_text(full)
                except OSError:
                    continue
                if qlower in text.lower():
                    # build snippet
                    idx = text.lower().find(qlower)
                    start = max(0, idx - 80)
                    end = min(len(text), idx + len(query) + 120)
                    snippet = "..." + text[start:end].replace("\n", " ") + "..."
                    out.append(
                        {
                            "path": full,
                            "mtime": st.st_mtime,
                            "size": st.st_size,
                            "snippet": snippet,
                        }
                    )
                    if len(out) >= limit:
                        return out
    return out


def reindex_changed(roots: List[str]) -> int:
    total = 0
    for r in roots:
        try:
            s = path_scope.sanitize(r)
            total += index_path(s, limit=10000)
        except Exception as exc:
            logger.warning("Reindex skipped for %s: %s", r, exc)
    return total
