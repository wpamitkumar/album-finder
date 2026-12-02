import hashlib
import json
import mimetypes
import shutil
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, File, HTTPException, Query, UploadFile, status
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from backend.auth import get_current_user, require_group_member
from backend.backup_worker import create_db_backup, list_backups
from backend.config import DATA_DIR, DB_PATH, MAX_UPLOAD_MB, get_group_dirs, get_storage_drives
from backend.database import db_session
from backend.face_engine import (
    invalidate_cluster_cache,
    match_or_create_cluster,
    process_photo_bytes,
    process_video_file,
    recompute_cluster_stats,
)

router = APIRouter(tags=["photos"])

IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".heic", ".heif"}
VIDEO_EXTENSIONS = {".mp4", ".mov", ".webm", ".mkv", ".m4v"}
ALLOWED_EXTENSIONS = IMAGE_EXTENSIONS | VIDEO_EXTENSIONS

_JOB_EXECUTOR = ThreadPoolExecutor(max_workers=2)


def _is_valid_media_magic(header: bytes) -> bool:
    """Verify magic bytes for JPEG, PNG, WebP, BMP, HEIC/HEIF, MP4/MOV/M4V, and WebM/MKV."""
    if len(header) < 12:
        return False
    if header.startswith(b"\xff\xd8\xff"):
        return True
    if header.startswith(b"\x89PNG\r\n\x1a\n"):
        return True
    if header[:4] == b"RIFF" and header[8:12] == b"WEBP":
        return True
    if header.startswith(b"BM"):
        return True
    if header[4:8] == b"ftyp":
        return True
    if header.startswith(b"\x1a\x45\xdf\xa3"):
        return True
    return False


class UpdatePhotoRequest(BaseModel):
    original_name: str = Field(min_length=1, max_length=160)


class ImportFolderRequest(BaseModel):
    folder_path: str = Field(min_length=1, max_length=500)


class CreateCommentRequest(BaseModel):
    body: str = Field(min_length=1, max_length=600)


def _batch_serialize_faces(conn, photo_ids: list[str]) -> dict[str, list[dict[str, Any]]]:
    """Load all detected faces for a page of photos in a single SQL query (eliminates N+1)."""
    if not photo_ids:
        return {}
    placeholders = ",".join("?" for _ in photo_ids)
    rows = conn.execute(
        f"""
        SELECT
            fd.photo_id,
            fd.id,
            fd.cluster_id,
            fc.name AS person_name,
            fd.box_x,
            fd.box_y,
            fd.box_w,
            fd.box_h,
            fd.confidence
        FROM face_detections fd
        JOIN face_clusters fc ON fc.id = fd.cluster_id
        WHERE fd.photo_id IN ({placeholders})
        ORDER BY fd.box_x ASC
        """,
        tuple(photo_ids),
    ).fetchall()
    grouped: dict[str, list[dict[str, Any]]] = {pid: [] for pid in photo_ids}
    for r in rows:
        item = dict(r)
        pid = item.pop("photo_id")
        grouped.setdefault(pid, []).append(item)
    return grouped


def _sync_photo_fts(conn, photo_id: str) -> None:
    row = conn.execute(
        """
        SELECT group_id, original_name, location_name, scene_tags, COALESCE(taken_at, created_at) AS dt
        FROM photos WHERE id = ?
        """,
        (photo_id,),
    ).fetchone()
    conn.execute("DELETE FROM photos_fts WHERE photo_id = ?", (photo_id,))
    if not row:
        return
    names = [
        r["name"]
        for r in conn.execute(
            """
            SELECT DISTINCT fc.name
            FROM face_detections fd
            JOIN face_clusters fc ON fc.id = fd.cluster_id
            WHERE fd.photo_id = ?
            """,
            (photo_id,),
        ).fetchall()
    ]
    text = " ".join(
        part for part in (row["original_name"], row["location_name"], row["scene_tags"], row["dt"], *names) if part
    )
    conn.execute(
        "INSERT INTO photos_fts (photo_id, group_id, search_text) VALUES (?, ?, ?)",
        (photo_id, row["group_id"], text),
    )


def _fts_query_expr(raw_q: str) -> str:
    tokens = ["".join(ch for ch in tok if ch.isalnum() or ch in ("_", "-")) for tok in raw_q.strip().split()]
    tokens = [t for t in tokens if t]
    if not tokens:
        return ""
    return " AND ".join(f'"{t}"*' for t in tokens)


def _ingest_single_media_file(
    group_id: str,
    user_id: str,
    storage_drive: str,
    original_name: str,
    ext: str,
    file_path: Path,
) -> tuple[bool, int]:
    """
    Stream SHA-256 deduplication within group, process image/video + faces, and save to DB.
    Returns (was_skipped_duplicate, faces_count).
    """
    h = hashlib.sha256()
    with file_path.open("rb") as f:
        while True:
            buf = f.read(1024 * 1024)
            if not buf:
                break
            h.update(buf)
    file_hash = h.hexdigest()

    with db_session() as conn:
        dup = conn.execute(
            "SELECT id FROM photos WHERE group_id = ? AND file_hash = ?",
            (group_id, file_hash),
        ).fetchone()
    if dup:
        return True, 0

    if ext in VIDEO_EXTENSIONS:
        processed = process_video_file(file_path, ext, group_id, storage_drive)
    else:
        processed = process_photo_bytes(file_path.read_bytes(), group_id, storage_drive, ext=ext)

    now = datetime.now(timezone.utc).isoformat()
    with db_session() as conn:
        conn.execute(
            """
            INSERT INTO photos (
                id, group_id, uploaded_by, original_name,
                filename, thumb_filename, preview_filename, media_type, file_hash,
                taken_at, gps_lat, gps_lon, location_name, scene_tags,
                width, height, face_count, created_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                processed.photo_id,
                group_id,
                user_id,
                original_name,
                processed.filename,
                processed.thumb_filename,
                processed.preview_filename,
                processed.media_type,
                file_hash,
                processed.taken_at,
                processed.gps_lat,
                processed.gps_lon,
                processed.location_name,
                processed.scene_tags,
                processed.width,
                processed.height,
                len(processed.faces),
                now,
            ),
        )

        for face in processed.faces:
            cluster_id, _, _ = match_or_create_cluster(
                conn=conn,
                group_id=group_id,
                embedding=face.embedding,
                face_id=face.face_id,
                now=now,
            )
            conn.execute(
                """
                INSERT INTO face_detections (
                    id, photo_id, group_id, cluster_id,
                    box_x, box_y, box_w, box_h, confidence,
                    embedding, face_filename, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    face.face_id,
                    processed.photo_id,
                    group_id,
                    cluster_id,
                    face.box_x,
                    face.box_y,
                    face.box_w,
                    face.box_h,
                    face.confidence,
                    json.dumps(face.embedding),
                    face.face_filename,
                    now,
                ),
            )
        _sync_photo_fts(conn, processed.photo_id)

    return False, len(processed.faces)


def _run_upload_job(
    job_id: str,
    group_id: str,
    user_id: str,
    storage_drive: str,
    items: list[tuple[str, str, Path]],
    cleanup_temp: bool = True,
) -> None:
    with db_session() as conn:
        conn.execute("UPDATE upload_jobs SET status = 'processing' WHERE id = ?", (job_id,))

    processed_count = 0
    skipped_count = 0
    faces_count = 0

    try:
        for original_name, ext, temp_path in items:
            try:
                skipped, n_faces = _ingest_single_media_file(
                    group_id=group_id,
                    user_id=user_id,
                    storage_drive=storage_drive,
                    original_name=original_name,
                    ext=ext,
                    file_path=temp_path,
                )
                if skipped:
                    skipped_count += 1
                else:
                    faces_count += n_faces
            except Exception:
                pass
            finally:
                if cleanup_temp:
                    try:
                        temp_path.unlink(missing_ok=True)
                    except OSError:
                        pass
            processed_count += 1
            with db_session() as conn:
                conn.execute(
                    """
                    UPDATE upload_jobs
                    SET processed_files = ?, skipped_duplicates = ?, faces_detected = ?
                    WHERE id = ?
                    """,
                    (processed_count, skipped_count, faces_count, job_id),
                )

        with db_session() as conn:
            conn.execute("UPDATE upload_jobs SET status = 'done' WHERE id = ?", (job_id,))
    except Exception as exc:
        with db_session() as conn:
            conn.execute(
                "UPDATE upload_jobs SET status = 'failed', error = ? WHERE id = ?",
                (str(exc), job_id),
            )


@router.post("/api/groups/{group_id}/photos", status_code=status.HTTP_202_ACCEPTED)
async def upload_photos(
    group_id: str,
    files: list[UploadFile] = File(...),
    current_user: dict = Depends(get_current_user),
):
    group = require_group_member(group_id, current_user["id"], min_role="contributor")
    storage_drive = group.get("storage_drive", "Default")
    if not files:
        raise HTTPException(status_code=400, detail="No files provided")

    max_bytes = MAX_UPLOAD_MB * 1024 * 1024
    temp_dir = DATA_DIR / "tmp_uploads"
    temp_dir.mkdir(parents=True, exist_ok=True)
    staged_items: list[tuple[str, str, Path]] = []

    try:
        for upload in files:
            ext = Path(upload.filename or "photo.jpg").suffix.lower()
            if ext and ext not in ALLOWED_EXTENSIONS:
                raise HTTPException(
                    status_code=400,
                    detail=f"Unsupported file type '{ext}'. Allowed: jpg, png, webp, bmp, heic, mp4, mov, webm, mkv",
                )

            temp_path = temp_dir / f"{uuid.uuid4()}{ext or '.jpg'}"
            total_read = 0
            header = b""
            with temp_path.open("wb") as out_f:
                while True:
                    chunk = await upload.read(1024 * 1024)
                    if not chunk:
                        break
                    if not header:
                        header = chunk[:16]
                        if not _is_valid_media_magic(header):
                            raise HTTPException(
                                status_code=400,
                                detail=f"File '{upload.filename}' is not a valid supported image or video format",
                            )
                    total_read += len(chunk)
                    if total_read > max_bytes:
                        raise HTTPException(
                            status_code=413,
                            detail=f"File '{upload.filename}' exceeds {MAX_UPLOAD_MB}MB limit",
                        )
                    out_f.write(chunk)
            staged_items.append((upload.filename or "photo.jpg", ext or ".jpg", temp_path))
    except Exception:
        for _, _, p in staged_items:
            try:
                p.unlink(missing_ok=True)
            except OSError:
                pass
        raise

    job_id = str(uuid.uuid4())
    now = datetime.now(timezone.utc).isoformat()
    with db_session() as conn:
        conn.execute(
            """
            INSERT INTO upload_jobs (id, group_id, user_id, status, total_files, created_at)
            VALUES (?, ?, ?, 'queued', ?, ?)
            """,
            (job_id, group_id, current_user["id"], len(staged_items), now),
        )

    _JOB_EXECUTOR.submit(
        _run_upload_job,
        job_id,
        group_id,
        current_user["id"],
        storage_drive,
        staged_items,
        True,
    )
    return {"job_id": job_id, "total_files": len(staged_items)}


@router.get("/api/groups/{group_id}/jobs/{job_id}")
def get_upload_job(
    group_id: str,
    job_id: str,
    current_user: dict = Depends(get_current_user),
):
    require_group_member(group_id, current_user["id"], min_role="viewer")
    with db_session() as conn:
        row = conn.execute(
            "SELECT * FROM upload_jobs WHERE id = ? AND group_id = ?",
            (job_id, group_id),
        ).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Job not found")
    return {"job": dict(row)}


def _run_import_job(
    job_id: str,
    group_id: str,
    user_id: str,
    storage_drive: str,
    file_paths: list[Path],
) -> None:
    with db_session() as conn:
        conn.execute("UPDATE upload_jobs SET status = 'processing' WHERE id = ?", (job_id,))

    processed_count = 0
    skipped_count = 0
    faces_count = 0

    try:
        for file_path in file_paths:
            try:
                skipped, n_faces = _ingest_single_media_file(
                    group_id=group_id,
                    user_id=user_id,
                    storage_drive=storage_drive,
                    original_name=file_path.name,
                    ext=file_path.suffix.lower(),
                    file_path=file_path,
                )
                if skipped:
                    skipped_count += 1
                else:
                    faces_count += n_faces
            except Exception:
                pass
            processed_count += 1
            with db_session() as conn:
                conn.execute(
                    """
                    UPDATE upload_jobs
                    SET processed_files = ?, skipped_duplicates = ?, faces_detected = ?
                    WHERE id = ?
                    """,
                    (processed_count, skipped_count, faces_count, job_id),
                )

        with db_session() as conn:
            conn.execute("UPDATE upload_jobs SET status = 'done' WHERE id = ?", (job_id,))
    except Exception as exc:
        with db_session() as conn:
            conn.execute(
                "UPDATE upload_jobs SET status = 'failed', error = ? WHERE id = ?",
                (str(exc), job_id),
            )


@router.post("/api/groups/{group_id}/import", status_code=status.HTTP_202_ACCEPTED)
def import_nas_folder(
    group_id: str,
    req: ImportFolderRequest,
    current_user: dict = Depends(get_current_user),
):
    """Admin-only: scan an existing folder inside a configured STORAGE_DRIVES root and import media."""
    group = require_group_member(group_id, current_user["id"], min_role="admin")
    storage_drive = group.get("storage_drive", "Default")

    target_path = Path(req.folder_path).resolve()
    allowed_roots = [p.resolve() for p in get_storage_drives().values()]
    if not any(target_path == root or root in target_path.parents for root in allowed_roots):
        raise HTTPException(
            status_code=403,
            detail="Import folder must reside inside one of the configured STORAGE_DRIVES directories",
        )
    if not target_path.exists() or not target_path.is_dir():
        raise HTTPException(status_code=404, detail="Folder not found")

    import_paths: list[Path] = []
    max_bytes = MAX_UPLOAD_MB * 1024 * 1024
    for file_path in sorted(target_path.rglob("*")):
        try:
            resolved = file_path.resolve()
        except OSError:
            continue
        if not resolved.is_file():
            continue
        if not any(root in resolved.parents for root in allowed_roots):
            continue
        if resolved.parent.name in {"uploads", "thumbs", "faces"}:
            continue
        ext = resolved.suffix.lower()
        if ext not in ALLOWED_EXTENSIONS:
            continue
        if resolved.stat().st_size > max_bytes:
            continue
        import_paths.append(resolved)

    if not import_paths:
        raise HTTPException(status_code=400, detail="No supported image or video files found in folder")

    job_id = str(uuid.uuid4())
    now = datetime.now(timezone.utc).isoformat()
    with db_session() as conn:
        conn.execute(
            """
            INSERT INTO upload_jobs (id, group_id, user_id, status, total_files, created_at)
            VALUES (?, ?, ?, 'queued', ?, ?)
            """,
            (job_id, group_id, current_user["id"], len(import_paths), now),
        )

    _JOB_EXECUTOR.submit(
        _run_import_job,
        job_id,
        group_id,
        current_user["id"],
        storage_drive,
        import_paths,
    )
    return {"job_id": job_id, "total_files": len(import_paths)}


@router.get("/api/groups/{group_id}/photos")
def list_group_photos(
    group_id: str,
    person_id: str | None = Query(default=None),
    moment: str | None = Query(default=None),
    q: str | None = Query(default=None),
    location: str | None = Query(default=None),
    limit: int = Query(default=60, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    current_user: dict = Depends(get_current_user),
):
    require_group_member(group_id, current_user["id"], min_role="viewer")

    with db_session() as conn:
        base_query = """
            SELECT DISTINCT
                p.id,
                p.group_id,
                p.uploaded_by,
                u.display_name AS uploader_name,
                p.original_name,
                p.media_type,
                p.taken_at,
                p.gps_lat,
                p.gps_lon,
                p.location_name,
                p.scene_tags,
                p.width,
                p.height,
                p.face_count,
                p.created_at,
                EXISTS(
                    SELECT 1 FROM photo_favorites pf
                    WHERE pf.photo_id = p.id AND pf.user_id = ?
                ) AS is_favorite,
                (SELECT COUNT(*) FROM photo_comments pc WHERE pc.photo_id = p.id) AS comment_count
            FROM photos p
            JOIN users u ON u.id = p.uploaded_by
        """
        params: list[Any] = [current_user["id"]]
        where_clauses = ["p.group_id = ?"]
        params.append(group_id)

        if person_id:
            base_query += " JOIN face_detections fd ON fd.photo_id = p.id "
            where_clauses.append("fd.cluster_id = ?")
            params.append(person_id)
        elif moment == "favorites":
            where_clauses.append(
                "EXISTS(SELECT 1 FROM photo_favorites pf2 WHERE pf2.photo_id = p.id AND pf2.user_id = ?)"
            )
            params.append(current_user["id"])
        elif moment == "together":
            where_clauses.append("p.face_count >= 2")
        elif moment == "solo":
            where_clauses.append("p.face_count = 1")
        elif moment == "scenery":
            where_clauses.append("p.face_count = 0")
        elif moment == "videos":
            where_clauses.append("p.media_type = 'video'")
        elif moment == "on_this_day":
            today = datetime.now(timezone.utc)
            mm_dd = f"%-{today.strftime('%m-%d')}%"
            this_year = today.strftime("%Y-")
            where_clauses.append(
                "(COALESCE(p.taken_at, p.created_at) LIKE ? AND COALESCE(p.taken_at, p.created_at) NOT LIKE ?)"
            )
            params.extend([mm_dd, f"{this_year}%"])

        if location:
            where_clauses.append("p.location_name = ?")
            params.append(location)

        if q and q.strip():
            fts_expr = _fts_query_expr(q)
            if fts_expr:
                where_clauses.append(
                    """(
                        p.id IN (SELECT photo_id FROM photos_fts WHERE group_id = ? AND photos_fts MATCH ?)
                        OR EXISTS (
                            SELECT 1
                            FROM face_detections fdq
                            JOIN face_clusters fcq ON fcq.id = fdq.cluster_id
                            WHERE fdq.photo_id = p.id AND LOWER(fcq.name) LIKE ?
                        )
                    )"""
                )
                params.extend([group_id, fts_expr, f"%{q.strip().lower()}%"])

        query = (
            f"{base_query} WHERE {' AND '.join(where_clauses)} "
            "ORDER BY COALESCE(p.taken_at, p.created_at) DESC LIMIT ? OFFSET ?"
        )
        params.extend([limit + 1, offset])
        rows = conn.execute(query, tuple(params)).fetchall()

        has_more = len(rows) > limit
        page_rows = rows[:limit]
        face_map = _batch_serialize_faces(conn, [r["id"] for r in page_rows])

        photos = []
        for r in page_rows:
            item = dict(r)
            item["is_favorite"] = bool(item["is_favorite"])
            item["faces"] = face_map.get(r["id"], [])
            photos.append(item)

    return {"photos": photos, "has_more": has_more}


@router.get("/api/groups/{group_id}/places")
def list_group_places(group_id: str, current_user: dict = Depends(get_current_user)):
    """Return grouped Places & GPS pins for photos with EXIF coordinates in this group."""
    require_group_member(group_id, current_user["id"], min_role="viewer")
    with db_session() as conn:
        places = conn.execute(
            """
            SELECT
                location_name,
                COUNT(*) AS photo_count,
                MAX(id) AS cover_photo_id,
                AVG(gps_lat) AS lat,
                AVG(gps_lon) AS lon
            FROM photos
            WHERE group_id = ? AND gps_lat IS NOT NULL AND gps_lon IS NOT NULL
            GROUP BY location_name
            ORDER BY photo_count DESC
            """,
            (group_id,),
        ).fetchall()

        pins = conn.execute(
            """
            SELECT id, original_name, location_name, gps_lat AS lat, gps_lon AS lon
            FROM photos
            WHERE group_id = ? AND gps_lat IS NOT NULL AND gps_lon IS NOT NULL
            ORDER BY COALESCE(taken_at, created_at) DESC
            LIMIT 300
            """,
            (group_id,),
        ).fetchall()

    return {
        "places": [dict(r) for r in places],
        "pins": [dict(r) for r in pins],
    }


@router.post("/api/groups/{group_id}/photos/{photo_id}/favorite")
def toggle_favorite_photo(
    group_id: str,
    photo_id: str,
    current_user: dict = Depends(get_current_user),
):
    require_group_member(group_id, current_user["id"], min_role="viewer")
    now = datetime.now(timezone.utc).isoformat()
    with db_session() as conn:
        photo = conn.execute(
            "SELECT id FROM photos WHERE id = ? AND group_id = ?",
            (photo_id, group_id),
        ).fetchone()
        if not photo:
            raise HTTPException(status_code=404, detail="Photo not found")

        existing = conn.execute(
            "SELECT 1 FROM photo_favorites WHERE photo_id = ? AND user_id = ?",
            (photo_id, current_user["id"]),
        ).fetchone()
        if existing:
            conn.execute(
                "DELETE FROM photo_favorites WHERE photo_id = ? AND user_id = ?",
                (photo_id, current_user["id"]),
            )
            return {"photo_id": photo_id, "is_favorite": False}
        conn.execute(
            "INSERT INTO photo_favorites (photo_id, user_id, created_at) VALUES (?, ?, ?)",
            (photo_id, current_user["id"], now),
        )
        return {"photo_id": photo_id, "is_favorite": True}


@router.get("/api/groups/{group_id}/photos/{photo_id}/comments")
def list_photo_comments(
    group_id: str,
    photo_id: str,
    current_user: dict = Depends(get_current_user),
):
    require_group_member(group_id, current_user["id"], min_role="viewer")
    with db_session() as conn:
        rows = conn.execute(
            """
            SELECT pc.id, pc.photo_id, pc.user_id, u.display_name, u.username, pc.body, pc.created_at
            FROM photo_comments pc
            JOIN users u ON u.id = pc.user_id
            WHERE pc.photo_id = ? AND pc.group_id = ?
            ORDER BY pc.created_at ASC
            """,
            (photo_id, group_id),
        ).fetchall()
    return {"comments": [dict(r) for r in rows]}


@router.post("/api/groups/{group_id}/photos/{photo_id}/comments", status_code=status.HTTP_201_CREATED)
def add_photo_comment(
    group_id: str,
    photo_id: str,
    req: CreateCommentRequest,
    current_user: dict = Depends(get_current_user),
):
    require_group_member(group_id, current_user["id"], min_role="viewer")
    comment_id = str(uuid.uuid4())
    now = datetime.now(timezone.utc).isoformat()
    body = req.body.strip()

    with db_session() as conn:
        photo = conn.execute(
            "SELECT id FROM photos WHERE id = ? AND group_id = ?",
            (photo_id, group_id),
        ).fetchone()
        if not photo:
            raise HTTPException(status_code=404, detail="Photo not found")
        conn.execute(
            """
            INSERT INTO photo_comments (id, photo_id, group_id, user_id, body, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (comment_id, photo_id, group_id, current_user["id"], body, now),
        )

    return {
        "comment": {
            "id": comment_id,
            "photo_id": photo_id,
            "user_id": current_user["id"],
            "display_name": current_user["display_name"],
            "username": current_user["username"],
            "body": body,
            "created_at": now,
        }
    }


@router.delete("/api/groups/{group_id}/comments/{comment_id}")
def delete_photo_comment(
    group_id: str,
    comment_id: str,
    current_user: dict = Depends(get_current_user),
):
    group = require_group_member(group_id, current_user["id"], min_role="viewer")
    with db_session() as conn:
        row = conn.execute(
            "SELECT user_id FROM photo_comments WHERE id = ? AND group_id = ?",
            (comment_id, group_id),
        ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Comment not found")
        if row["user_id"] != current_user["id"] and group["role"] != "admin":
            raise HTTPException(status_code=403, detail="Cannot delete another member's comment")
        conn.execute("DELETE FROM photo_comments WHERE id = ?", (comment_id,))
    return {"deleted": True}


@router.get("/api/groups/{group_id}/storage-health")
def get_storage_health(group_id: str, current_user: dict = Depends(get_current_user)):
    group = require_group_member(group_id, current_user["id"], min_role="admin")
    uploads_dir, thumbs_dir, faces_dir = get_group_dirs(group_id, group.get("storage_drive", "Default"))

    def _dir_size_mb(p: Path) -> float:
        total = sum(f.stat().st_size for f in p.rglob("*") if f.is_file())
        return round(total / (1024 * 1024), 2)

    drives_out = []
    for name, path in get_storage_drives().items():
        path.mkdir(parents=True, exist_ok=True)
        usage = shutil.disk_usage(path)
        drives_out.append(
            {
                "name": name,
                "free_gb": round(usage.free / (1024**3), 1),
                "total_gb": round(usage.total / (1024**3), 1),
            }
        )

    db_size_mb = round(DB_PATH.stat().st_size / (1024 * 1024), 2) if DB_PATH.exists() else 0.0
    return {
        "group_usage_mb": round(_dir_size_mb(uploads_dir) + _dir_size_mb(thumbs_dir) + _dir_size_mb(faces_dir), 2),
        "db_size_mb": db_size_mb,
        "drives": drives_out,
        "backups": list_backups(),
    }


@router.post("/api/groups/{group_id}/backup")
def trigger_manual_backup(group_id: str, current_user: dict = Depends(get_current_user)):
    require_group_member(group_id, current_user["id"], min_role="admin")
    backup = create_db_backup()
    return {"backup": backup}


@router.get("/api/groups/{group_id}/featured")
def get_featured_albums(group_id: str, current_user: dict = Depends(get_current_user)):
    """Return Google Photos / iPhone-style Featured Albums & People highlights for the group."""
    require_group_member(group_id, current_user["id"], min_role="viewer")

    with db_session() as conn:
        featured_people = conn.execute(
            """
            SELECT
                fc.id,
                fc.name,
                fc.cover_face_id,
                fc.face_count,
                COUNT(DISTINCT fd.photo_id) AS photo_count
            FROM face_clusters fc
            JOIN face_detections fd ON fd.cluster_id = fc.id
            WHERE fc.group_id = ? AND fc.is_featured = 1
            GROUP BY fc.id
            ORDER BY photo_count DESC, fc.created_at ASC
            LIMIT 12
            """,
            (group_id,),
        ).fetchall()

        together_photos = conn.execute(
            "SELECT id FROM photos WHERE group_id = ? AND face_count >= 2 ORDER BY COALESCE(taken_at, created_at) DESC",
            (group_id,),
        ).fetchall()

        solo_photos = conn.execute(
            "SELECT id FROM photos WHERE group_id = ? AND face_count = 1 ORDER BY COALESCE(taken_at, created_at) DESC",
            (group_id,),
        ).fetchall()

        video_items = conn.execute(
            "SELECT id FROM photos WHERE group_id = ? AND media_type = 'video' ORDER BY COALESCE(taken_at, created_at) DESC",
            (group_id,),
        ).fetchall()

        today = datetime.now(timezone.utc)
        mm_dd = f"%-{today.strftime('%m-%d')}%"
        this_year = f"{today.strftime('%Y-')}%"
        on_this_day = conn.execute(
            """
            SELECT id FROM photos
            WHERE group_id = ?
              AND COALESCE(taken_at, created_at) LIKE ?
              AND COALESCE(taken_at, created_at) NOT LIKE ?
            ORDER BY COALESCE(taken_at, created_at) DESC
            """,
            (group_id, mm_dd, this_year),
        ).fetchall()

        fav_photos = conn.execute(
            """
            SELECT p.id FROM photos p
            JOIN photo_favorites pf ON pf.photo_id = p.id
            WHERE p.group_id = ? AND pf.user_id = ?
            ORDER BY pf.created_at DESC
            """,
            (group_id, current_user["id"]),
        ).fetchall()

        recent_photos = conn.execute(
            "SELECT id FROM photos WHERE group_id = ? ORDER BY COALESCE(taken_at, created_at) DESC LIMIT 12",
            (group_id,),
        ).fetchall()

        moments = []
        if fav_photos:
            moments.append(
                {
                    "id": "favorites",
                    "title": "Favorites",
                    "subtitle": f"{len(fav_photos)} starred memories",
                    "count": len(fav_photos),
                    "cover_photo_id": fav_photos[0]["id"],
                    "accent": "linear-gradient(135deg, #f43f5e, #fb923c)",
                }
            )
        if on_this_day:
            moments.append(
                {
                    "id": "on_this_day",
                    "title": "On This Day",
                    "subtitle": f"{len(on_this_day)} memories from previous years",
                    "count": len(on_this_day),
                    "cover_photo_id": on_this_day[0]["id"],
                    "accent": "linear-gradient(135deg, #8b5cf6, #ec4899)",
                }
            )
        if together_photos:
            moments.append(
                {
                    "id": "together",
                    "title": "Group Moments",
                    "subtitle": f"{len(together_photos)} items with multiple people",
                    "count": len(together_photos),
                    "cover_photo_id": together_photos[0]["id"],
                    "accent": "linear-gradient(135deg, #6366f1, #ec4899)",
                }
            )
        if solo_photos:
            moments.append(
                {
                    "id": "solo",
                    "title": "Solo Portraits",
                    "subtitle": f"{len(solo_photos)} portrait shots",
                    "count": len(solo_photos),
                    "cover_photo_id": solo_photos[0]["id"],
                    "accent": "linear-gradient(135deg, #0ea5e9, #10b981)",
                }
            )
        if video_items:
            moments.append(
                {
                    "id": "videos",
                    "title": "Videos",
                    "subtitle": f"{len(video_items)} video clip(s)",
                    "count": len(video_items),
                    "cover_photo_id": video_items[0]["id"],
                    "accent": "linear-gradient(135deg, #14b8a6, #3b82f6)",
                }
            )
        if recent_photos:
            moments.append(
                {
                    "id": "recent",
                    "title": "Recent Highlights",
                    "subtitle": f"Latest {len(recent_photos)} items in group",
                    "count": len(recent_photos),
                    "cover_photo_id": recent_photos[0]["id"],
                    "accent": "linear-gradient(135deg, #f59e0b, #ef4444)",
                }
            )

    return {
        "featured_people": [dict(r) for r in featured_people],
        "moments": moments,
    }


@router.patch("/api/groups/{group_id}/photos/{photo_id}")
def update_photo(
    group_id: str,
    photo_id: str,
    req: UpdatePhotoRequest,
    current_user: dict = Depends(get_current_user),
):
    group = require_group_member(group_id, current_user["id"], min_role="contributor")
    with db_session() as conn:
        photo = conn.execute(
            "SELECT id, uploaded_by FROM photos WHERE id = ? AND group_id = ?",
            (photo_id, group_id),
        ).fetchone()
        if not photo:
            raise HTTPException(status_code=404, detail="Photo not found")
        if photo["uploaded_by"] != current_user["id"] and group["role"] != "admin":
            raise HTTPException(
                status_code=403,
                detail="Contributors can only edit photos they uploaded",
            )
        new_name = req.original_name.strip()
        conn.execute(
            "UPDATE photos SET original_name = ? WHERE id = ?",
            (new_name, photo_id),
        )
        _sync_photo_fts(conn, photo_id)
    return {"id": photo_id, "original_name": new_name}


@router.delete("/api/groups/{group_id}/photos/{photo_id}")
def delete_photo(
    group_id: str,
    photo_id: str,
    current_user: dict = Depends(get_current_user),
):
    group = require_group_member(group_id, current_user["id"], min_role="contributor")

    with db_session() as conn:
        photo = conn.execute(
            "SELECT * FROM photos WHERE id = ? AND group_id = ?",
            (photo_id, group_id),
        ).fetchone()
        if not photo:
            raise HTTPException(status_code=404, detail="Photo not found")

        if photo["uploaded_by"] != current_user["id"] and group["role"] != "admin":
            raise HTTPException(
                status_code=403,
                detail="Only the uploader or a group admin can delete this photo",
            )

        faces = conn.execute(
            "SELECT id, cluster_id, face_filename FROM face_detections WHERE photo_id = ?",
            (photo_id,),
        ).fetchall()
        affected_clusters = {f["cluster_id"] for f in faces}

        conn.execute("DELETE FROM photos WHERE id = ?", (photo_id,))
        conn.execute("DELETE FROM photos_fts WHERE photo_id = ?", (photo_id,))

        for cid in affected_clusters:
            recompute_cluster_stats(conn, cid)
    if affected_clusters:
        invalidate_cluster_cache(group_id)

    uploads_dir, thumbs_dir, faces_dir = get_group_dirs(group_id, group.get("storage_drive", "Default"))
    to_remove = [
        uploads_dir / photo["filename"],
        thumbs_dir / photo["thumb_filename"],
        *[faces_dir / f["face_filename"] for f in faces],
    ]
    if photo["preview_filename"]:
        to_remove.append(thumbs_dir / photo["preview_filename"])
    for path in to_remove:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass

    return {"deleted": True, "photo_id": photo_id}


CACHE_HEADERS = {"Cache-Control": "private, max-age=604800, immutable"}


@router.get("/api/media/photos/{photo_id}")
def serve_optimized_preview(photo_id: str, current_user: dict = Depends(get_current_user)):
    """Serve fast optimized preview for viewing images (or stream video)."""
    with db_session() as conn:
        row = conn.execute(
            "SELECT group_id, filename, preview_filename, media_type FROM photos WHERE id = ?",
            (photo_id,),
        ).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Photo not found")
    group = require_group_member(row["group_id"], current_user["id"], min_role="viewer")
    uploads_dir, thumbs_dir, _ = get_group_dirs(row["group_id"], group.get("storage_drive", "Default"))

    if row["media_type"] == "image" and row["preview_filename"]:
        preview_path = thumbs_dir / row["preview_filename"]
        if preview_path.exists():
            return FileResponse(preview_path, media_type="image/jpeg", headers=CACHE_HEADERS)

    path = uploads_dir / row["filename"]
    if not path.exists():
        raise HTTPException(status_code=404, detail="Photo file missing")
    mime_type, _ = mimetypes.guess_type(str(path))
    return FileResponse(path, media_type=mime_type or "application/octet-stream", headers=CACHE_HEADERS)


@router.get("/api/media/download/{photo_id}")
def download_original_media(photo_id: str, current_user: dict = Depends(get_current_user)):
    """Download the untouched original file with 100% original clarity."""
    with db_session() as conn:
        row = conn.execute(
            "SELECT group_id, filename, original_name FROM photos WHERE id = ?",
            (photo_id,),
        ).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Media not found")
    group = require_group_member(row["group_id"], current_user["id"], min_role="viewer")
    uploads_dir, _, _ = get_group_dirs(row["group_id"], group.get("storage_drive", "Default"))
    path = uploads_dir / row["filename"]
    if not path.exists():
        raise HTTPException(status_code=404, detail="Original file missing")
    mime_type, _ = mimetypes.guess_type(str(path))
    safe_download_name = Path(row["original_name"] or row["filename"]).name.replace('"', "").replace("\r", "").replace("\n", "")
    return FileResponse(
        path,
        media_type=mime_type or "application/octet-stream",
        filename=safe_download_name or row["filename"],
    )


@router.get("/api/media/thumbs/{photo_id}")
def serve_photo_thumb(photo_id: str, current_user: dict = Depends(get_current_user)):
    with db_session() as conn:
        row = conn.execute("SELECT group_id, thumb_filename FROM photos WHERE id = ?", (photo_id,)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Thumbnail not found")
    group = require_group_member(row["group_id"], current_user["id"], min_role="viewer")
    _, thumbs_dir, _ = get_group_dirs(row["group_id"], group.get("storage_drive", "Default"))
    path = thumbs_dir / row["thumb_filename"]
    if not path.exists():
        raise HTTPException(status_code=404, detail="Thumbnail file missing")
    return FileResponse(path, media_type="image/jpeg", headers=CACHE_HEADERS)


@router.get("/api/media/faces/{face_id}")
def serve_face_avatar(face_id: str, current_user: dict = Depends(get_current_user)):
    with db_session() as conn:
        row = conn.execute(
            "SELECT group_id, face_filename FROM face_detections WHERE id = ?",
            (face_id,),
        ).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Face crop not found")
    group = require_group_member(row["group_id"], current_user["id"], min_role="viewer")
    _, _, faces_dir = get_group_dirs(row["group_id"], group.get("storage_drive", "Default"))
    path = faces_dir / row["face_filename"]
    if not path.exists():
        raise HTTPException(status_code=404, detail="Face file missing")
    return FileResponse(path, media_type="image/jpeg", headers=CACHE_HEADERS)
