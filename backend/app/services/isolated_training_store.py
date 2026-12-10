"""SQLite persistence for Universal Visual Style & Genre Isolated Training.

The store is intentionally self-contained in its own database file so that the
existing MovieAIProducer ORM schema and the legacy ``jobs.db`` of the Polya
Director trainer are never mutated or destroyed.
"""

from __future__ import annotations

import hashlib
import io
import json
import mimetypes
import re
import shutil
import sqlite3
import subprocess
import time
import uuid
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from typing import Any, Iterable

from backend.app.domain.isolated_training_catalog import (
    SPECIAL_GENRE_KEYS,
    get_isolated_training_catalog,
    get_isolated_training_target,
    is_cinematic_technique_key,
    is_special_genre_key,
    normalize_style_key,
)

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent.parent
DEFAULT_DB_PATH = PROJECT_ROOT / "data" / "isolated_training.db"
DATASETS_DIR = PROJECT_ROOT / "data" / "isolated_training_datasets"
LEGACY_DIRECTOR_JOBS_DB = Path("/home/ubuntu/polia-director-trainer/data/jobs.db")
DIRECTOR_KB_DB = Path("/home/ubuntu/polia-director-trainer/data/polia_kb.db")
SCREENWRITER_KB_DB = Path(
    "/home/ubuntu/polia-screenwriter-trainer/data/polia_screenwriter_kb.db"
)

VALID_STATUSES = ("queued", "processing", "trained", "failed")
INDEXABLE_STATUSES = ("queued", "failed")
ITEM_TYPES = ("url", "file", "note")

_DIRECTOR_TERMS = (
    "camera", "lens", "lens", "shot", "frame", "compos", "light", "lighting",
    "color", "colour", "grade", "palette", "cut", "transition", "angle",
    "movement", "dolly", "pan", "tilt", "tracking", "handheld", "exposure",
    "cinemat", "visual", "depth of field", "aspect ratio", "vfx", "render",
    "kamera", "lensa", "pencahayaan", "warna", "shot", "transisi", "komposisi",
    "grading", "optical", "slow motion", "drone",
)
_SCREENWRITER_TERMS = (
    "dialog", "dialogue", "hook", "cold open", "beat", "conflict", "tone",
    "story", "narrative", "character", "voice", "subtext", "arc", "scene",
    "act", "structure", "pacing", "emotion", "backstory", "stakes", "twist",
    "monolog", "voiceover", "cliffhanger", "dialog", "karakter", "konflik",
    "cerita", "adegan", "ritme", "narasi", "tone", "ending",
)

_YT_ID_RE = re.compile(r"^[0-9A-Za-z_-]{11}$")
DOCUMENT_EXTENSIONS = frozenset({".pdf", ".txt", ".md", ".docx"})
VIDEO_EXTENSIONS = frozenset({".mp4"})
_ALLOWED_FILE_EXTENSIONS = DOCUMENT_EXTENSIONS | VIDEO_EXTENSIONS
_MAX_FILE_SIZE_BYTES = 25 * 1024 * 1024  # 25 MB — dokumen teks
_MAX_VIDEO_FILE_SIZE_BYTES = 150 * 1024 * 1024  # 150 MB — klip 1-3 menit
VIDEO_TMP_DIR = PROJECT_ROOT / "data" / "isolated_training_video_tmp"
_CHUNK_MAX_CHARS = 1200
_CHUNK_OVERLAP_CHARS = 200
_SINGLE_PATTERNS = (
    re.compile(r"(?:youtube\.com/watch\?(?:[^#]*&)?v=)([0-9A-Za-z_-]{11})"),
    re.compile(r"(?:youtu\.be/)([0-9A-Za-z_-]{11})"),
    re.compile(r"(?:youtube\.com/shorts/)([0-9A-Za-z_-]{11})"),
    re.compile(r"(?:youtube\.com/embed/)([0-9A-Za-z_-]{11})"),
    re.compile(r"(?:youtube\.com/live/)([0-9A-Za-z_-]{11})"),
)
_PLAYLIST_RE = re.compile(r"youtube\.com/playlist\?[^#]*list=([0-9A-Za-z_-]+)")
_CHANNEL_RE = re.compile(
    r"(?:youtube\.com/)(?:@[0-9A-Za-z_.-]+|channel/[0-9A-Za-z_-]+|c/[0-9A-Za-z_.-]+|user/[0-9A-Za-z_.-]+)"
)


class InvalidYouTubeURLError(ValueError):
    pass


class DuplicateTrainingURLError(ValueError):
    pass


def _ytdlp_bin() -> str:
    candidates = [
        shutil.which("yt-dlp"),
        "/home/ubuntu/polia-director-trainer/.venv/bin/yt-dlp",
        "/home/ubuntu/local/bin/yt-dlp",
        "/usr/local/bin/yt-dlp",
        "/usr/bin/yt-dlp",
    ]
    for candidate in candidates:
        if candidate and Path(candidate).is_file():
            return candidate
    return "yt-dlp"


def extract_video_id(url: str) -> str | None:
    cleaned = (url or "").strip()
    if _YT_ID_RE.match(cleaned):
        return cleaned
    for pattern in _SINGLE_PATTERNS:
        match = pattern.search(cleaned)
        if match:
            return match.group(1)
    return None


def classify_youtube_url(url: str) -> str:
    """Return ``video``, ``playlist`` or ``channel``; raise on unsupported URLs."""
    cleaned = (url or "").strip()
    if not cleaned:
        raise InvalidYouTubeURLError("URL tidak boleh kosong.")
    if extract_video_id(cleaned):
        return "video"
    if _PLAYLIST_RE.search(cleaned):
        return "playlist"
    if _CHANNEL_RE.search(cleaned):
        return "channel"
    raise InvalidYouTubeURLError(
        "URL YouTube tidak valid. Gunakan video (watch?v=/youtu.be/), Shorts, "
        "Playlist, atau Channel YouTube."
    )


def normalize_youtube_url(url: str) -> str:
    kind = classify_youtube_url(url)
    cleaned = url.strip()
    if kind == "video":
        video_id = extract_video_id(cleaned)
        return f"https://www.youtube.com/watch?v={video_id}"
    if kind == "playlist":
        match = _PLAYLIST_RE.search(cleaned)
        return f"https://www.youtube.com/playlist?list={match.group(1)}"
    # Channel: strip tracking query/hash but keep the path.
    base = cleaned.split("?", 1)[0].split("#", 1)[0].rstrip("/")
    if not base.startswith("http"):
        base = f"https://{base}"
    return base


def is_video_file_name(filename: str) -> bool:
    return Path(str(filename or "")).suffix.lower() in VIDEO_EXTENSIONS


def validate_upload(file_name: str, size_bytes: int, *, max_video_bytes: int | None = None) -> str:
    """Validate extension + size; returns the media kind (``document`` | ``video``)."""
    suffix = Path(str(file_name or "")).suffix.lower()
    if suffix not in _ALLOWED_FILE_EXTENSIONS:
        raise ValueError(
            f"Ekstensi {suffix or '(kosong)'} tidak didukung. "
            "Gunakan PDF, TXT, MD, DOCX, atau MP4."
        )
    if suffix in VIDEO_EXTENSIONS:
        limit = int(max_video_bytes or _MAX_VIDEO_FILE_SIZE_BYTES)
        if size_bytes > limit:
            raise ValueError(f"Ukuran video melebihi batas {limit // (1024 * 1024)} MB.")
        return "video"
    if size_bytes > _MAX_FILE_SIZE_BYTES:
        raise ValueError("Ukuran file melebihi batas 25 MB.")
    return "document"


def extract_text_from_bytes(
    filename: str,
    payload: bytes,
    *,
    max_chars: int = 400_000,
) -> str:
    """Cleanly extract text from .txt/.md/.pdf/.docx uploads."""
    suffix = Path(filename).suffix.lower()
    if suffix in VIDEO_EXTENSIONS:
        raise ValueError(
            "File .mp4 dianalisis lewat pipeline multimodal (video_multimodal), bukan ekstraksi teks."
        )
    if suffix not in DOCUMENT_EXTENSIONS:
        raise ValueError(f"Ekstensi {suffix} tidak didukung. Gunakan PDF, TXT, MD, atau DOCX.")
    if len(payload) > _MAX_FILE_SIZE_BYTES:
        raise ValueError("Ukuran file melebihi batas 25 MB.")

    if suffix in (".txt", ".md"):
        text = payload.decode("utf-8-sig", errors="replace")
    elif suffix == ".pdf":
        from pypdf import PdfReader

        reader = PdfReader(io.BytesIO(payload))
        text = "\n".join((page.extract_text() or "") for page in reader.pages)
    else:
        with zipfile.ZipFile(io.BytesIO(payload)) as archive:
            xml = archive.read("word/document.xml")
        root = ET.fromstring(xml)
        ns = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
        paragraphs = []
        for para in root.iter(f"{ns}p"):
            pieces = [node.text or "" for node in para.iter(f"{ns}t")]
            if pieces:
                paragraphs.append("".join(pieces))
        text = "\n".join(paragraphs)

    text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", text)
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    return text[:max_chars]


def split_text_chunks(
    text: str,
    *,
    max_chars: int = _CHUNK_MAX_CHARS,
    overlap: int = _CHUNK_OVERLAP_CHARS,
) -> list[str]:
    """Split text into overlapping chunks on paragraph/word boundaries."""
    cleaned = (text or "").strip()
    if not cleaned:
        return []
    chunks: list[str] = []
    start = 0
    length = len(cleaned)
    while start < length:
        end = min(start + max_chars, length)
        if end < length:
            boundary = max(cleaned.rfind("\n\n", start + max_chars // 2, end),
                           cleaned.rfind(". ", start + max_chars // 2, end))
            if boundary > start:
                end = boundary + 1
        piece = cleaned[start:end].strip()
        if piece:
            chunks.append(piece)
        if end >= length:
            break
        start = max(end - overlap, start + 1)
    return chunks


def extract_track_text(text: str, track: str) -> str:
    """Extract sentences relevant to one agent track; keep full text if no signal."""
    terms = _DIRECTOR_TERMS if track == "director" else _SCREENWRITER_TERMS
    lowered = text.lower()
    selected = [
        sentence.strip()
        for sentence in re.split(r"(?<=[.!?\n])\s+", text)
        if any(term in sentence.lower() for term in terms)
    ]
    if not selected and not any(term in lowered for term in terms):
        return text
    return "\n".join(selected) if selected else text


def build_style_chunks(
    *,
    style_key: str,
    namespace: str,
    item_type: str,
    item_id: int,
    title: str,
    text: str,
    target_agents: Iterable[str],
    priority: int,
) -> list[dict[str, Any]]:
    """Build dual-track chunk records with deterministic ids and strict namespace."""
    agents = sorted(set(target_agents or ("screenwriter", "director"))) or ["screenwriter", "director"]
    source_id = f"{item_type}:{item_id}"
    chunks: list[dict[str, Any]] = []
    for track in agents:
        track_text = extract_track_text(text, track)
        for idx, piece in enumerate(split_text_chunks(track_text)):
            digest = hashlib.sha256(
                f"{namespace}|{source_id}|{track}|{idx}|{piece}".encode("utf-8")
            ).hexdigest()[:24]
            chunks.append(
                {
                    "chunk_id": f"{style_key}_{source_id.replace(':', '_')}_{track}_{digest}",
                    "namespace": namespace,
                    "style_key": style_key,
                    "track": track,
                    "source_type": item_type,
                    "source_id": source_id,
                    "title": title,
                    "content": piece,
                    "priority": priority,
                }
            )
    return chunks


def _resolve_multi_video_urls(url: str, max_items: int) -> list[str]:
    """Expand a playlist/channel URL with yt-dlp, capped strictly by ``max_items``."""
    limit = max(1, min(int(max_items or 10), 50))
    cmd = [
        _ytdlp_bin(),
        "--flat-playlist",
        "--no-warnings",
        "--ignore-errors",
        "--playlist-end",
        str(limit),
        "--print",
        "%(id)s\t%(url)s",
        url,
    ]
    try:
        result = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=45,
        )
    except Exception:
        return []
    if result.returncode != 0:
        return []

    resolved: list[str] = []
    seen: set[str] = set()
    for line in result.stdout.splitlines():
        parts = line.strip().split("\t")
        if len(parts) != 2:
            continue
        video_id, raw_url = parts[0].strip(), parts[1].strip()
        if not _YT_ID_RE.match(video_id):
            continue
        if video_id in seen:
            continue
        seen.add(video_id)
        resolved.append(f"https://www.youtube.com/watch?v={video_id}")
        if len(resolved) >= limit:
            break
    return resolved


class IsolatedTrainingStore:
    def __init__(self, db_path: Path | None = None):
        self.db_path = Path(db_path or DEFAULT_DB_PATH)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()
        self.import_legacy_special_genre_jobs()

    def reap_stuck_workers(self) -> None:
        """Move PROCESSING items that have timed out (> 1h) to FAILED."""
        timeout = time.time() - 3600
        with self._connect() as conn:
            for table in ("isolated_training_urls", "isolated_training_files"):
                conn.execute(
                    f"UPDATE {table} SET status = 'failed', error_message = 'Worker timeout' "
                    f"WHERE status = 'processing' AND updated_at < ?",
                    (timeout,),
                )

    # ------------------------------------------------------------------
    # Connection / schema
    # ------------------------------------------------------------------
    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=15.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        return conn

    @staticmethod
    def _ensure_item_agent_columns(conn: sqlite3.Connection, table: str) -> None:
        existing = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
        for column in ("director_job_id", "screenwriter_job_id", "director_status", "screenwriter_status"):
            if column not in existing:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} TEXT")

    @staticmethod
    def _ensure_video_columns(conn: sqlite3.Connection) -> None:
        """Additive migration for multimodal .mp4 ingestion metadata."""
        table = "isolated_training_files"
        existing = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
        additions = (
            ("media_type", "TEXT"),
            ("duration_sec", "REAL"),
            ("frame_count", "INTEGER"),
            ("analysis_json", "TEXT"),
        )
        for column, sql_type in additions:
            if column not in existing:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {sql_type}")

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS isolated_training_urls (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    style_key TEXT NOT NULL,
                    url TEXT NOT NULL,
                    normalized_url TEXT NOT NULL,
                    video_id TEXT,
                    title TEXT,
                    max_items INTEGER NOT NULL DEFAULT 10,
                    target_agents TEXT NOT NULL DEFAULT 'screenwriter,director',
                    status TEXT NOT NULL DEFAULT 'queued',
                    error_message TEXT,
                    director_job_id TEXT,
                    screenwriter_job_id TEXT,
                    director_status TEXT,
                    screenwriter_status TEXT,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    trained_at REAL,
                    UNIQUE(style_key, normalized_url)
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_iso_style_status "
                "ON isolated_training_urls(style_key, status)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_iso_video_id "
                "ON isolated_training_urls(style_key, video_id)"
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS isolated_training_files (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    style_key TEXT NOT NULL,
                    file_name TEXT NOT NULL,
                    stored_path TEXT NOT NULL,
                    extension TEXT NOT NULL,
                    title TEXT NOT NULL,
                    extracted_text TEXT NOT NULL DEFAULT '',
                    target_agents TEXT NOT NULL DEFAULT 'screenwriter,director',
                    status TEXT NOT NULL DEFAULT 'queued',
                    error_message TEXT,
                    director_job_id TEXT,
                    screenwriter_job_id TEXT,
                    director_status TEXT,
                    screenwriter_status TEXT,
                    chunk_count INTEGER NOT NULL DEFAULT 0,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    trained_at REAL
                )
                """
            )
            self._ensure_item_agent_columns(conn, "isolated_training_files")
            self._ensure_video_columns(conn)
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_iso_files_style_status "
                "ON isolated_training_files(style_key, status)"
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS isolated_training_notes (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    style_key TEXT NOT NULL,
                    title TEXT NOT NULL,
                    content TEXT NOT NULL,
                    target_agents TEXT NOT NULL DEFAULT 'screenwriter,director',
                    priority INTEGER NOT NULL DEFAULT 10,
                    status TEXT NOT NULL DEFAULT 'queued',
                    error_message TEXT,
                    director_job_id TEXT,
                    screenwriter_job_id TEXT,
                    director_status TEXT,
                    screenwriter_status TEXT,
                    chunk_count INTEGER NOT NULL DEFAULT 0,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    trained_at REAL
                )
                """
            )
            self._ensure_item_agent_columns(conn, "isolated_training_notes")
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_iso_notes_style_status "
                "ON isolated_training_notes(style_key, status)"
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS isolated_training_chunks (
                    chunk_id TEXT PRIMARY KEY,
                    style_key TEXT NOT NULL,
                    namespace TEXT NOT NULL,
                    track TEXT NOT NULL,
                    source_type TEXT NOT NULL,
                    source_id TEXT NOT NULL,
                    title TEXT NOT NULL,
                    content_hash TEXT NOT NULL,
                    created_at REAL NOT NULL
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_iso_chunks_source "
                "ON isolated_training_chunks(style_key, source_type, source_id)"
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS isolated_training_runs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    style_key TEXT NOT NULL,
                    status TEXT NOT NULL,
                    summary_json TEXT NOT NULL DEFAULT '{}',
                    error_message TEXT,
                    started_at REAL NOT NULL,
                    finished_at REAL
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_iso_runs_style "
                "ON isolated_training_runs(style_key, started_at DESC)"
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS technique_usage (
                    style_key TEXT PRIMARY KEY,
                    enabled_train INTEGER NOT NULL DEFAULT 1,
                    enabled_use INTEGER NOT NULL DEFAULT 1,
                    updated_at REAL NOT NULL
                )
                """
            )
            conn.commit()

    # ------------------------------------------------------------------
    # Legacy migration (additive only)
    # ------------------------------------------------------------------
    def import_legacy_special_genre_jobs(self) -> int:
        """Copy legacy special-genre jobs into the new queue without deleting them."""
        if not LEGACY_DIRECTOR_JOBS_DB.exists():
            return 0
        try:
            legacy = sqlite3.connect(
                f"file:{LEGACY_DIRECTOR_JOBS_DB}?mode=ro", uri=True, timeout=5.0
            )
            legacy.row_factory = sqlite3.Row
            placeholders = ",".join("?" for _ in SPECIAL_GENRE_KEYS)
            rows = legacy.execute(
                f"SELECT job_id, url, video_id, genre, status, error_message, created_at "
                f"FROM jobs WHERE genre IN ({placeholders})",
                tuple(SPECIAL_GENRE_KEYS),
            ).fetchall()
            legacy.close()
        except Exception:
            return 0

        inserted = 0
        now = time.time()
        with self._connect() as conn:
            for row in rows:
                status_raw = str(row["status"] or "").upper()
                if status_raw == "COMPLETED":
                    status = "trained"
                elif status_raw == "FAILED":
                    status = "failed"
                elif status_raw in ("PROCESSING", "QUEUED"):
                    status = "processing" if status_raw == "PROCESSING" else "queued"
                else:
                    status = "queued"
                try:
                    normalized = normalize_youtube_url(row["url"])
                except Exception:
                    normalized = str(row["url"]).strip()
                cursor = conn.execute(
                    """
                    INSERT OR IGNORE INTO isolated_training_urls (
                        style_key, url, normalized_url, video_id, title, max_items,
                        target_agents, status, error_message, director_job_id,
                        director_status, created_at, updated_at, trained_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        row["genre"],
                        row["url"],
                        normalized,
                        row["video_id"],
                        None,
                        1,
                        "screenwriter,director",
                        status,
                        row["error_message"],
                        row["job_id"],
                        status_raw or None,
                        float(row["created_at"] or now),
                        now,
                        now if status == "trained" else None,
                    ),
                )
                if cursor.rowcount > 0:
                    inserted += 1
            conn.commit()
        return inserted

    # ------------------------------------------------------------------
    # Knowledge base counts (read-only, best effort)
    # ------------------------------------------------------------------
    @staticmethod
    def _director_kb_counts() -> dict[str, int]:
        counts: dict[str, int] = {}
        if not DIRECTOR_KB_DB.exists():
            return counts
        try:
            conn = sqlite3.connect(f"file:{DIRECTOR_KB_DB}?mode=ro", uri=True, timeout=5.0)
            rows = conn.execute(
                "SELECT genre, style_code, COUNT(*) AS cnt FROM sequence_grammars "
                "GROUP BY genre, style_code"
            ).fetchall()
            for genre, style_code, cnt in rows:
                g_key = normalize_style_key(genre)
                s_key = normalize_style_key(style_code)
                if g_key and (is_special_genre_key(g_key) or is_cinematic_technique_key(g_key)):
                    key = g_key
                else:
                    key = s_key or g_key
                if key:
                    counts[key] = counts.get(key, 0) + int(cnt)
            try:
                sk_rows = conn.execute(
                    "SELECT namespace, COUNT(*) AS cnt FROM style_knowledge "
                    "WHERE namespace IS NOT NULL AND namespace != '' GROUP BY namespace"
                ).fetchall()
                for namespace, cnt in sk_rows:
                    key = normalize_style_key(namespace)
                    if key:
                        counts[key] = counts.get(key, 0) + int(cnt)
            except Exception:
                pass
            conn.close()
        except Exception:
            return counts
        return counts

    @staticmethod
    def _screenwriter_kb_counts() -> dict[str, int]:
        counts: dict[str, int] = {}
        if not SCREENWRITER_KB_DB.exists():
            return counts
        try:
            conn = sqlite3.connect(
                f"file:{SCREENWRITER_KB_DB}?mode=ro", uri=True, timeout=5.0
            )
            for table, col in (
                ("craft_rules", "style_code"),
                ("scene_beats", "style_code"),
                ("dialogue_micro_patterns", "style_code"),
                ("character_voice_arcs", "style_code"),
                ("style_knowledge", "namespace"),
            ):
                try:
                    rows = conn.execute(
                        f"SELECT {col}, COUNT(*) AS cnt FROM {table} "
                        f"WHERE {col} IS NOT NULL AND {col} != '' GROUP BY {col}"
                    ).fetchall()
                except Exception:
                    continue
                for style_code, cnt in rows:
                    key = normalize_style_key(style_code)
                    if key:
                        counts[key] = counts.get(key, 0) + int(cnt)
            conn.close()
        except Exception:
            return counts
        return counts

    # ------------------------------------------------------------------
    # Queue operations
    # ------------------------------------------------------------------
    def _local_counts(self) -> dict[str, dict[str, Any]]:
        summary: dict[str, dict[str, Any]] = {}
        with self._connect() as conn:
            for table in ("isolated_training_urls", "isolated_training_files", "isolated_training_notes"):
                rows = conn.execute(
                    f"""
                    SELECT style_key,
                           COUNT(*) AS total,
                           SUM(CASE WHEN status = 'queued' THEN 1 ELSE 0 END) AS queued,
                           SUM(CASE WHEN status = 'processing' THEN 1 ELSE 0 END) AS processing,
                           SUM(CASE WHEN status = 'trained' THEN 1 ELSE 0 END) AS trained,
                           SUM(CASE WHEN status = 'failed' THEN 1 ELSE 0 END) AS failed,
                           MAX(CASE WHEN status = 'trained' THEN updated_at ELSE NULL END) AS last_trained_at
                    FROM {table}
                    GROUP BY style_key
                    """
                ).fetchall()
                for row in rows:
                    key = str(row["style_key"])
                    bucket = summary.setdefault(
                        key,
                        {
                            "url_count": 0,
                            "file_count": 0,
                            "notes_count": 0,
                            "queued_count": 0,
                            "processing_count": 0,
                            "failed_count": 0,
                            "trained_url_count": 0,
                            "trained_file_count": 0,
                            "trained_notes_count": 0,
                            "last_trained_at": None,
                        },
                    )
                    label = {
                        "isolated_training_urls": "url",
                        "isolated_training_files": "file",
                        "isolated_training_notes": "notes",
                    }[table]
                    bucket[f"{label}_count"] = int(row["total"] or 0)
                    bucket[f"trained_{label}_count"] = int(row["trained"] or 0)
                    bucket["queued_count"] += int(row["queued"] or 0)
                    bucket["processing_count"] += int(row["processing"] or 0)
                    bucket["failed_count"] += int(row["failed"] or 0)
                    trained_at = row["last_trained_at"]
                    if trained_at is not None:
                        current = bucket["last_trained_at"]
                        if current is None or float(trained_at) > float(current):
                            bucket["last_trained_at"] = float(trained_at)
        return summary

    def list_styles(self) -> list[dict[str, Any]]:
        local = self._local_counts()
        director_kb = self._director_kb_counts()
        screenwriter_kb = self._screenwriter_kb_counts()
        usage_map = self._usage_map()

        result: list[dict[str, Any]] = []
        for entry in get_isolated_training_catalog():
            key = entry["style_key"]
            usage = usage_map.get(key, {"enabled_train": True, "enabled_use": True})
            counts = local.get(key, {})
            queued = int(counts.get("queued_count", 0))
            processing = int(counts.get("processing_count", 0))
            url_count = int(counts.get("url_count", 0))
            file_count = int(counts.get("file_count", 0))
            notes_count = int(counts.get("notes_count", 0))
            trained_items = (
                int(counts.get("trained_url_count", 0))
                + int(counts.get("trained_file_count", 0))
                + int(counts.get("trained_notes_count", 0))
            )
            kb_count = int(director_kb.get(key, 0)) + int(screenwriter_kb.get(key, 0))

            if processing > 0:
                training_status = "training"
            elif queued > 0:
                training_status = "queued"
            elif int(counts.get("failed_count", 0)) > 0:
                training_status = "failed"
            else:
                training_status = "idle"

            result.append(
                {
                    **entry,
                    "url_count": url_count,
                    "file_count": file_count,
                    "notes_count": notes_count,
                    "dataset_count": url_count + file_count + notes_count,
                    "queue_count": url_count + file_count + notes_count,
                    "queued_count": queued,
                    "processing_count": processing,
                    "failed_count": int(counts.get("failed_count", 0)),
                    "trained_url_count": int(counts.get("trained_url_count", 0)),
                    "kb_count": kb_count,
                    "trained_count": trained_items,
                    "training_status": training_status,
                    "last_trained_at": counts.get("last_trained_at"),
                    "enabled_train": bool(usage["enabled_train"]),
                    "enabled_use": bool(usage["enabled_use"]),
                }
            )
        return result

    def _usage_map(self) -> dict[str, dict[str, bool]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT style_key, enabled_train, enabled_use FROM technique_usage"
            ).fetchall()
        return {
            str(row["style_key"]): {
                "enabled_train": bool(row["enabled_train"]),
                "enabled_use": bool(row["enabled_use"]),
            }
            for row in rows
        }

    def get_usage(self, style_key: str) -> dict[str, Any]:
        key = self.require_style_key(style_key)
        with self._connect() as conn:
            row = conn.execute(
                "SELECT enabled_train, enabled_use FROM technique_usage WHERE style_key = ?",
                (key,),
            ).fetchone()
        if row is None:
            return {"style_key": key, "enabled_train": True, "enabled_use": True}
        return {
            "style_key": key,
            "enabled_train": bool(row["enabled_train"]),
            "enabled_use": bool(row["enabled_use"]),
        }

    def set_usage(
        self,
        style_key: str,
        *,
        enabled_train: bool | None = None,
        enabled_use: bool | None = None,
    ) -> dict[str, Any]:
        current = self.get_usage(style_key)
        merged = {
            "enabled_train": current["enabled_train"] if enabled_train is None else bool(enabled_train),
            "enabled_use": current["enabled_use"] if enabled_use is None else bool(enabled_use),
        }
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO technique_usage (style_key, enabled_train, enabled_use, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(style_key) DO UPDATE SET
                    enabled_train = excluded.enabled_train,
                    enabled_use = excluded.enabled_use,
                    updated_at = excluded.updated_at
                """,
                (
                    current["style_key"],
                    int(merged["enabled_train"]),
                    int(merged["enabled_use"]),
                    time.time(),
                ),
            )
            conn.commit()
        return {"style_key": current["style_key"], **merged}

    def add_url(
        self,
        style_key: str,
        url: str,
        max_items: int = 10,
        target_agents: Iterable[str] | None = None,
    ) -> dict[str, Any]:
        target = get_isolated_training_target(style_key)
        if target is None:
            raise InvalidYouTubeURLError(f"Style/genre '{style_key}' tidak dikenal.")
        key = target["style_key"]

        kind = classify_youtube_url(url)
        agents = sorted(
            {
                str(agent).strip().lower()
                for agent in (target_agents or ("screenwriter", "director"))
                if str(agent).strip().lower() in ("screenwriter", "director")
            }
        )
        if not agents:
            agents = ["screenwriter", "director"]

        if kind == "video":
            candidates = [normalize_youtube_url(url)]
        else:
            candidates = _resolve_multi_video_urls(url, max_items)
            if not candidates:
                # Keep the source URL as a single queue entry so the user can retry.
                candidates = [normalize_youtube_url(url)]

        inserted: list[dict[str, Any]] = []
        duplicates: list[str] = []
        now = time.time()
        with self._connect() as conn:
            for candidate in candidates:
                video_id = extract_video_id(candidate)
                exists = conn.execute(
                    "SELECT id FROM isolated_training_urls WHERE style_key = ? AND "
                    "(normalized_url = ? OR (video_id IS NOT NULL AND video_id = ?))",
                    (key, candidate, video_id),
                ).fetchone()
                if exists:
                    duplicates.append(candidate)
                    continue
                cursor = conn.execute(
                    """
                    INSERT INTO isolated_training_urls (
                        style_key, url, normalized_url, video_id, max_items,
                        target_agents, status, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, 'queued', ?, ?)
                    """,
                    (
                        key,
                        candidate,
                        candidate,
                        video_id,
                        max(1, min(int(max_items or 10), 50)),
                        ",".join(agents),
                        now,
                        now,
                    ),
                )
                inserted.append(
                    {
                        "id": cursor.lastrowid,
                        "style_key": key,
                        "url": candidate,
                        "video_id": video_id,
                        "status": "queued",
                    }
                )
            conn.commit()

        return {
            "style_key": key,
            "source_kind": kind,
            "inserted": inserted,
            "duplicates": duplicates,
            "urls_processed": len(candidates),
        }

    def list_queue(self, style_key: str) -> list[dict[str, Any]]:
        key = normalize_style_key(style_key)
        if key is None:
            return []
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM isolated_training_urls WHERE style_key = ? "
                "ORDER BY created_at DESC, id DESC",
                (key,),
            ).fetchall()
        return [self._row_to_dict(row) for row in rows]

    @staticmethod
    def _row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
        data = dict(row)
        data["target_agents"] = [
            agent for agent in str(data.get("target_agents") or "").split(",") if agent
        ]
        return data

    def get_row(self, style_key: str, url_id: int) -> dict[str, Any] | None:
        key = normalize_style_key(style_key)
        if key is None:
            return None
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM isolated_training_urls WHERE style_key = ? AND id = ?",
                (key, int(url_id)),
            ).fetchone()
        return self._row_to_dict(row) if row else None

    def get_rows_for_training(
        self, style_key: str, url_ids: list[int] | None = None
    ) -> list[dict[str, Any]]:
        key = normalize_style_key(style_key)
        if key is None:
            return []
        with self._connect() as conn:
            if url_ids:
                placeholders = ",".join("?" for _ in url_ids)
                rows = conn.execute(
                    f"SELECT * FROM isolated_training_urls WHERE style_key = ? "
                    f"AND id IN ({placeholders}) ORDER BY id ASC",
                    (key, *[int(i) for i in url_ids]),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM isolated_training_urls WHERE style_key = ? "
                    "AND status IN ('queued', 'failed') ORDER BY id ASC",
                    (key,),
                ).fetchall()
        return [self._row_to_dict(row) for row in rows]

    def delete_url(self, style_key: str, url_id: int) -> bool:
        key = normalize_style_key(style_key)
        if key is None:
            return False
        with self._connect() as conn:
            cursor = conn.execute(
                "DELETE FROM isolated_training_urls WHERE style_key = ? AND id = ?",
                (key, int(url_id)),
            )
            conn.commit()
            return cursor.rowcount > 0

    def update_row(self, row_id: int, **fields: Any) -> None:
        allowed = {
            "status",
            "error_message",
            "director_job_id",
            "screenwriter_job_id",
            "director_status",
            "screenwriter_status",
            "trained_at",
            "title",
        }
        updates = {k: v for k, v in fields.items() if k in allowed}
        if not updates:
            return
        updates["updated_at"] = time.time()
        assignments = ", ".join(f"{key} = ?" for key in updates)
        values = list(updates.values()) + [int(row_id)]
        with self._connect() as conn:
            conn.execute(
                f"UPDATE isolated_training_urls SET {assignments} WHERE id = ?",
                values,
            )
            conn.commit()

    # ------------------------------------------------------------------
    # Multi-source dataset operations (files / notes / unified queue)
    # ------------------------------------------------------------------
    @staticmethod
    def _agents_to_str(target_agents: Iterable[str] | None) -> str:
        agents = sorted(
            {
                str(agent).strip().lower()
                for agent in (target_agents or ("screenwriter", "director"))
                if str(agent).strip().lower() in ("screenwriter", "director")
            }
        )
        return ",".join(agents or ("screenwriter", "director"))

    @staticmethod
    def _table_for_item(item_type: str) -> str | None:
        return {
            "url": "isolated_training_urls",
            "file": "isolated_training_files",
            "note": "isolated_training_notes",
        }.get(str(item_type).lower())

    def require_style_key(self, style_key: str) -> str:
        target = get_isolated_training_target(style_key)
        if target is None:
            raise ValueError(f"Style/genre '{style_key}' tidak dikenal.")
        return str(target["style_key"])

    def add_file(
        self,
        style_key: str,
        file_name: str,
        payload: bytes,
        target_agents: Iterable[str] | None = None,
    ) -> dict[str, Any]:
        key = self.require_style_key(style_key)
        extracted = extract_text_from_bytes(file_name, payload)
        now = time.time()
        safe_name = re.sub(r"[^A-Za-z0-9._-]+", "_", Path(file_name).name).strip("_")
        with self._connect() as conn:
            cursor = conn.execute(
                """
                INSERT INTO isolated_training_files (
                    style_key, file_name, stored_path, extension, title, extracted_text,
                    target_agents, status, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'queued', ?, ?)
                """,
                (
                    key,
                    Path(file_name).name,
                    "",
                    Path(file_name).suffix.lower(),
                    Path(file_name).name,
                    extracted,
                    self._agents_to_str(target_agents),
                    now,
                    now,
                ),
            )
            item_id = int(cursor.lastrowid)
            dataset_dir = DATASETS_DIR / key
            dataset_dir.mkdir(parents=True, exist_ok=True)
            stored_path = dataset_dir / f"{item_id}_{safe_name}"
            stored_path.write_bytes(payload)
            conn.execute(
                "UPDATE isolated_training_files SET stored_path = ? WHERE id = ?",
                (str(stored_path), item_id),
            )
            conn.commit()
        return {
            "id": item_id,
            "style_key": key,
            "item_type": "file",
            "file_name": Path(file_name).name,
            "extracted_chars": len(extracted),
            "status": "queued",
        }

    def add_video_file(
        self,
        style_key: str,
        file_name: str,
        payload: bytes,
        target_agents: Iterable[str] | None = None,
        *,
        max_bytes: int | None = None,
    ) -> dict[str, Any]:
        """Stage a ``.mp4`` clip for multimodal analysis.

        The clip is written to a scratch folder (never the permanent dataset
        folder) and announced as ``processing`` so the training button cannot
        index an empty document while Muse is still reading the frames.
        """
        key = self.require_style_key(style_key)
        kind = validate_upload(file_name, len(payload), max_video_bytes=max_bytes)
        if kind != "video":
            raise ValueError("add_video_file hanya menerima file .mp4.")

        now = time.time()
        safe_name = re.sub(r"[^A-Za-z0-9._-]+", "_", Path(file_name).name).strip("_") or "clip.mp4"
        VIDEO_TMP_DIR.mkdir(parents=True, exist_ok=True)
        staged_path = VIDEO_TMP_DIR / f"{int(now)}_{uuid.uuid4().hex[:8]}_{safe_name}"
        staged_path.write_bytes(payload)

        with self._connect() as conn:
            cursor = conn.execute(
                """
                INSERT INTO isolated_training_files (
                    style_key, file_name, stored_path, extension, title, extracted_text,
                    target_agents, status, media_type, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, '', ?, 'processing', 'video/mp4', ?, ?)
                """,
                (
                    key,
                    Path(file_name).name,
                    str(staged_path),
                    Path(file_name).suffix.lower(),
                    Path(file_name).name,
                    self._agents_to_str(target_agents),
                    now,
                    now,
                ),
            )
            item_id = int(cursor.lastrowid or 0)
            conn.commit()

        return {
            "id": item_id,
            "style_key": key,
            "item_type": "file",
            "file_name": Path(file_name).name,
            "stored_path": str(staged_path),
            "size_bytes": len(payload),
            "media_type": "video/mp4",
            "status": "processing",
            "target_agents": sorted(self._agents_to_str(target_agents).split(",")),
        }

    def attach_video_analysis(
        self,
        item_id: int,
        *,
        markdown: str,
        analysis: dict[str, Any],
        duration_sec: float,
        frame_count: int,
    ) -> None:
        """Persist the Muse analysis as trainable text and drop the staged clip."""
        self.update_item(
            "file",
            item_id,
            extracted_text=markdown,
            analysis_json=json.dumps(analysis, ensure_ascii=False),
            duration_sec=float(duration_sec),
            frame_count=int(frame_count),
            status="queued",
            error_message=None,
            stored_path="",
        )

    @staticmethod
    def video_tmp_path(item: dict[str, Any]) -> str | None:
        """Return the staged clip path only while it lives inside the scratch dir."""
        raw = str(item.get("stored_path") or "").strip()
        if not raw:
            return None
        path = Path(raw)
        try:
            if path.is_file() and VIDEO_TMP_DIR in path.parents:
                return str(path)
        except OSError:
            return None
        return None

    def add_note(
        self,
        style_key: str,
        title: str,
        content: str,
        target_agents: Iterable[str] | None = None,
    ) -> dict[str, Any]:
        key = self.require_style_key(style_key)
        cleaned_title = str(title or "").strip()[:200] or "Catatan Manual"
        cleaned_content = str(content or "").strip()
        if not cleaned_content:
            raise ValueError("Isi catatan tidak boleh kosong.")
        now = time.time()
        with self._connect() as conn:
            cursor = conn.execute(
                """
                INSERT INTO isolated_training_notes (
                    style_key, title, content, target_agents, priority,
                    status, created_at, updated_at
                ) VALUES (?, ?, ?, ?, 10, 'queued', ?, ?)
                """,
                (key, cleaned_title, cleaned_content, self._agents_to_str(target_agents), now, now),
            )
            conn.commit()
            item_id = int(cursor.lastrowid)
        return {
            "id": item_id,
            "style_key": key,
            "item_type": "note",
            "title": cleaned_title,
            "status": "queued",
        }

    def update_note(
        self,
        style_key: str,
        note_id: int,
        *,
        title: str | None = None,
        content: str | None = None,
        target_agents: Iterable[str] | None = None,
    ) -> dict[str, Any] | None:
        key = normalize_style_key(style_key)
        if key is None:
            return None
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM isolated_training_notes WHERE style_key = ? AND id = ?",
                (key, int(note_id)),
            ).fetchone()
            if row is None:
                return None
            updates: dict[str, Any] = {
                "title": (str(title).strip()[:200] or "Catatan Manual") if title is not None else row["title"],
                "content": str(content).strip() if content is not None else row["content"],
                "status": "queued" if (content is not None or target_agents is not None) else row["status"],
                "error_message": None,
                "updated_at": time.time(),
            }
            if not updates["content"]:
                raise ValueError("Isi catatan tidak boleh kosong.")
            if target_agents is not None:
                updates["target_agents"] = self._agents_to_str(target_agents)
            assignments = ", ".join(f"{field} = ?" for field in updates)
            conn.execute(
                f"UPDATE isolated_training_notes SET {assignments} WHERE id = ?",
                (*updates.values(), int(note_id)),
            )
            conn.commit()
        return self.get_item(style_key, "note", note_id)

    def _dataset_rows(self, style_key: str) -> list[dict[str, Any]]:
        key = normalize_style_key(style_key)
        if key is None:
            return []
        items: list[dict[str, Any]] = []
        with self._connect() as conn:
            for item_type, table in (
                ("url", "isolated_training_urls"),
                ("file", "isolated_training_files"),
                ("note", "isolated_training_notes"),
            ):
                rows = conn.execute(
                    f"SELECT * FROM {table} WHERE style_key = ?", (key,)
                ).fetchall()
                for row in rows:
                    data = self._row_to_dict(row)
                    data["item_type"] = item_type
                    data.pop("extracted_text", None)
                    analysis_raw = data.pop("analysis_json", None)
                    if item_type == "file":
                        data["has_analysis"] = bool(analysis_raw)
                    if data.get("stored_path"):
                        data["tmp_clip_pending"] = True
                    data.pop("stored_path", None)
                    items.append(data)
        items.sort(key=lambda row: (float(row.get("created_at") or 0), int(row["id"])), reverse=True)
        return items

    def list_datasets(self, style_key: str) -> list[dict[str, Any]]:
        return self._dataset_rows(style_key)

    def get_item(self, style_key: str, item_type: str, item_id: int) -> dict[str, Any] | None:
        key = normalize_style_key(style_key)
        table = self._table_for_item(item_type)
        if key is None or table is None:
            return None
        with self._connect() as conn:
            row = conn.execute(
                f"SELECT * FROM {table} WHERE style_key = ? AND id = ?", (key, int(item_id))
            ).fetchone()
        if row is None:
            return None
        data = self._row_to_dict(row)
        data["item_type"] = item_type
        return data

    def get_training_items(self, style_key: str) -> list[dict[str, Any]]:
        return [
            item
            for item in self._dataset_rows(style_key)
            if item.get("status") in ("queued", "failed")
        ]

    def update_item(self, item_type: str, item_id: int, **fields: Any) -> None:
        table = self._table_for_item(item_type)
        if table is None:
            return
        allowed = {
            "status", "error_message", "director_job_id", "screenwriter_job_id",
            "director_status", "screenwriter_status", "trained_at", "title",
            "chunk_count", "extracted_text", "stored_path", "media_type",
            "duration_sec", "frame_count", "analysis_json",
        }
        updates = {key: value for key, value in fields.items() if key in allowed}
        if not updates:
            return
        updates["updated_at"] = time.time()
        assignments = ", ".join(f"{key} = ?" for key in updates)
        with self._connect() as conn:
            conn.execute(
                f"UPDATE {table} SET {assignments} WHERE id = ?",
                (*updates.values(), int(item_id)),
            )
            conn.commit()

    def delete_item(
        self, style_key: str, item_type: str, item_id: int
    ) -> dict[str, Any] | None:
        key = normalize_style_key(style_key)
        table = self._table_for_item(item_type)
        if key is None or table is None:
            return None
        with self._connect() as conn:
            row = conn.execute(
                f"SELECT * FROM {table} WHERE style_key = ? AND id = ?", (key, int(item_id))
            ).fetchone()
            if row is None:
                return None
            data = self._row_to_dict(row)
            data["item_type"] = item_type
            source_id = f"{item_type}:{item_id}"
            chunk_rows = conn.execute(
                "SELECT chunk_id, namespace, track FROM isolated_training_chunks "
                "WHERE style_key = ? AND source_id = ?",
                (key, source_id),
            ).fetchall()
            chunks = [dict(chunk) for chunk in chunk_rows]
            conn.execute(
                "DELETE FROM isolated_training_chunks WHERE style_key = ? AND source_id = ?",
                (key, source_id),
            )
            conn.execute(
                f"DELETE FROM {table} WHERE style_key = ? AND id = ?", (key, int(item_id))
            )
            conn.commit()
        if item_type == "file" and data.get("stored_path"):
            path = Path(str(data["stored_path"]))
            try:
                if path.is_file() and (DATASETS_DIR in path.parents or VIDEO_TMP_DIR in path.parents):
                    path.unlink(missing_ok=True)
            except OSError:
                pass
        data["deleted_chunks"] = chunks
        return data

    def replace_chunks(
        self, style_key: str, item_type: str, item_id: int, chunks: list[dict[str, Any]]
    ) -> int:
        key = normalize_style_key(style_key)
        if key is None:
            return 0
        source_id = f"{item_type}:{item_id}"
        now = time.time()
        with self._connect() as conn:
            conn.execute(
                "DELETE FROM isolated_training_chunks WHERE style_key = ? AND source_id = ?",
                (key, source_id),
            )
            for chunk in chunks:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO isolated_training_chunks (
                        chunk_id, style_key, namespace, track, source_type,
                        source_id, title, content_hash, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        chunk["chunk_id"],
                        key,
                        chunk["namespace"],
                        chunk["track"],
                        chunk["source_type"],
                        chunk["source_id"],
                        str(chunk.get("title") or "")[:300],
                        hashlib.sha256(chunk["content"].encode("utf-8")).hexdigest(),
                        now,
                    ),
                )
            table = self._table_for_item(item_type)
            if table:
                conn.execute(
                    f"UPDATE {table} SET chunk_count = ? WHERE style_key = ? AND id = ?",
                    (len(chunks), key, int(item_id)),
                )
            conn.commit()
        return len(chunks)

    def chunks_by_style_key(self, style_key: str, track: str | None = None) -> list[dict[str, Any]]:
        """Resolve a style_key to its namespace, then read via ``chunks_by_namespace``."""
        target = get_isolated_training_target(style_key)
        if target is None:
            return []
        return self.chunks_by_namespace(str(target["director_namespace"]), track=track)

    def chunks_by_namespace(self, namespace: str, track: str | None = None) -> list[dict[str, Any]]:
        with self._connect() as conn:
            if track:
                rows = conn.execute(
                    "SELECT * FROM isolated_training_chunks WHERE namespace = ? AND track = ?",
                    (namespace, track),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM isolated_training_chunks WHERE namespace = ?", (namespace,)
                ).fetchall()
        return [dict(row) for row in rows]

    def record_run(self, style_key: str, summary: dict[str, Any], status: str = "processing") -> int:
        key = normalize_style_key(style_key) or style_key
        with self._connect() as conn:
            cursor = conn.execute(
                """
                INSERT INTO isolated_training_runs (style_key, status, summary_json, started_at)
                VALUES (?, ?, ?, ?)
                """,
                (key, status, json.dumps(summary, ensure_ascii=False), time.time()),
            )
            conn.commit()
            return int(cursor.lastrowid)

    def finish_run(
        self,
        run_id: int,
        *,
        status: str,
        summary: dict[str, Any],
        error_message: str | None = None,
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE isolated_training_runs
                SET status = ?, summary_json = ?, error_message = ?, finished_at = ?
                WHERE id = ?
                """,
                (
                    status,
                    json.dumps(summary, ensure_ascii=False),
                    error_message,
                    time.time(),
                    int(run_id),
                ),
            )
            conn.commit()

    def counts_by_style(self) -> dict[str, int]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT style_key, COUNT(*) AS cnt FROM isolated_training_urls GROUP BY style_key"
            ).fetchall()
        return {row["style_key"]: int(row["cnt"]) for row in rows}

    def raw_json(self, style_key: str) -> str:
        return json.dumps(self.list_queue(style_key), ensure_ascii=False)
