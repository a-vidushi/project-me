"""
main.py — FastAPI Application Entry Point
===========================================
WHY THIS FILE EXISTS:
  This is the "glue" that wires everything together:
    1. Creates the FastAPI app instance
    2. Includes the API routers (auth.py for login/logout)
    3. Includes the WebSocket routers (ws.py for lobby + game)
    4. Serves static HTML files (login.html, lobby.html, game.html)
    5. Redirects "/" to "/login.html"

IMPORTANT — MOUNT ORDER:
  FastAPI processes requests in this priority order:
    1. Explicit routes (from include_router and @app decorators)
    2. Mounted sub-applications (StaticFiles)
  So /api/login, /api/logout, /ws/lobby, /ws/game/{id} are all matched
  BEFORE the static file mount, even though mount("/") is a catch-all.

HOW TO RUN:
  From the project root directory:
    uv run uvicorn backend.main:app --reload
  This starts the server at http://localhost:8000
"""

import os
from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

# Import our routers — auth.py handles login/logout, ws.py handles WebSockets
from backend.routers import auth, ws

# Import face cache — pre-computes face encodings so login is fast
from backend.face_cache import initialize_cache

# Create the FastAPI application
app = FastAPI()


# ─── Startup Event ──────────────────────────────────────────────────────────────
# This runs ONCE when the server starts (before accepting any requests).
# It loads the face encoding cache from disk, or builds it from MongoDB.
@app.on_event("startup")
async def startup_event():
    initialize_cache()
    # Reset all is_online flags — no one is in the lobby when the server starts
    try:
        from backend.db import get_mysql_connection
        conn = get_mysql_connection()
        cursor = conn.cursor()
        cursor.execute("UPDATE users SET is_online = FALSE")
        conn.commit()
        conn.close()
    except Exception:
        pass  # DB may not be ready yet

# ─── Register API Routes ────────────────────────────────────────────────────────
# include_router() adds all the @router.post/@router.websocket endpoints
# from each file into the main app's route table.
# These are checked BEFORE mounted static files (priority order).
app.include_router(auth.router)   # → POST /api/login, POST /api/logout
app.include_router(ws.router)     # → WS /ws/lobby, WS /ws/game/{room_id}


# ─── Serve Static Files ─────────────────────────────────────────────────────────
# The static/ directory contains our frontend HTML files.
# We figure out its path relative to THIS file (main.py is in backend/).
# os.path.dirname(__file__)        → /path/to/backend/
# os.path.dirname(that)            → /path/to/project-root/
# os.path.join(that, "static")     → /path/to/project-root/static/
static_dir = os.path.join(os.path.dirname(os.path.dirname(__file__)), "static")

# Mount at "/" with html=True so that:
#   /login.html → serves static/login.html
#   /lobby.html → serves static/lobby.html
#   /game.html  → serves static/game.html
# html=True also serves index.html for directory requests (e.g. "/")
app.mount("/", StaticFiles(directory=static_dir, html=True), name="static")
