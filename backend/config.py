import os
import secrets
import shutil
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = Path(os.getenv("DATA_DIR", str(BASE_DIR / "data")))
MODELS_DIR = Path(os.getenv("MODELS_DIR", str(BASE_DIR / "models")))
FRONTEND_DIR = BASE_DIR / "frontend"

GROUPS_DIR = DATA_DIR / "groups"
DB_PATH = DATA_DIR / "album.db"

YUNET_MODEL_PATH = MODELS_DIR / "face_detection_yunet_2023mar.onnx"
SFACE_MODEL_PATH = MODELS_DIR / "face_recognition_sface_2021dec.onnx"

def _load_or_create_jwt_secret() -> str:
    env_secret = os.getenv("JWT_SECRET", "").strip()
    if env_secret and env_secret != "dev-secret-change-in-production":
        return env_secret
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    secret_file = DATA_DIR / ".jwt_secret"
    if secret_file.exists():
        stored = secret_file.read_text(encoding="utf-8").strip()
        if stored:
            return stored
    generated = secrets.token_urlsafe(48)
    secret_file.write_text(generated, encoding="utf-8")
    try:
        os.chmod(secret_file, 0o600)
    except OSError:
        pass
    return generated


JWT_SECRET = _load_or_create_jwt_secret()
JWT_ALGORITHM = "HS256"
JWT_EXPIRE_HOURS = int(os.getenv("JWT_EXPIRE_HOURS", "168"))
CORS_ORIGINS = [
    o.strip()
    for o in os.getenv("CORS_ORIGINS", "").split(",")
    if o.strip() and o.strip() != "*"
]

FACE_DETECT_SCORE_THRESHOLD = float(os.getenv("FACE_DETECT_SCORE_THRESHOLD", "0.75"))
FACE_MATCH_THRESHOLD = float(os.getenv("FACE_MATCH_THRESHOLD", "0.40"))
MAX_UPLOAD_MB = int(os.getenv("MAX_UPLOAD_MB", "1024"))


def ensure_directories() -> None:
    for d in (DATA_DIR, GROUPS_DIR, MODELS_DIR):
        d.mkdir(parents=True, exist_ok=True)
    for drive_path in get_storage_drives().values():
        drive_path.mkdir(parents=True, exist_ok=True)


def get_storage_drives() -> dict[str, Path]:
    """
    Parse STORAGE_DRIVES env var (format: 'Name1:/path1,Name2:/path2').
    Always includes 'Default' pointing to GROUPS_DIR if not explicitly overridden.
    """
    raw = os.getenv("STORAGE_DRIVES", "").strip()
    drives: dict[str, Path] = {"Default": GROUPS_DIR}
    if raw:
        for entry in raw.split(","):
            entry = entry.strip()
            if ":" not in entry:
                continue
            name, path_str = entry.split(":", 1)
            name = name.strip()
            path_str = path_str.strip()
            if name and path_str:
                drives[name] = Path(path_str)
    return drives


def get_drive_root(storage_drive: str | None) -> Path:
    drives = get_storage_drives()
    if storage_drive and storage_drive in drives:
        return drives[storage_drive]
    return drives["Default"]


def get_group_dirs(group_id: str, storage_drive: str | None = "Default") -> tuple[Path, Path, Path]:
    """Return (uploads_dir, thumbs_dir, faces_dir) isolated to a specific group on its assigned drive."""
    base = get_drive_root(storage_drive) / group_id
    uploads = base / "uploads"
    thumbs = base / "thumbs"
    faces = base / "faces"
    for d in (uploads, thumbs, faces):
        d.mkdir(parents=True, exist_ok=True)
    return uploads, thumbs, faces


def delete_group_dir(group_id: str, storage_drive: str | None = "Default") -> None:
    """Remove a group's entire folder tree from its assigned drive."""
    shutil.rmtree(get_drive_root(storage_drive) / group_id, ignore_errors=True)
