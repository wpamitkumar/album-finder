import os
import sqlite3
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from backend.config import DATA_DIR, DB_PATH

BACKUPS_DIR = DATA_DIR / "backups"
BACKUP_INTERVAL_HOURS = int(os.getenv("BACKUP_INTERVAL_HOURS", "24"))
MAX_BACKUPS = int(os.getenv("MAX_BACKUPS", "7"))


def create_db_backup() -> dict[str, str | float]:
    """Perform an online SQLite backup of album.db and prune old backups."""
    BACKUPS_DIR.mkdir(parents=True, exist_ok=True)
    ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    dest = BACKUPS_DIR / f"album_{ts}.db"

    src_conn = sqlite3.connect(str(DB_PATH))
    dst_conn = sqlite3.connect(str(dest))
    try:
        src_conn.backup(dst_conn)
    finally:
        dst_conn.close()
        src_conn.close()

    # Keep only the most recent MAX_BACKUPS files
    backups = sorted(BACKUPS_DIR.glob("album_*.db"), key=lambda p: p.stat().st_mtime, reverse=True)
    for old in backups[MAX_BACKUPS:]:
        try:
            old.unlink(missing_ok=True)
        except OSError:
            pass

    return {
        "filename": dest.name,
        "size_mb": round(dest.stat().st_size / (1024 * 1024), 2),
        "created_at": datetime.now(timezone.utc).isoformat(),
    }


def list_backups() -> list[dict[str, str | float]]:
    if not BACKUPS_DIR.exists():
        return []
    out = []
    for p in sorted(BACKUPS_DIR.glob("album_*.db"), key=lambda f: f.stat().st_mtime, reverse=True):
        st = p.stat()
        out.append(
            {
                "filename": p.name,
                "size_mb": round(st.st_size / (1024 * 1024), 2),
                "created_at": datetime.fromtimestamp(st.st_mtime, tz=timezone.utc).isoformat(),
            }
        )
    return out


def start_backup_scheduler() -> None:
    if BACKUP_INTERVAL_HOURS <= 0:
        return

    def _loop() -> None:
        while True:
            time.sleep(BACKUP_INTERVAL_HOURS * 3600)
            try:
                if DB_PATH.exists():
                    create_db_backup()
            except Exception:
                pass

    t = threading.Thread(target=_loop, daemon=True, name="db-backup-worker")
    t.start()
