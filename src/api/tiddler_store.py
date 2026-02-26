"""
Tiddler Store for Bags & Recipes

Disposable SQLite cache layer. Stores tiddlers keyed by (bag_id, title).
Provides recipe-based resolution (Python dict merge by priority) and
write routing logic.

This is a LOCAL CACHE. S3 is the source of truth. Delete the SQLite file
at any time and it will be rebuilt from S3.
"""

import hashlib
import json
import sqlite3
from datetime import datetime
from pathlib import Path
from threading import RLock
from typing import Callable, Optional


class TiddlerStore:
    """Bag-aware SQLite cache for tiddlers with recipe resolution."""

    def __init__(self, recipe_id: str, wiki_dir: Path):
        self.recipe_id = recipe_id
        self.wiki_dir = Path(wiki_dir)
        self.wiki_dir.mkdir(parents=True, exist_ok=True)

        self._db_path = self.wiki_dir / f"{recipe_id}_tiddlers.db"
        self._lock = RLock()
        self._sync_callbacks = []
        self._recipe_bags = []  # Populated by set_recipe()

        self._init_database()

    def _init_database(self):
        """Create all tables and indexes."""
        with self._lock:
            conn = sqlite3.connect(str(self._db_path))
            cursor = conn.cursor()

            cursor.execute("""
                CREATE TABLE IF NOT EXISTS tiddlers (
                    bag_id TEXT NOT NULL,
                    title TEXT NOT NULL,
                    tiddler_data JSON NOT NULL,
                    PRIMARY KEY (bag_id, title)
                )
            """)

            cursor.execute("""
                CREATE TABLE IF NOT EXISTS recipe_cache (
                    bag_id TEXT NOT NULL PRIMARY KEY,
                    priority INTEGER NOT NULL,
                    access TEXT NOT NULL DEFAULT 'private'
                )
            """)

            cursor.execute("""
                CREATE TABLE IF NOT EXISTS s3_etag_cache (
                    bag_id TEXT NOT NULL,
                    title_hash TEXT NOT NULL,
                    title TEXT NOT NULL,
                    local_etag TEXT,
                    remote_etag TEXT,
                    last_sync_time TEXT,
                    sync_status TEXT DEFAULT 'synced',
                    PRIMARY KEY (bag_id, title_hash)
                )
            """)

            cursor.execute("""
                CREATE INDEX IF NOT EXISTS idx_etag_sync_status
                ON s3_etag_cache(bag_id, sync_status)
            """)

            cursor.execute("""
                CREATE TABLE IF NOT EXISTS offline_queue (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    bag_id TEXT NOT NULL,
                    title TEXT NOT NULL,
                    operation TEXT NOT NULL,
                    tiddler_data JSON,
                    queued_at TEXT NOT NULL,
                    retry_count INTEGER DEFAULT 0,
                    last_error TEXT,
                    UNIQUE(bag_id, title, operation)
                )
            """)

            cursor.execute("""
                CREATE TABLE IF NOT EXISTS wiki_metadata (
                    key TEXT PRIMARY KEY,
                    value TEXT
                )
            """)

            cursor.execute("""
                CREATE TABLE IF NOT EXISTS wiki_html_cache (
                    id INTEGER PRIMARY KEY CHECK(id = 1),
                    html TEXT,
                    plugin_hash TEXT,
                    generated_at TEXT
                )
            """)

            conn.commit()
            conn.close()

    # =========================================================================
    # Recipe Management
    # =========================================================================

    def set_recipe(self, bags: list[dict]):
        """Set the recipe for this store.

        Args:
            bags: List of dicts with keys: bag_id, priority, access
                  Ordered by priority (lowest first, highest last).
        """
        self._recipe_bags = sorted(bags, key=lambda b: b["priority"])

        with self._lock:
            conn = sqlite3.connect(str(self._db_path))
            cursor = conn.cursor()
            cursor.execute("DELETE FROM recipe_cache")
            for bag in bags:
                cursor.execute(
                    "INSERT INTO recipe_cache (bag_id, priority, access) VALUES (?, ?, ?)",
                    (bag["bag_id"], bag["priority"], bag["access"]),
                )
            conn.commit()
            conn.close()

    def get_recipe(self) -> list[dict]:
        """Get the recipe bag list ordered by priority."""
        if self._recipe_bags:
            return self._recipe_bags

        with self._lock:
            conn = sqlite3.connect(str(self._db_path))
            cursor = conn.cursor()
            cursor.execute("SELECT bag_id, priority, access FROM recipe_cache ORDER BY priority")
            rows = cursor.fetchall()
            conn.close()

        self._recipe_bags = [
            {"bag_id": r[0], "priority": r[1], "access": r[2]} for r in rows
        ]
        return self._recipe_bags

    def _get_private_bag_id(self) -> Optional[str]:
        """Get the private bag ID (highest priority private bag)."""
        for bag in reversed(self.get_recipe()):
            if bag["access"] == "private":
                return bag["bag_id"]
        return None

    # =========================================================================
    # Tiddler Operations (bag-aware)
    # =========================================================================

    def get_tiddler(self, title: str, bag_id: str = None) -> Optional[str]:
        """Get a tiddler as JSON string.

        Args:
            title: Tiddler title
            bag_id: Specific bag to read from. If None, returns resolved tiddler.

        Returns:
            Tiddler JSON string, or None if not found
        """
        if bag_id:
            return self._get_tiddler_from_bag(title, bag_id)
        return self.get_resolved_tiddler(title)

    def _get_tiddler_from_bag(self, title: str, bag_id: str) -> Optional[str]:
        """Get a tiddler from a specific bag."""
        with self._lock:
            conn = sqlite3.connect(str(self._db_path))
            cursor = conn.cursor()
            cursor.execute(
                "SELECT tiddler_data FROM tiddlers WHERE bag_id = ? AND title = ?",
                (bag_id, title),
            )
            row = cursor.fetchone()
            conn.close()
        return row[0] if row else None

    def put_tiddler(
        self, title: str, tiddler_json: str, source: str = "tiddlywiki", bag_id: str = None
    ) -> dict:
        """Store a tiddler in a specific bag.

        Args:
            title: Tiddler title
            tiddler_json: Tiddler data as JSON string
            source: Origin of change ('tiddlywiki', 's3', 'initial', 'conflict')
            bag_id: Target bag. If None, uses recipe_id (single-bag fallback).

        Returns:
            dict with success status
        """
        if bag_id is None:
            bag_id = self.recipe_id

        # Validate JSON
        try:
            parsed = json.loads(tiddler_json)
        except json.JSONDecodeError as e:
            return {"success": False, "error": f"Invalid JSON: {e}"}

        # Check if this is a plugin tiddler (for HTML cache invalidation)
        is_plugin_tiddler = (
            parsed.get("plugin-type")
            or "$:/tags/RawMarkup" in (parsed.get("tags") or "")
            or title.startswith("$:/themes/")
        )
        if is_plugin_tiddler:
            print(f"[TiddlerStore] Plugin tiddler modified, clearing HTML cache: {title}")
            self.clear_html_cache()

        with self._lock:
            conn = sqlite3.connect(str(self._db_path))
            cursor = conn.cursor()
            cursor.execute(
                "REPLACE INTO tiddlers (bag_id, title, tiddler_data) VALUES (?, ?, json(?))",
                (bag_id, title, tiddler_json),
            )
            conn.commit()
            conn.close()

        # Trigger sync callbacks only for tiddlywiki-originated changes
        if source == "tiddlywiki":
            self._trigger_sync_callbacks("put", title, tiddler_json)

        return {"success": True}

    def delete_tiddler(
        self, title: str, source: str = "tiddlywiki", bag_id: str = None
    ) -> bool:
        """Delete a tiddler from a specific bag.

        Args:
            title: Tiddler title
            source: Origin of change
            bag_id: Bag to delete from. If None, uses recipe_id.

        Returns:
            True if deleted, False if not found
        """
        if bag_id is None:
            bag_id = self.recipe_id

        with self._lock:
            conn = sqlite3.connect(str(self._db_path))
            cursor = conn.cursor()
            cursor.execute(
                "DELETE FROM tiddlers WHERE bag_id = ? AND title = ?",
                (bag_id, title),
            )
            deleted = cursor.rowcount > 0
            conn.commit()
            conn.close()

        if deleted and (
            title.startswith("$:/plugins/") or title.startswith("$:/themes/")
        ):
            print(f"[TiddlerStore] Plugin/theme tiddler deleted, clearing HTML cache: {title}")
            self.clear_html_cache()

        if deleted and source == "tiddlywiki":
            self._trigger_sync_callbacks("delete", title)

        return deleted

    def get_bag_tiddlers(self, bag_id: str) -> list[dict]:
        """Get all tiddlers in a specific bag."""
        with self._lock:
            conn = sqlite3.connect(str(self._db_path))
            cursor = conn.cursor()
            cursor.execute(
                "SELECT title, tiddler_data FROM tiddlers WHERE bag_id = ?",
                (bag_id,),
            )
            rows = cursor.fetchall()
            conn.close()

        result = []
        for title, tiddler_data in rows:
            try:
                result.append(json.loads(tiddler_data))
            except json.JSONDecodeError:
                print(f"[TiddlerStore] Warning: invalid JSON for tiddler '{title}' in bag '{bag_id}'")
        return result

    # =========================================================================
    # Resolution (Python dict merge by priority)
    # =========================================================================

    def get_resolved_tiddler_set(self) -> list[dict]:
        """Get all tiddlers resolved by recipe priority.

        Iterates bags from lowest to highest priority. Higher priority
        bags overwrite lower priority on title collision.

        Returns:
            List of parsed tiddler dicts (the winning version for each title)
        """
        recipe = self.get_recipe()
        if not recipe:
            # No recipe set — return all tiddlers from default bag
            return self.get_bag_tiddlers(self.recipe_id)

        resolved = {}
        for bag in recipe:
            tiddlers = self.get_bag_tiddlers(bag["bag_id"])
            for tiddler in tiddlers:
                title = tiddler.get("title", "")
                if title:
                    resolved[title] = tiddler

        return list(resolved.values())

    def get_resolved_tiddler(self, title: str) -> Optional[str]:
        """Get the winning tiddler for a title by recipe priority.

        Returns:
            Tiddler JSON string from the highest-priority bag, or None
        """
        recipe = self.get_recipe()
        if not recipe:
            return self._get_tiddler_from_bag(title, self.recipe_id)

        # Check bags from highest to lowest priority
        for bag in reversed(recipe):
            result = self._get_tiddler_from_bag(title, bag["bag_id"])
            if result is not None:
                return result
        return None

    def get_all_tiddlers_as_list(self) -> list[dict]:
        """Get resolved tiddler set (used by baking and tiddler injection)."""
        return self.get_resolved_tiddler_set()

    # =========================================================================
    # Write Routing
    # =========================================================================

    def get_writable_bag_for_tiddler(self, title: str) -> Optional[str]:
        """Determine which bag a write should go to.

        - If tiddler exists in a 'shared' bag → return that shared bag
        - If tiddler exists in a 'template' bag → return the private bag (override)
        - If tiddler is new → return highest-priority private or shared bag
        - No writable bag → return None (read-only recipe)
        """
        recipe = self.get_recipe()
        if not recipe:
            return self.recipe_id

        # Check which bag currently provides this tiddler
        source_bag = self.get_tiddler_bag(title)

        if source_bag:
            source_access = None
            for bag in recipe:
                if bag["bag_id"] == source_bag:
                    source_access = bag["access"]
                    break

            if source_access == "shared":
                return source_bag
            elif source_access == "template":
                # Override goes to the private bag
                return self._get_private_bag_id()
            elif source_access == "private":
                return source_bag

        # New tiddler — find highest-priority writable bag
        for bag in reversed(recipe):
            if bag["access"] in ("private", "shared"):
                return bag["bag_id"]

        return None  # Read-only recipe

    def get_tiddler_bag(self, title: str) -> Optional[str]:
        """Which bag currently provides a tiddler (highest priority wins)."""
        recipe = self.get_recipe()
        if not recipe:
            result = self._get_tiddler_from_bag(title, self.recipe_id)
            return self.recipe_id if result else None

        for bag in reversed(recipe):
            result = self._get_tiddler_from_bag(title, bag["bag_id"])
            if result is not None:
                return bag["bag_id"]
        return None

    def move_tiddler(self, title: str, from_bag_id: str, to_bag_id: str) -> dict:
        """Atomically move a tiddler from one bag to another within SQLite.

        Args:
            title: Tiddler title
            from_bag_id: Source bag
            to_bag_id: Target bag

        Returns:
            dict with success status and tiddler_data if successful
        """
        with self._lock:
            conn = sqlite3.connect(str(self._db_path))
            cursor = conn.cursor()
            try:
                cursor.execute(
                    "SELECT tiddler_data FROM tiddlers WHERE bag_id = ? AND title = ?",
                    (from_bag_id, title),
                )
                row = cursor.fetchone()
                if not row:
                    return {"success": False, "error": f"Tiddler '{title}' not found in source bag"}

                tiddler_data = row[0]

                cursor.execute(
                    "REPLACE INTO tiddlers (bag_id, title, tiddler_data) VALUES (?, ?, json(?))",
                    (to_bag_id, title, tiddler_data),
                )
                cursor.execute(
                    "DELETE FROM tiddlers WHERE bag_id = ? AND title = ?",
                    (from_bag_id, title),
                )
                conn.commit()
                return {"success": True, "tiddler_data": tiddler_data}
            except Exception as e:
                conn.rollback()
                return {"success": False, "error": str(e)}
            finally:
                conn.close()

    def is_override(self, title: str) -> bool:
        """Check if a tiddler in the private bag shadows a template tiddler."""
        recipe = self.get_recipe()
        if not recipe:
            return False

        private_bag = self._get_private_bag_id()
        if not private_bag:
            return False

        # Check if it exists in the private bag
        private_version = self._get_tiddler_from_bag(title, private_bag)
        if not private_version:
            return False

        # Check if it also exists in any template bag
        for bag in recipe:
            if bag["access"] == "template" and bag["bag_id"] != private_bag:
                template_version = self._get_tiddler_from_bag(title, bag["bag_id"])
                if template_version is not None:
                    return True

        return False

    # =========================================================================
    # ETag Cache (bag-scoped)
    # =========================================================================

    def get_etag_cache(self, bag_id: str, title: str) -> Optional[dict]:
        """Get cached ETag info for a tiddler in a bag."""
        title_hash = self.title_to_hash(title)
        with self._lock:
            conn = sqlite3.connect(str(self._db_path))
            cursor = conn.cursor()
            cursor.execute(
                """SELECT title_hash, title, local_etag, remote_etag,
                          last_sync_time, sync_status
                   FROM s3_etag_cache WHERE bag_id = ? AND title_hash = ?""",
                (bag_id, title_hash),
            )
            row = cursor.fetchone()
            conn.close()

        if not row:
            return None

        return {
            "title_hash": row[0],
            "title": row[1],
            "local_etag": row[2],
            "remote_etag": row[3],
            "last_sync_time": row[4],
            "sync_status": row[5],
        }

    def update_etag_cache(
        self,
        bag_id: str,
        title: str,
        local_etag: str = None,
        remote_etag: str = None,
        sync_status: str = "synced",
    ):
        """Insert or update ETag cache for a tiddler in a bag."""
        title_hash = self.title_to_hash(title)
        now = datetime.utcnow().isoformat() + "Z"

        with self._lock:
            conn = sqlite3.connect(str(self._db_path))
            cursor = conn.cursor()

            cursor.execute(
                "SELECT local_etag, remote_etag FROM s3_etag_cache WHERE bag_id = ? AND title_hash = ?",
                (bag_id, title_hash),
            )
            existing = cursor.fetchone()

            if existing:
                new_local = local_etag if local_etag is not None else existing[0]
                new_remote = remote_etag if remote_etag is not None else existing[1]
                cursor.execute(
                    """UPDATE s3_etag_cache
                       SET local_etag = ?, remote_etag = ?, last_sync_time = ?, sync_status = ?
                       WHERE bag_id = ? AND title_hash = ?""",
                    (new_local, new_remote, now, sync_status, bag_id, title_hash),
                )
            else:
                cursor.execute(
                    """INSERT INTO s3_etag_cache
                       (bag_id, title_hash, title, local_etag, remote_etag, last_sync_time, sync_status)
                       VALUES (?, ?, ?, ?, ?, ?, ?)""",
                    (bag_id, title_hash, title, local_etag, remote_etag, now, sync_status),
                )

            conn.commit()
            conn.close()

    def get_all_etag_cache(self, bag_id: str) -> dict:
        """Get all ETag cache entries for a bag.

        Returns:
            dict mapping title_hash to cache info
        """
        with self._lock:
            conn = sqlite3.connect(str(self._db_path))
            cursor = conn.cursor()
            cursor.execute(
                """SELECT title_hash, title, local_etag, remote_etag,
                          last_sync_time, sync_status
                   FROM s3_etag_cache WHERE bag_id = ?""",
                (bag_id,),
            )
            rows = cursor.fetchall()
            conn.close()

        return {
            row[0]: {
                "title_hash": row[0],
                "title": row[1],
                "local_etag": row[2],
                "remote_etag": row[3],
                "last_sync_time": row[4],
                "sync_status": row[5],
            }
            for row in rows
        }

    def delete_etag_cache(self, bag_id: str, title: str):
        """Remove ETag cache entry for a tiddler in a bag."""
        title_hash = self.title_to_hash(title)
        with self._lock:
            conn = sqlite3.connect(str(self._db_path))
            cursor = conn.cursor()
            cursor.execute(
                "DELETE FROM s3_etag_cache WHERE bag_id = ? AND title_hash = ?",
                (bag_id, title_hash),
            )
            conn.commit()
            conn.close()

    def get_cached_remote_etag(self, bag_id: str, title: str) -> Optional[str]:
        """Shorthand to get just the remote_etag value."""
        cache = self.get_etag_cache(bag_id, title)
        return cache["remote_etag"] if cache else None

    # =========================================================================
    # Offline Queue (bag-scoped)
    # =========================================================================

    def add_to_offline_queue(
        self, bag_id: str, title: str, operation: str, tiddler_data: str = None
    ):
        """Add a tiddler change to the offline queue."""
        now = datetime.utcnow().isoformat() + "Z"

        with self._lock:
            conn = sqlite3.connect(str(self._db_path))
            cursor = conn.cursor()
            cursor.execute(
                """INSERT INTO offline_queue (bag_id, title, operation, tiddler_data, queued_at)
                   VALUES (?, ?, ?, ?, ?)
                   ON CONFLICT(bag_id, title, operation) DO UPDATE SET
                   tiddler_data = excluded.tiddler_data, queued_at = excluded.queued_at""",
                (bag_id, title, operation, tiddler_data, now),
            )
            conn.commit()
            conn.close()

    def get_offline_queue(self) -> list[dict]:
        """Get all pending offline queue items."""
        with self._lock:
            conn = sqlite3.connect(str(self._db_path))
            cursor = conn.cursor()
            cursor.execute(
                """SELECT id, bag_id, title, operation, tiddler_data,
                          queued_at, retry_count, last_error
                   FROM offline_queue ORDER BY queued_at"""
            )
            rows = cursor.fetchall()
            conn.close()

        return [
            {
                "id": r[0],
                "bag_id": r[1],
                "title": r[2],
                "operation": r[3],
                "tiddler_data": r[4],
                "queued_at": r[5],
                "retry_count": r[6],
                "last_error": r[7],
            }
            for r in rows
        ]

    def remove_from_offline_queue(self, queue_id: int):
        """Remove a processed item from the offline queue."""
        with self._lock:
            conn = sqlite3.connect(str(self._db_path))
            cursor = conn.cursor()
            cursor.execute("DELETE FROM offline_queue WHERE id = ?", (queue_id,))
            conn.commit()
            conn.close()

    def update_offline_queue_error(self, queue_id: int, error: str):
        """Update retry count and error for a failed queue item."""
        with self._lock:
            conn = sqlite3.connect(str(self._db_path))
            cursor = conn.cursor()
            cursor.execute(
                """UPDATE offline_queue
                   SET retry_count = retry_count + 1, last_error = ?
                   WHERE id = ?""",
                (error, queue_id),
            )
            conn.commit()
            conn.close()

    def get_offline_queue_count(self) -> int:
        """Count pending offline queue items."""
        with self._lock:
            conn = sqlite3.connect(str(self._db_path))
            cursor = conn.cursor()
            cursor.execute("SELECT COUNT(*) FROM offline_queue")
            count = cursor.fetchone()[0]
            conn.close()
        return count

    # =========================================================================
    # HTML Cache
    # =========================================================================

    def compute_plugin_hash(self) -> str:
        """Compute hash of all plugin/theme/rawmarkup tiddlers from resolved set.

        Used as cache key for baked HTML.
        """
        with self._lock:
            conn = sqlite3.connect(str(self._db_path))
            cursor = conn.cursor()

            # Get plugin tiddlers from all bags in recipe
            recipe = self.get_recipe()
            bag_ids = [b["bag_id"] for b in recipe] if recipe else [self.recipe_id]

            plugins = []
            for bag_id in bag_ids:
                cursor.execute(
                    """SELECT title,
                              json_extract(tiddler_data, '$.version') as version
                       FROM tiddlers
                       WHERE bag_id = ?
                         AND (json_extract(tiddler_data, '$."plugin-type"') IS NOT NULL
                              OR json_extract(tiddler_data, '$.tags') LIKE '%$:/tags/RawMarkup%'
                              OR title LIKE '$:/themes/%')
                       ORDER BY title""",
                    (bag_id,),
                )
                plugins.extend(cursor.fetchall())

            conn.close()

        # Deduplicate by title (last occurrence wins — higher priority bags come later)
        plugin_map = {}
        for title, version in plugins:
            plugin_map[title] = version or ""

        # Build deterministic hash
        hash_input = "|".join(
            f"{t}:{v}" for t, v in sorted(plugin_map.items())
        )
        return hashlib.sha256(hash_input.encode("utf-8")).hexdigest()

    def get_cached_html(self, plugin_hash: str) -> Optional[str]:
        """Get cached baked HTML if plugin hash matches."""
        with self._lock:
            conn = sqlite3.connect(str(self._db_path))
            cursor = conn.cursor()
            cursor.execute(
                "SELECT html FROM wiki_html_cache WHERE id = 1 AND plugin_hash = ?",
                (plugin_hash,),
            )
            row = cursor.fetchone()
            conn.close()
        return row[0] if row else None

    def update_html_cache(self, html: str, plugin_hash: str):
        """Store baked HTML with plugin hash."""
        now = datetime.utcnow().isoformat() + "Z"
        with self._lock:
            conn = sqlite3.connect(str(self._db_path))
            cursor = conn.cursor()
            cursor.execute(
                """INSERT INTO wiki_html_cache (id, html, plugin_hash, generated_at)
                   VALUES (1, ?, ?, ?)
                   ON CONFLICT(id) DO UPDATE SET
                   html = excluded.html, plugin_hash = excluded.plugin_hash,
                   generated_at = excluded.generated_at""",
                (html, plugin_hash, now),
            )
            conn.commit()
            conn.close()

    def clear_html_cache(self):
        """Clear cached HTML (called when plugins change)."""
        with self._lock:
            conn = sqlite3.connect(str(self._db_path))
            cursor = conn.cursor()
            cursor.execute("DELETE FROM wiki_html_cache")
            conn.commit()
            conn.close()

    # =========================================================================
    # Sync Callbacks
    # =========================================================================

    def register_sync_callback(self, callback: Callable, events: list[str] = None):
        """Register a callback for tiddler changes."""
        if events is None:
            events = ["all"]
        self._sync_callbacks.append({"callback": callback, "events": events})

    def unregister_sync_callback(self, callback: Callable):
        """Remove a sync callback."""
        self._sync_callbacks = [
            cb for cb in self._sync_callbacks if cb["callback"] != callback
        ]

    def _trigger_sync_callbacks(self, event: str, title: str, data: str = None):
        """Fire registered sync callbacks."""
        # Skip phantom and conflict tiddlers
        if title.startswith("$:/DeletedTiddlers/"):
            print(f"[TiddlerStore] Skipping sync callback for phantom tiddler: {title}")
            return
        if title.startswith("[CONFLICT]"):
            print(f"[TiddlerStore] Skipping sync callback for conflict tiddler: {title}")
            return

        for cb_info in self._sync_callbacks:
            if "all" in cb_info["events"] or event in cb_info["events"]:
                try:
                    cb_info["callback"](event, title, data)
                except Exception as e:
                    print(f"[TiddlerStore] Sync callback error: {e}")

    # =========================================================================
    # Metadata
    # =========================================================================

    def record_html_save(self):
        """Record timestamp of HTML save."""
        now = datetime.utcnow().strftime("%Y%m%d%H%M%S") + "000"
        with self._lock:
            conn = sqlite3.connect(str(self._db_path))
            cursor = conn.cursor()
            cursor.execute(
                "REPLACE INTO wiki_metadata (key, value) VALUES ('last_html_save', ?)",
                (now,),
            )
            conn.commit()
            conn.close()

    def get_last_html_save(self) -> Optional[str]:
        """Get timestamp of last HTML save."""
        with self._lock:
            conn = sqlite3.connect(str(self._db_path))
            cursor = conn.cursor()
            cursor.execute(
                "SELECT value FROM wiki_metadata WHERE key = 'last_html_save'"
            )
            row = cursor.fetchone()
            conn.close()
        return row[0] if row else None

    def get_updated_tiddlers(
        self, since_timestamp: str = None, current_tiddlers: list = None
    ) -> dict:
        """Get tiddlers modified since timestamp (used by TiddlyWiki syncer).

        Returns resolved tiddler changes across all bags.

        Returns:
            dict with modifications (list of titles) and deletions (list of titles)
        """
        modifications = []
        deletions = []

        with self._lock:
            conn = sqlite3.connect(str(self._db_path))
            cursor = conn.cursor()

            if since_timestamp is None:
                # First sync — return all resolved non-system tiddlers
                last_html_save = self.get_last_html_save()
                if not last_html_save:
                    print("[TiddlerStore] First sync, no HTML save - returning all tiddlers")
                    resolved = self.get_resolved_tiddler_set()
                    modifications = [
                        t.get("title", "") for t in resolved
                        if not t.get("title", "").startswith("$:/")
                    ]
                else:
                    # Return tiddlers modified after last save
                    recipe = self.get_recipe()
                    bag_ids = [b["bag_id"] for b in recipe] if recipe else [self.recipe_id]

                    seen_titles = set()
                    for bag_id in bag_ids:
                        cursor.execute(
                            """SELECT title FROM tiddlers
                               WHERE bag_id = ?
                               AND json_extract(tiddler_data, '$.modified') > ?
                               AND title NOT LIKE '$:/%'""",
                            (bag_id, last_html_save),
                        )
                        for row in cursor.fetchall():
                            if row[0] not in seen_titles:
                                modifications.append(row[0])
                                seen_titles.add(row[0])
            else:
                # Incremental sync — tiddlers modified after given timestamp
                tw_timestamp = self._iso_to_tiddlywiki_timestamp(since_timestamp)

                recipe = self.get_recipe()
                bag_ids = [b["bag_id"] for b in recipe] if recipe else [self.recipe_id]

                seen_titles = set()
                for bag_id in bag_ids:
                    cursor.execute(
                        """SELECT title FROM tiddlers
                           WHERE bag_id = ?
                           AND json_extract(tiddler_data, '$.modified') > ?
                           AND title NOT LIKE '$:/%'""",
                        (bag_id, tw_timestamp),
                    )
                    for row in cursor.fetchall():
                        if row[0] not in seen_titles:
                            modifications.append(row[0])
                            seen_titles.add(row[0])

                # Detect deletions
                deletions = self._detect_deletions(cursor, current_tiddlers)

            conn.close()

        return {"modifications": modifications, "deletions": deletions}

    def _detect_deletions(self, cursor, current_tiddlers: list = None) -> list:
        """Detect tiddlers deleted from SQLite (resolved set)."""
        if not current_tiddlers:
            return []

        # Get resolved non-system tiddler titles
        resolved = self.get_resolved_tiddler_set()
        sqlite_titles = set(
            t.get("title", "") for t in resolved if not t.get("title", "").startswith("$:/")
        )

        current_set = set(t for t in current_tiddlers if not t.startswith("$:/"))

        # Tiddlers in TiddlyWiki but not in resolved set were deleted
        return list(current_set - sqlite_titles)

    @staticmethod
    def _iso_to_tiddlywiki_timestamp(iso_timestamp: str) -> str:
        """Convert ISO timestamp to TiddlyWiki format (YYYYMMDDHHMMSSmmm)."""
        try:
            clean = iso_timestamp.replace("Z", "").replace("T", " ")
            if "." in clean:
                dt = datetime.strptime(clean, "%Y-%m-%d %H:%M:%S.%f")
            else:
                dt = datetime.strptime(clean, "%Y-%m-%d %H:%M:%S")
            return dt.strftime("%Y%m%d%H%M%S") + f"{dt.microsecond // 1000:03d}"
        except (ValueError, AttributeError):
            return iso_timestamp

    # =========================================================================
    # Utility
    # =========================================================================

    @staticmethod
    def title_to_hash(title: str) -> str:
        """Convert tiddler title to SHA256 hash."""
        return hashlib.sha256(title.encode("utf-8")).hexdigest()

    def close(self):
        """Close the database connection."""
        pass  # Connections are opened/closed per operation for thread safety
