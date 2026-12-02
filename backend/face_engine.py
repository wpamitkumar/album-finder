import io
import json
import sqlite3
import subprocess
import threading
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import cv2
import numpy as np
from PIL import ExifTags, Image, ImageOps

try:
    import pillow_heif

    pillow_heif.register_heif_opener()
except ImportError:
    pass

try:
    import reverse_geocode
except ImportError:
    reverse_geocode = None

from backend.config import (
    FACE_DETECT_SCORE_THRESHOLD,
    FACE_MATCH_THRESHOLD,
    SFACE_MODEL_PATH,
    YUNET_MODEL_PATH,
    get_group_dirs,
)

_MODEL_LOCK = threading.Lock()
_DETECTOR: Any = None
_RECOGNIZER: Any = None
_CLUSTER_CACHE_LOCK = threading.Lock()
_CLUSTER_CACHE: dict[str, dict[str, Any]] = {}


def invalidate_cluster_cache(group_id: str | None = None) -> None:
    with _CLUSTER_CACHE_LOCK:
        if group_id is None:
            _CLUSTER_CACHE.clear()
        else:
            _CLUSTER_CACHE.pop(group_id, None)


@dataclass
class DetectedFace:
    face_id: str
    box_x: float
    box_y: float
    box_w: float
    box_h: float
    confidence: float
    embedding: list[float]
    face_filename: str


@dataclass
class ProcessedPhoto:
    photo_id: str
    filename: str
    thumb_filename: str
    preview_filename: str
    media_type: str
    taken_at: str | None
    gps_lat: float | None
    gps_lon: float | None
    location_name: str
    scene_tags: str
    width: int
    height: int
    faces: list[DetectedFace]


def _ensure_models() -> tuple[Any, Any]:
    global _DETECTOR, _RECOGNIZER
    if _DETECTOR is not None and _RECOGNIZER is not None:
        return _DETECTOR, _RECOGNIZER

    if not YUNET_MODEL_PATH.exists() or not SFACE_MODEL_PATH.exists():
        raise RuntimeError(
            f"Face models not found in {YUNET_MODEL_PATH.parent}. "
            "Ensure YuNet and SFace ONNX models are downloaded."
        )

    _DETECTOR = cv2.FaceDetectorYN.create(
        str(YUNET_MODEL_PATH),
        "",
        (320, 320),
        score_threshold=FACE_DETECT_SCORE_THRESHOLD,
        nms_threshold=0.3,
        top_k=5000,
    )
    _RECOGNIZER = cv2.FaceRecognizerSF.create(str(SFACE_MODEL_PATH), "")
    return _DETECTOR, _RECOGNIZER


def _normalize_vec(vec: np.ndarray) -> np.ndarray:
    norm = float(np.linalg.norm(vec))
    if norm <= 1e-12:
        return vec
    return vec / norm


def _dms_to_decimal(dms: Any, ref: str | None) -> float | None:
    try:
        deg, mins, secs = [float(x) for x in dms]
        val = deg + mins / 60.0 + secs / 3600.0
        if ref in ("S", "W"):
            val = -val
        return round(val, 6)
    except Exception:
        return None


def extract_exif_metadata(img: Image.Image) -> tuple[str | None, float | None, float | None]:
    """Extract (taken_at_iso, gps_lat, gps_lon) from image EXIF if available."""
    taken_at: str | None = None
    gps_lat: float | None = None
    gps_lon: float | None = None

    try:
        exif = img.getexif()
        if not exif:
            return None, None, None

        raw_date = exif.get(36867) or exif.get(36868) or exif.get(306)
        if raw_date and isinstance(raw_date, str):
            cleaned = raw_date.strip().replace("\x00", "")
            for fmt in ("%Y:%m:%d %H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y:%m:%d"):
                try:
                    dt = datetime.strptime(cleaned, fmt).replace(tzinfo=timezone.utc)
                    taken_at = dt.isoformat()
                    break
                except ValueError:
                    continue

        gps_ifd = exif.get_ifd(ExifTags.IFD.GPSInfo) if hasattr(ExifTags, "IFD") else None
        if gps_ifd:
            gps_lat = _dms_to_decimal(gps_ifd.get(2), gps_ifd.get(1))
            gps_lon = _dms_to_decimal(gps_ifd.get(4), gps_ifd.get(3))
    except Exception:
        pass

    return taken_at, gps_lat, gps_lon


def resolve_location_name(gps_lat: float | None, gps_lon: float | None) -> str:
    """Offline reverse geocoding to 'City, CC' when reverse_geocode is available."""
    if gps_lat is None or gps_lon is None:
        return ""
    if reverse_geocode is not None:
        try:
            res = reverse_geocode.get((gps_lat, gps_lon))
            city = res.get("city", "")
            cc = res.get("country_code", "")
            if city and cc:
                return f"{city}, {cc}"
            return city or cc
        except Exception:
            pass
    return f"{gps_lat:.2f}, {gps_lon:.2f}"


def extract_scene_tags(img: Image.Image, face_count: int) -> str:
    """Fast visual scene classification tags for natural-language search."""
    tags: list[str] = []
    if face_count == 1:
        tags.append("portrait")
    elif face_count >= 2:
        tags.append("group")
    else:
        tags.append("scenery")

    small = img.resize((64, 64), Image.Resampling.BILINEAR)
    hsv = np.array(small.convert("HSV"), dtype=np.float32)
    h, s, v = hsv[:, :, 0], hsv[:, :, 1], hsv[:, :, 2]

    mean_v = float(np.mean(v))
    mean_s = float(np.mean(s))
    if mean_v < 65:
        tags.append("night")
    elif mean_v > 175:
        tags.append("bright")

    if mean_s < 28:
        tags.append("monochrome")

    # Warm tones (sunset/golden hour: hue 0..25 or 230..255 with decent saturation)
    warm_mask = ((h < 25) | (h > 230)) & (s > 80) & (v > 80)
    if float(np.mean(warm_mask)) > 0.25:
        tags.append("sunset")

    # Green foliage / nature (hue 45..100 in PIL 0..255 HSV)
    green_mask = (h >= 45) & (h <= 105) & (s > 55)
    if float(np.mean(green_mask)) > 0.22:
        tags.append("nature")

    # Blue sky / water (hue 130..185 in PIL 0..255 HSV)
    blue_mask = (h >= 125) & (h <= 185) & (s > 55)
    if float(np.mean(blue_mask)) > 0.22:
        tags.append("sky")

    return ",".join(tags)


def detect_faces_on_pil_image(img: Image.Image, faces_dir: Path) -> list[DetectedFace]:
    """Run YuNet + SFace on a PIL RGB image and save 256x256 face crops into faces_dir."""
    orig_w, orig_h = img.size
    det_img = img.copy()
    det_img.thumbnail((1280, 1280), Image.Resampling.LANCZOS)
    det_w, det_h = det_img.size
    bgr = np.array(det_img)[:, :, ::-1].copy()

    detector, recognizer = _ensure_models()
    detected_faces: list[DetectedFace] = []

    with _MODEL_LOCK:
        detector.setInputSize((det_w, det_h))
        _, raw_faces = detector.detect(bgr)

        if raw_faces is not None and len(raw_faces) > 0:
            for face_row in raw_faces:
                x, y, w, h = float(face_row[0]), float(face_row[1]), float(face_row[2]), float(face_row[3])
                score = float(face_row[14])
                if score < FACE_DETECT_SCORE_THRESHOLD or w < 20 or h < 20:
                    continue

                aligned = recognizer.alignCrop(bgr, face_row)
                feat = recognizer.feature(aligned)
                emb = _normalize_vec(feat.flatten().astype(np.float32))

                nx = max(0.0, min(1.0, x / det_w))
                ny = max(0.0, min(1.0, y / det_h))
                nw = max(0.01, min(1.0 - nx, w / det_w))
                nh = max(0.01, min(1.0 - ny, h / det_h))

                cx = (nx + nw / 2.0) * orig_w
                cy = (ny + nh / 2.0) * orig_h
                side = max(nw * orig_w, nh * orig_h) * 1.56
                left = max(0, int(cx - side / 2.0))
                top = max(0, int(cy - side / 2.0))
                right = min(orig_w, int(cx + side / 2.0))
                bottom = min(orig_h, int(cy + side / 2.0))

                face_id = str(uuid.uuid4())
                face_filename = f"{face_id}.jpg"
                face_crop = img.crop((left, top, right, bottom))
                face_crop = ImageOps.fit(face_crop, (256, 256), method=Image.Resampling.LANCZOS)
                face_crop.save(faces_dir / face_filename, format="JPEG", quality=88, optimize=True)

                detected_faces.append(
                    DetectedFace(
                        face_id=face_id,
                        box_x=nx,
                        box_y=ny,
                        box_w=nw,
                        box_h=nh,
                        confidence=score,
                        embedding=emb.tolist(),
                        face_filename=face_filename,
                    )
                )

    return detected_faces


def process_photo_bytes(
    raw_bytes: bytes,
    group_id: str,
    storage_drive: str = "Default",
    ext: str = ".jpg",
) -> ProcessedPhoto:
    """Save untouched original for downloads, optimized preview/thumb for fast viewing, and detect faces."""
    uploads_dir, thumbs_dir, faces_dir = get_group_dirs(group_id, storage_drive)
    raw_img = Image.open(io.BytesIO(raw_bytes))
    taken_at, gps_lat, gps_lon = extract_exif_metadata(raw_img)
    img = ImageOps.exif_transpose(raw_img).convert("RGB")
    orig_w, orig_h = img.size

    photo_id = str(uuid.uuid4())
    safe_ext = ext if ext in {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".heic", ".heif"} else ".jpg"
    filename = f"{photo_id}{safe_ext}"
    thumb_filename = f"{photo_id}_thumb.jpg"
    preview_filename = f"{photo_id}_preview.jpg"

    # Keep exact untouched original bytes for full-clarity downloads
    (uploads_dir / filename).write_bytes(raw_bytes)

    # Optimized preview (max 1600px) for fast lightbox & slideshow viewing
    preview_img = img.copy()
    preview_img.thumbnail((1600, 1600), Image.Resampling.LANCZOS)
    preview_img.save(thumbs_dir / preview_filename, format="JPEG", quality=85, optimize=True)

    # Gallery thumbnail (max 640px)
    thumb_img = img.copy()
    thumb_img.thumbnail((640, 640), Image.Resampling.LANCZOS)
    thumb_img.save(thumbs_dir / thumb_filename, format="JPEG", quality=82, optimize=True)

    faces = detect_faces_on_pil_image(img, faces_dir)
    location_name = resolve_location_name(gps_lat, gps_lon)
    scene_tags = extract_scene_tags(img, len(faces))
    return ProcessedPhoto(
        photo_id=photo_id,
        filename=filename,
        thumb_filename=thumb_filename,
        preview_filename=preview_filename,
        media_type="image",
        taken_at=taken_at,
        gps_lat=gps_lat,
        gps_lon=gps_lon,
        location_name=location_name,
        scene_tags=scene_tags,
        width=orig_w,
        height=orig_h,
        faces=faces,
    )


def process_video_file(
    src_video_path: Path,
    ext: str,
    group_id: str,
    storage_drive: str = "Default",
) -> ProcessedPhoto:
    """Move/save video to group's folder, generate thumbnail, and detect faces on sampled keyframes."""
    uploads_dir, thumbs_dir, faces_dir = get_group_dirs(group_id, storage_drive)
    photo_id = str(uuid.uuid4())
    safe_ext = ext if ext in {".mp4", ".mov", ".webm", ".mkv", ".m4v"} else ".mp4"
    filename = f"{photo_id}{safe_ext}"
    thumb_filename = f"{photo_id}_thumb.jpg"
    video_path = uploads_dir / filename
    import shutil

    shutil.copy2(src_video_path, video_path)

    cap = cv2.VideoCapture(str(video_path))
    frames_pil: list[Image.Image] = []
    width, height = 1280, 720

    if cap.isOpened():
        total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
        sample_indices = [0]
        if total_frames > 15:
            sample_indices = sorted({0, total_frames // 3, (2 * total_frames) // 3})
        for idx in sample_indices:
            cap.set(cv2.CAP_PROP_POS_FRAMES, idx)
            ok, frame_bgr = cap.read()
            if ok and frame_bgr is not None:
                rgb = frame_bgr[:, :, ::-1]
                pil_f = Image.fromarray(rgb)
                if not frames_pil:
                    width, height = pil_f.size
                frames_pil.append(pil_f)
        cap.release()

    # Fallback to ffmpeg if OpenCV couldn't decode the video codec
    if not frames_pil:
        thumb_path = thumbs_dir / thumb_filename
        subprocess.run(
            ["ffmpeg", "-y", "-i", str(video_path), "-ss", "00:00:01", "-vframes", "1", str(thumb_path)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
        if thumb_path.exists():
            with Image.open(thumb_path) as t_img:
                frames_pil.append(t_img.convert("RGB"))
                width, height = frames_pil[0].size

    if frames_pil:
        thumb_img = frames_pil[0].copy()
        thumb_img.thumbnail((640, 640), Image.Resampling.LANCZOS)
        thumb_img.save(thumbs_dir / thumb_filename, format="JPEG", quality=85, optimize=True)
    else:
        Image.new("RGB", (640, 360), (20, 24, 34)).save(thumbs_dir / thumb_filename, format="JPEG")

    # Detect faces on the first frame that yields faces (or aggregate across sampled keyframes)
    faces: list[DetectedFace] = []
    for frame in frames_pil:
        found = detect_faces_on_pil_image(frame, faces_dir)
        if found:
            faces = found
            break

    return ProcessedPhoto(
        photo_id=photo_id,
        filename=filename,
        thumb_filename=thumb_filename,
        preview_filename="",
        media_type="video",
        taken_at=None,
        gps_lat=None,
        gps_lon=None,
        location_name="",
        scene_tags="video",
        width=width,
        height=height,
        faces=faces,
    )


def match_or_create_cluster(
    conn: sqlite3.Connection,
    group_id: str,
    embedding: list[float],
    face_id: str,
    now: str,
) -> tuple[str, str, bool]:
    """Match a face embedding ONLY against face_clusters in the same group_id using cached numpy matrix."""
    emb_vec = _normalize_vec(np.array(embedding, dtype=np.float32))

    with _CLUSTER_CACHE_LOCK:
        cache_entry = _CLUSTER_CACHE.get(group_id)
        if cache_entry is None:
            rows = conn.execute(
                "SELECT id, name, mean_embedding, face_count FROM face_clusters WHERE group_id = ?",
                (group_id,),
            ).fetchall()
            ids = [r["id"] for r in rows]
            names = [r["name"] for r in rows]
            counts = [int(r["face_count"]) for r in rows]
            vecs = [_normalize_vec(np.array(json.loads(r["mean_embedding"]), dtype=np.float32)) for r in rows]
            matrix = np.vstack(vecs) if vecs else np.empty((0, 128), dtype=np.float32)
            cache_entry = {"ids": ids, "names": names, "counts": counts, "matrix": matrix}
            _CLUSTER_CACHE[group_id] = cache_entry

        matrix = cache_entry["matrix"]
        best_idx = -1
        best_score = -1.0
        if matrix.shape[0] > 0:
            scores = matrix @ emb_vec
            best_idx = int(np.argmax(scores))
            best_score = float(scores[best_idx])

        if best_idx >= 0 and best_score >= FACE_MATCH_THRESHOLD:
            cid = cache_entry["ids"][best_idx]
            cname = cache_entry["names"][best_idx]
            old_count = cache_entry["counts"][best_idx]
            old_mean = matrix[best_idx]
            new_count = old_count + 1
            new_mean = _normalize_vec((old_mean * old_count + emb_vec) / float(new_count))

            cache_entry["counts"][best_idx] = new_count
            cache_entry["matrix"][best_idx] = new_mean

            conn.execute(
                "UPDATE face_clusters SET mean_embedding = ?, face_count = ? WHERE id = ?",
                (json.dumps(new_mean.tolist()), new_count, cid),
            )
            return cid, cname, False

        cluster_id = str(uuid.uuid4())
        cluster_num = len(cache_entry["ids"]) + 1
        cluster_name = f"Person {cluster_num}"
        conn.execute(
            """
            INSERT INTO face_clusters (id, group_id, name, cover_face_id, mean_embedding, face_count, is_featured, created_at)
            VALUES (?, ?, ?, ?, ?, 1, 1, ?)
            """,
            (cluster_id, group_id, cluster_name, face_id, json.dumps(emb_vec.tolist()), now),
        )
        cache_entry["ids"].append(cluster_id)
        cache_entry["names"].append(cluster_name)
        cache_entry["counts"].append(1)
        cache_entry["matrix"] = (
            np.vstack([matrix, emb_vec.reshape(1, -1)])
            if matrix.shape[0] > 0
            else emb_vec.reshape(1, -1)
        )
        return cluster_id, cluster_name, True


def recompute_cluster_stats(conn: sqlite3.Connection, cluster_id: str) -> None:
    """Recompute face_count, cover_face_id, and mean_embedding for a cluster, or delete if empty."""
    rows = conn.execute(
        """
        SELECT id, embedding
        FROM face_detections
        WHERE cluster_id = ?
        ORDER BY confidence DESC
        """,
        (cluster_id,),
    ).fetchall()

    if not rows:
        conn.execute("DELETE FROM face_clusters WHERE id = ?", (cluster_id,))
        return

    vecs = [np.array(json.loads(r["embedding"]), dtype=np.float32) for r in rows]
    mean_vec = _normalize_vec(np.mean(vecs, axis=0))
    cover_face_id = rows[0]["id"]
    conn.execute(
        """
        UPDATE face_clusters
        SET face_count = ?, cover_face_id = ?, mean_embedding = ?
        WHERE id = ?
        """,
        (len(rows), cover_face_id, json.dumps(mean_vec.tolist()), cluster_id),
    )


def rescan_group_clusters(
    conn: sqlite3.Connection,
    group_id: str,
    now: str,
    threshold: float | None = None,
) -> int:
    """Re-cluster all detected faces within a single group from scratch."""
    match_threshold = threshold if threshold is not None else FACE_MATCH_THRESHOLD
    faces = conn.execute(
        """
        SELECT id, embedding, confidence
        FROM face_detections
        WHERE group_id = ?
        ORDER BY created_at ASC, confidence DESC
        """,
        (group_id,),
    ).fetchall()

    if not faces:
        conn.execute("DELETE FROM face_clusters WHERE group_id = ?", (group_id,))
        return 0

    clusters: list[dict[str, Any]] = []
    assignments: list[tuple[str, str]] = []

    for f in faces:
        emb = _normalize_vec(np.array(json.loads(f["embedding"]), dtype=np.float32))
        best_idx = -1
        best_score = -1.0
        for idx, c in enumerate(clusters):
            score = float(np.dot(emb, c["mean"]))
            if score > best_score:
                best_score = score
                best_idx = idx

        if best_idx >= 0 and best_score >= match_threshold:
            c = clusters[best_idx]
            c["vecs"].append(emb)
            c["mean"] = _normalize_vec(np.mean(c["vecs"], axis=0))
            assignments.append((c["id"], f["id"]))
        else:
            cid = str(uuid.uuid4())
            clusters.append(
                {
                    "id": cid,
                    "name": f"Person {len(clusters) + 1}",
                    "cover_face_id": f["id"],
                    "vecs": [emb],
                    "mean": emb,
                }
            )
            assignments.append((cid, f["id"]))

    old_cluster_ids = [
        r["id"]
        for r in conn.execute("SELECT id FROM face_clusters WHERE group_id = ?", (group_id,)).fetchall()
    ]
    for c in clusters:
        conn.execute(
            """
            INSERT INTO face_clusters (id, group_id, name, cover_face_id, mean_embedding, face_count, is_featured, created_at)
            VALUES (?, ?, ?, ?, ?, ?, 1, ?)
            """,
            (c["id"], group_id, c["name"], c["cover_face_id"], json.dumps(c["mean"].tolist()), len(c["vecs"]), now),
        )
    for cid, fid in assignments:
        conn.execute("UPDATE face_detections SET cluster_id = ? WHERE id = ?", (cid, fid))
    for old_id in old_cluster_ids:
        conn.execute("DELETE FROM face_clusters WHERE id = ?", (old_id,))

    return len(clusters)
