"""Tiddler storage module for managing TiddlyWiki tiddlers in SQLite."""

import hashlib
import sqlite3
import threading
import json
from pathlib import Path
from datetime import datetime
from typing import Callable, Optional


class TiddlerStore:
    """Manages tiddler storage in SQLite database for a specific wiki."""

    def __init__(self, wiki_id: str, wiki_dir: Path):
        """Initialize TiddlerStore for a specific wiki.

        Args:
            wiki_id: UUID of the wiki
            wiki_dir: Directory where the wiki files are stored
        """
        self.wiki_id = wiki_id
        self.wiki_dir = Path(wiki_dir)

        # Path to the persistent SQLite database file (stored alongside wiki HTML)
        self.db_path = self.wiki_dir / f"{wiki_id}_tiddlers.db"

        # Initialize file-based SQLite database
        self.db_conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        # Use RLock (reentrant lock) to allow the same thread to acquire it multiple times
        self.db_lock = threading.RLock()

        # Sync callbacks for S3 integration
        self._sync_callbacks: list[tuple[Callable, list[str]]] = []

        self._init_database()

        print(f"[TiddlerStore] Using persistent DB at: {self.db_path}")

    def _iso_to_tiddlywiki_timestamp(self, iso_timestamp: str) -> str:
        """Convert ISO timestamp to TiddlyWiki timestamp format.

        Args:
            iso_timestamp: ISO format timestamp (e.g., '2026-01-06T22:54:28.206Z')

        Returns:
            str: TiddlyWiki format timestamp (e.g., '20260106225428206')
        """
        try:
            # Parse ISO timestamp
            dt = datetime.fromisoformat(iso_timestamp.replace("Z", "+00:00"))

            # Format as TiddlyWiki timestamp: YYYYMMDDHHMMSSmmm
            tw_timestamp = dt.strftime("%Y%m%d%H%M%S") + f"{dt.microsecond // 1000:03d}"

            return tw_timestamp
        except Exception as e:
            print(f"[TiddlerStore] Error converting timestamp '{iso_timestamp}': {e}")
            # Return original timestamp as fallback
            return iso_timestamp

    def _init_database(self):
        """Initialize the SQLite database with 2-column JSON1 schema."""
        with self.db_lock:
            cursor = self.db_conn.cursor()

            # Create tiddlers table with JSON type for tiddler data
            cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS tiddlers (
                    title TEXT PRIMARY KEY,
                    tiddler_data JSON NOT NULL
                )
            """
            )

            # Create an index on the modified field extracted from JSON for efficient sync queries
            # This allows fast queries like: WHERE json_extract(tiddler_data, '$.modified') > ?
            cursor.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_tiddler_modified
                ON tiddlers(json_extract(tiddler_data, '$.modified'))
                """
            )

            # Create metadata table to track HTML save timestamps
            cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS wiki_metadata (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                )
                """
            )

            # S3 sync tables

            # Track S3 object ETags for efficient change detection
            cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS s3_etag_cache (
                    title_hash TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    local_etag TEXT,
                    remote_etag TEXT,
                    last_sync_time TEXT,
                    sync_status TEXT DEFAULT 'synced'
                )
                """
            )

            cursor.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_s3_etag_sync_status
                ON s3_etag_cache(sync_status)
                """
            )

            # Queue for offline changes to sync when back online
            cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS offline_queue (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    title TEXT NOT NULL,
                    operation TEXT NOT NULL,
                    tiddler_data JSON,
                    queued_at TEXT NOT NULL,
                    retry_count INTEGER DEFAULT 0,
                    last_error TEXT,
                    UNIQUE(title, operation)
                )
                """
            )

            cursor.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_offline_queue_queued_at
                ON offline_queue(queued_at)
                """
            )

            # Store conflicting versions for resolution
            cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS conflicts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    title TEXT NOT NULL UNIQUE,
                    local_version JSON NOT NULL,
                    remote_version JSON NOT NULL,
                    local_modified TEXT,
                    remote_modified TEXT,
                    detected_at TEXT NOT NULL,
                    resolved INTEGER DEFAULT 0,
                    resolution TEXT
                )
                """
            )

            self.db_conn.commit()
            print(f"[TiddlerStore] Initialized SQLite DB for wiki {self.wiki_id}")

    def record_html_save(self):
        """Record the timestamp when the HTML file was saved.

        This timestamp is used on first sync to determine which tiddlers
        were modified after the HTML save (avoiding redundant loads).
        """
        with self.db_lock:
            cursor = self.db_conn.cursor()

            # Get current time in TiddlyWiki format
            now = datetime.utcnow()
            tw_timestamp = (
                now.strftime("%Y%m%d%H%M%S") + f"{now.microsecond // 1000:03d}"
            )

            cursor.execute(
                """
                REPLACE INTO wiki_metadata (key, value)
                VALUES ('last_html_save', ?)
                """,
                (tw_timestamp,),
            )
            self.db_conn.commit()
            print(f"[TiddlerStore] Recorded HTML save at: {tw_timestamp}")

    def get_last_html_save(self) -> str:
        """Get the timestamp of the last HTML save.

        Returns:
            str: TiddlyWiki format timestamp, or None if never saved
        """
        with self.db_lock:
            cursor = self.db_conn.cursor()
            cursor.execute(
                "SELECT value FROM wiki_metadata WHERE key = 'last_html_save'"
            )
            row = cursor.fetchone()
            return row[0] if row else None

    def get_tiddler(self, title: str) -> str:
        """Get a tiddler from the database.

        Args:
            title: Tiddler title

        Returns:
            str: Tiddler data as JSON string, or None if not found
        """
        with self.db_lock:
            cursor = self.db_conn.cursor()
            cursor.execute(
                "SELECT tiddler_data FROM tiddlers WHERE title = ?",
                (title,),
            )
            row = cursor.fetchone()

            if row:
                # Return the JSON string directly - no need to parse
                return row[0]
            return None

    def put_tiddler(self, title: str, tiddler_json: str, source: str = 'tiddlywiki') -> dict:
        """Create or update a tiddler in the database.

        Args:
            title: Tiddler title
            tiddler_json: Tiddler data as JSON string (from TiddlyWiki's getTiddlerAsJson)
            source: Where this change originated ('tiddlywiki', 's3', 'initial')
                   Used to prevent sync loops - only 'tiddlywiki' changes trigger S3 sync

        Returns:
            dict: Success status
        """
        with self.db_lock:
            cursor = self.db_conn.cursor()

            # SQLite's json() function validates and stores the JSON
            # No need to parse and re-serialize - pass string directly
            cursor.execute(
                """
                REPLACE INTO tiddlers (title, tiddler_data)
                VALUES (?, json(?))
                """,
                (title, tiddler_json),
            )
            self.db_conn.commit()

            print(f"[TiddlerStore] Saved tiddler: {title} (source: {source})")

        # Trigger sync callbacks only for tiddlywiki-originated changes
        # This prevents sync loops (S3->SQLite->S3)
        if source == 'tiddlywiki':
            self._trigger_sync_callbacks('put', title, tiddler_json)

        return {"success": True}

    def delete_tiddler(self, title: str, source: str = 'tiddlywiki') -> bool:
        """Delete a tiddler from the database.

        Args:
            title: Tiddler title
            source: Where this change originated ('tiddlywiki', 's3', 'initial')
                   Used to prevent sync loops - only 'tiddlywiki' changes trigger S3 sync

        Returns:
            bool: True if tiddler was deleted, False if it didn't exist
        """
        with self.db_lock:
            cursor = self.db_conn.cursor()
            cursor.execute("DELETE FROM tiddlers WHERE title = ?", (title,))
            self.db_conn.commit()

            deleted = cursor.rowcount > 0
            if deleted:
                print(f"[TiddlerStore] Deleted tiddler: {title} (source: {source})")

        # Trigger sync callbacks only for tiddlywiki-originated changes
        if deleted and source == 'tiddlywiki':
            self._trigger_sync_callbacks('delete', title)

        return deleted

    def get_updated_tiddlers(
        self, since_timestamp: str = None, current_tiddlers: list = None
    ) -> dict:
        """Get tiddlers that have been modified or deleted since a given timestamp.

        Uses json_extract to query the 'modified' field from within the JSON data.

        On first sync (when since_timestamp is None), uses the last HTML save timestamp
        as the baseline to avoid loading tiddlers that are already in the HTML file.

        This function reports SQLite→TiddlyWiki changes only:
        - Modifications: Tiddlers in SQLite that were modified since last sync
        - Deletions: Tiddlers that exist in TiddlyWiki but were deleted from SQLite (external deletions)

        Args:
            since_timestamp: TiddlyWiki timestamp format (e.g., '20260106120000000')
                           or ISO format. If None, uses last HTML save timestamp.
            current_tiddlers: List of tiddler titles currently loaded in TiddlyWiki.
                            Used for deletion detection. If None, deletions won't be detected.

        Returns:
            dict: {
                'modifications': [list of tiddler titles that were modified in SQLite],
                'deletions': [list of tiddler titles that were deleted from SQLite]
            }
        """
        with self.db_lock:
            cursor = self.db_conn.cursor()

            if since_timestamp is None:
                # First sync after HTML load - use last HTML save timestamp as baseline
                # This avoids loading tiddlers that are already embedded in the HTML file
                last_html_save = self.get_last_html_save()

                if last_html_save is None:
                    # No HTML save recorded yet - return all tiddlers
                    # (New database or pre-existing database before this feature)
                    print(
                        "[TiddlerStore] First sync, no HTML save recorded - returning all tiddlers"
                    )
                    cursor.execute(
                        "SELECT title FROM tiddlers WHERE title NOT LIKE '$:/%'"
                    )
                    rows = cursor.fetchall()
                    modifications = [row[0] for row in rows]
                    print(f"[TiddlerStore] Found {len(modifications)} tiddlers")
                    return {"modifications": modifications, "deletions": []}

                # Return tiddlers modified AFTER the last HTML save
                print(
                    f"[TiddlerStore] First sync, using last HTML save as baseline: {last_html_save}"
                )
                cursor.execute(
                    """
                    SELECT title FROM tiddlers
                    WHERE json_extract(tiddler_data, '$.modified') > ?
                    AND title NOT LIKE '$:/%'
                    """,
                    (last_html_save,),
                )
                rows = cursor.fetchall()
                modifications = [row[0] for row in rows]
                print(
                    f"[TiddlerStore] Found {len(modifications)} tiddlers modified after HTML save"
                )

                # Detect deletions
                deletions = self._detect_deletions(cursor, current_tiddlers)

                return {"modifications": modifications, "deletions": deletions}
            else:
                # Subsequent syncs - use provided timestamp
                # Convert ISO timestamp to TiddlyWiki format for comparison
                tw_timestamp = self._iso_to_tiddlywiki_timestamp(since_timestamp)

                cursor.execute(
                    """
                    SELECT title FROM tiddlers
                    WHERE json_extract(tiddler_data, '$.modified') > ?
                    AND title NOT LIKE '$:/%'
                    """,
                    (tw_timestamp,),
                )
                rows = cursor.fetchall()
                modifications = [row[0] for row in rows]

                # Detect deletions
                deletions = self._detect_deletions(cursor, current_tiddlers)

                return {"modifications": modifications, "deletions": deletions}

    def _detect_deletions(self, cursor, current_tiddlers: list) -> list:
        """Detect tiddlers that were deleted from SQLite (external deletions).

        Reports SQLite→TiddlyWiki deletions: tiddlers that TiddlyWiki has in memory
        but are missing from SQLite (were deleted externally from the database).

        System tiddlers ($:/) are excluded as they are stored but not synced back.

        Args:
            cursor: Database cursor
            current_tiddlers: List of tiddler titles currently loaded in TiddlyWiki

        Returns:
            list: Titles of tiddlers that exist in TiddlyWiki but not in SQLite (were deleted from SQLite)
        """
        if current_tiddlers is None:
            # No current tiddlers provided - can't detect deletions
            return []

        # Get non-system tiddler titles from SQLite (exclude $:/)
        # System tiddlers are stored but never synced back, so ignore them for deletion detection
        cursor.execute("SELECT title FROM tiddlers WHERE title NOT LIKE '$:/%'")
        rows = cursor.fetchall()
        sqlite_tiddlers = set(row[0] for row in rows)

        # Filter out system tiddlers from current_tiddlers as well
        current_set = set(t for t in current_tiddlers if not t.startswith("$:/"))

        # Tiddlers in TiddlyWiki but NOT in SQLite were deleted from SQLite (external deletion)
        # This reports SQLite→TiddlyWiki changes (what TiddlyWiki needs to know about)
        deletions = list(current_set - sqlite_tiddlers)

        if deletions:
            print(
                f"[TiddlerStore] Detected {len(deletions)} external SQLite deletions: {deletions[:5]}"
            )

        return deletions

    def get_all_tiddlers_as_list(self) -> list:
        """Get all tiddlers as a list of dictionaries for HTML injection.

        Returns:
            list: List of tiddler dictionaries (parsed from JSON)
        """
        with self.db_lock:
            cursor = self.db_conn.cursor()
            cursor.execute("SELECT tiddler_data FROM tiddlers")
            rows = cursor.fetchall()

            tiddlers = []
            for row in rows:
                try:
                    # Parse the JSON string to a dictionary
                    tiddler_dict = json.loads(row[0])
                    tiddlers.append(tiddler_dict)
                except json.JSONDecodeError as e:
                    print(f"[TiddlerStore] Error parsing tiddler JSON: {e}")
                    continue

            print(
                f"[TiddlerStore] Retrieved {len(tiddlers)} tiddlers for HTML injection"
            )
            return tiddlers

    # =========================================================================
    # Sync Callback Methods
    # =========================================================================

    def register_sync_callback(
        self, callback: Callable, events: Optional[list[str]] = None
    ):
        """Register a callback for sync events.

        Args:
            callback: Function to call on sync events. Signature: (event, title, data=None)
            events: List of events to listen for: ['put', 'delete', 'all']
                   Default is ['all'] which triggers on all events.
        """
        if events is None:
            events = ['all']
        self._sync_callbacks.append((callback, events))
        print(f"[TiddlerStore] Registered sync callback for events: {events}")

    def unregister_sync_callback(self, callback: Callable):
        """Unregister a sync callback.

        Args:
            callback: The callback function to remove
        """
        self._sync_callbacks = [
            (cb, events) for cb, events in self._sync_callbacks if cb != callback
        ]

    def _trigger_sync_callbacks(
        self, event: str, title: str, data: Optional[str] = None
    ):
        """Trigger registered sync callbacks.

        Args:
            event: The event type ('put' or 'delete')
            title: The tiddler title
            data: The tiddler data (for 'put' events)
        """
        print(f"[TiddlerStore] _trigger_sync_callbacks: event={event}, title={title}, num_callbacks={len(self._sync_callbacks)}")
        for callback, events in self._sync_callbacks:
            if 'all' in events or event in events:
                try:
                    print(f"[TiddlerStore] Invoking callback for: {title}")
                    callback(event, title, data)
                except Exception as e:
                    print(f"[TiddlerStore] Sync callback error: {e}")
                    import traceback
                    traceback.print_exc()

    # =========================================================================
    # S3 ETag Cache Methods
    # =========================================================================

    @staticmethod
    def title_to_hash(title: str) -> str:
        """Convert tiddler title to SHA256 hash.

        Args:
            title: Tiddler title

        Returns:
            SHA256 hash of the title
        """
        return hashlib.sha256(title.encode('utf-8')).hexdigest()

    def get_etag_cache(self, title: str) -> Optional[dict]:
        """Get cached ETag info for a tiddler.

        Args:
            title: Tiddler title

        Returns:
            dict with cache info, or None if not cached
        """
        title_hash = self.title_to_hash(title)

        with self.db_lock:
            cursor = self.db_conn.cursor()
            cursor.execute(
                """
                SELECT title_hash, title, local_etag, remote_etag,
                       last_sync_time, sync_status
                FROM s3_etag_cache WHERE title_hash = ?
                """,
                (title_hash,)
            )
            row = cursor.fetchone()

            if row:
                return {
                    "title_hash": row[0],
                    "title": row[1],
                    "local_etag": row[2],
                    "remote_etag": row[3],
                    "last_sync_time": row[4],
                    "sync_status": row[5]
                }
            return None

    def update_etag_cache(
        self,
        title: str,
        local_etag: Optional[str] = None,
        remote_etag: Optional[str] = None,
        sync_status: str = 'synced'
    ):
        """Update ETag cache for a tiddler.

        Args:
            title: Tiddler title
            local_etag: ETag after local upload to S3
            remote_etag: ETag from S3 listing
            sync_status: 'synced', 'pending_push', 'pending_pull', 'conflict'
        """
        title_hash = self.title_to_hash(title)
        now = datetime.utcnow().isoformat() + 'Z'

        with self.db_lock:
            cursor = self.db_conn.cursor()
            cursor.execute(
                """
                INSERT INTO s3_etag_cache (title_hash, title, local_etag, remote_etag,
                                          last_sync_time, sync_status)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(title_hash) DO UPDATE SET
                    local_etag = COALESCE(?, local_etag),
                    remote_etag = COALESCE(?, remote_etag),
                    last_sync_time = ?,
                    sync_status = ?
                """,
                (title_hash, title, local_etag, remote_etag, now, sync_status,
                 local_etag, remote_etag, now, sync_status)
            )
            self.db_conn.commit()

    def get_all_etag_cache(self) -> dict:
        """Get all cached ETags as a dict mapping title_hash to info.

        Returns:
            dict: {title_hash: {title, local_etag, remote_etag, ...}, ...}
        """
        with self.db_lock:
            cursor = self.db_conn.cursor()
            cursor.execute(
                """
                SELECT title_hash, title, local_etag, remote_etag,
                       last_sync_time, sync_status
                FROM s3_etag_cache
                """
            )
            rows = cursor.fetchall()

            return {
                row[0]: {
                    "title_hash": row[0],
                    "title": row[1],
                    "local_etag": row[2],
                    "remote_etag": row[3],
                    "last_sync_time": row[4],
                    "sync_status": row[5]
                }
                for row in rows
            }

    def delete_etag_cache(self, title: str):
        """Delete ETag cache entry for a tiddler.

        Args:
            title: Tiddler title
        """
        title_hash = self.title_to_hash(title)

        with self.db_lock:
            cursor = self.db_conn.cursor()
            cursor.execute(
                "DELETE FROM s3_etag_cache WHERE title_hash = ?",
                (title_hash,)
            )
            self.db_conn.commit()

    # =========================================================================
    # Offline Queue Methods
    # =========================================================================

    def add_to_offline_queue(
        self, title: str, operation: str, tiddler_data: Optional[str] = None
    ):
        """Add a tiddler operation to the offline queue.

        Args:
            title: Tiddler title
            operation: 'put' or 'delete'
            tiddler_data: Tiddler JSON data (for 'put' operations)
        """
        now = datetime.utcnow().isoformat() + 'Z'

        with self.db_lock:
            cursor = self.db_conn.cursor()
            # Use REPLACE to update existing entry for same title/operation
            cursor.execute(
                """
                INSERT INTO offline_queue (title, operation, tiddler_data, queued_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(title, operation) DO UPDATE SET
                    tiddler_data = ?,
                    queued_at = ?,
                    retry_count = 0,
                    last_error = NULL
                """,
                (title, operation, tiddler_data, now, tiddler_data, now)
            )
            self.db_conn.commit()
            print(f"[TiddlerStore] Queued offline operation: {operation} {title}")

    def get_offline_queue(self) -> list[dict]:
        """Get all pending offline operations in order.

        Returns:
            list of dicts with operation details
        """
        with self.db_lock:
            cursor = self.db_conn.cursor()
            cursor.execute(
                """
                SELECT id, title, operation, tiddler_data, queued_at,
                       retry_count, last_error
                FROM offline_queue
                ORDER BY queued_at ASC
                """
            )
            rows = cursor.fetchall()

            return [
                {
                    "id": row[0],
                    "title": row[1],
                    "operation": row[2],
                    "tiddler_data": row[3],
                    "queued_at": row[4],
                    "retry_count": row[5],
                    "last_error": row[6]
                }
                for row in rows
            ]

    def remove_from_offline_queue(self, queue_id: int):
        """Remove an item from the offline queue.

        Args:
            queue_id: The queue item ID
        """
        with self.db_lock:
            cursor = self.db_conn.cursor()
            cursor.execute("DELETE FROM offline_queue WHERE id = ?", (queue_id,))
            self.db_conn.commit()

    def update_offline_queue_error(self, queue_id: int, error: str):
        """Update retry count and error for a queue item.

        Args:
            queue_id: The queue item ID
            error: Error message
        """
        with self.db_lock:
            cursor = self.db_conn.cursor()
            cursor.execute(
                """
                UPDATE offline_queue
                SET retry_count = retry_count + 1, last_error = ?
                WHERE id = ?
                """,
                (error, queue_id)
            )
            self.db_conn.commit()

    def get_offline_queue_count(self) -> int:
        """Get count of pending offline operations.

        Returns:
            int: Number of pending operations
        """
        with self.db_lock:
            cursor = self.db_conn.cursor()
            cursor.execute("SELECT COUNT(*) FROM offline_queue")
            return cursor.fetchone()[0]

    # =========================================================================
    # Conflict Methods
    # =========================================================================

    def store_conflict(
        self,
        title: str,
        local_version: dict,
        remote_version: dict
    ):
        """Store a sync conflict for later resolution.

        Args:
            title: Tiddler title
            local_version: Local tiddler data dict
            remote_version: Remote tiddler data dict from S3
        """
        now = datetime.utcnow().isoformat() + 'Z'
        local_json = json.dumps(local_version, ensure_ascii=False)
        remote_json = json.dumps(remote_version, ensure_ascii=False)
        local_modified = local_version.get('modified', '')
        remote_modified = remote_version.get('modified', '')

        with self.db_lock:
            cursor = self.db_conn.cursor()
            cursor.execute(
                """
                INSERT INTO conflicts (title, local_version, remote_version,
                                      local_modified, remote_modified, detected_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(title) DO UPDATE SET
                    local_version = ?,
                    remote_version = ?,
                    local_modified = ?,
                    remote_modified = ?,
                    detected_at = ?,
                    resolved = 0,
                    resolution = NULL
                """,
                (title, local_json, remote_json, local_modified, remote_modified, now,
                 local_json, remote_json, local_modified, remote_modified, now)
            )
            self.db_conn.commit()
            print(f"[TiddlerStore] Stored conflict for: {title}")

    def get_conflicts(self) -> list[dict]:
        """Get all unresolved conflicts.

        Returns:
            list of conflict dicts
        """
        with self.db_lock:
            cursor = self.db_conn.cursor()
            cursor.execute(
                """
                SELECT id, title, local_version, remote_version,
                       local_modified, remote_modified, detected_at
                FROM conflicts
                WHERE resolved = 0
                ORDER BY detected_at DESC
                """
            )
            rows = cursor.fetchall()

            return [
                {
                    "id": row[0],
                    "title": row[1],
                    "local_version": json.loads(row[2]),
                    "remote_version": json.loads(row[3]),
                    "local_modified": row[4],
                    "remote_modified": row[5],
                    "detected_at": row[6]
                }
                for row in rows
            ]

    def resolve_conflict(self, title: str, resolution: str) -> dict:
        """Resolve a conflict.

        Args:
            title: Tiddler title
            resolution: 'keep_local', 'keep_remote', or 'merge'

        Returns:
            dict with the chosen version data
        """
        with self.db_lock:
            cursor = self.db_conn.cursor()

            # Get conflict data
            cursor.execute(
                """
                SELECT local_version, remote_version
                FROM conflicts WHERE title = ? AND resolved = 0
                """,
                (title,)
            )
            row = cursor.fetchone()

            if not row:
                return {"error": "Conflict not found"}

            local_version = json.loads(row[0])
            remote_version = json.loads(row[1])

            # Mark as resolved
            cursor.execute(
                """
                UPDATE conflicts
                SET resolved = 1, resolution = ?
                WHERE title = ?
                """,
                (resolution, title)
            )
            self.db_conn.commit()

            # Return the chosen version
            if resolution == 'keep_local':
                return {"success": True, "chosen_version": local_version}
            elif resolution == 'keep_remote':
                return {"success": True, "chosen_version": remote_version}
            else:
                # For 'merge', return both for frontend handling
                return {
                    "success": True,
                    "local_version": local_version,
                    "remote_version": remote_version
                }

    def get_conflict_count(self) -> int:
        """Get count of unresolved conflicts.

        Returns:
            int: Number of unresolved conflicts
        """
        with self.db_lock:
            cursor = self.db_conn.cursor()
            cursor.execute("SELECT COUNT(*) FROM conflicts WHERE resolved = 0")
            return cursor.fetchone()[0]

    def close(self):
        """Close the database connection."""
        if hasattr(self, "db_conn"):
            self.db_conn.close()
            print(f"[TiddlerStore] Closed database for wiki {self.wiki_id}")

    def __del__(self):
        """Clean up database connection when store is destroyed."""
        self.close()
