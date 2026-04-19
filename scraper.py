import csv 
from dotenv import load_dotenv
import os
import requests
from pymongo import MongoClient
import mysql.connector 
import bson

load_dotenv()

MYSQL_CONFIG = {
    "host": os.getenv("MYSQL_HOST"),
    "user": os.getenv("MYSQL_USER"),
    "password": os.getenv("MYSQL_PASSWORD"),
    "database": os.getenv("MYSQL_DATABASE")
}

MONGO_URI = os.getenv("MONGO_URI")
MONGO_DB = "arena_db"
MONGO_COLLECTION = "profile_images"

def getdata(filename):
    """Returns: list of tuples: (uid, name, website)"""
    with open (filename) as file:
        data = list(csv.reader(file, delimiter = ','))
    return data[1:]

def init_mysql(cursor):
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS users (
            uid VARCHAR(255) PRIMARY KEY,
            name VARCHAR(255),
            elo_rating INT DEFAULT 1200,
            is_online BOOLEAN DEFAULT FALSE
        )
    """)

def scrape_image(website_url, uid):
    url = f"https://{website_url.rstrip('/')}/images/pfp.jpg"
    try:
        response = requests.get(url, timeout=10)
        if response.status_code == 404:            
            print(f"[{uid}] 404 Not Found: {url}")
            return None
        response.raise_for_status()
        return bson.Binary(response.content)
    except requests.exceptions.Timeout:
        print(f"[{uid}] Timeout while fetching {url}")
        return None
    except requests.exceptions.RequestException as e:
        print(f"[{uid}] Request error: {e}")
        return None


def insert_mysql(cursor, uid, name):
    cursor.execute("""
        INSERT IGNORE INTO users (uid, name, elo_rating, is_online)
        VALUES (%s, %s, 1200, FALSE)
    """, (uid, name))

def upsert_mongo(collection, uid, image):
    collection.update_one(
        {"uid": uid},
        {"$set": {"uid": uid, "image": image}},
        upsert=True
    )


def process(filename):
    data = getdata(filename)

    conn = mysql.connector.connect(**MYSQL_CONFIG)
    cursor = conn.cursor()
    init_mysql(cursor)

    client = MongoClient(MONGO_URI)
    collection = client[MONGO_DB][MONGO_COLLECTION]

    success, failed = 0, 0

    for row in data:
        if len(row) < 3:
            print(f"Skipping bad row: {row}")
            continue
        uid, name, website_url = row[0].strip(), row[1].strip(), row[2].strip()

        print(f"Processing [{uid}] {name}")

        try:
            insert_mysql(cursor, uid, name)
            conn.commit()
        except Exception as e:
            print(f"[{uid}] MySQL error: {e}")
            conn.rollback()
            failed += 1
            continue

        image = scrape_image(website_url, uid)
        if image:
            try:
                upsert_mongo(collection, uid, image)
                print(f"[{uid}] Image stored in MongoDB.")
                success += 1
            except Exception as e:
                print(f"[{uid}] MongoDB error: {e}")
                failed += 1
        else:
            print(f"[{uid}] ✗ No image stored (scrape failed).")
            failed += 1

    cursor.close()
    conn.close()
    client.close()

    print(f"\nDone. Success: {success} | Failed/Skipped: {failed}")



filename = "batch_data.csv"
process(filename)