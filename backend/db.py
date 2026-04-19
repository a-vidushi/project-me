"""
db.py — Database Connection Layer
==================================
WHY THIS FILE EXISTS:
  The project uses "Polyglot Persistence" (Phase 1 requirement):
    - MySQL  → structured user metadata (uid, name, elo, online status)
    - MongoDB → unstructured binary blobs (profile images for facial recognition)

  This module centralises ALL database access so that routers (auth.py, ws.py)
  never create their own connections. Single source of truth for DB config.

HOW IT WORKS:
  - get_mysql_connection()   → returns a fresh mysql.connector connection
  - get_mongodb_collection() → returns the pymongo collection handle
  - get_all_profile_images() → pulls every {uid: image} pair from Mongo into a dict
    (needed by the facial recognition black-box in Phase 2)
"""

import mysql.connector          # MySQL driver — already in pyproject.toml
from pymongo import MongoClient  # MongoDB driver — already in pyproject.toml
import logging

# Import DB credentials from our central config (reads .env file)
from backend.config import (
    MYSQL_HOST, MYSQL_USER, MYSQL_PASSWORD, MYSQL_DATABASE,
    MONGO_URI, MONGO_DB, MONGO_COLLECTION
)

logger = logging.getLogger(__name__)


# ─── MySQL ──────────────────────────────────────────────────────────────────────

def get_mysql_connection():
    """
    Returns a NEW MySQL connection each time it's called.

    WHY a new connection every time?
      - Simple and safe for a small-scale project.
      - Each request gets its own connection → no threading issues.
      - The caller is responsible for calling conn.close() when done.

    In production you'd use a connection pool, but that's overkill here.
    """
    try:
        conn = mysql.connector.connect(
            host=MYSQL_HOST,
            user=MYSQL_USER,
            password=MYSQL_PASSWORD,
            database=MYSQL_DATABASE
        )
        return conn
    except mysql.connector.Error as err:
        logger.error(f"MySQL connection failed: {err}")
        raise  # Let the caller (auth.py / ws.py) decide how to handle it


# ─── MongoDB ────────────────────────────────────────────────────────────────────

def get_mongodb_collection():
    """
    Returns the MongoDB collection object for profile images.

    WHY MongoClient is created each time:
      - pymongo's MongoClient internally manages a connection pool,
        so creating a new MongoClient object is lightweight.
      - For a cleaner approach you could make this a singleton,
        but for this project scale it's fine.
    """
    try:
        client = MongoClient(MONGO_URI)
        db = client[MONGO_DB]              # Database: "arena_db"
        return db[MONGO_COLLECTION]        # Collection: "profile_images"
    except Exception as e:
        logger.error(f"MongoDB connection failed: {e}")
        raise


def get_all_profile_images() -> dict:
    """
    Fetches ALL profile images from MongoDB into a Python dict.

    Returns:
        { "2025101001": <binary image data>, "2025101002": <binary>, ... }

    WHY load everything into memory?
      - The facial_recognition_module.find_closest_match() requires a dict
        of ALL known faces to compare against the login frame.
      - With ~200 students this is a few hundred MB at most — fits in RAM.

    The scraper (scraper.py) stores documents as:
        { "uid": "2025101001", "image": Binary(...) }
    so we read those exact fields here.
    """
    collection = get_mongodb_collection()
    images_dict = {}
    try:
        # Only fetch uid and image fields, skip _id to save bandwidth
        cursor = collection.find({}, {"uid": 1, "image": 1, "_id": 0})
        for doc in cursor:
            if "uid" in doc and "image" in doc:
                images_dict[doc["uid"]] = doc["image"]
        return images_dict
    except Exception as e:
        logger.error(f"Failed to fetch images from MongoDB: {e}")
        return {}
