import secrets
import shutil
import uuid
from datetime import datetime, timedelta, timezone
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, Field

from backend.auth import get_current_user, require_group_member
from backend.config import delete_group_dir, get_group_dirs, get_storage_drives
from backend.database import db_session
from backend.rate_limit import check_rate_limit

router = APIRouter(prefix="/api/groups", tags=["groups"])

RoleType = Literal["admin", "contributor", "viewer"]


class CreateGroupRequest(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    description: str = Field(default="", max_length=240)
    storage_drive: str = Field(default="Default", max_length=64)


class UpdateGroupRequest(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=80)
    description: str | None = Field(default=None, max_length=240)


class JoinGroupRequest(BaseModel):
    invite_code: str = Field(min_length=4, max_length=24)


class AddMemberRequest(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    role: RoleType = "contributor"


class UpdateMemberRoleRequest(BaseModel):
    role: RoleType


class CreateInviteRequest(BaseModel):
    role: RoleType = "contributor"
    invited_label: str = Field(default="", max_length=60)
    expires_hours: int = Field(default=168, ge=1, le=8760)


@router.get("/drives")
def list_available_drives(current_user: dict = Depends(get_current_user)):
    drives_out = []
    for name, path in get_storage_drives().items():
        path.mkdir(parents=True, exist_ok=True)
        usage = shutil.disk_usage(path)
        drives_out.append(
            {
                "name": name,
                "path": str(path),
                "total_gb": round(usage.total / (1024**3), 1),
                "free_gb": round(usage.free / (1024**3), 1),
            }
        )
    return {"drives": drives_out}


@router.get("")
def list_my_groups(current_user: dict = Depends(get_current_user)):
    with db_session() as conn:
        rows = conn.execute(
            """
            SELECT
                g.id,
                g.name,
                g.description,
                CASE WHEN gm.role = 'admin' THEN g.invite_code ELSE '' END AS invite_code,
                g.storage_drive,
                g.created_by,
                g.created_at,
                gm.role,
                (SELECT COUNT(*) FROM group_members m WHERE m.group_id = g.id) AS member_count,
                (SELECT COUNT(*) FROM photos p WHERE p.group_id = g.id) AS photo_count,
                (SELECT COUNT(*) FROM face_clusters fc WHERE fc.group_id = g.id) AS people_count
            FROM groups g
            JOIN group_members gm ON gm.group_id = g.id
            WHERE gm.user_id = ?
            ORDER BY g.created_at DESC
            """,
            (current_user["id"],),
        ).fetchall()
    return {"groups": [dict(r) for r in rows]}


@router.post("", status_code=status.HTTP_201_CREATED)
def create_group(req: CreateGroupRequest, current_user: dict = Depends(get_current_user)):
    drives = get_storage_drives()
    drive_name = req.storage_drive.strip() or "Default"
    if drive_name not in drives:
        raise HTTPException(
            status_code=400,
            detail=f"Unknown storage drive '{drive_name}'. Available: {', '.join(drives.keys())}",
        )

    group_id = str(uuid.uuid4())
    invite_code = f"GRP-{secrets.token_hex(5).upper()}"
    now = datetime.now(timezone.utc).isoformat()

    with db_session() as conn:
        conn.execute(
            """
            INSERT INTO groups (id, name, description, invite_code, storage_drive, created_by, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (group_id, req.name.strip(), req.description.strip(), invite_code, drive_name, current_user["id"], now),
        )
        conn.execute(
            """
            INSERT INTO group_members (group_id, user_id, role, joined_at)
            VALUES (?, ?, 'admin', ?)
            """,
            (group_id, current_user["id"], now),
        )

    get_group_dirs(group_id, drive_name)
    return {
        "group": {
            "id": group_id,
            "name": req.name.strip(),
            "description": req.description.strip(),
            "invite_code": invite_code,
            "storage_drive": drive_name,
            "created_by": current_user["id"],
            "created_at": now,
            "role": "admin",
            "member_count": 1,
            "photo_count": 0,
            "people_count": 0,
        }
    }


@router.patch("/{group_id}")
def update_group(
    group_id: str,
    req: UpdateGroupRequest,
    current_user: dict = Depends(get_current_user),
):
    group = require_group_member(group_id, current_user["id"], min_role="admin")
    new_name = req.name.strip() if req.name is not None else group["name"]
    new_desc = req.description.strip() if req.description is not None else group["description"]

    with db_session() as conn:
        conn.execute(
            "UPDATE groups SET name = ?, description = ? WHERE id = ?",
            (new_name, new_desc, group_id),
        )
    return {"id": group_id, "name": new_name, "description": new_desc}


@router.delete("/{group_id}")
def delete_group(group_id: str, current_user: dict = Depends(get_current_user)):
    group = require_group_member(group_id, current_user["id"], min_role="admin")
    with db_session() as conn:
        conn.execute("DELETE FROM groups WHERE id = ?", (group_id,))
    delete_group_dir(group_id, group.get("storage_drive"))
    return {"deleted": True, "group_id": group_id}


@router.post("/join")
def join_group(req: JoinGroupRequest, request: Request, current_user: dict = Depends(get_current_user)):
    check_rate_limit(request, "join_group", max_requests=10, window_seconds=60)
    code = req.invite_code.strip().upper()
    now_dt = datetime.now(timezone.utc)
    now = now_dt.isoformat()

    with db_session() as conn:
        # 1. Check per-user single-use invite codes first
        user_invite = conn.execute(
            """
            SELECT gi.*, g.name AS group_name
            FROM group_invites gi
            JOIN groups g ON g.id = gi.group_id
            WHERE gi.code = ?
            """,
            (code,),
        ).fetchone()

        if user_invite:
            if user_invite["used_by"] is not None:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="This invite code has already been used",
                )
            if user_invite["expires_at"]:
                exp_dt = datetime.fromisoformat(user_invite["expires_at"])
                if exp_dt < now_dt:
                    raise HTTPException(
                        status_code=status.HTTP_410_GONE,
                        detail="This invite code has expired",
                    )
            existing = conn.execute(
                "SELECT 1 FROM group_members WHERE group_id = ? AND user_id = ?",
                (user_invite["group_id"], current_user["id"]),
            ).fetchone()
            if existing:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="You are already a member of this group",
                )

            conn.execute(
                """
                INSERT INTO group_members (group_id, user_id, role, joined_at)
                VALUES (?, ?, ?, ?)
                """,
                (user_invite["group_id"], current_user["id"], user_invite["role"], now),
            )
            conn.execute(
                "UPDATE group_invites SET used_by = ?, used_at = ? WHERE id = ?",
                (current_user["id"], now, user_invite["id"]),
            )
            return {
                "group_id": user_invite["group_id"],
                "name": user_invite["group_name"],
                "role": user_invite["role"],
                "joined": True,
            }

        # 2. Fallback to shared group invite code
        group = conn.execute(
            "SELECT * FROM groups WHERE invite_code = ?",
            (code,),
        ).fetchone()
        if not group:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="No group or invite found with that code",
            )

        existing = conn.execute(
            "SELECT 1 FROM group_members WHERE group_id = ? AND user_id = ?",
            (group["id"], current_user["id"]),
        ).fetchone()
        if not existing:
            conn.execute(
                """
                INSERT INTO group_members (group_id, user_id, role, joined_at)
                VALUES (?, ?, 'contributor', ?)
                """,
                (group["id"], current_user["id"], now),
            )

    return {"group_id": group["id"], "name": group["name"], "role": "contributor", "joined": not bool(existing)}


@router.get("/{group_id}/members")
def list_group_members(group_id: str, current_user: dict = Depends(get_current_user)):
    require_group_member(group_id, current_user["id"], min_role="viewer")
    with db_session() as conn:
        rows = conn.execute(
            """
            SELECT u.id, u.username, u.display_name, gm.role, gm.joined_at
            FROM group_members gm
            JOIN users u ON u.id = gm.user_id
            WHERE gm.group_id = ?
            ORDER BY
                CASE gm.role WHEN 'admin' THEN 1 WHEN 'contributor' THEN 2 ELSE 3 END,
                gm.joined_at ASC
            """,
            (group_id,),
        ).fetchall()
    return {"members": [dict(r) for r in rows]}


@router.post("/{group_id}/members", status_code=status.HTTP_201_CREATED)
def add_group_member(
    group_id: str,
    req: AddMemberRequest,
    current_user: dict = Depends(get_current_user),
):
    require_group_member(group_id, current_user["id"], min_role="admin")
    username_clean = req.username.strip().lstrip("@").lower()
    now = datetime.now(timezone.utc).isoformat()

    with db_session() as conn:
        target = conn.execute(
            "SELECT id, username, display_name FROM users WHERE username = ?",
            (username_clean,),
        ).fetchone()
        if not target:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"User '@{username_clean}' not found",
            )

        existing = conn.execute(
            "SELECT role FROM group_members WHERE group_id = ? AND user_id = ?",
            (group_id, target["id"]),
        ).fetchone()
        if existing:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"@{username_clean} is already in this group",
            )

        conn.execute(
            """
            INSERT INTO group_members (group_id, user_id, role, joined_at)
            VALUES (?, ?, ?, ?)
            """,
            (group_id, target["id"], req.role, now),
        )

    return {
        "member": {
            "id": target["id"],
            "username": target["username"],
            "display_name": target["display_name"],
            "role": req.role,
            "joined_at": now,
        }
    }


@router.patch("/{group_id}/members/{user_id}")
def update_member_role(
    group_id: str,
    user_id: str,
    req: UpdateMemberRoleRequest,
    current_user: dict = Depends(get_current_user),
):
    require_group_member(group_id, current_user["id"], min_role="admin")

    with db_session() as conn:
        member = conn.execute(
            "SELECT role FROM group_members WHERE group_id = ? AND user_id = ?",
            (group_id, user_id),
        ).fetchone()
        if not member:
            raise HTTPException(status_code=404, detail="Member not found in this group")

        if member["role"] == "admin" and req.role != "admin":
            admin_count = conn.execute(
                "SELECT COUNT(*) AS cnt FROM group_members WHERE group_id = ? AND role = 'admin'",
                (group_id,),
            ).fetchone()["cnt"]
            if admin_count <= 1:
                raise HTTPException(
                    status_code=400,
                    detail="Cannot demote the last admin of the group",
                )

        conn.execute(
            "UPDATE group_members SET role = ? WHERE group_id = ? AND user_id = ?",
            (req.role, group_id, user_id),
        )

    return {"user_id": user_id, "role": req.role}


@router.delete("/{group_id}/members/{user_id}")
def remove_group_member(
    group_id: str,
    user_id: str,
    current_user: dict = Depends(get_current_user),
):
    is_self = user_id == current_user["id"]
    require_group_member(group_id, current_user["id"], min_role="viewer" if is_self else "admin")

    with db_session() as conn:
        member = conn.execute(
            "SELECT role FROM group_members WHERE group_id = ? AND user_id = ?",
            (group_id, user_id),
        ).fetchone()
        if not member:
            raise HTTPException(status_code=404, detail="Member not found in this group")

        if member["role"] == "admin":
            admin_count = conn.execute(
                "SELECT COUNT(*) AS cnt FROM group_members WHERE group_id = ? AND role = 'admin'",
                (group_id,),
            ).fetchone()["cnt"]
            if admin_count <= 1:
                raise HTTPException(
                    status_code=400,
                    detail="Cannot remove the last admin. Promote another admin or delete the group.",
                )

        conn.execute(
            "DELETE FROM group_members WHERE group_id = ? AND user_id = ?",
            (group_id, user_id),
        )

    return {"removed": True, "user_id": user_id}


@router.get("/{group_id}/invites")
def list_group_invites(group_id: str, current_user: dict = Depends(get_current_user)):
    require_group_member(group_id, current_user["id"], min_role="admin")
    with db_session() as conn:
        rows = conn.execute(
            """
            SELECT
                gi.id,
                gi.code,
                gi.role,
                gi.invited_label,
                gi.used_by,
                u_used.username AS used_by_username,
                gi.used_at,
                gi.expires_at,
                gi.created_at
            FROM group_invites gi
            LEFT JOIN users u_used ON u_used.id = gi.used_by
            WHERE gi.group_id = ?
            ORDER BY gi.created_at DESC
            """,
            (group_id,),
        ).fetchall()
    return {"invites": [dict(r) for r in rows]}


@router.post("/{group_id}/invites", status_code=status.HTTP_201_CREATED)
def create_group_invite(
    group_id: str,
    req: CreateInviteRequest,
    current_user: dict = Depends(get_current_user),
):
    require_group_member(group_id, current_user["id"], min_role="admin")
    invite_id = str(uuid.uuid4())
    code = f"INV-{secrets.token_hex(5).upper()}"
    now_dt = datetime.now(timezone.utc)
    now = now_dt.isoformat()
    expires_at = (now_dt + timedelta(hours=req.expires_hours)).isoformat()
    label = req.invited_label.strip()

    with db_session() as conn:
        conn.execute(
            """
            INSERT INTO group_invites (id, group_id, code, role, invited_label, created_by, expires_at, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (invite_id, group_id, code, req.role, label, current_user["id"], expires_at, now),
        )

    return {
        "invite": {
            "id": invite_id,
            "code": code,
            "role": req.role,
            "invited_label": label,
            "used_by": None,
            "used_by_username": None,
            "used_at": None,
            "expires_at": expires_at,
            "created_at": now,
        }
    }


@router.delete("/{group_id}/invites/{invite_id}")
def revoke_group_invite(
    group_id: str,
    invite_id: str,
    current_user: dict = Depends(get_current_user),
):
    require_group_member(group_id, current_user["id"], min_role="admin")
    with db_session() as conn:
        cur = conn.execute(
            "DELETE FROM group_invites WHERE id = ? AND group_id = ?",
            (invite_id, group_id),
        )
        if cur.rowcount == 0:
            raise HTTPException(status_code=404, detail="Invite not found")
    return {"revoked": True, "invite_id": invite_id}
