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

            # Bag-level tiddler storage for recipe cascade resolution.
            # Each row is a tiddler belonging to a specific bag.
            # The main `tiddlers` table holds the post-cascade "active" tiddlers.
            cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS bag_tiddlers (
                    bag_id TEXT NOT NULL,
                    title TEXT NOT NULL,
                    tiddler_data JSON NOT NULL,
                    PRIMARY KEY (bag_id, title)
                )
                """
            )

            cursor.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_bag_tiddlers_title
                ON bag_tiddlers(title)
                """
            )

            # S3 sync tables

            # Track S3 object ETags for efficient change detection.
            # Compound PK (bag_id, title_hash) since tiddlers are stored per-bag on S3.
            cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS s3_etag_cache (
                    bag_id TEXT NOT NULL DEFAULT '',
                    title_hash TEXT NOT NULL,
                    title TEXT NOT NULL,
                    local_etag TEXT,
                    remote_etag TEXT,
                    last_sync_time TEXT,
                    sync_status TEXT DEFAULT 'synced',
                    PRIMARY KEY (bag_id, title_hash)
                )
                """
            )

            cursor.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_s3_etag_sync_status
                ON s3_etag_cache(sync_status)
                """
            )

            # Queue for offline changes to sync when back online.
            # bag_id identifies which bag on S3 to push to.
            cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS offline_queue (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    bag_id TEXT NOT NULL DEFAULT '',
                    title TEXT NOT NULL,
                    operation TEXT NOT NULL,
                    tiddler_data JSON,
                    queued_at TEXT NOT NULL,
                    retry_count INTEGER DEFAULT 0,
                    last_error TEXT,
                    UNIQUE(bag_id, title, operation)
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

            # Cache for baked wiki HTML (singleton row via CHECK constraint)
            cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS wiki_html_cache (
                    id INTEGER PRIMARY KEY CHECK(id = 1),
                    html TEXT NOT NULL,
                    plugin_hash TEXT NOT NULL,
                    generated_at TEXT NOT NULL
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

        # Auto-invalidate HTML cache when a plugin/theme/rawmarkup tiddler is saved
        try:
            parsed = json.loads(tiddler_json)
            is_plugin_tiddler = (
                parsed.get("plugin-type")
                or "$:/tags/RawMarkup" in (parsed.get("tags") or "")
                or title.startswith("$:/themes/")
            )
            if is_plugin_tiddler:
                print(f"[TiddlerStore] Plugin tiddler modified, clearing HTML cache: {title}")
                self.clear_html_cache()
        except (json.JSONDecodeError, Exception):
            pass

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

        # Auto-invalidate HTML cache when a plugin/theme tiddler is deleted
        if deleted and (
            title.startswith("$:/plugins/")
            or title.startswith("$:/themes/")
        ):
            print(f"[TiddlerStore] Plugin/theme tiddler deleted, clearing HTML cache: {title}")
            self.clear_html_cache()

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
    # Wiki HTML Cache Methods
    # =========================================================================

    def compute_plugin_hash(self) -> str:
        """Compute a hash of all plugin/theme/rawmarkup tiddlers for cache invalidation.

        Returns:
            str: SHA256 hex digest, or empty string if no relevant tiddlers.
        """
        with self.db_lock:
            cursor = self.db_conn.cursor()
            cursor.execute(
                """
                SELECT title,
                       json_extract(tiddler_data, '$.version') as version
                FROM tiddlers
                WHERE json_extract(tiddler_data, '$."plugin-type"') IS NOT NULL
                   OR json_extract(tiddler_data, '$.tags') LIKE '%$:/tags/RawMarkup%'
                   OR title LIKE '$:/themes/%'
                ORDER BY title
                """
            )
            rows = cursor.fetchall()

        if not rows:
            return ""

        parts = [f"{title}:{version or ''}" for title, version in rows]
        combined = "|".join(parts)
        return hashlib.sha256(combined.encode("utf-8")).hexdigest()

    def get_cached_html(self, plugin_hash: str) -> Optional[str]:
        """Return cached baked HTML if plugin_hash matches.

        Args:
            plugin_hash: The current plugin hash

        Returns:
            str: Cached HTML content, or None if cache is missing or stale.
        """
        with self.db_lock:
            cursor = self.db_conn.cursor()
            cursor.execute(
                "SELECT html, plugin_hash FROM wiki_html_cache WHERE id = 1"
            )
            row = cursor.fetchone()

        if not row:
            print(f"[TiddlerStore] HTML cache empty for wiki {self.wiki_id}")
            return None

        cached_html, cached_hash = row
        if cached_hash != plugin_hash:
            print(
                f"[TiddlerStore] HTML cache stale for wiki {self.wiki_id}: "
                f"stored={cached_hash[:8]}, current={plugin_hash[:8] if plugin_hash else 'empty'}"
            )
            return None

        print(f"[TiddlerStore] HTML cache hit for wiki {self.wiki_id}")
        return cached_html

    def update_html_cache(self, html: str, plugin_hash: str):
        """Store baked HTML in the SQLite cache.

        Args:
            html: The complete baked HTML string.
            plugin_hash: The plugin hash at the time of baking.
        """
        now = datetime.utcnow().isoformat() + "Z"
        with self.db_lock:
            cursor = self.db_conn.cursor()
            cursor.execute(
                """
                INSERT INTO wiki_html_cache (id, html, plugin_hash, generated_at)
                VALUES (1, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    html = excluded.html,
                    plugin_hash = excluded.plugin_hash,
                    generated_at = excluded.generated_at
                """,
                (html, plugin_hash, now),
            )
            self.db_conn.commit()
        print(
            f"[TiddlerStore] HTML cache updated for wiki {self.wiki_id}, "
            f"hash={plugin_hash[:8] if plugin_hash else 'empty'}, size={len(html)} bytes"
        )

    def clear_html_cache(self):
        """Invalidate the HTML cache (e.g., after a plugin tiddler changes)."""
        with self.db_lock:
            cursor = self.db_conn.cursor()
            cursor.execute("DELETE FROM wiki_html_cache WHERE id = 1")
            self.db_conn.commit()
        print(f"[TiddlerStore] HTML cache cleared for wiki {self.wiki_id}")

    # =========================================================================
    # Bag Tiddler Methods (for recipe cascade resolution)
    # =========================================================================

    def put_bag_tiddler(
        self, bag_id: str, title: str, tiddler_json: str, source: str = 'tiddlywiki'
    ) -> dict:
        """Store a tiddler in a specific bag.

        Args:
            bag_id: UUID of the bag
            title: Tiddler title
            tiddler_json: Tiddler data as JSON string
            source: Where this change originated ('tiddlywiki', 's3', 'cascade')

        Returns:
            dict: Success status
        """
        with self.db_lock:
            cursor = self.db_conn.cursor()
            cursor.execute(
                """
                INSERT INTO bag_tiddlers (bag_id, title, tiddler_data)
                VALUES (?, ?, json(?))
                ON CONFLICT(bag_id, title) DO UPDATE SET
                    tiddler_data = json(excluded.tiddler_data)
                """,
                (bag_id, title, tiddler_json),
            )
            self.db_conn.commit()

        print(f"[TiddlerStore] Saved bag tiddler: {title} in bag {bag_id[:8]} (source: {source})")

        # Trigger sync callbacks for tiddlywiki-originated changes
        if source == 'tiddlywiki':
            self._trigger_sync_callbacks('put', title, tiddler_json, bag_id=bag_id)

        return {"success": True}

    def get_bag_tiddler(self, bag_id: str, title: str) -> Optional[str]:
        """Get a tiddler from a specific bag.

        Args:
            bag_id: UUID of the bag
            title: Tiddler title

        Returns:
            str: Tiddler data as JSON string, or None if not found
        """
        with self.db_lock:
            cursor = self.db_conn.cursor()
            cursor.execute(
                "SELECT tiddler_data FROM bag_tiddlers WHERE bag_id = ? AND title = ?",
                (bag_id, title),
            )
            row = cursor.fetchone()
            return row[0] if row else None

    def delete_bag_tiddler(
        self, bag_id: str, title: str, source: str = 'tiddlywiki'
    ) -> bool:
        """Delete a tiddler from a specific bag.

        Args:
            bag_id: UUID of the bag
            title: Tiddler title
            source: Where this change originated ('tiddlywiki', 's3')

        Returns:
            bool: True if tiddler was deleted
        """
        with self.db_lock:
            cursor = self.db_conn.cursor()
            cursor.execute(
                "DELETE FROM bag_tiddlers WHERE bag_id = ? AND title = ?",
                (bag_id, title),
            )
            self.db_conn.commit()
            deleted = cursor.rowcount > 0

        if deleted:
            print(f"[TiddlerStore] Deleted bag tiddler: {title} from bag {bag_id[:8]} (source: {source})")
            if source == 'tiddlywiki':
                self._trigger_sync_callbacks('delete', title, bag_id=bag_id)

        return deleted

    def get_all_bag_tiddlers(self, bag_id: str) -> list[dict]:
        """Get all tiddlers in a specific bag.

        Args:
            bag_id: UUID of the bag

        Returns:
            list: List of {"title": str, "tiddler_data": str} dicts
        """
        with self.db_lock:
            cursor = self.db_conn.cursor()
            cursor.execute(
                "SELECT title, tiddler_data FROM bag_tiddlers WHERE bag_id = ?",
                (bag_id,),
            )
            rows = cursor.fetchall()

        return [{"title": row[0], "tiddler_data": row[1]} for row in rows]

    def get_bag_contents_for_recipe(self, bag_ids: list[str]) -> dict[str, dict[str, str]]:
        """Get all tiddlers for multiple bags, structured for cascade resolution.

        Args:
            bag_ids: List of bag UUIDs

        Returns:
            dict: {bag_id: {title: tiddler_json_str, ...}, ...}
        """
        result = {bag_id: {} for bag_id in bag_ids}

        with self.db_lock:
            cursor = self.db_conn.cursor()
            placeholders = ",".join("?" for _ in bag_ids)
            cursor.execute(
                f"SELECT bag_id, title, tiddler_data FROM bag_tiddlers WHERE bag_id IN ({placeholders})",
                bag_ids,
            )
            rows = cursor.fetchall()

        for bag_id, title, tiddler_data in rows:
            result[bag_id][title] = tiddler_data

        return result

    def apply_cascade(self, cascade_result: list[tuple[str, str, str]]):
        """Replace the tiddlers table with cascade resolution results.

        The tiddlers table acts as a materialized view of the cascade.
        TiddlyWiki reads from this table unchanged.

        Args:
            cascade_result: List of (bag_id, title, tiddler_json) tuples
                           from BagRecipeManager.resolve_cascade()
        """
        with self.db_lock:
            cursor = self.db_conn.cursor()

            # Replace all tiddlers atomically
            cursor.execute("DELETE FROM tiddlers")

            for bag_id, title, tiddler_json in cascade_result:
                cursor.execute(
                    """
                    INSERT INTO tiddlers (title, tiddler_data)
                    VALUES (?, json(?))
                    """,
                    (title, tiddler_json),
                )

            self.db_conn.commit()

        print(f"[TiddlerStore] Applied cascade: {len(cascade_result)} tiddlers in materialized view")

    def find_bag_for_tiddler(self, title: str, recipe_bag_ids_ordered: list[str]) -> Optional[str]:
        """Find which bag owns a tiddler, respecting recipe priority order.

        Searches bags from highest to lowest priority (reverse order)
        to find the winning bag for a given title.

        Args:
            title: Tiddler title
            recipe_bag_ids_ordered: Bag IDs ordered by priority ascending
                                    (lowest first, highest last — as returned
                                    by BagRecipeManager.get_recipe_bags_ordered)

        Returns:
            str: bag_id of the owning bag, or None if not found in any bag
        """
        with self.db_lock:
            cursor = self.db_conn.cursor()
            # Search highest priority first
            for bag_id in reversed(recipe_bag_ids_ordered):
                cursor.execute(
                    "SELECT 1 FROM bag_tiddlers WHERE bag_id = ? AND title = ?",
                    (bag_id, title),
                )
                if cursor.fetchone():
                    return bag_id
        return None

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
        self, event: str, title: str, data: Optional[str] = None, bag_id: Optional[str] = None
    ):
        """Trigger registered sync callbacks.

        Args:
            event: The event type ('put' or 'delete')
            title: The tiddler title
            data: The tiddler data (for 'put' events)
            bag_id: The bag ID this tiddler belongs to (for bag-aware sync)
        """
        # Skip phantom tiddlers - they should not be synced to S3
        if title.startswith('$:/DeletedTiddlers/'):
            print(f"[TiddlerStore] Skipping sync callback for phantom tiddler: {title}")
            return

        # Skip conflict tiddlers - they are LOCAL-ONLY and should not be synced to S3
        if title.startswith('[CONFLICT]'):
            print(f"[TiddlerStore] Skipping sync callback for conflict tiddler: {title}")
            return

        print(f"[TiddlerStore] _trigger_sync_callbacks: event={event}, title={title}, bag_id={bag_id}, num_callbacks={len(self._sync_callbacks)}")
        for callback, events in self._sync_callbacks:
            if 'all' in events or event in events:
                try:
                    print(f"[TiddlerStore] Invoking callback for: {title}")
                    # Only pass bag_id when set, to avoid breaking existing callbacks
                    if bag_id is not None:
                        callback(event, title, data, bag_id=bag_id)
                    else:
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

    def get_etag_cache(self, title: str, bag_id: str = '') -> Optional[dict]:
        """Get cached ETag info for a tiddler.

        Args:
            title: Tiddler title
            bag_id: Bag UUID (empty string for legacy/non-bag context)

        Returns:
            dict with cache info, or None if not cached
        """
        title_hash = self.title_to_hash(title)

        with self.db_lock:
            cursor = self.db_conn.cursor()
            cursor.execute(
                """
                SELECT bag_id, title_hash, title, local_etag, remote_etag,
                       last_sync_time, sync_status
                FROM s3_etag_cache WHERE bag_id = ? AND title_hash = ?
                """,
                (bag_id, title_hash)
            )
            row = cursor.fetchone()

            if row:
                return {
                    "bag_id": row[0],
                    "title_hash": row[1],
                    "title": row[2],
                    "local_etag": row[3],
                    "remote_etag": row[4],
                    "last_sync_time": row[5],
                    "sync_status": row[6]
                }
            return None

    def update_etag_cache(
        self,
        title: str,
        local_etag: Optional[str] = None,
        remote_etag: Optional[str] = None,
        sync_status: str = 'synced',
        bag_id: str = ''
    ):
        """Update ETag cache for a tiddler.

        Args:
            title: Tiddler title
            local_etag: ETag after local upload to S3
            remote_etag: ETag from S3 listing
            sync_status: 'synced', 'pending_push', 'pending_pull', 'conflict'
            bag_id: Bag UUID (empty string for legacy/non-bag context)
        """
        title_hash = self.title_to_hash(title)
        now = datetime.utcnow().isoformat() + 'Z'

        with self.db_lock:
            cursor = self.db_conn.cursor()
            cursor.execute(
                """
                INSERT INTO s3_etag_cache (bag_id, title_hash, title, local_etag, remote_etag,
                                          last_sync_time, sync_status)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(bag_id, title_hash) DO UPDATE SET
                    local_etag = COALESCE(?, local_etag),
                    remote_etag = COALESCE(?, remote_etag),
                    last_sync_time = ?,
                    sync_status = ?
                """,
                (bag_id, title_hash, title, local_etag, remote_etag, now, sync_status,
                 local_etag, remote_etag, now, sync_status)
            )
            self.db_conn.commit()

    def get_all_etag_cache(self, bag_id: Optional[str] = None) -> dict:
        """Get cached ETags, optionally filtered by bag.

        Args:
            bag_id: If provided, only return ETags for this bag.
                    If None, return all ETags.

        Returns:
            dict: {title_hash: {bag_id, title, local_etag, remote_etag, ...}, ...}
                  Note: when bag_id is None, keys may collide if same title_hash
                  exists in multiple bags. Use bag-scoped queries for bag-aware sync.
        """
        with self.db_lock:
            cursor = self.db_conn.cursor()
            if bag_id is not None:
                cursor.execute(
                    """
                    SELECT bag_id, title_hash, title, local_etag, remote_etag,
                           last_sync_time, sync_status
                    FROM s3_etag_cache WHERE bag_id = ?
                    """,
                    (bag_id,)
                )
            else:
                cursor.execute(
                    """
                    SELECT bag_id, title_hash, title, local_etag, remote_etag,
                           last_sync_time, sync_status
                    FROM s3_etag_cache
                    """
                )
            rows = cursor.fetchall()

            return {
                row[1]: {
                    "bag_id": row[0],
                    "title_hash": row[1],
                    "title": row[2],
                    "local_etag": row[3],
                    "remote_etag": row[4],
                    "last_sync_time": row[5],
                    "sync_status": row[6]
                }
                for row in rows
            }

    def delete_etag_cache(self, title: str, bag_id: str = ''):
        """Delete ETag cache entry for a tiddler.

        Args:
            title: Tiddler title
            bag_id: Bag UUID (empty string for legacy/non-bag context)
        """
        title_hash = self.title_to_hash(title)

        with self.db_lock:
            cursor = self.db_conn.cursor()
            cursor.execute(
                "DELETE FROM s3_etag_cache WHERE bag_id = ? AND title_hash = ?",
                (bag_id, title_hash)
            )
            self.db_conn.commit()

    # =========================================================================
    # Offline Queue Methods
    # =========================================================================

    def add_to_offline_queue(
        self, title: str, operation: str, tiddler_data: Optional[str] = None,
        bag_id: str = ''
    ):
        """Add a tiddler operation to the offline queue.

        Args:
            title: Tiddler title
            operation: 'put' or 'delete'
            tiddler_data: Tiddler JSON data (for 'put' operations)
            bag_id: Bag UUID identifying the S3 bag path to push to
        """
        now = datetime.utcnow().isoformat() + 'Z'

        with self.db_lock:
            cursor = self.db_conn.cursor()
            cursor.execute(
                """
                INSERT INTO offline_queue (bag_id, title, operation, tiddler_data, queued_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(bag_id, title, operation) DO UPDATE SET
                    tiddler_data = ?,
                    queued_at = ?,
                    retry_count = 0,
                    last_error = NULL
                """,
                (bag_id, title, operation, tiddler_data, now, tiddler_data, now)
            )
            self.db_conn.commit()
            print(f"[TiddlerStore] Queued offline operation: {operation} {title} (bag={bag_id[:8] if bag_id else 'none'})")

    def get_offline_queue(self) -> list[dict]:
        """Get all pending offline operations in order.

        Returns:
            list of dicts with operation details including bag_id
        """
        with self.db_lock:
            cursor = self.db_conn.cursor()
            cursor.execute(
                """
                SELECT id, bag_id, title, operation, tiddler_data, queued_at,
                       retry_count, last_error
                FROM offline_queue
                ORDER BY queued_at ASC
                """
            )
            rows = cursor.fetchall()

            return [
                {
                    "id": row[0],
                    "bag_id": row[1],
                    "title": row[2],
                    "operation": row[3],
                    "tiddler_data": row[4],
                    "queued_at": row[5],
                    "retry_count": row[6],
                    "last_error": row[7]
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
    # Utility Methods
    # =========================================================================

    def get_cached_remote_etag(self, title: str, bag_id: str = '') -> Optional[str]:
        """Get the cached remote ETag for a tiddler.

        Args:
            title: Tiddler title
            bag_id: Bag UUID (empty string for legacy/non-bag context)

        Returns:
            The cached remote ETag, or None if not cached
        """
        cache = self.get_etag_cache(title, bag_id=bag_id)
        return cache["remote_etag"] if cache else None

    def close(self):
        """Close the database connection."""
        if hasattr(self, "db_conn"):
            self.db_conn.close()
            print(f"[TiddlerStore] Closed database for wiki {self.wiki_id}")

    def __del__(self):
        """Clean up database connection when store is destroyed."""
        self.close()
