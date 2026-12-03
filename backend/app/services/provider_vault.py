import json
import sqlite3
from cryptography.fernet import Fernet
import os
from typing import Dict, List, Optional

from backend.app.db.init_db import init_db

SECRET_KEY_PATH = "/home/ubuntu/MovieAIProducer/backend/app/db/secret.key"
DB_PATH = "/home/ubuntu/MovieAIProducer/backend/app/db/storage.sqlite"

def get_cipher() -> Fernet:
    if not os.path.exists(SECRET_KEY_PATH):
        # In production this should be set via environment variable
        key = Fernet.generate_key()
        with open(SECRET_KEY_PATH, "wb") as f:
            f.write(key)
    with open(SECRET_KEY_PATH, "rb") as f:
        key = f.read()
    return Fernet(key)

def encrypt_key(plain_key: str) -> str:
    cipher = get_cipher()
    return cipher.encrypt(plain_key.encode()).decode()

def decrypt_key(encrypted_key: str) -> str:
    cipher = get_cipher()
    return cipher.decrypt(encrypted_key.encode()).decode()

def mask_api_key(value: str) -> str:
    if not value:
        return ""
    if len(value) <= 8:
        return "••••"
    return f"{value[:4]}••••{value[-4:]}"


def get_provider_credential(provider_key: str) -> Optional[dict]:
    init_db()
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    cursor.execute("SELECT encrypted_key, base_url_override, extra_config_json FROM user_provider_credentials WHERE provider_key = ?", (provider_key,))
    row = cursor.fetchone()
    conn.close()

    if not row:
        return None

    return {
        "api_key": decrypt_key(row[0]),
        "base_url_override": row[1],
        "extra_config_json": row[2]
    }


def save_provider_credential(provider_key: str, api_key: str, base_url_override: Optional[str], extra_config: Dict) -> None:
    init_db()
    encrypted_key = encrypt_key(api_key)
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    cursor.execute(
        "INSERT OR REPLACE INTO user_provider_credentials "
        "(provider_key, encrypted_key, base_url_override, extra_config_json) "
        "VALUES (?, ?, ?, ?)",
        (provider_key, encrypted_key, base_url_override, json.dumps(extra_config)),
    )
    conn.commit()
    conn.close()


def list_configured_provider_keys() -> List[str]:
    init_db()
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    cursor.execute("SELECT provider_key FROM user_provider_credentials")
    rows = cursor.fetchall()
    conn.close()
    return [row[0] for row in rows]
