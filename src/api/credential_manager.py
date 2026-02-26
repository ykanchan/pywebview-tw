"""
Credential Manager for S3

Manages encrypted storage of AWS credentials using Fernet symmetric encryption.
Credentials are encrypted with a key derived from the user's master password.
"""

import base64
import hashlib
import os
import sqlite3
from datetime import datetime
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC
from cryptography.hazmat.backends import default_backend


class CredentialManager:
    """Manages encrypted AWS credentials storage."""

    def __init__(self, db_path: Path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_database()

    def _init_database(self):
        """Initialize the database schema."""
        conn = sqlite3.connect(str(self.db_path))
        cursor = conn.cursor()

        # AWS credentials table (singleton row)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS s3_credentials (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                access_key_encrypted BLOB NOT NULL,
                secret_key_encrypted BLOB NOT NULL,
                region TEXT DEFAULT 'us-east-1',
                bucket_name TEXT NOT NULL,
                dynamodb_table_name TEXT DEFAULT NULL,
                salt BLOB NOT NULL,
                password_hash TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
        """)

        # Per-recipe S3 configuration
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS recipe_s3_config (
                recipe_id TEXT PRIMARY KEY,
                s3_enabled INTEGER DEFAULT 0,
                last_registry_sync TEXT,
                poll_interval_seconds INTEGER DEFAULT 30,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
        """)

        conn.commit()
        conn.close()

    def _derive_key(self, password: str, salt: bytes) -> bytes:
        """Derive encryption key from password using PBKDF2."""
        kdf = PBKDF2HMAC(
            algorithm=hashes.SHA256(),
            length=32,
            salt=salt,
            iterations=480000,
            backend=default_backend()
        )
        key = base64.urlsafe_b64encode(kdf.derive(password.encode()))
        return key

    def _hash_password(self, password: str, salt: bytes) -> str:
        """Create a hash of the password for validation."""
        return hashlib.pbkdf2_hmac(
            'sha256',
            password.encode(),
            salt,
            100000
        ).hex()

    def credentials_exist(self) -> bool:
        """Check if AWS credentials are configured."""
        conn = sqlite3.connect(str(self.db_path))
        cursor = conn.cursor()
        cursor.execute("SELECT COUNT(*) FROM s3_credentials WHERE id = 1")
        count = cursor.fetchone()[0]
        conn.close()
        return count > 0

    def validate_password(self, master_password: str) -> bool:
        """Validate master password against stored hash."""
        if not self.credentials_exist():
            return False

        conn = sqlite3.connect(str(self.db_path))
        cursor = conn.cursor()
        cursor.execute("SELECT salt, password_hash FROM s3_credentials WHERE id = 1")
        row = cursor.fetchone()
        conn.close()

        if not row:
            return False

        salt, stored_hash = row
        computed_hash = self._hash_password(master_password, salt)
        return computed_hash == stored_hash

    def store_credentials(
        self,
        access_key: str,
        secret_key: str,
        bucket: str,
        region: str,
        master_password: str,
    ) -> dict:
        """Encrypt and store AWS credentials."""
        salt = os.urandom(16)
        key = self._derive_key(master_password, salt)
        fernet = Fernet(key)

        access_key_encrypted = fernet.encrypt(access_key.encode())
        secret_key_encrypted = fernet.encrypt(secret_key.encode())
        password_hash = self._hash_password(master_password, salt)

        now = datetime.utcnow().isoformat() + 'Z'

        conn = sqlite3.connect(str(self.db_path))
        cursor = conn.cursor()

        cursor.execute("""
            REPLACE INTO s3_credentials (
                id, access_key_encrypted, secret_key_encrypted,
                region, bucket_name,
                salt, password_hash, created_at, updated_at
            ) VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            access_key_encrypted,
            secret_key_encrypted,
            region,
            bucket,
            salt,
            password_hash,
            now,
            now
        ))

        conn.commit()
        conn.close()

        return {"success": True}

    def get_credentials(self, master_password: str) -> dict:
        """Decrypt and return AWS credentials."""
        if not self.credentials_exist():
            raise ValueError("No AWS credentials configured")

        conn = sqlite3.connect(str(self.db_path))
        cursor = conn.cursor()
        cursor.execute("""
            SELECT access_key_encrypted, secret_key_encrypted,
                   region, bucket_name,
                   salt, password_hash
            FROM s3_credentials WHERE id = 1
        """)
        row = cursor.fetchone()
        conn.close()

        if not row:
            raise ValueError("No AWS credentials configured")

        (access_key_encrypted, secret_key_encrypted,
         region, bucket, salt, stored_hash) = row

        computed_hash = self._hash_password(master_password, salt)
        if computed_hash != stored_hash:
            raise ValueError("Invalid master password")

        key = self._derive_key(master_password, salt)
        fernet = Fernet(key)

        try:
            access_key = fernet.decrypt(access_key_encrypted).decode()
            secret_key = fernet.decrypt(secret_key_encrypted).decode()
        except InvalidToken:
            raise ValueError("Failed to decrypt credentials")

        return {
            "access_key": access_key,
            "secret_key": secret_key,
            "bucket": bucket,
            "region": region,
        }

    def get_config_without_secrets(self) -> dict:
        """Get configuration without sensitive data."""
        if not self.credentials_exist():
            return {"configured": False}

        conn = sqlite3.connect(str(self.db_path))
        cursor = conn.cursor()
        cursor.execute("""
            SELECT region, bucket_name, created_at, updated_at
            FROM s3_credentials WHERE id = 1
        """)
        row = cursor.fetchone()
        conn.close()

        if not row:
            return {"configured": False}

        return {
            "configured": True,
            "region": row[0],
            "bucket": row[1],
            "created_at": row[2],
            "updated_at": row[3]
        }

    def delete_credentials(self) -> dict:
        """Delete stored AWS credentials."""
        conn = sqlite3.connect(str(self.db_path))
        cursor = conn.cursor()
        cursor.execute("DELETE FROM s3_credentials WHERE id = 1")
        conn.commit()
        conn.close()
        return {"success": True}

    # =========================================================================
    # Per-recipe S3 configuration
    # =========================================================================

    def get_recipe_s3_config(self, recipe_id: str) -> dict:
        """Get S3 configuration for a specific recipe."""
        conn = sqlite3.connect(str(self.db_path))
        cursor = conn.cursor()
        cursor.execute("""
            SELECT s3_enabled, last_registry_sync, poll_interval_seconds
            FROM recipe_s3_config WHERE recipe_id = ?
        """, (recipe_id,))
        row = cursor.fetchone()
        conn.close()

        if not row:
            return {
                "recipe_id": recipe_id,
                "s3_enabled": False,
                "last_registry_sync": None,
                "poll_interval_seconds": 30
            }

        return {
            "recipe_id": recipe_id,
            "s3_enabled": bool(row[0]),
            "last_registry_sync": row[1],
            "poll_interval_seconds": row[2] or 30
        }

    def set_recipe_s3_enabled(self, recipe_id: str, enabled: bool) -> dict:
        """Enable or disable S3 sync for a specific recipe."""
        now = datetime.utcnow().isoformat() + 'Z'

        conn = sqlite3.connect(str(self.db_path))
        cursor = conn.cursor()

        cursor.execute("SELECT recipe_id FROM recipe_s3_config WHERE recipe_id = ?", (recipe_id,))
        exists = cursor.fetchone() is not None

        if exists:
            cursor.execute("""
                UPDATE recipe_s3_config
                SET s3_enabled = ?, updated_at = ?
                WHERE recipe_id = ?
            """, (1 if enabled else 0, now, recipe_id))
        else:
            cursor.execute("""
                INSERT INTO recipe_s3_config (
                    recipe_id, s3_enabled, poll_interval_seconds,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?)
            """, (recipe_id, 1 if enabled else 0, 30, now, now))

        conn.commit()
        conn.close()

        return {"success": True, "recipe_id": recipe_id, "s3_enabled": enabled}

    def update_recipe_last_sync(self, recipe_id: str) -> dict:
        """Update the last registry sync timestamp for a recipe."""
        now = datetime.utcnow().isoformat() + 'Z'

        conn = sqlite3.connect(str(self.db_path))
        cursor = conn.cursor()
        cursor.execute("""
            UPDATE recipe_s3_config
            SET last_registry_sync = ?, updated_at = ?
            WHERE recipe_id = ?
        """, (now, now, recipe_id))
        conn.commit()
        conn.close()

        return {"success": True, "last_registry_sync": now}

    def get_all_s3_enabled_recipes(self) -> list:
        """Get all recipes with S3 sync enabled."""
        conn = sqlite3.connect(str(self.db_path))
        cursor = conn.cursor()
        cursor.execute("""
            SELECT recipe_id FROM recipe_s3_config WHERE s3_enabled = 1
        """)
        rows = cursor.fetchall()
        conn.close()

        return [row[0] for row in rows]
