"""Tiddler storage module using per-wiki cascaded architecture.

Each wiki has a single SQLite database containing:
- Cascade-resolved tiddlers (only winners after recipe cascade)
- Bag tiddler index (metadata tracking what exists in each S3 bag)
- Recipe cache (bag list + priorities + plugins)
- HTML cache, offline queue, sync change tracking

Cascade resolution happens at SYNC time (not read time).
S3 bags are the shared source of truth.
"""

import hashlib
import sqlite3
import threading
import json
from pathlib import Path
from datetime import datetime
from typing import Callable, Optional


class TiddlerStore:
    """Manages tiddler storage for a single wiki using one SQLite database."""

    def __init__(self, wiki_id: str, wiki_dir: Path):
        """Initialize TiddlerStore for a specific wiki.

        Args:
            wiki_id: UUID of the wiki
            wiki_dir: Directory where wiki DB files are stored (wikis/)
        """
        self.wiki_id = wiki_id
        self.wiki_dir = Path(wiki_dir)

        # Single DB connection for this wiki
        self.db_path = self.wiki_dir / f"{wiki_id}.db"
        self.conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self.lock = threading.RLock()

        # Sync callbacks for S3 integration
        self._sync_callbacks: list[tuple[Callable, list[str]]] = []

        # Initialize schema
        self._init_db()

        print(f"[TiddlerStore] Initialized wiki DB at: {self.db_path}")

    def _init_db(self):
        """Initialize the database schema."""
        with self.lock:
            cursor = self.conn.cursor()

            # Cascaded tiddlers (only winners after recipe cascade)
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS tiddlers (
                    title TEXT PRIMARY KEY,
                    tiddler_json TEXT NOT NULL,
                    source_bag_id TEXT NOT NULL,
                    last_modified TEXT
                )
            """)

            # Bag tiddler index (metadata from S3 listing, NO content)
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS bag_tiddler_index (
                    bag_id TEXT,
                    title TEXT,
                    title_hash TEXT,
                    etag TEXT,
                    last_modified TEXT,
                    PRIMARY KEY (bag_id, title)
                )
            """)

            # Recipe cache (last-write-wins from S3)
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS recipe (
                    recipe_json TEXT NOT NULL,
                    etag TEXT,
                    last_synced TEXT
                )
            """)

            # HTML cache
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS wiki_html_cache (
                    id INTEGER PRIMARY KEY CHECK(id = 1),
                    html TEXT NOT NULL,
                    plugin_hash TEXT NOT NULL,
                    generated_at TEXT NOT NULL
                )
            """)

            # Wiki metadata key-value
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS wiki_metadata (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                )
            """)

            # Offline queue for S3 push (includes bag_id)
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS offline_queue (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    title TEXT NOT NULL,
                    operation TEXT NOT NULL,
                    bag_id TEXT NOT NULL,
                    tiddler_data JSON,
                    queued_at TEXT NOT NULL,
                    retry_count INTEGER DEFAULT 0,
                    last_error TEXT,
                    UNIQUE(title, operation)
                )
            """)

            # Sync changes for notification badges
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS sync_changes (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    bag_id TEXT,
                    tiddler_title TEXT,
                    change_type TEXT,
                    timestamp TEXT DEFAULT CURRENT_TIMESTAMP,
                    seen INTEGER DEFAULT 0
                )
            """)
            cursor.execute("""
                CREATE INDEX IF NOT EXISTS idx_sync_changes_unseen
                ON sync_changes(seen)
            """)

            self.conn.commit()
            print(f"[TiddlerStore] DB schema initialized")

    # =========================================================================
    # Tiddler CRUD (reads from pre-cascaded tiddlers table)
    # =========================================================================

    def get_tiddler(self, title: str) -> Optional[str]:
        """Get a tiddler (already cascade-resolved).

        Args:
            title: Tiddler title

        Returns:
            str: Tiddler data as JSON string, or None if not found
        """
        with self.lock:
            cursor = self.conn.cursor()
            cursor.execute(
                "SELECT tiddler_json FROM tiddlers WHERE title = ?", (title,)
            )
            row = cursor.fetchone()
        return row[0] if row else None

    def get_tiddler_with_bag(self, title: str) -> Optional[dict]:
        """Get a tiddler with its source bag ID.

        Args:
            title: Tiddler title

        Returns:
            dict: {tiddler_json, bag_id} or None
        """
        with self.lock:
            cursor = self.conn.cursor()
            cursor.execute(
                "SELECT tiddler_json, source_bag_id FROM tiddlers WHERE title = ?",
                (title,),
            )
            row = cursor.fetchone()
        if row:
            return {"tiddler_json": row[0], "bag_id": row[1]}
        return None

    def put_tiddler(
        self,
        title: str,
        tiddler_json: str,
        source: str = "tiddlywiki",
        bag_id: Optional[str] = None,
    ) -> dict:
        """Create or update a tiddler.

        Args:
            title: Tiddler title
            tiddler_json: Tiddler data as JSON string
            source: Where this change originated ('tiddlywiki', 's3', 'initial', 'conflict')
            bag_id: Target bag ID. If None, uses write routing logic.

        Returns:
            dict: {success, bag_id}
        """
        if bag_id is None:
            bag_id = self.get_write_target_bag(title)

        # Extract last_modified from tiddler data
        last_modified = None
        try:
            parsed = json.loads(tiddler_json)
            last_modified = parsed.get("modified")
        except (json.JSONDecodeError, Exception):
            pass

        with self.lock:
            cursor = self.conn.cursor()
            cursor.execute(
                """
                REPLACE INTO tiddlers (title, tiddler_json, source_bag_id, last_modified)
                VALUES (?, ?, ?, ?)
                """,
                (title, tiddler_json, bag_id, last_modified),
            )

            # Only update bag_tiddler_index for user-originated changes.
            # S3 index is updated during on_demand_sync; conflict tiddlers are local-only.
            if source == "tiddlywiki":
                title_hash = self.title_to_hash(title)
                cursor.execute(
                    """
                    INSERT INTO bag_tiddler_index (bag_id, title, title_hash, etag, last_modified)
                    VALUES (?, ?, ?, NULL, ?)
                    ON CONFLICT(bag_id, title) DO UPDATE SET
                        last_modified = excluded.last_modified
                    """,
                    (bag_id, title, title_hash, last_modified),
                )

            self.conn.commit()

        print(f"[TiddlerStore] Saved tiddler: {title} -> bag {bag_id} (source: {source})")

        # Auto-invalidate HTML cache when plugin/theme/rawmarkup tiddler changes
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
        if source == "tiddlywiki":
            self._trigger_sync_callbacks("put", title, tiddler_json, bag_id)

        return {"success": True, "bag_id": bag_id}

    def delete_tiddler(self, title: str, source: str = "tiddlywiki") -> dict:
        """Delete a tiddler with cascade reveal.

        If the tiddler is in a readonly bag, deletion fails.
        If a lower-priority version exists in bag_tiddler_index, it is noted
        so the caller can download it from S3.

        Args:
            title: Tiddler title
            source: Where this change originated

        Returns:
            dict: {deleted, revealed_from_bag, readonly_rejected, source_bag_id}
        """
        with self.lock:
            cursor = self.conn.cursor()

            # Find which bag owns this tiddler
            cursor.execute(
                "SELECT source_bag_id FROM tiddlers WHERE title = ?", (title,)
            )
            row = cursor.fetchone()

        if not row:
            return {"deleted": False, "revealed_from_bag": None, "readonly_rejected": False, "source_bag_id": None}

        source_bag_id = row[0]

        # Check if the bag is writable (only for user-initiated deletes)
        if source == "tiddlywiki":
            recipe = self.get_recipe()
            if recipe:
                bag_entry = next(
                    (b for b in recipe.get("bags", []) if b["bag_id"] == source_bag_id),
                    None,
                )
                if bag_entry and not bag_entry.get("is_writable", True):
                    print(f"[TiddlerStore] Cannot delete from readonly bag: {title}")
                    return {"deleted": False, "revealed_from_bag": None, "readonly_rejected": True, "source_bag_id": source_bag_id}

        # Check for cascade reveal (lower-priority bag with same title)
        revealed_from_bag = self._find_next_cascade_bag(title, source_bag_id)

        with self.lock:
            cursor = self.conn.cursor()

            # Delete from tiddlers table
            cursor.execute("DELETE FROM tiddlers WHERE title = ?", (title,))
            deleted = cursor.rowcount > 0

            # Remove from bag_tiddler_index for the source bag
            cursor.execute(
                "DELETE FROM bag_tiddler_index WHERE bag_id = ? AND title = ?",
                (source_bag_id, title),
            )

            self.conn.commit()

        if deleted:
            print(f"[TiddlerStore] Deleted tiddler: {title} from bag {source_bag_id} (source: {source})")
            if revealed_from_bag:
                print(f"[TiddlerStore] Lower-priority version available from bag: {revealed_from_bag}")

        # Auto-invalidate HTML cache for plugin/theme deletions
        if deleted and (
            title.startswith("$:/plugins/") or title.startswith("$:/themes/")
        ):
            self.clear_html_cache()

        # Trigger sync callbacks
        if deleted and source == "tiddlywiki":
            self._trigger_sync_callbacks("delete", title, bag_id=source_bag_id)

        return {
            "deleted": deleted,
            "revealed_from_bag": revealed_from_bag,
            "readonly_rejected": False,
            "source_bag_id": source_bag_id,
        }

    def _find_next_cascade_bag(self, title: str, current_bag_id: str) -> Optional[str]:
        """Find the next lower-priority bag that has this tiddler.

        Args:
            title: Tiddler title
            current_bag_id: The bag being deleted from

        Returns:
            str: bag_id of next cascade version, or None
        """
        recipe = self.get_recipe()
        if not recipe:
            return None

        bags = recipe.get("bags", [])
        # Bags sorted by priority DESC (highest first)
        sorted_bags = sorted(bags, key=lambda b: b.get("priority", 0), reverse=True)

        found_current = False
        for bag in sorted_bags:
            if bag["bag_id"] == current_bag_id:
                found_current = True
                continue
            if found_current:
                # Check if this lower-priority bag has the tiddler
                with self.lock:
                    cursor = self.conn.cursor()
                    cursor.execute(
                        "SELECT bag_id FROM bag_tiddler_index WHERE bag_id = ? AND title = ?",
                        (bag["bag_id"], title),
                    )
                    if cursor.fetchone():
                        return bag["bag_id"]

        return None

    def get_updated_tiddlers(
        self, since_timestamp: str = None, current_tiddlers: list = None
    ) -> dict:
        """Get tiddlers modified or deleted since a timestamp.

        Args:
            since_timestamp: TiddlyWiki or ISO timestamp. If None, returns all.
            current_tiddlers: Tiddler titles currently in TiddlyWiki (for deletion detection).

        Returns:
            dict: {modifications: [titles], deletions: [titles]}
        """
        if since_timestamp is None:
            # First sync - use last HTML save as baseline
            last_html_save = self.get_last_html_save()

            if last_html_save is None:
                # No HTML save recorded - return all tiddlers
                print("[TiddlerStore] First sync, no HTML save - returning all tiddlers")
                with self.lock:
                    cursor = self.conn.cursor()
                    cursor.execute(
                        "SELECT title FROM tiddlers WHERE title NOT LIKE '$:/%'"
                    )
                    modifications = [row[0] for row in cursor.fetchall()]
                return {"modifications": modifications, "deletions": []}

            print(f"[TiddlerStore] First sync, using last HTML save: {last_html_save}")
            tw_timestamp = last_html_save
        else:
            tw_timestamp = self._iso_to_tiddlywiki_timestamp(since_timestamp)

        # Query tiddlers modified since timestamp
        with self.lock:
            cursor = self.conn.cursor()
            cursor.execute(
                """
                SELECT title FROM tiddlers
                WHERE last_modified > ?
                AND title NOT LIKE '$:/%'
                """,
                (tw_timestamp,),
            )
            modifications = [row[0] for row in cursor.fetchall()]

        # Detect deletions
        deletions = self._detect_deletions(current_tiddlers)

        return {"modifications": modifications, "deletions": deletions}

    def _detect_deletions(self, current_tiddlers: Optional[list]) -> list:
        """Detect tiddlers that exist in TiddlyWiki but not in our tiddlers table.

        Args:
            current_tiddlers: Tiddler titles currently in TiddlyWiki

        Returns:
            list: Titles that should be deleted from TiddlyWiki
        """
        if current_tiddlers is None:
            return []

        with self.lock:
            cursor = self.conn.cursor()
            cursor.execute(
                "SELECT title FROM tiddlers WHERE title NOT LIKE '$:/%'"
            )
            local_titles = set(row[0] for row in cursor.fetchall())

        current_set = set(t for t in current_tiddlers if not t.startswith("$:/"))
        deletions = list(current_set - local_titles)

        if deletions:
            print(f"[TiddlerStore] Detected {len(deletions)} deletions: {deletions[:5]}")

        return deletions

    def get_all_tiddlers_as_list(self) -> list:
        """Get all tiddlers as parsed JSON dicts.

        Returns:
            list: List of tiddler dictionaries
        """
        with self.lock:
            cursor = self.conn.cursor()
            cursor.execute("SELECT tiddler_json FROM tiddlers")
            rows = cursor.fetchall()

        tiddlers = []
        for row in rows:
            try:
                tiddlers.append(json.loads(row[0]))
            except json.JSONDecodeError:
                pass

        print(f"[TiddlerStore] Retrieved {len(tiddlers)} tiddlers")
        return tiddlers

    # =========================================================================
    # Recipe Methods
    # =========================================================================

    def get_recipe(self) -> Optional[dict]:
        """Get the cached recipe.

        Returns:
            dict: Recipe data {bags: [...], plugins: [...]}, or None
        """
        with self.lock:
            cursor = self.conn.cursor()
            cursor.execute("SELECT recipe_json FROM recipe LIMIT 1")
            row = cursor.fetchone()
        if row:
            try:
                return json.loads(row[0])
            except json.JSONDecodeError:
                return None
        return None

    def save_recipe(self, recipe_data: dict, etag: str = None):
        """Save recipe data.

        Args:
            recipe_data: Recipe dict {bags: [...], plugins: [...]}
            etag: S3 ETag for the recipe
        """
        now = datetime.utcnow().isoformat() + "Z"
        recipe_json = json.dumps(recipe_data)

        with self.lock:
            cursor = self.conn.cursor()
            # Delete any existing recipe and insert new one
            cursor.execute("DELETE FROM recipe")
            cursor.execute(
                "INSERT INTO recipe (recipe_json, etag, last_synced) VALUES (?, ?, ?)",
                (recipe_json, etag, now),
            )
            self.conn.commit()

        print(f"[TiddlerStore] Recipe saved: {len(recipe_data.get('bags', []))} bags, {len(recipe_data.get('plugins', []))} plugins")

    def get_recipe_bags_sorted(self) -> list[dict]:
        """Get recipe bags sorted by priority (highest first).

        Returns:
            list: Sorted bag entries [{bag_id, priority, is_writable, name}, ...]
        """
        recipe = self.get_recipe()
        if not recipe:
            return []
        bags = recipe.get("bags", [])
        return sorted(bags, key=lambda b: b.get("priority", 0), reverse=True)

    def get_write_target_bag(self, title: str) -> str:
        """Determine which bag to write a tiddler to.

        Rules:
        1. If title exists in tiddlers table → use its source_bag_id
        2. Otherwise → use highest-priority writable bag from recipe

        Args:
            title: Tiddler title

        Returns:
            str: Target bag ID

        Raises:
            ValueError: If no writable bag is available
        """
        # Check if tiddler already exists
        with self.lock:
            cursor = self.conn.cursor()
            cursor.execute(
                "SELECT source_bag_id FROM tiddlers WHERE title = ?", (title,)
            )
            row = cursor.fetchone()

        if row:
            return row[0]

        # Fall back to highest-priority writable bag
        return self.get_highest_writable_bag()

    def get_highest_writable_bag(self) -> str:
        """Get the highest-priority writable bag from the recipe.

        Returns:
            str: Bag ID

        Raises:
            ValueError: If no writable bag is available
        """
        bags = self.get_recipe_bags_sorted()
        for bag in bags:
            if bag.get("is_writable", True):
                return bag["bag_id"]
        raise ValueError("No writable bag available in recipe")

    # =========================================================================
    # Bag Tiddler Index
    # =========================================================================

    def update_bag_tiddler_index(self, bag_id: str, entries: list[dict]):
        """Batch update the bag tiddler index from S3 listing.

        Args:
            bag_id: Bag identifier
            entries: List of {title, title_hash, etag, last_modified}
        """
        with self.lock:
            cursor = self.conn.cursor()

            # Get current entries for this bag
            cursor.execute(
                "SELECT title FROM bag_tiddler_index WHERE bag_id = ?", (bag_id,)
            )
            current_titles = set(row[0] for row in cursor.fetchall())

            new_titles = set()
            for entry in entries:
                new_titles.add(entry["title"])
                cursor.execute(
                    """
                    INSERT INTO bag_tiddler_index (bag_id, title, title_hash, etag, last_modified)
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(bag_id, title) DO UPDATE SET
                        title_hash = excluded.title_hash,
                        etag = excluded.etag,
                        last_modified = excluded.last_modified
                    """,
                    (bag_id, entry["title"], entry["title_hash"], entry.get("etag"), entry.get("last_modified")),
                )

            # Remove entries no longer in S3
            deleted_titles = current_titles - new_titles
            for title in deleted_titles:
                cursor.execute(
                    "DELETE FROM bag_tiddler_index WHERE bag_id = ? AND title = ?",
                    (bag_id, title),
                )

            self.conn.commit()

        print(f"[TiddlerStore] Updated bag index for {bag_id}: {len(entries)} entries, {len(deleted_titles)} removed")

    def get_bag_tiddler_index(self, bag_id: str) -> dict:
        """Get all index entries for a bag.

        Args:
            bag_id: Bag identifier

        Returns:
            dict: {title: {title_hash, etag, last_modified}}
        """
        with self.lock:
            cursor = self.conn.cursor()
            cursor.execute(
                "SELECT title, title_hash, etag, last_modified FROM bag_tiddler_index WHERE bag_id = ?",
                (bag_id,),
            )
            rows = cursor.fetchall()

        return {
            row[0]: {"title_hash": row[1], "etag": row[2], "last_modified": row[3]}
            for row in rows
        }

    def compute_cascade_winners(self) -> dict:
        """Compute which tiddler version wins for each title across all bags.

        Walks bags by priority (highest first). First bag that has a title wins.

        Returns:
            dict: {title: {bag_id, title_hash, etag}}
        """
        bags = self.get_recipe_bags_sorted()
        winners = {}

        with self.lock:
            cursor = self.conn.cursor()
            for bag in bags:
                bag_id = bag["bag_id"]
                cursor.execute(
                    "SELECT title, title_hash, etag FROM bag_tiddler_index WHERE bag_id = ?",
                    (bag_id,),
                )
                for row in cursor.fetchall():
                    title = row[0]
                    if title not in winners:
                        winners[title] = {
                            "bag_id": bag_id,
                            "title_hash": row[1],
                            "etag": row[2],
                        }

        return winners

    def get_tiddler_bag_info(self, title: str) -> dict:
        """Get bag info for a tiddler including lower-priority versions.

        Args:
            title: Tiddler title

        Returns:
            dict: {bag_id, bag_name, is_writable, has_lower_priority_versions, lower_bags}
        """
        with self.lock:
            cursor = self.conn.cursor()
            cursor.execute(
                "SELECT source_bag_id FROM tiddlers WHERE title = ?", (title,)
            )
            row = cursor.fetchone()

        if not row:
            return {
                "bag_id": None,
                "bag_name": None,
                "is_writable": False,
                "has_lower_priority_versions": False,
                "lower_bags": [],
            }

        source_bag_id = row[0]
        recipe = self.get_recipe()
        bags = recipe.get("bags", []) if recipe else []
        sorted_bags = sorted(bags, key=lambda b: b.get("priority", 0), reverse=True)

        # Find bag info
        bag_entry = next((b for b in sorted_bags if b["bag_id"] == source_bag_id), None)
        bag_name = bag_entry.get("name", "") if bag_entry else ""
        is_writable = bag_entry.get("is_writable", True) if bag_entry else True

        # Check lower-priority bags for this title
        lower_bags = []
        found_current = False
        for bag in sorted_bags:
            if bag["bag_id"] == source_bag_id:
                found_current = True
                continue
            if found_current:
                with self.lock:
                    cursor = self.conn.cursor()
                    cursor.execute(
                        "SELECT 1 FROM bag_tiddler_index WHERE bag_id = ? AND title = ?",
                        (bag["bag_id"], title),
                    )
                    if cursor.fetchone():
                        lower_bags.append(bag["bag_id"])

        return {
            "bag_id": source_bag_id,
            "bag_name": bag_name,
            "is_writable": is_writable,
            "has_lower_priority_versions": len(lower_bags) > 0,
            "lower_bags": lower_bags,
        }

    def update_single_bag_tiddler_etag(self, bag_id: str, title: str, etag: str):
        """Update the etag for a single entry in the bag tiddler index.

        Called after pushing a tiddler to S3 to record the new S3 etag.

        Args:
            bag_id: Bag identifier
            title: Tiddler title
            etag: New S3 ETag
        """
        with self.lock:
            cursor = self.conn.cursor()
            cursor.execute(
                "UPDATE bag_tiddler_index SET etag = ? WHERE bag_id = ? AND title = ?",
                (etag, bag_id, title),
            )
            self.conn.commit()

    def get_current_tiddler_sources(self) -> dict:
        """Get mapping of title -> source_bag_id for all current tiddlers.

        Used by cascade comparison to determine what changed.

        Returns:
            dict: {title: source_bag_id}
        """
        with self.lock:
            cursor = self.conn.cursor()
            cursor.execute("SELECT title, source_bag_id FROM tiddlers")
            return {row[0]: row[1] for row in cursor.fetchall()}

    # =========================================================================
    # Timestamp Helpers
    # =========================================================================

    def _iso_to_tiddlywiki_timestamp(self, iso_timestamp: str) -> str:
        """Convert ISO timestamp to TiddlyWiki timestamp format."""
        try:
            dt = datetime.fromisoformat(iso_timestamp.replace("Z", "+00:00"))
            return dt.strftime("%Y%m%d%H%M%S") + f"{dt.microsecond // 1000:03d}"
        except Exception as e:
            print(f"[TiddlerStore] Error converting timestamp '{iso_timestamp}': {e}")
            return iso_timestamp

    # =========================================================================
    # Wiki HTML Cache Methods
    # =========================================================================

    def compute_plugin_hash(self) -> str:
        """Compute a hash of all plugin/theme/rawmarkup tiddlers for cache invalidation.

        Returns:
            str: SHA256 hex digest, or empty string if no relevant tiddlers.
        """
        all_tiddlers = self.get_all_tiddlers_as_list()

        parts = []
        for t in sorted(all_tiddlers, key=lambda x: x.get("title", "")):
            is_plugin = (
                t.get("plugin-type")
                or "$:/tags/RawMarkup" in (t.get("tags") or "")
                or (t.get("title") or "").startswith("$:/themes/")
            )
            if is_plugin:
                title = t.get("title", "")
                version = t.get("version", "")
                parts.append(f"{title}:{version}")

        if not parts:
            return ""

        combined = "|".join(parts)
        return hashlib.sha256(combined.encode("utf-8")).hexdigest()

    def get_cached_html(self, plugin_hash: str) -> Optional[str]:
        """Return cached baked HTML if plugin_hash matches."""
        with self.lock:
            cursor = self.conn.cursor()
            cursor.execute(
                "SELECT html, plugin_hash FROM wiki_html_cache WHERE id = 1"
            )
            row = cursor.fetchone()

        if not row:
            return None

        cached_html, cached_hash = row
        if cached_hash != plugin_hash:
            print(
                f"[TiddlerStore] HTML cache stale: stored={cached_hash[:8]}, "
                f"current={plugin_hash[:8] if plugin_hash else 'empty'}"
            )
            return None

        print(f"[TiddlerStore] HTML cache hit for wiki {self.wiki_id}")
        return cached_html

    def update_html_cache(self, html: str, plugin_hash: str):
        """Store baked HTML in the cache."""
        now = datetime.utcnow().isoformat() + "Z"
        with self.lock:
            cursor = self.conn.cursor()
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
            self.conn.commit()
        print(
            f"[TiddlerStore] HTML cache updated, "
            f"hash={plugin_hash[:8] if plugin_hash else 'empty'}, size={len(html)} bytes"
        )

    def clear_html_cache(self):
        """Invalidate the HTML cache."""
        with self.lock:
            cursor = self.conn.cursor()
            cursor.execute("DELETE FROM wiki_html_cache WHERE id = 1")
            self.conn.commit()
        print(f"[TiddlerStore] HTML cache cleared")

    # =========================================================================
    # Wiki Metadata
    # =========================================================================

    def record_html_save(self):
        """Record the timestamp when the HTML file was saved."""
        now = datetime.utcnow()
        tw_timestamp = now.strftime("%Y%m%d%H%M%S") + f"{now.microsecond // 1000:03d}"

        with self.lock:
            cursor = self.conn.cursor()
            cursor.execute(
                "REPLACE INTO wiki_metadata (key, value) VALUES ('last_html_save', ?)",
                (tw_timestamp,),
            )
            self.conn.commit()
        print(f"[TiddlerStore] Recorded HTML save at: {tw_timestamp}")

    def get_last_html_save(self) -> Optional[str]:
        """Get the timestamp of the last HTML save."""
        with self.lock:
            cursor = self.conn.cursor()
            cursor.execute(
                "SELECT value FROM wiki_metadata WHERE key = 'last_html_save'"
            )
            row = cursor.fetchone()
            return row[0] if row else None

    # =========================================================================
    # Sync Callback Methods
    # =========================================================================

    def register_sync_callback(
        self, callback: Callable, events: Optional[list[str]] = None
    ):
        """Register a callback for sync events.

        Args:
            callback: Function signature: (event, title, data=None)
            events: List of events: ['put', 'delete', 'all']. Default ['all'].
        """
        if events is None:
            events = ["all"]
        self._sync_callbacks.append((callback, events))
        print(f"[TiddlerStore] Registered sync callback for events: {events}")

    def unregister_sync_callback(self, callback: Callable):
        """Unregister a sync callback."""
        self._sync_callbacks = [
            (cb, events) for cb, events in self._sync_callbacks if cb != callback
        ]

    def _trigger_sync_callbacks(
        self, event: str, title: str, data: Optional[str] = None, bag_id: Optional[str] = None
    ):
        """Trigger registered sync callbacks.

        Args:
            event: 'put' or 'delete'
            title: Tiddler title
            data: Tiddler JSON (for 'put')
            bag_id: Target bag ID
        """
        if title.startswith("$:/DeletedTiddlers/"):
            return
        if title.startswith("[CONFLICT]"):
            return

        for callback, events in self._sync_callbacks:
            if "all" in events or event in events:
                try:
                    callback(event, title, data, bag_id)
                except Exception as e:
                    print(f"[TiddlerStore] Sync callback error: {e}")
                    import traceback
                    traceback.print_exc()

    # =========================================================================
    # Offline Queue Methods
    # =========================================================================

    def add_to_offline_queue(
        self, title: str, operation: str, bag_id: str, tiddler_data: Optional[str] = None
    ):
        """Add a tiddler operation to the offline queue."""
        now = datetime.utcnow().isoformat() + "Z"

        with self.lock:
            cursor = self.conn.cursor()
            cursor.execute(
                """
                INSERT INTO offline_queue (title, operation, bag_id, tiddler_data, queued_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(title, operation) DO UPDATE SET
                    bag_id = ?,
                    tiddler_data = ?,
                    queued_at = ?,
                    retry_count = 0,
                    last_error = NULL
                """,
                (title, operation, bag_id, tiddler_data, now, bag_id, tiddler_data, now),
            )
            self.conn.commit()
        print(f"[TiddlerStore] Queued offline operation: {operation} {title} (bag: {bag_id})")

    def get_offline_queue(self) -> list[dict]:
        """Get all pending offline operations."""
        with self.lock:
            cursor = self.conn.cursor()
            cursor.execute(
                """
                SELECT id, title, operation, bag_id, tiddler_data, queued_at,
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
                "bag_id": row[3],
                "tiddler_data": row[4],
                "queued_at": row[5],
                "retry_count": row[6],
                "last_error": row[7],
            }
            for row in rows
        ]

    def remove_from_offline_queue(self, queue_id: int):
        """Remove an item from the offline queue."""
        with self.lock:
            cursor = self.conn.cursor()
            cursor.execute("DELETE FROM offline_queue WHERE id = ?", (queue_id,))
            self.conn.commit()

    def update_offline_queue_error(self, queue_id: int, error: str):
        """Update retry count and error for a queue item."""
        with self.lock:
            cursor = self.conn.cursor()
            cursor.execute(
                """
                UPDATE offline_queue
                SET retry_count = retry_count + 1, last_error = ?
                WHERE id = ?
                """,
                (error, queue_id),
            )
            self.conn.commit()

    def get_offline_queue_count(self) -> int:
        """Get count of pending offline operations."""
        with self.lock:
            cursor = self.conn.cursor()
            cursor.execute("SELECT COUNT(*) FROM offline_queue")
            return cursor.fetchone()[0]

    # =========================================================================
    # Change Tracking & Notification
    # =========================================================================

    def record_change(self, bag_id: str, tiddler_title: str, change_type: str):
        """Record a sync change for notification.

        Args:
            bag_id: Bag identifier
            tiddler_title: Tiddler title
            change_type: Type of change ('added', 'modified', 'deleted')
        """
        with self.lock:
            cursor = self.conn.cursor()
            cursor.execute(
                """INSERT INTO sync_changes (bag_id, tiddler_title, change_type)
                   VALUES (?, ?, ?)""",
                (bag_id, tiddler_title, change_type),
            )
            self.conn.commit()

    def get_unseen_changes(self) -> list:
        """Get unseen changes for this wiki.

        Returns:
            list: Change dicts with keys: bag_id, tiddler_title, change_type, timestamp
        """
        with self.lock:
            cursor = self.conn.cursor()
            cursor.execute(
                """SELECT bag_id, tiddler_title, change_type, timestamp
                   FROM sync_changes
                   WHERE seen = 0
                   ORDER BY timestamp DESC"""
            )
            rows = cursor.fetchall()

        return [
            {
                "bag_id": row[0],
                "tiddler_title": row[1],
                "change_type": row[2],
                "timestamp": row[3],
            }
            for row in rows
        ]

    def mark_changes_seen(self):
        """Mark all changes as seen for this wiki."""
        with self.lock:
            cursor = self.conn.cursor()
            cursor.execute("UPDATE sync_changes SET seen = 1 WHERE seen = 0")
            self.conn.commit()

    # =========================================================================
    # Static Helpers
    # =========================================================================

    @staticmethod
    def title_to_hash(title: str) -> str:
        """Convert tiddler title to SHA256 hash."""
        return hashlib.sha256(title.encode("utf-8")).hexdigest()

    # =========================================================================
    # Cleanup
    # =========================================================================

    def close(self):
        """Close database connection."""
        if hasattr(self, "conn"):
            try:
                self.conn.close()
                print(f"[TiddlerStore] Closed DB for wiki {self.wiki_id}")
            except Exception:
                pass

    def __del__(self):
        """Clean up connections on garbage collection."""
        self.close()
