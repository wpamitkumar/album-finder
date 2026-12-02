# Album Finder — Group-Based Face Recognition & Featured Gallery

A Dockerized photo gallery inspired by **Google Photos** and **iPhone Photos**, featuring automatic human face detection, face recognition, featured albums, and **group-isolated photo sharing**.

## Features

- **Human & Face Detection + Recognition**: Uses OpenCV **YuNet** (face detection) and **SFace** (128-D face embeddings) to detect faces, generate face crop avatars, and cluster matching faces into People albums.
- **Strict Group Isolation**: Photos, face embeddings, person clusters, and labels are scoped per group. Joining a second group keeps its people and face recognition completely separate.
- **Featured Albums & Moments**: Auto-curated *Group Moments* (2+ people), *Solo Portraits*, *Recent Highlights*, and *Featured People* circular strips.
- **Interactive Lightbox**: View full photos with toggleable face bounding boxes and clickable person tags, plus rename and merge duplicate face clusters.
- **User & Group Sharing**: Register/Sign In, create groups, share invite codes (`GRP-XXXXXX`), and collaborate on shared group galleries.

## Quick Start with Docker

```bash
docker compose up --build -d
```

Or with plain `docker`:

```bash
docker build -t album-finder .
docker run -d --name album-finder -p 8000:8000 -v album_data:/app/data album-finder
```

Then open **http://localhost:8000** in your browser.

## Environment Variables

| Variable | Default | Description |
| --- | --- | --- |
| `JWT_SECRET` | `dev-secret-change-in-production` | Secret key for signing JWT auth tokens |
| `FACE_MATCH_THRESHOLD` | `0.40` | Cosine similarity threshold for matching faces within a group |
| `FACE_DETECT_SCORE_THRESHOLD` | `0.75` | Minimum confidence for YuNet face detection |
| `MAX_UPLOAD_MB` | `1024` | Maximum upload size per file in MB (1 GB) |
| `STORAGE_DRIVES` | `Default:/app/data/groups` | Comma-separated `Name:/container/path` list for multi-drive group storage |

## Using Multiple Drives on a Home Server

Mount your extra drives into the container in `docker-compose.yml` and register them in `STORAGE_DRIVES`:

```yaml
environment:
  - STORAGE_DRIVES=Default:/app/data/groups,SSD1:/mnt/drives/ssd1,HDD2:/mnt/drives/hdd2
volumes:
  - album_data:/app/data
  - /mnt/ssd1/photos:/mnt/drives/ssd1
  - /mnt/hdd2/photos:/mnt/drives/hdd2
```

When creating a group, you can pick which drive (`Default`, `SSD1`, `HDD2`, etc.) stores that group's photos, thumbnails, and face crops.
