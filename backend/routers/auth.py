"""
auth.py — Biometric Authentication Gateway (Phase 2)
=====================================================
WHY THIS FILE EXISTS:
  Phase 2 of iss-project.md requires:
    1. Accept a webcam frame (base64) via POST /api/login
    2. Load all profile images from MongoDB
    3. Call the black-box facial_recognition_module.find_closest_match()
    4. On match: create a server-side session, set is_online=TRUE in MySQL
    5. POST /api/logout: clear session, set is_online=FALSE

HOW SESSIONS WORK:
  We use `itsdangerous.URLSafeSerializer` to sign a JSON cookie.
  - The cookie contains {uid, name, elo_rating} — enough for the frontend.
  - It's cryptographically signed with SESSION_SECRET so clients can't tamper.
  - httponly=True prevents JavaScript from reading it (XSS protection).
  - The WebSocket handlers (ws.py) read this same cookie to authenticate.

ROUTES:
  POST /api/login   → facial verification → set session cookie
  POST /api/logout  → clear session cookie, mark user offline
"""

from fastapi import APIRouter, Cookie, HTTPException, Response
from pydantic import BaseModel
import logging

from backend.db import get_mysql_connection, get_all_profile_images
from utils.facial_recognition_module import find_closest_match
from backend.face_cache import find_match_cached, rebuild_cache, get_cache_stats
from backend.config import SESSION_SECRET

# itsdangerous: cryptographic signing library (already in pyproject.toml)
# URLSafeSerializer produces URL-safe base64 tokens from Python dicts
# BadSignature is raised when someone tampers with the cookie
from itsdangerous import URLSafeSerializer, BadSignature

router = APIRouter()
logger = logging.getLogger(__name__)

# Create the serializer with our secret key.
# This is used to SIGN (not encrypt) session data into a cookie string.
# Example: {"uid": "123", "name": "Alice"} → "eyJhbGci..."
serializer = URLSafeSerializer(SESSION_SECRET)


# ─── Request Schema ─────────────────────────────────────────────────────────────

class LoginRequest(BaseModel):
    """
    Pydantic model for the login POST body.
    The frontend (login.html) sends: { "image": "<base64 string>" }
    after capturing a webcam frame with canvas.toDataURL().
    """
    image: str  # Base64-encoded JPEG image data (no data:image/jpeg prefix)


# ─── POST /api/login ────────────────────────────────────────────────────────────

@router.post("/api/login")
async def login(request: LoginRequest, response: Response):
    """
    Biometric login flow:
      1. Fetch all stored profile images from MongoDB → {uid: image_data}
      2. Call find_closest_match(webcam_frame, db_images)
         → returns matched uid or None
      3. If matched: look up user in MySQL, set is_online=TRUE, create session
      4. Return {success: true, name: "...", uid: "..."}
    """
    try:
        # ── Step 1 + 2: Use CACHED face encodings for fast lookup ──
        # Instead of fetching all images from MongoDB and re-encoding them
        # every login (slow — ~200 neural net runs), we compare the webcam
        # frame against PRE-COMPUTED encodings stored in face_cache.py.
        # This reduces login from O(N * neural_net) to O(1 * neural_net).
        #
        # Fallback: if the cache is empty, use the original slow path.
        stats = get_cache_stats()
        
        if stats["cached_entries"] > 0:
            # Cache is ready — use fast path
            matched_uid = find_match_cached(request.image)
        else:
            # Cache is still building or empty — use slow path
            db_images = get_all_profile_images()
            if db_images:
                logger.info("Cache miss — falling back to uncached recognition")
                matched_uid = find_closest_match(request.image, db_images)

        if not matched_uid:
            # No face matched with confidence ≤ 0.7 (threshold inside the module)
            return {"success": False, "message": "Face not recognised"}

        # ── Step 3: Cross-reference with MySQL (project requirement) ──
        # Confirm the matched uid actually exists in our relational DB
        conn = get_mysql_connection()
        try:
            cursor = conn.cursor(dictionary=True)  # Returns rows as dicts

            # Fetch user metadata
            cursor.execute(
                "SELECT uid, name, elo_rating FROM users WHERE uid = %s",
                (matched_uid,)
            )
            user = cursor.fetchone()

            if not user:
                return {
                    "success": False,
                    "message": "UID matched in face DB but not found in MySQL"
                }

            # Mark user as online (Phase 2, Step 4c)
            cursor.execute(
                "UPDATE users SET is_online = TRUE WHERE uid = %s",
                (matched_uid,)
            )
            conn.commit()

        except Exception as e:
            logger.error(f"MySQL error during login: {e}")
            raise HTTPException(status_code=500, detail="Database error")
        finally:
            conn.close()  # Always close the connection

        # ── Step 4: Create session cookie ──
        # Pack user info into a signed token and set it as an HTTP-only cookie.
        # ws.py will read this same cookie to authenticate WebSocket connections.
        session_data = {
            "uid": user["uid"],
            "name": user["name"],
            "elo_rating": user["elo_rating"]
        }
        token = serializer.dumps(session_data)

        # httponly=True → JS can't read the cookie (security)
        # samesite="lax" → cookie sent on same-site navigations (default)
        response.set_cookie(key="session", value=token, httponly=True)

        return {"success": True, "name": user["name"], "uid": user["uid"]}

    except HTTPException:
        raise  # Re-raise HTTP exceptions as-is
    except Exception as e:
        logger.error(f"Unexpected login error: {e}")
        return {"success": False, "message": "Internal server error"}


# ─── POST /api/logout ───────────────────────────────────────────────────────────

@router.post("/api/logout")
async def logout(response: Response, session: str | None = Cookie(None)):
    """
    Logout flow:
      1. Read the session cookie
      2. Extract uid from it
      3. Set is_online = FALSE in MySQL
      4. Delete the cookie
    """
    if session:
        try:
            session_data = serializer.loads(session)
            uid = session_data.get("uid")

            if uid:
                conn = get_mysql_connection()
                try:
                    cursor = conn.cursor()
                    cursor.execute(
                        "UPDATE users SET is_online = FALSE WHERE uid = %s",
                        (uid,)
                    )
                    conn.commit()
                except Exception as e:
                    logger.error(f"MySQL error on logout: {e}")
                finally:
                    conn.close()

        except BadSignature:
            pass  # Cookie was tampered with — just delete it and move on

    response.delete_cookie("session")
    return {"success": True}


# ─── Admin: Rebuild Face Cache ──────────────────────────────────────────────────

@router.post("/api/admin/rebuild-cache")
async def admin_rebuild_cache():
    """
    Trigger a full rebuild of the face encoding cache.

    WHEN TO USE:
      - After running the scraper to add new student images to MongoDB
      - If login recognition seems broken or stale

    This is intentionally NOT protected by auth for development convenience.
    In production, you'd add admin-only authentication here.
    """
    count = rebuild_cache()
    stats = get_cache_stats()
    return {
        "success": True,
        "message": f"Cache rebuilt with {count} face encodings",
        "stats": stats
    }


@router.get("/api/admin/cache-stats")
async def admin_cache_stats():
    """Return current cache statistics for debugging."""
    return get_cache_stats()


# ─── Cookie Utility (used by ws.py) ─────────────────────────────────────────────

def get_current_user_from_cookie(session_cookie: str | None) -> dict | None:
    """
    Extracts and verifies session data from the signed cookie.

    Used by WebSocket handlers (ws.py) to authenticate connections.
    WebSockets can't use standard HTTP headers for auth, but they DO
    send cookies automatically — so we piggyback on the login cookie.

    Returns:
        {"uid": "...", "name": "...", "elo_rating": ...} or None if invalid
    """
    if not session_cookie:
        return None
    try:
        return serializer.loads(session_cookie)
    except BadSignature:
        return None

# ─── Leaderboard Endpoint ───────────────────────────────────────────────────────

@router.get("/api/leaderboard")
async def get_leaderboard():
    """
    Returns all players sorted by ELO rating descending.
    """
    try:
        conn = get_mysql_connection()
        cursor = conn.cursor(dictionary=True)
        cursor.execute("""
            SELECT uid, name, elo_rating, is_online 
            FROM users 
            ORDER BY elo_rating DESC 
        """)
        players = cursor.fetchall()
        return {"success": True, "leaderboard": players}
    except Exception as e:
        logger.error(f"Failed to fetch leaderboard: {e}")
        raise HTTPException(status_code=500, detail="Database error")
    finally:
        if 'conn' in locals() and conn.is_connected():
            conn.close()
