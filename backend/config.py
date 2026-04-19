import os #stdlib for env vars
from dotenv import load_dotenv #for loading env vars from .env file to os.environ

load_dotenv()

# MySQL - host user password database uri
MYSQL_HOST = os.getenv("MYSQL_HOST", "localhost")
MYSQL_USER = os.getenv("MYSQL_USER", "root")
MYSQL_PASSWORD = os.getenv("MYSQL_PASSWORD", "")
MYSQL_DATABASE = os.getenv("MYSQL_DATABASE", "arena")

# MongoDB
MONGO_URI        = os.getenv("MONGO_URI", "mongodb://localhost:27017/")
MONGO_DB         = "arena_db"          
MONGO_COLLECTION = "profile_images"

# Session secret -- long key used to encrypt cookies
SESSION_SECRET = os.getenv("SESSION_SECRET", "change-me-in-production")

