import sqlite3
from contextlib import contextmanager
from typing import Iterator

from backend.config import DB_PATH, ensure_directories


def get_connection() -> sqlite3.Connection:
    conn = sqlite3.connect(str(DB_PATH), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    return conn


@contextmanager
def db_session() -> Iterator[sqlite3.Connection]:
    conn = get_connection()
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db() -> None:
    ensure_directories()
    with db_session() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
                id TEXT PRIMARY KEY,
                username TEXT NOT NULL UNIQUE,
                display_name TEXT NOT NULL,
                password_hash TEXT NOT NULL,
                token_version INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS groups (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                description TEXT NOT NULL DEFAULT '',
                invite_code TEXT NOT NULL UNIQUE,
                storage_drive TEXT NOT NULL DEFAULT 'Default',
                created_by TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS group_members (
                group_id TEXT NOT NULL REFERENCES groups(id) ON DELETE CASCADE,
                user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                role TEXT NOT NULL DEFAULT 'contributor',
                joined_at TEXT NOT NULL,
                PRIMARY KEY (group_id, user_id)
            );

            CREATE TABLE IF NOT EXISTS photos (
                id TEXT PRIMARY KEY,
                group_id TEXT NOT NULL REFERENCES groups(id) ON DELETE CASCADE,
                uploaded_by TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                original_name TEXT NOT NULL,
                filename TEXT NOT NULL,
                thumb_filename TEXT NOT NULL,
                media_type TEXT NOT NULL DEFAULT 'image',
                file_hash TEXT NOT NULL DEFAULT '',
                taken_at TEXT,
                gps_lat REAL,
                gps_lon REAL,
                location_name TEXT NOT NULL DEFAULT '',
                scene_tags TEXT NOT NULL DEFAULT '',
                width INTEGER NOT NULL,
                height INTEGER NOT NULL,
                face_count INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_photos_group_created
                ON photos(group_id, created_at DESC);
            CREATE INDEX IF NOT EXISTS idx_photos_group_hash
                ON photos(group_id, file_hash);
            CREATE INDEX IF NOT EXISTS idx_photos_group_location
                ON photos(group_id, location_name);
            CREATE INDEX IF NOT EXISTS idx_photos_group_faces
                ON photos(group_id, face_count);

            CREATE VIRTUAL TABLE IF NOT EXISTS photos_fts USING fts5(
                photo_id UNINDEXED,
                group_id UNINDEXED,
                search_text
            );

            CREATE TABLE IF NOT EXISTS face_clusters (
                id TEXT PRIMARY KEY,
                group_id TEXT NOT NULL REFERENCES groups(id) ON DELETE CASCADE,
                name TEXT NOT NULL,
                cover_face_id TEXT,
                mean_embedding TEXT NOT NULL,
                face_count INTEGER NOT NULL DEFAULT 1,
                is_featured INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_clusters_group
                ON face_clusters(group_id, face_count DESC);

            CREATE TABLE IF NOT EXISTS face_detections (
                id TEXT PRIMARY KEY,
                photo_id TEXT NOT NULL REFERENCES photos(id) ON DELETE CASCADE,
                group_id TEXT NOT NULL REFERENCES groups(id) ON DELETE CASCADE,
                cluster_id TEXT NOT NULL REFERENCES face_clusters(id) ON DELETE CASCADE,
                box_x REAL NOT NULL,
                box_y REAL NOT NULL,
                box_w REAL NOT NULL,
                box_h REAL NOT NULL,
                confidence REAL NOT NULL,
                embedding TEXT NOT NULL,
                face_filename TEXT NOT NULL,
                created_at TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_faces_photo ON face_detections(photo_id);
            CREATE INDEX IF NOT EXISTS idx_faces_cluster ON face_detections(cluster_id);
            CREATE INDEX IF NOT EXISTS idx_faces_group ON face_detections(group_id);

            CREATE TABLE IF NOT EXISTS group_invites (
                id TEXT PRIMARY KEY,
                group_id TEXT NOT NULL REFERENCES groups(id) ON DELETE CASCADE,
                code TEXT NOT NULL UNIQUE,
                role TEXT NOT NULL DEFAULT 'contributor',
                invited_label TEXT NOT NULL DEFAULT '',
                created_by TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                used_by TEXT REFERENCES users(id) ON DELETE SET NULL,
                used_at TEXT,
                expires_at TEXT,
                created_at TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_invites_group ON group_invites(group_id, created_at DESC);

            CREATE TABLE IF NOT EXISTS upload_jobs (
                id TEXT PRIMARY KEY,
                group_id TEXT NOT NULL REFERENCES groups(id) ON DELETE CASCADE,
                user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                status TEXT NOT NULL DEFAULT 'queued',
                total_files INTEGER NOT NULL DEFAULT 0,
                processed_files INTEGER NOT NULL DEFAULT 0,
                skipped_duplicates INTEGER NOT NULL DEFAULT 0,
                faces_detected INTEGER NOT NULL DEFAULT 0,
                error TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS photo_favorites (
                photo_id TEXT NOT NULL REFERENCES photos(id) ON DELETE CASCADE,
                user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                created_at TEXT NOT NULL,
                PRIMARY KEY (photo_id, user_id)
            );

            CREATE TABLE IF NOT EXISTS photo_comments (
                id TEXT PRIMARY KEY,
                photo_id TEXT NOT NULL REFERENCES photos(id) ON DELETE CASCADE,
                group_id TEXT NOT NULL REFERENCES groups(id) ON DELETE CASCADE,
                user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                body TEXT NOT NULL,
                created_at TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_comments_photo ON photo_comments(photo_id, created_at ASC);
            """
        )
        # Normalize legacy role names if migrating from earlier schema
        conn.execute("UPDATE group_members SET role = 'admin' WHERE role = 'owner'")
        conn.execute("UPDATE group_members SET role = 'contributor' WHERE role = 'member'")
        user_cols = {r["name"] for r in conn.execute("PRAGMA table_info(users)").fetchall()}
        if "token_version" not in user_cols:
            conn.execute("ALTER TABLE users ADD COLUMN token_version INTEGER NOT NULL DEFAULT 1")

        group_cols = {r["name"] for r in conn.execute("PRAGMA table_info(groups)").fetchall()}
        if "storage_drive" not in group_cols:
            conn.execute("ALTER TABLE groups ADD COLUMN storage_drive TEXT NOT NULL DEFAULT 'Default'")

        photo_cols = {r["name"] for r in conn.execute("PRAGMA table_info(photos)").fetchall()}
        for col_name, col_def in (
            ("media_type", "TEXT NOT NULL DEFAULT 'image'"),
            ("file_hash", "TEXT NOT NULL DEFAULT ''"),
            ("taken_at", "TEXT"),
            ("gps_lat", "REAL"),
            ("gps_lon", "REAL"),
            ("location_name", "TEXT NOT NULL DEFAULT ''"),
            ("scene_tags", "TEXT NOT NULL DEFAULT ''"),
            ("preview_filename", "TEXT NOT NULL DEFAULT ''"),
        ):
            if col_name not in photo_cols:
                conn.execute(f"ALTER TABLE photos ADD COLUMN {col_name} {col_def}")

        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_photos_group_taken ON photos(group_id, COALESCE(taken_at, created_at) DESC)"
        )
