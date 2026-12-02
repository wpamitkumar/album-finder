from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from backend.backup_worker import start_backup_scheduler
from backend.config import CORS_ORIGINS, FRONTEND_DIR, ensure_directories
from backend.database import init_db
from backend.routes import auth_routes, group_routes, people_routes, photo_routes

app = FastAPI(
    title="Album Finder — Group Face Recognition Gallery",
    version="1.0.0",
)

if CORS_ORIGINS:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=CORS_ORIGINS,
        allow_credentials=True,
        allow_methods=["GET", "POST", "PATCH", "DELETE"],
        allow_headers=["Authorization", "Content-Type"],
    )


@app.middleware("http")
async def add_security_headers(request, call_next):
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "same-origin")
    response.headers.setdefault(
        "Content-Security-Policy",
        "default-src 'self'; img-src 'self' data: blob:; media-src 'self'; "
        "script-src 'self'; style-src 'self' 'unsafe-inline'; object-src 'none'; "
        "frame-ancestors 'none'; base-uri 'self'",
    )
    return response


@app.on_event("startup")
def on_startup() -> None:
    ensure_directories()
    init_db()
    start_backup_scheduler()


@app.get("/api/health")
def health():
    return {"status": "ok"}


app.include_router(auth_routes.router)
app.include_router(group_routes.router)
app.include_router(photo_routes.router)
app.include_router(people_routes.router)

if FRONTEND_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(FRONTEND_DIR)), name="static")


@app.get("/{full_path:path}")
def serve_spa(full_path: str):
    index_file = FRONTEND_DIR / "index.html"
    if index_file.exists():
        return FileResponse(index_file)
    return {"message": "Frontend not found"}
