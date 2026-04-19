"""
face_cache.py — Face Encoding Cache Layer
============================================
WHY THIS FILE EXISTS:
  The facial recognition login is SLOW because every login attempt:
    1. Fetches ALL profile images from MongoDB
    2. Runs the face detection neural network on EACH image to get a 128-d encoding
    3. Compares the login frame's encoding against all stored encodings

  Step 2 is the bottleneck — running a neural network on ~200 images takes
  several seconds. But stored profile images NEVER CHANGE between logins,
  so their face encodings always produce the same 128-d vectors.

HOW CACHING WORKS:
  1. On first server startup (or when cache is stale / missing):
     - Fetch all profile images from MongoDB
     - Compute the 128-d face encoding for each image using the black-box module
     - Store the results in a dict: { uid: numpy_array(128,) }
     - Persist this dict to disk as a pickle file (face_cache.pkl)

  2. On subsequent startups:
     - Load the pickle file from disk → encodings are ready instantly
     - No need to re-fetch images or re-run the neural network

  3. On each login attempt:
     - Only compute ONE encoding (the webcam frame)
     - Compare it against the cached encodings using face_recognition.face_distance()
     - This reduces login from O(N * neural_net) to O(1 * neural_net + N * vector_math)

  4. Cache invalidation:
     - If new students are added to MongoDB, call rebuild_cache()
     - The /api/admin/rebuild-cache endpoint triggers this manually

WHAT'S CACHED (and why):
  - We cache the ENCODINGS (128-dimension float vectors), NOT the raw images.
  - Each encoding is just 128 floats ≈ 1 KB per student.
  - 200 students ≈ 200 KB total — trivially small.
  - The expensive part (neural network inference) is what we skip.

WHY PICKLE:
  - numpy arrays serialize/deserialize efficiently with pickle
  - The cache file is local and trusted (not user-supplied), so pickle is safe
  - Alternative: save as .npz, but pickle preserves the uid→encoding mapping directly
"""

import os
import pickle
import logging
import time
import threading
from typing import Dict, Optional

import numpy as np
import face_recognition

from utils.facial_recognition_module import get_face_encoding
from backend.db import get_all_profile_images

logger = logging.getLogger(__name__)

# Path to the persistent cache file — stored in the project root
# os.path.dirname(__file__)            → /path/to/backend/
# os.path.dirname(that)                → /path/to/project-root/
CACHE_DIR = os.path.dirname(os.path.dirname(__file__))
CACHE_FILE = os.path.join(CACHE_DIR, "face_cache.pkl")


# ─── In-memory cache (loaded once, used on every login) ────────────────────────

# This dict lives in memory for the lifetime of the server process.
# Structure: { "2025101001": numpy.array([0.12, -0.34, ...]), ... }
_encoding_cache: Dict[str, np.ndarray] = {}


def _load_cache_from_disk() -> Dict[str, np.ndarray]:
    """
    Load previously computed face encodings from the pickle file.
    Returns an empty dict if the file doesn't exist or is corrupted.
    """
    if not os.path.exists(CACHE_FILE):
        logger.info("No cache file found at %s", CACHE_FILE)
        return {}

    try:
        with open(CACHE_FILE, "rb") as f:
            data = pickle.load(f)
        logger.info(
            "Loaded face encoding cache from disk: %d entries", len(data)
        )
        return data
    except Exception as e:
        logger.warning("Failed to load cache file (will rebuild): %s", e)
        return {}


def _save_cache_to_disk(cache: Dict[str, np.ndarray]) -> None:
    """Persist the encoding cache to disk so it survives server restarts."""
    try:
        with open(CACHE_FILE, "wb") as f:
            pickle.dump(cache, f)
        logger.info(
            "Saved face encoding cache to disk: %d entries", len(cache)
        )
    except Exception as e:
        logger.error("Failed to save cache file: %s", e)


def rebuild_cache() -> int:
    """
    Rebuild the entire face encoding cache from MongoDB.

    This is the EXPENSIVE operation — it:
      1. Fetches all profile images from MongoDB
      2. Runs the neural network on each image to extract the 128-d encoding
      3. Stores results in memory AND on disk

    Returns:
      The number of faces successfully encoded.

    WHEN TO CALL THIS:
      - On first server start (if no cache file exists)
      - When new students are added to the database
      - Via the /api/admin/rebuild-cache endpoint
    """
    global _encoding_cache

    logger.info("Rebuilding face encoding cache from MongoDB...")
    start_time = time.time()

    # Step 1: Fetch all raw images from MongoDB
    db_images = get_all_profile_images()
    if not db_images:
        logger.warning("No profile images found in MongoDB — cache is empty")
        _encoding_cache = {}
        _save_cache_to_disk(_encoding_cache)
        return 0

    # Step 2: Compute face encodings (the slow part — neural network inference)
    new_cache: Dict[str, np.ndarray] = {}
    failed = 0

    for uid, image_data in db_images.items():
        encoding = get_face_encoding(image_data)
        if encoding is not None:
            new_cache[uid] = encoding
        else:
            failed += 1
            logger.warning("No face detected for uid=%s (skipped)", uid)

    # Step 3: Store in memory and persist to disk
    _encoding_cache = new_cache
    _save_cache_to_disk(_encoding_cache)

    elapsed = time.time() - start_time
    logger.info(
        "Cache rebuilt in %.1fs: %d encoded, %d failed (no face detected)",
        elapsed, len(new_cache), failed
    )
    return len(new_cache)


def initialize_cache() -> None:
    """
    Called once at server startup.

    Strategy:
      1. Try to load from disk (instant — no neural network needed)
      2. If no cache file exists, kick off rebuild in a BACKGROUND THREAD
         so the server starts immediately. Login falls back to the slow
         uncached path until the cache is ready.
    """
    global _encoding_cache

    _encoding_cache = _load_cache_from_disk()

    if not _encoding_cache:
        logger.info("No cached encodings — building in background thread...")
        thread = threading.Thread(target=rebuild_cache, daemon=True)
        thread.start()
    else:
        logger.info(
            "Face encoding cache ready: %d entries (loaded from disk)",
            len(_encoding_cache)
        )


def find_match_cached(login_image_data) -> Optional[str]:
    """
    Drop-in replacement for find_closest_match() that uses cached encodings.

    Instead of:
      find_closest_match(login_frame, db_images)
        → encodes login_frame (1 neural net run)
        → encodes EVERY db image (N neural net runs)  ← THIS IS SLOW
        → compares distances

    We do:
      find_match_cached(login_frame)
        → encodes login_frame (1 neural net run)
        → compares against PRE-COMPUTED cached encodings (just vector math)

    The face_recognition.face_distance() function computes Euclidean distance
    between 128-d vectors — this is pure NumPy math, not neural network
    inference. It runs in microseconds per comparison.

    Returns:
      The matched uid string, or None if no match.
    """
    if not _encoding_cache:
        logger.warning("Face cache is empty — cannot match")
        return None

    # Step 1: Encode the login webcam frame (ONE neural network run)
    print("Processing login frame...")
    login_encoding = get_face_encoding(login_image_data)

    if login_encoding is None:
        print("No face detected in login frame.")
        return None

    # Step 2: Compare against ALL cached encodings using vectorised NumPy math
    # Prepare parallel arrays: uids and their corresponding encodings
    uids = list(_encoding_cache.keys())
    known_encodings = list(_encoding_cache.values())

    print(f"Comparing against {len(uids)} cached encodings...")

    # face_recognition.face_distance() returns an array of distances
    # This is a single vectorised operation — extremely fast
    distances = face_recognition.face_distance(known_encodings, login_encoding)

    # Find the closest match
    best_index = np.argmin(distances)
    best_distance = distances[best_index]

    threshold = 0.5
    if best_distance <= threshold:
        matched_uid = uids[best_index]
        print(f"Match found: UID={matched_uid}  distance={best_distance:.3f}")
        return matched_uid

    print(
        f"No match found. Closest distance was {best_distance:.3f} "
        f"(threshold is <= {threshold})"
    )
    return None


def get_cache_stats() -> dict:
    """Return cache statistics for debugging / admin endpoints."""
    return {
        "cached_entries": len(_encoding_cache),
        "cache_file_exists": os.path.exists(CACHE_FILE),
        "cache_file_size_kb": (
            round(os.path.getsize(CACHE_FILE) / 1024, 1)
            if os.path.exists(CACHE_FILE) else 0
        ),
        "cached_uids": list(_encoding_cache.keys())
    }
