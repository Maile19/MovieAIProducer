import sqlite3
import os

DB_PATH = "/home/ubuntu/MovieAIProducer/backend/app/db/storage.sqlite"

def init_db():
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    
    # 1. Credentials Table
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS user_provider_credentials (
            provider_key TEXT PRIMARY KEY,
            encrypted_key TEXT NOT NULL,
            base_url_override TEXT,
            extra_config_json TEXT
        )
    """)
    
    # 2. Scene Jobs Table
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS scene_video_jobs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            project_id TEXT NOT NULL,
            scene_id TEXT NOT NULL,
            engine TEXT NOT NULL,
            provider_key TEXT NOT NULL,
            status TEXT NOT NULL,
            progress REAL DEFAULT 0.0,
            config_json TEXT,
            compiled_prompt TEXT,
            audio_path TEXT,
            video_path TEXT,
            cloud_job_id TEXT,
            error_message TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)
    
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS full_movie_exports (
            export_id TEXT PRIMARY KEY,
            project_id TEXT NOT NULL,
            status TEXT NOT NULL,
            progress REAL DEFAULT 0.0,
            scene_count INTEGER DEFAULT 0,
            video_path TEXT,
            error_message TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)

    conn.commit()
    conn.close()

if __name__ == "__main__":
    init_db()
