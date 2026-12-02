import json
import uuid
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field

from backend.auth import get_current_user, require_group_member
from backend.database import db_session
from backend.face_engine import invalidate_cluster_cache, recompute_cluster_stats, rescan_group_clusters
from backend.routes.photo_routes import _sync_photo_fts

router = APIRouter(prefix="/api/groups/{group_id}", tags=["people"])


class UpdatePersonRequest(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=60)
    is_featured: bool | None = None


class MergePeopleRequest(BaseModel):
    source_cluster_id: str
    target_cluster_id: str


class RescanFacesRequest(BaseModel):
    threshold: float | None = Field(default=None, ge=0.20, le=0.85)


class ReassignFaceRequest(BaseModel):
    target_cluster_id: str | None = None
    new_person_name: str | None = Field(default=None, min_length=1, max_length=60)


@router.get("/people")
def list_people(group_id: str, current_user: dict = Depends(get_current_user)):
    require_group_member(group_id, current_user["id"], min_role="viewer")
    with db_session() as conn:
        rows = conn.execute(
            """
            SELECT
                fc.id,
                fc.name,
                fc.cover_face_id,
                fc.face_count,
                fc.is_featured,
                fc.created_at,
                COUNT(DISTINCT fd.photo_id) AS photo_count
            FROM face_clusters fc
            LEFT JOIN face_detections fd ON fd.cluster_id = fc.id
            WHERE fc.group_id = ?
            GROUP BY fc.id
            ORDER BY photo_count DESC, fc.created_at ASC
            """,
            (group_id,),
        ).fetchall()
    return {"people": [dict(r) for r in rows]}


@router.patch("/people/{cluster_id}")
def update_person(
    group_id: str,
    cluster_id: str,
    req: UpdatePersonRequest,
    current_user: dict = Depends(get_current_user),
):
    require_group_member(group_id, current_user["id"], min_role="admin")
    with db_session() as conn:
        row = conn.execute(
            "SELECT * FROM face_clusters WHERE id = ? AND group_id = ?",
            (cluster_id, group_id),
        ).fetchone()
        if not row:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Person not found")

        new_name = req.name.strip() if req.name is not None else row["name"]
        new_featured = int(req.is_featured) if req.is_featured is not None else row["is_featured"]

        conn.execute(
            "UPDATE face_clusters SET name = ?, is_featured = ? WHERE id = ?",
            (new_name, new_featured, cluster_id),
        )
        affected_photos = conn.execute(
            "SELECT DISTINCT photo_id FROM face_detections WHERE cluster_id = ?",
            (cluster_id,),
        ).fetchall()
        for r in affected_photos:
            _sync_photo_fts(conn, r["photo_id"])
    invalidate_cluster_cache(group_id)

    return {"id": cluster_id, "name": new_name, "is_featured": bool(new_featured)}


@router.post("/people/merge")
def merge_people(
    group_id: str,
    req: MergePeopleRequest,
    current_user: dict = Depends(get_current_user),
):
    require_group_member(group_id, current_user["id"], min_role="admin")
    if req.source_cluster_id == req.target_cluster_id:
        raise HTTPException(status_code=400, detail="Source and target person must be different")

    with db_session() as conn:
        src = conn.execute(
            "SELECT id FROM face_clusters WHERE id = ? AND group_id = ?",
            (req.source_cluster_id, group_id),
        ).fetchone()
        dst = conn.execute(
            "SELECT id, name FROM face_clusters WHERE id = ? AND group_id = ?",
            (req.target_cluster_id, group_id),
        ).fetchone()
        if not src or not dst:
            raise HTTPException(status_code=404, detail="Person cluster not found in this group")

        conn.execute(
            "UPDATE face_detections SET cluster_id = ? WHERE cluster_id = ? AND group_id = ?",
            (req.target_cluster_id, req.source_cluster_id, group_id),
        )
        conn.execute("DELETE FROM face_clusters WHERE id = ?", (req.source_cluster_id,))
        recompute_cluster_stats(conn, req.target_cluster_id)
        affected_photos = conn.execute(
            "SELECT DISTINCT photo_id FROM face_detections WHERE cluster_id = ?",
            (req.target_cluster_id,),
        ).fetchall()
        for r in affected_photos:
            _sync_photo_fts(conn, r["photo_id"])
    invalidate_cluster_cache(group_id)

    return {"merged_into": req.target_cluster_id, "name": dst["name"]}


@router.post("/people/rescan")
def rescan_people(
    group_id: str,
    req: RescanFacesRequest | None = None,
    current_user: dict = Depends(get_current_user),
):
    require_group_member(group_id, current_user["id"], min_role="admin")
    now = datetime.now(timezone.utc).isoformat()
    threshold = req.threshold if req else None
    with db_session() as conn:
        cluster_count = rescan_group_clusters(conn, group_id, now, threshold=threshold)
        group_photos = conn.execute(
            "SELECT id FROM photos WHERE group_id = ?",
            (group_id,),
        ).fetchall()
        for r in group_photos:
            _sync_photo_fts(conn, r["id"])
    invalidate_cluster_cache(group_id)
    return {"rescanned": True, "people_count": cluster_count}


@router.patch("/faces/{face_id}")
def reassign_face(
    group_id: str,
    face_id: str,
    req: ReassignFaceRequest,
    current_user: dict = Depends(get_current_user),
):
    group = require_group_member(group_id, current_user["id"], min_role="contributor")
    now = datetime.now(timezone.utc).isoformat()

    with db_session() as conn:
        face = conn.execute(
            """
            SELECT fd.id, fd.cluster_id, fd.embedding, p.uploaded_by
            FROM face_detections fd
            JOIN photos p ON p.id = fd.photo_id
            WHERE fd.id = ? AND fd.group_id = ?
            """,
            (face_id, group_id),
        ).fetchone()
        if not face:
            raise HTTPException(status_code=404, detail="Face not found in this group")
        if face["uploaded_by"] != current_user["id"] and group["role"] != "admin":
            raise HTTPException(
                status_code=403,
                detail="Contributors can only edit faces on photos they uploaded",
            )

        old_cluster_id = face["cluster_id"]

        if req.target_cluster_id:
            target = conn.execute(
                "SELECT id, name FROM face_clusters WHERE id = ? AND group_id = ?",
                (req.target_cluster_id, group_id),
            ).fetchone()
            if not target:
                raise HTTPException(status_code=404, detail="Target person not found in this group")
            new_cluster_id = target["id"]
            new_name = target["name"]
        else:
            new_cluster_id = str(uuid.uuid4())
            count = conn.execute(
                "SELECT COUNT(*) AS cnt FROM face_clusters WHERE group_id = ?",
                (group_id,),
            ).fetchone()["cnt"]
            new_name = (req.new_person_name or f"Person {count + 1}").strip()
            conn.execute(
                """
                INSERT INTO face_clusters (id, group_id, name, cover_face_id, mean_embedding, face_count, is_featured, created_at)
                VALUES (?, ?, ?, ?, ?, 1, 1, ?)
                """,
                (new_cluster_id, group_id, new_name, face_id, face["embedding"], now),
            )

        conn.execute(
            "UPDATE face_detections SET cluster_id = ? WHERE id = ?",
            (new_cluster_id, face_id),
        )
        if old_cluster_id != new_cluster_id:
            recompute_cluster_stats(conn, old_cluster_id)
            recompute_cluster_stats(conn, new_cluster_id)
        face_photo = conn.execute("SELECT photo_id FROM face_detections WHERE id = ?", (face_id,)).fetchone()
        if face_photo:
            _sync_photo_fts(conn, face_photo["photo_id"])
    invalidate_cluster_cache(group_id)

    return {"face_id": face_id, "cluster_id": new_cluster_id, "person_name": new_name}
