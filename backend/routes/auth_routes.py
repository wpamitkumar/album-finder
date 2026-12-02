import secrets
import uuid
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from pydantic import BaseModel, Field

from backend.auth import (
    SESSION_COOKIE_NAME,
    create_access_token,
    get_current_user,
    hash_password,
    verify_password,
)
from backend.config import JWT_EXPIRE_HOURS, get_group_dirs
from backend.database import db_session
from backend.rate_limit import check_rate_limit

router = APIRouter(prefix="/api/auth", tags=["auth"])


class RegisterRequest(BaseModel):
    username: str = Field(min_length=3, max_length=32, pattern=r"^[a-zA-Z0-9_.-]+$")
    display_name: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=6, max_length=128)


class LoginRequest(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=128)


class ChangePasswordRequest(BaseModel):
    current_password: str = Field(min_length=1, max_length=128)
    new_password: str = Field(min_length=6, max_length=128)


def _set_session_cookie(response: Response, request: Request, token: str) -> None:
    is_https = request.url.scheme == "https" or request.headers.get("x-forwarded-proto") == "https"
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=token,
        httponly=True,
        samesite="lax",
        secure=is_https,
        max_age=JWT_EXPIRE_HOURS * 3600,
        path="/",
    )


@router.post("/register", status_code=status.HTTP_201_CREATED)
def register(req: RegisterRequest, request: Request, response: Response):
    check_rate_limit(request, "register", max_requests=5, window_seconds=300)
    username_clean = req.username.strip().lower()
    display_name = req.display_name.strip()
    now = datetime.now(timezone.utc).isoformat()
    user_id = str(uuid.uuid4())
    pw_hash = hash_password(req.password)

    with db_session() as conn:
        existing = conn.execute(
            "SELECT id FROM users WHERE username = ?", (username_clean,)
        ).fetchone()
        if existing:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Username is already taken",
            )

        conn.execute(
            """
            INSERT INTO users (id, username, display_name, password_hash, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (user_id, username_clean, display_name, pw_hash, now),
        )

        # Create a default personal group so the user can start uploading immediately
        default_group_id = str(uuid.uuid4())
        invite_code = f"GRP-{secrets.token_hex(5).upper()}"
        conn.execute(
            """
            INSERT INTO groups (id, name, description, invite_code, created_by, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                default_group_id,
                f"{display_name}'s Album",
                "Personal photo space & face album",
                invite_code,
                user_id,
                now,
            ),
        )
        conn.execute(
            """
            INSERT INTO group_members (group_id, user_id, role, joined_at)
            VALUES (?, ?, 'admin', ?)
            """,
            (default_group_id, user_id, now),
        )
    get_group_dirs(default_group_id)

    token = create_access_token(user_id, username_clean)
    _set_session_cookie(response, request, token)
    return {
        "access_token": token,
        "user": {
            "id": user_id,
            "username": username_clean,
            "display_name": display_name,
        },
    }


@router.post("/login")
def login(req: LoginRequest, request: Request, response: Response):
    check_rate_limit(request, "login", max_requests=10, window_seconds=60)
    username_clean = req.username.strip().lower()
    with db_session() as conn:
        user = conn.execute(
            "SELECT id, username, display_name, password_hash, token_version FROM users WHERE username = ?",
            (username_clean,),
        ).fetchone()

    if not user or not verify_password(req.password, user["password_hash"]):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid username or password",
        )

    token = create_access_token(user["id"], user["username"], int(user["token_version"]))
    _set_session_cookie(response, request, token)
    return {
        "access_token": token,
        "user": {
            "id": user["id"],
            "username": user["username"],
            "display_name": user["display_name"],
        },
    }


@router.post("/change-password")
def change_password(
    req: ChangePasswordRequest,
    request: Request,
    response: Response,
    current_user: dict = Depends(get_current_user),
):
    with db_session() as conn:
        user = conn.execute(
            "SELECT password_hash, token_version FROM users WHERE id = ?",
            (current_user["id"],),
        ).fetchone()
        if not user or not verify_password(req.current_password, user["password_hash"]):
            raise HTTPException(status_code=401, detail="Current password is incorrect")
        new_tv = int(user["token_version"]) + 1
        conn.execute(
            "UPDATE users SET password_hash = ?, token_version = ? WHERE id = ?",
            (hash_password(req.new_password), new_tv, current_user["id"]),
        )

    token = create_access_token(current_user["id"], current_user["username"], new_tv)
    _set_session_cookie(response, request, token)
    return {"changed": True, "access_token": token}


@router.post("/logout-all")
def logout_all_devices(response: Response, current_user: dict = Depends(get_current_user)):
    with db_session() as conn:
        conn.execute(
            "UPDATE users SET token_version = token_version + 1 WHERE id = ?",
            (current_user["id"],),
        )
    response.delete_cookie(key=SESSION_COOKIE_NAME, path="/")
    return {"logged_out_all": True}


@router.post("/logout")
def logout_endpoint(response: Response):
    response.delete_cookie(key=SESSION_COOKIE_NAME, path="/")
    return {"logged_out": True}


@router.get("/me")
def me(current_user: dict = Depends(get_current_user)):
    return {"user": current_user}
