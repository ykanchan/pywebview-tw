"""
Credential Manager for S3 Sync

Manages encrypted storage of S3 credentials using Fernet symmetric encryption.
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
    """Manages encrypted S3 credentials storage."""

    def __init__(self, db_path: Path):
        """Initialize with path to s3_config.db.

        Args:
            db_path: Path to the SQLite database file for S3 configuration
        """
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_database()

    def _init_database(self):
        """Initialize the database schema."""
        conn = sqlite3.connect(str(self.db_path))
        cursor = conn.cursor()

        # S3 credentials table (singleton row)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS s3_credentials (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                access_key_encrypted BLOB NOT NULL,
                secret_key_encrypted BLOB NOT NULL,
                region TEXT DEFAULT 'us-east-1',
                bucket_name TEXT NOT NULL,
                salt BLOB NOT NULL,
                password_hash TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
        """)

        # Per-wiki S3 configuration
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS wiki_s3_config (
                wiki_id TEXT PRIMARY KEY,
                s3_enabled INTEGER DEFAULT 0,
                s3_path_prefix TEXT,
                last_registry_sync TEXT,
                poll_interval_seconds INTEGER DEFAULT 30,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
        """)

        conn.commit()
        conn.close()

    def _derive_key(self, password: str, salt: bytes) -> bytes:
        """Derive encryption key from password using PBKDF2.

        Args:
            password: User's master password
            salt: Random salt for key derivation

        Returns:
            32-byte key suitable for Fernet encryption
        """
        kdf = PBKDF2HMAC(
            algorithm=hashes.SHA256(),
            length=32,
            salt=salt,
            iterations=480000,  # OWASP recommended minimum
            backend=default_backend()  # Required for older cryptography versions
        )
        key = base64.urlsafe_b64encode(kdf.derive(password.encode()))
        return key

    def _hash_password(self, password: str, salt: bytes) -> str:
        """Create a hash of the password for validation.

        Args:
            password: User's master password
            salt: Salt used for hashing

        Returns:
            Hex-encoded hash string
        """
        return hashlib.pbkdf2_hmac(
            'sha256',
            password.encode(),
            salt,
            100000  # Separate iteration count for validation hash
        ).hex()

    def credentials_exist(self) -> bool:
        """Check if S3 credentials are configured.

        Returns:
            True if credentials exist, False otherwise
        """
        conn = sqlite3.connect(str(self.db_path))
        cursor = conn.cursor()
        cursor.execute("SELECT COUNT(*) FROM s3_credentials WHERE id = 1")
        count = cursor.fetchone()[0]
        conn.close()
        return count > 0

    def validate_password(self, master_password: str) -> bool:
        """Validate master password against stored hash.

        Args:
            master_password: Password to validate

        Returns:
            True if password is correct, False otherwise
        """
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
        master_password: str
    ) -> dict:
        """Encrypt and store S3 credentials.

        Args:
            access_key: AWS Access Key ID
            secret_key: AWS Secret Access Key
            bucket: S3 bucket name
            region: AWS region
            master_password: Password to encrypt credentials

        Returns:
            dict with success status
        """
        # Generate random salt
        salt = os.urandom(16)

        # Derive encryption key
        key = self._derive_key(master_password, salt)
        fernet = Fernet(key)

        # Encrypt credentials
        access_key_encrypted = fernet.encrypt(access_key.encode())
        secret_key_encrypted = fernet.encrypt(secret_key.encode())

        # Hash password for validation
        password_hash = self._hash_password(master_password, salt)

        now = datetime.utcnow().isoformat() + 'Z'

        conn = sqlite3.connect(str(self.db_path))
        cursor = conn.cursor()

        # Use REPLACE to update existing or insert new
        cursor.execute("""
            REPLACE INTO s3_credentials (
                id, access_key_encrypted, secret_key_encrypted,
                region, bucket_name, salt, password_hash,
                created_at, updated_at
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
        """Decrypt and return S3 credentials.

        Args:
            master_password: Password to decrypt credentials

        Returns:
            dict with credentials or error

        Raises:
            ValueError: If password is incorrect or credentials don't exist
        """
        if not self.credentials_exist():
            raise ValueError("No S3 credentials configured")

        conn = sqlite3.connect(str(self.db_path))
        cursor = conn.cursor()
        cursor.execute("""
            SELECT access_key_encrypted, secret_key_encrypted,
                   region, bucket_name, salt, password_hash
            FROM s3_credentials WHERE id = 1
        """)
        row = cursor.fetchone()
        conn.close()

        if not row:
            raise ValueError("No S3 credentials configured")

        (access_key_encrypted, secret_key_encrypted,
         region, bucket, salt, stored_hash) = row

        # Validate password
        computed_hash = self._hash_password(master_password, salt)
        if computed_hash != stored_hash:
            raise ValueError("Invalid master password")

        # Derive key and decrypt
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
            "region": region
        }

    def get_config_without_secrets(self) -> dict:
        """Get S3 configuration without sensitive data.

        Returns:
            dict with bucket and region, or empty dict if not configured
        """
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
        """Delete stored S3 credentials.

        Returns:
            dict with success status
        """
        conn = sqlite3.connect(str(self.db_path))
        cursor = conn.cursor()
        cursor.execute("DELETE FROM s3_credentials WHERE id = 1")
        conn.commit()
        conn.close()
        return {"success": True}

    # Per-wiki S3 configuration methods

    def get_wiki_s3_config(self, wiki_id: str) -> dict:
        """Get S3 configuration for a specific wiki.

        Args:
            wiki_id: Wiki identifier

        Returns:
            dict with wiki S3 settings
        """
        conn = sqlite3.connect(str(self.db_path))
        cursor = conn.cursor()
        cursor.execute("""
            SELECT s3_enabled, s3_path_prefix, last_registry_sync, poll_interval_seconds
            FROM wiki_s3_config WHERE wiki_id = ?
        """, (wiki_id,))
        row = cursor.fetchone()
        conn.close()

        if not row:
            return {
                "wiki_id": wiki_id,
                "s3_enabled": False,
                "s3_path_prefix": f"wikis/{wiki_id}",
                "last_registry_sync": None,
                "poll_interval_seconds": 30
            }

        return {
            "wiki_id": wiki_id,
            "s3_enabled": bool(row[0]),
            "s3_path_prefix": row[1] or f"wikis/{wiki_id}",
            "last_registry_sync": row[2],
            "poll_interval_seconds": row[3] or 30
        }

    def set_wiki_s3_enabled(self, wiki_id: str, enabled: bool) -> dict:
        """Enable or disable S3 sync for a specific wiki.

        Args:
            wiki_id: Wiki identifier
            enabled: Whether to enable S3 sync

        Returns:
            dict with success status
        """
        now = datetime.utcnow().isoformat() + 'Z'

        conn = sqlite3.connect(str(self.db_path))
        cursor = conn.cursor()

        # Check if config exists
        cursor.execute("SELECT wiki_id FROM wiki_s3_config WHERE wiki_id = ?", (wiki_id,))
        exists = cursor.fetchone() is not None

        if exists:
            cursor.execute("""
                UPDATE wiki_s3_config
                SET s3_enabled = ?, updated_at = ?
                WHERE wiki_id = ?
            """, (1 if enabled else 0, now, wiki_id))
        else:
            cursor.execute("""
                INSERT INTO wiki_s3_config (
                    wiki_id, s3_enabled, s3_path_prefix,
                    poll_interval_seconds, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?)
            """, (wiki_id, 1 if enabled else 0, f"wikis/{wiki_id}", 30, now, now))

        conn.commit()
        conn.close()

        return {"success": True, "wiki_id": wiki_id, "s3_enabled": enabled}

    def update_wiki_last_sync(self, wiki_id: str) -> dict:
        """Update the last registry sync timestamp for a wiki.

        Args:
            wiki_id: Wiki identifier

        Returns:
            dict with success status
        """
        now = datetime.utcnow().isoformat() + 'Z'

        conn = sqlite3.connect(str(self.db_path))
        cursor = conn.cursor()
        cursor.execute("""
            UPDATE wiki_s3_config
            SET last_registry_sync = ?, updated_at = ?
            WHERE wiki_id = ?
        """, (now, now, wiki_id))
        conn.commit()
        conn.close()

        return {"success": True, "last_registry_sync": now}

    def get_all_s3_enabled_wikis(self) -> list:
        """Get all wikis with S3 sync enabled.

        Returns:
            List of wiki IDs with S3 enabled
        """
        conn = sqlite3.connect(str(self.db_path))
        cursor = conn.cursor()
        cursor.execute("""
            SELECT wiki_id FROM wiki_s3_config WHERE s3_enabled = 1
        """)
        rows = cursor.fetchall()
        conn.close()

        return [row[0] for row in rows]
