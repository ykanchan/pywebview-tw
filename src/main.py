"""Multi-wiki TiddlyWiki Manager Application."""

__version__ = "2.0.0"

import webview
import os
import sys
import threading
from pathlib import Path
from typing import Optional

# Load .env file for local development
from dotenv import load_dotenv

load_dotenv()

from api.wiki_manager import WikiManager
from api.window_manager import WindowManager
from api.tiddler_store import TiddlerStore
from api.credential_manager import CredentialManager
from api.bag_recipe_manager import BagRecipeManager
from api.s3_sync_manager import (
    S3SyncManager,
    NetworkError,
    AuthenticationError,
    ConfigurationError,
)
from api.sync_coordinator import SyncCoordinator

###
framework_path = os.path.join(
    sys._MEIPASS if hasattr(sys, "_MEIPASS") else ".", "Frameworks"
)
os.environ["DYLD_LIBRARY_PATH"] = f"{framework_path}:/opt/homebrew/opt/sqlite3/lib"
###


class WikiWindowAPI:
    """API for individual wiki windows - each window gets its own instance."""

    def __init__(
        self,
        wiki_id: str,
        wiki_dir: str,
        wiki_manager: WikiManager,
        window_manager: WindowManager,
        s3_manager: Optional[S3SyncManager] = None,
        credential_manager: Optional[CredentialManager] = None,
        bag_recipe_manager: Optional[BagRecipeManager] = None,
        recipe_id: Optional[str] = None,
    ):
        """Initialize API for a specific wiki window.

        Args:
            wiki_id: UUID of the wiki
            wiki_dir: Path to the wikis directory
            wiki_manager: WikiManager instance for operations
            window_manager: WindowManager instance for rebake/reload
            s3_manager: Optional S3SyncManager for cloud sync
            credential_manager: Optional CredentialManager for S3 config
            bag_recipe_manager: Optional BagRecipeManager for bag/recipe operations
            recipe_id: Optional recipe ID associated with this wiki
        """
        self.wiki_id = wiki_id
        self.wiki_manager = wiki_manager
        self._window_manager = window_manager
        self._s3_manager = s3_manager
        self._credential_manager = credential_manager
        self._bag_recipe_manager = bag_recipe_manager
        self._recipe_id = recipe_id
        self._window = None  # Will be set after window creation

        # Initialize TiddlerStore for this wiki (private to avoid PyWebView serialization issues)
        self._tiddler_store = TiddlerStore(wiki_id, Path(wiki_dir))
        print(f"[WikiWindowAPI] Initialized TiddlerStore for wiki {wiki_id}")

        # Cache recipe bag info for quick lookup
        self._writable_bag_id: Optional[str] = None
        self._recipe_bag_ids_ordered: list[str] = []
        if bag_recipe_manager and recipe_id:
            try:
                self._writable_bag_id = bag_recipe_manager.get_writable_bag(recipe_id)
                ordered = bag_recipe_manager.get_recipe_bags_ordered(recipe_id)
                self._recipe_bag_ids_ordered = [e['bag_id'] for e in ordered]
                print(f"[WikiWindowAPI] Recipe {recipe_id}: writable_bag={self._writable_bag_id[:8]}, bags={len(self._recipe_bag_ids_ordered)}")
            except ValueError as e:
                print(f"[WikiWindowAPI] Warning: recipe lookup failed: {e}")

        # Debounced rebake state — triggered when plugin/theme/rawmarkup tiddlers change
        self._rebake_timer: Optional[threading.Timer] = None
        self._rebake_lock = threading.Lock()
        self._bake_ready = threading.Event()
        self._bake_ready.set()  # No bake in progress initially

        # Register tiddler change callback (for plugin rebake + S3 sync)
        self._tiddler_store.register_sync_callback(
            self._on_tiddler_change, events=["put", "delete"]
        )

        # Initialize SyncCoordinator if S3 is enabled for this wiki
        self._sync_coordinator: Optional[SyncCoordinator] = None
        self._init_s3_sync()

    def set_window(self, window):
        """Set the window reference for this API instance.

        This is called by WindowManager after the window is created,
        allowing us to push updates to TiddlyWiki via evaluate_js.

        Args:
            window: The pywebview window instance
        """
        self._window = window
        print(f"[WikiWindowAPI] Window reference set for wiki {self.wiki_id}")

        # Push initial sync status to TiddlyWiki
        # Use a small delay to ensure TiddlyWiki is fully booted
        import threading

        def push_initial_state():
            import time

            time.sleep(2.0)  # Wait for TiddlyWiki to boot
            print(f"[WikiWindowAPI] Pushing initial sync state to TiddlyWiki")
            if self._sync_coordinator:
                self._push_status_to_tiddlywiki(
                    self._sync_coordinator.get_sync_status()
                )

        threading.Thread(target=push_initial_state, daemon=True).start()

    def save(self, payload: dict) -> str:
        """Save wiki content for this specific wiki (full HTML save).

        Uploads to S3 if enabled. Does NOT update the HTML cache —
        only the hidden boot baking process should populate it, because
        the save HTML may not reflect pending plugin changes that need a reload.

        Args:
            payload: Dictionary with 'text' (HTML content)

        Returns:
            str: Success message
        """
        try:
            print(f"[WikiWindowAPI] save called for wiki: {self.wiki_id}")

            html_content = payload.get("text", "")
            if not html_content:
                raise ValueError("No content to save")

            print(f"[WikiWindowAPI] Content length: {len(html_content)} bytes")

            # Record the HTML save timestamp for smart first-sync
            self._tiddler_store.record_html_save()

            # Upload HTML to S3 if sync is enabled
            if self._s3_manager:
                try:
                    print(f"[WikiWindowAPI] Uploading HTML to S3...")
                    self._s3_manager.upload_wiki_html(self.wiki_id, html_content)
                    print(f"[WikiWindowAPI] HTML uploaded to S3 successfully")
                except Exception as s3_error:
                    print(
                        f"[WikiWindowAPI] S3 HTML upload failed (non-fatal): {s3_error}"
                    )

            print(f"[WikiWindowAPI] Save successful")
            return "Save successful"

        except Exception as e:
            print(f"[WikiWindowAPI] Error saving: {e}")
            import traceback

            traceback.print_exc()
            raise

    # Tiddler sync adaptor methods
    def get_updated_tiddlers(
        self, since_timestamp: str = None, current_tiddlers: list = None
    ) -> dict:
        """Get tiddlers that have been modified since a given timestamp.

        This method is used by the sync adaptor for efficient synchronization.
        It returns only the titles of tiddlers that have changed, not the full content.

        When S3 sync is enabled, this method first syncs with S3 (push pending changes,
        pull remote changes) before returning SQLite changes. This way TiddlyWiki's
        syncer controls the sync timing.

        Args:
            since_timestamp: ISO format timestamp. If None, returns all tiddlers.
            current_tiddlers: List of tiddler titles currently loaded in TiddlyWiki.
                            Used for deletion detection.

        Returns:
            dict: {
                'modifications': [list of tiddler titles],
                'deletions': [list of deleted tiddler titles],
                's3_sync': {optional sync stats if S3 enabled}
            }
        """
        try:
            # If S3 sync is enabled, do S3 sync first
            s3_sync_result = None
            if self._sync_coordinator:
                try:
                    s3_sync_result = self._sync_coordinator.sync_and_get_changes()
                except Exception as e:
                    # Log error but continue - return local changes anyway
                    print(f"[WikiWindowAPI] S3 sync error (continuing with local): {e}")
                    import traceback

                    traceback.print_exc()

            # Get SQLite changes (includes any S3-pulled changes)
            result = self._tiddler_store.get_updated_tiddlers(
                since_timestamp, current_tiddlers
            )

            # Merge S3-pulled titles into modifications/deletions
            # (timestamp-based query may miss them if their 'modified' field is older)
            if s3_sync_result:
                existing_mods = set(result.get("modifications", []))
                for title in s3_sync_result.get("downloaded_titles", []):
                    if title not in existing_mods:
                        result["modifications"].append(title)

                existing_dels = set(result.get("deletions", []))
                for title in s3_sync_result.get("deleted_titles", []):
                    if title not in existing_dels:
                        result["deletions"].append(title)

                result["s3_sync"] = s3_sync_result

            return result
        except Exception as e:
            print(f"[WikiWindowAPI] Error getting updated tiddlers: {e}")
            import traceback

            traceback.print_exc()
            raise

    def get_tiddler(self, title: str) -> str:
        """Get a complete tiddler by title.

        Args:
            title: Tiddler title

        Returns:
            str: Complete tiddler data as JSON string, or None if not found
        """
        try:
            print(f"[WikiWindowAPI] get_tiddler called: {title}")
            tiddler_json = self._tiddler_store.get_tiddler(title)
            if tiddler_json:
                print(f"[WikiWindowAPI] Found tiddler: {title}")
            else:
                print(f"[WikiWindowAPI] Tiddler not found: {title}")
            return tiddler_json
        except Exception as e:
            print(f"[WikiWindowAPI] Error getting tiddler: {e}")
            import traceback

            traceback.print_exc()
            raise

    def put_tiddler(self, title: str, tiddler_json: str) -> dict:
        """Create or update a tiddler (bag-aware).

        If bags/recipes are configured:
        1. Look up which bag currently owns this title (if exists)
        2. If new: assign to writable (top-priority) bag
        3. Enforce readonly — reject if target bag is not writable
        4. Store in bag_tiddlers table
        5. Update cascade (tiddlers table)

        Args:
            title: Tiddler title
            tiddler_json: Tiddler data as JSON string (from TiddlyWiki's getTiddlerAsJson)

        Returns:
            dict: Response with success status and adaptorInfo
        """
        try:
            print(f"[WikiWindowAPI] put_tiddler called: {title}")

            # Sync history tiddler is local-only — skip sync callback
            source = "conflict" if title == "$:/SyncOverwriteLog" else "tiddlywiki"

            if self._bag_recipe_manager and self._recipe_id and self._writable_bag_id:
                # Bag-aware path
                existing_bag = self._tiddler_store.find_bag_for_tiddler(
                    title, self._recipe_bag_ids_ordered
                )

                if existing_bag:
                    # Tiddler exists — check if its bag is writable
                    if existing_bag != self._writable_bag_id:
                        # Readonly bag — create override in writable bag
                        print(f"[WikiWindowAPI] Tiddler '{title}' in readonly bag {existing_bag[:8]}, creating override in writable bag")
                    target_bag = self._writable_bag_id
                else:
                    # New tiddler — goes to writable bag
                    target_bag = self._writable_bag_id

                # Store in bag_tiddlers
                self._tiddler_store.put_bag_tiddler(
                    target_bag, title, tiddler_json, source=source
                )

                # Update cascade for this title
                self._recompute_cascade_for_title(title)

                return {
                    "success": True,
                    "adaptorInfo": {"bag": target_bag}
                }
            else:
                # Legacy path — no bag context
                result = self._tiddler_store.put_tiddler(title, tiddler_json, source=source)
                return result

        except Exception as e:
            print(f"[WikiWindowAPI] Error putting tiddler: {e}")
            import traceback

            traceback.print_exc()
            raise

    def delete_tiddler(self, title: str) -> dict:
        """Delete a tiddler (bag-aware with cascade reveal).

        If bags/recipes are configured:
        1. Find which bag owns this title (highest priority first)
        2. Enforce readonly — reject if that bag is not writable
        3. Delete from bag_tiddlers
        4. Recompute cascade — if same title exists in lower-priority bag, it gets revealed

        Args:
            title: Tiddler title

        Returns:
            dict: Response indicating success, with optional reveal info
        """
        try:
            print(f"[WikiWindowAPI] delete_tiddler called: {title}")

            source = "conflict" if title == "$:/SyncOverwriteLog" else "tiddlywiki"

            if self._bag_recipe_manager and self._recipe_id and self._writable_bag_id:
                # Bag-aware path
                owning_bag = self._tiddler_store.find_bag_for_tiddler(
                    title, self._recipe_bag_ids_ordered
                )

                if not owning_bag:
                    print(f"[WikiWindowAPI] Tiddler not found in any bag: {title}")
                    # Still delete from tiddlers table if present
                    self._tiddler_store.delete_tiddler(title, source=source)
                    return {"status": "success"}

                if owning_bag != self._writable_bag_id:
                    print(f"[WikiWindowAPI] Cannot delete '{title}' — belongs to readonly bag {owning_bag[:8]}")
                    return {"status": "error", "error": "readonly", "message": f"Cannot delete: tiddler belongs to a readonly bag"}

                # Delete from writable bag
                self._tiddler_store.delete_bag_tiddler(owning_bag, title, source=source)

                # Recompute cascade — may reveal lower-priority version
                self._recompute_cascade_for_title(title)

                return {"status": "success"}
            else:
                # Legacy path
                deleted = self._tiddler_store.delete_tiddler(title, source=source)
                if deleted:
                    print(f"[WikiWindowAPI] Deleted tiddler: {title}")
                else:
                    print(f"[WikiWindowAPI] Tiddler not found (already deleted?): {title}")
                return {"status": "success"}

        except Exception as e:
            print(f"[WikiWindowAPI] Error deleting tiddler: {e}")
            import traceback

            traceback.print_exc()
            raise

    # S3 Sync Methods

    def _init_s3_sync(self):
        """Initialize S3 sync if enabled for this wiki."""
        print(f"[WikiWindowAPI] _init_s3_sync called for wiki {self.wiki_id}")
        print(
            f"[WikiWindowAPI] s3_manager={self._s3_manager is not None}, credential_manager={self._credential_manager is not None}"
        )

        if not self._s3_manager or not self._credential_manager:
            print(f"[WikiWindowAPI] S3 sync not configured - missing manager(s)")
            return

        # Check if S3 is enabled for this wiki
        wiki_config = self._credential_manager.get_wiki_s3_config(self.wiki_id)
        print(f"[WikiWindowAPI] Wiki S3 config: {wiki_config}")

        if not wiki_config.get("s3_enabled"):
            print(f"[WikiWindowAPI] S3 sync not enabled for wiki {self.wiki_id}")
            return

        print(f"[WikiWindowAPI] Initializing S3 sync for wiki {self.wiki_id}")

        # Create SyncCoordinator with callbacks and bag/recipe context
        self._sync_coordinator = SyncCoordinator(
            wiki_id=self.wiki_id,
            tiddler_store=self._tiddler_store,
            s3_manager=self._s3_manager,
            bag_recipe_manager=self._bag_recipe_manager,
            recipe_id=self._recipe_id,
            on_status_change=self._push_status_to_tiddlywiki,
            on_notification=self._push_notification_to_tiddlywiki,
            on_sync_log=self._push_sync_log_to_tiddlywiki,
        )
        print(f"[WikiWindowAPI] SyncCoordinator created (bag-aware, driven by TiddlyWiki syncer)")

    def _on_tiddler_change(self, event: str, title: str, data: Optional[str] = None, bag_id: Optional[str] = None):
        """Handle tiddler change events for S3 sync and plugin rebake.

        Args:
            event: 'put' or 'delete'
            title: Tiddler title
            data: Tiddler JSON data (for 'put')
            bag_id: Bag UUID this change belongs to (for bag-aware sync)
        """
        print(
            f"[WikiWindowAPI] _on_tiddler_change called: event={event}, title={title}, bag_id={bag_id}"
        )
        if self._sync_coordinator:
            print(f"[WikiWindowAPI] Queuing S3 push for: {title}")
            self._sync_coordinator.queue_push(title, event, data, bag_id=bag_id)

            # If an overwrite was logged, push the log tiddler to TiddlyWiki immediately
            if self._sync_coordinator._overwrite_log_dirty:
                self._inject_tiddler_to_tiddlywiki("$:/SyncOverwriteLog")
                self._sync_coordinator._overwrite_log_dirty = False
        else:
            print(f"[WikiWindowAPI] No sync coordinator - S3 sync not enabled")

        # Check if this is a plugin/theme/rawmarkup change → schedule rebake
        is_plugin = False
        if event == "put" and data:
            try:
                import json

                parsed = json.loads(data)
                is_plugin = (
                    parsed.get("plugin-type")
                    or "$:/tags/RawMarkup" in (parsed.get("tags") or "")
                    or title.startswith("$:/themes/")
                )
            except (json.JSONDecodeError, Exception):
                pass
        elif event == "delete":
            is_plugin = title.startswith("$:/plugins/") or title.startswith(
                "$:/themes/"
            )

        if is_plugin:
            print(f"[WikiWindowAPI] Plugin tiddler changed, scheduling rebake: {title}")
            self._schedule_rebake()

    # =========================================================================
    # Bag/Recipe Cascade Methods
    # =========================================================================

    def _recompute_cascade_for_title(self, title: str):
        """Recompute cascade for a single title and update the tiddlers table.

        After a put or delete on a bag_tiddler, this determines the winning
        version across all bags and updates the materialized tiddlers table.

        Args:
            title: Tiddler title to recompute
        """
        if not self._bag_recipe_manager or not self._recipe_id:
            return

        bag_contents = self._tiddler_store.get_bag_contents_for_recipe(
            self._recipe_bag_ids_ordered
        )

        winner = self._bag_recipe_manager.resolve_cascade_for_title(
            self._recipe_id, title, bag_contents
        )

        with self._tiddler_store.db_lock:
            cursor = self._tiddler_store.db_conn.cursor()
            if winner:
                bag_id, tiddler_json = winner
                cursor.execute(
                    """
                    INSERT INTO tiddlers (title, tiddler_data)
                    VALUES (?, json(?))
                    ON CONFLICT(title) DO UPDATE SET
                        tiddler_data = json(excluded.tiddler_data)
                    """,
                    (title, tiddler_json),
                )
                print(f"[WikiWindowAPI] Cascade: '{title}' winner from bag {bag_id[:8]}")
            else:
                cursor.execute("DELETE FROM tiddlers WHERE title = ?", (title,))
                print(f"[WikiWindowAPI] Cascade: '{title}' removed (no winner)")
            self._tiddler_store.db_conn.commit()

    def get_wiki_bags(self) -> list:
        """Get bags in this wiki's recipe with names, priorities, and writable status.

        Returns:
            list of dicts: [{"bag_id", "name", "description", "priority", "writable"}, ...]
        """
        if not self._bag_recipe_manager or not self._recipe_id:
            return []

        try:
            return self._bag_recipe_manager.get_recipe_bag_details(self._recipe_id)
        except ValueError:
            return []

    def get_tiddler_info(self, title: str) -> dict:
        """Get bag info for a tiddler (used by TiddlyWiki's adaptorInfo).

        Args:
            title: Tiddler title

        Returns:
            dict with bag info: {"bag": bag_id} or empty dict
        """
        if not self._recipe_bag_ids_ordered:
            return {}

        bag_id = self._tiddler_store.find_bag_for_tiddler(
            title, self._recipe_bag_ids_ordered
        )
        if bag_id:
            return {"bag": bag_id}
        return {}

    # =========================================================================
    # Debounced Rebake — auto-rebuild HTML when plugins change
    # =========================================================================

    def _schedule_rebake(self):
        """Schedule a debounced rebake (3s after last plugin change)."""
        self._bake_ready.clear()
        if self._rebake_timer:
            self._rebake_timer.cancel()
        self._rebake_timer = threading.Timer(3.0, self._do_rebake)
        self._rebake_timer.daemon = True
        self._rebake_timer.start()
        print(f"[WikiWindowAPI] Rebake scheduled (3s debounce)")

    def _do_rebake(self):
        """Run hidden boot bake and reload the wiki window."""
        with self._rebake_lock:
            try:
                print(f"[WikiWindowAPI] Rebake starting for wiki {self.wiki_id}")

                # Gather plugin tiddlers for baking
                tiddlers = self._tiddler_store.get_all_tiddlers_as_list()
                plugin_tiddlers = [
                    t
                    for t in tiddlers
                    if t.get("plugin-type")
                    or "$:/tags/RawMarkup" in (t.get("tags") or "")
                    or (t.get("title") or "").startswith("$:/themes/")
                ]

                plugin_hash = self._tiddler_store.compute_plugin_hash()

                baked_html = self._window_manager.bake_wiki_html(
                    plugin_tiddlers=plugin_tiddlers,
                    tiddler_store=self._tiddler_store,
                    plugin_hash=plugin_hash,
                )

                print(
                    f"[WikiWindowAPI] Rebake complete ({len(baked_html)} bytes), updating temp file"
                )
                self._window_manager.update_wiki_temp_file(self.wiki_id, baked_html)

            except Exception as e:
                print(f"[WikiWindowAPI] Rebake failed: {e}")
                import traceback

                traceback.print_exc()
            finally:
                self._bake_ready.set()

    def _inject_tiddler_to_tiddlywiki(self, title: str):
        """Push a tiddler from SQLite directly into TiddlyWiki via evaluate_js.

        Used for local-only tiddlers (like $:/SyncOverwriteLog) that need to
        appear in the UI immediately but are filtered from get_updated_tiddlers.

        Args:
            title: Tiddler title to inject
        """
        if not self._window:
            return

        try:
            tiddler_json = self._tiddler_store.get_tiddler(title)
            if not tiddler_json:
                return

            # Escape for JS embedding
            import json

            escaped = json.dumps(tiddler_json)

            js_code = f"""
            (function() {{
                if (window.$tw && $tw.wiki) {{
                    var data = JSON.parse({escaped});
                    $tw.wiki.addTiddler(new $tw.Tiddler(data));
                    console.log('[PyWebView] Injected tiddler: {title}');
                }}
            }})();
            """
            self._window.evaluate_js(js_code)
        except Exception as e:
            print(f"[WikiWindowAPI] Error injecting tiddler {title}: {e}")

    def _push_status_to_tiddlywiki(self, status: dict):
        """Push sync status update to TiddlyWiki via evaluate_js.

        This is called by SyncCoordinator when status changes.

        Args:
            status: Sync status dict
        """
        if not self._window:
            print("[WikiWindowAPI] Cannot push status - no window reference")
            return

        try:
            import json

            status_json = json.dumps(status)
            status_json.replace("'", "\\'")
            js_code = f"""
            (function() {{
                if (window.$tw && $tw.wiki) {{
                    // Update status tiddler
                    $tw.wiki.addTiddler(new $tw.Tiddler({{
                        title: "$:/temp/S3SyncStatus",
                        text: '{status_json}',
                        type: "application/json",
                        s3_enabled: "{str(status.get('enabled', False)).lower()}",
                        s3_online: "{str(status.get('online', False)).lower()}",
                        s3_syncing: "{str(status.get('syncing', False)).lower()}",
                        s3_last_sync: "{status.get('last_sync', '')}",
                        s3_pending_push: "{status.get('pending_push', 0)}"
                    }}));
                    console.log('[PyWebView] Sync status pushed to TiddlyWiki');
                }}
            }})();
            """
            self._window.evaluate_js(js_code)
        except Exception as e:
            print(f"[WikiWindowAPI] Error pushing status to TiddlyWiki: {e}")

    def _push_notification_to_tiddlywiki(self, notification: dict):
        """Push a notification to TiddlyWiki via evaluate_js.

        This is called by SyncCoordinator when a notification should be shown.

        Args:
            notification: Notification dict with id, title, type, message, timestamp
        """
        if not self._window:
            print("[WikiWindowAPI] Cannot push notification - no window reference")
            return

        try:
            import json

            notification_json = json.dumps(notification)
            js_code = f"""
            (function() {{
                if (window.$tw && $tw.wiki) {{
                    // Dispatch custom event for toast notification
                    var event = new CustomEvent('sync-notification', {{
                        detail: {notification_json}
                    }});
                    document.dispatchEvent(event);
                    console.log('[PyWebView] Sync notification dispatched:', {notification_json});
                }}
            }})();
            """
            self._window.evaluate_js(js_code)
            print(
                f"[WikiWindowAPI] Pushed notification to TiddlyWiki: {notification['type']}"
            )
        except Exception as e:
            print(f"[WikiWindowAPI] Error pushing notification to TiddlyWiki: {e}")

    def get_s3_sync_status(self) -> dict:
        """Get current S3 sync status.

        Returns:
            dict with sync status information
        """
        if not self._sync_coordinator:
            return {"enabled": False, "wiki_id": self.wiki_id}
        return self._sync_coordinator.get_sync_status()

    def force_sync(self) -> dict:
        """Force an immediate sync with S3.

        Returns:
            dict with sync status
        """
        if not self._sync_coordinator:
            return {"error": "S3 sync not enabled"}

        try:
            self._sync_coordinator.force_sync()
            return self._sync_coordinator.get_sync_status()
        except Exception as e:
            return {"error": str(e)}

    def stop_sync(self):
        """Clean up sync coordinator (called when window closes).

        Note: No background thread to stop since sync is driven by TiddlyWiki's syncer.
        This method is kept for interface compatibility.
        """
        if self._sync_coordinator:
            print(f"[WikiWindowAPI] Cleaning up S3 sync for wiki {self.wiki_id}")
            # No thread to stop - sync is driven by TiddlyWiki's syncer
            self._sync_coordinator = None

    def _push_sync_log_to_tiddlywiki(self, message: str):
        """Push a sync log message to TiddlyWiki's syncer.logger.

        This is called by SyncCoordinator when a sync event should be logged.

        Args:
            message: Log message to send to syncer.logger
        """
        if not self._window:
            print("[WikiWindowAPI] Cannot push sync log - no window reference")
            return

        try:
            # Escape the message for JavaScript
            escaped_message = (
                message.replace("\\", "\\\\").replace("'", "\\'").replace("\n", "\\n")
            )
            js_code = f"""
            (function() {{
                if (window.$tw && $tw.syncer && $tw.syncer.logger) {{
                    $tw.syncer.logger.log('{escaped_message}');
                }} else {{
                    console.log('[S3 Sync]', '{escaped_message}');
                }}
            }})();
            """
            self._window.evaluate_js(js_code)
        except Exception as e:
            print(f"[WikiWindowAPI] Error pushing sync log to TiddlyWiki: {e}")

    # =========================================================================
    # Version History Methods
    # =========================================================================

    def get_tiddler_version_history(self, title: str, limit: int = 20) -> dict:
        """Get version history for a tiddler from S3.

        Args:
            title: Tiddler title
            limit: Maximum number of versions to return (default: 20)

        Returns:
            dict with versions list or error:
            {
                'versions': [
                    {
                        'version_id': str,
                        'etag': str,
                        'last_modified': str,
                        'size': int,
                        'is_delete_marker': bool,
                        'is_latest': bool
                    },
                    ...
                ]
            }
            or {'error': str} if S3 not enabled or error occurs
        """
        if not self._s3_manager:
            return {"error": "S3 sync not enabled"}

        try:
            # Convert title to hash
            title_hash = self._s3_manager.title_to_hash(title)

            # Get versions from S3
            versions = self._s3_manager.get_tiddler_versions(
                self.wiki_id, title_hash, limit
            )

            return {"versions": versions}

        except Exception as e:
            print(f"[WikiWindowAPI] Error getting version history for {title}: {e}")
            import traceback

            traceback.print_exc()
            return {"error": str(e)}

    def get_tiddler_version(self, title: str, version_id: str) -> dict:
        """Get a specific version of a tiddler from S3.

        Args:
            title: Tiddler title
            version_id: S3 VersionId to retrieve

        Returns:
            dict with tiddler data or error:
            {
                'tiddler': dict,  # Full tiddler as object
                'version_id': str,
                'last_modified': str,
                'is_latest': bool
            }
            or {'error': str} if S3 not enabled or version not found
        """
        if not self._s3_manager:
            return {"error": "S3 sync not enabled"}

        try:
            # Convert title to hash
            title_hash = self._s3_manager.title_to_hash(title)

            # Download specific version
            result = self._s3_manager.download_tiddler_version(
                self.wiki_id, title_hash, version_id
            )

            if not result:
                return {"error": f"Version not found: {version_id}"}

            return {
                "tiddler": result["tiddler_data"],
                "version_id": result["version_id"],
                "last_modified": result["last_modified"],
                "is_latest": result["is_latest"],
            }

        except Exception as e:
            print(
                f"[WikiWindowAPI] Error getting version {version_id} for {title}: {e}"
            )
            import traceback

            traceback.print_exc()
            return {"error": str(e)}

    def compare_tiddler_versions(
        self, title: str, version_id_old: str, version_id_new: str
    ) -> dict:
        """Compare two versions of a tiddler.

        Args:
            title: Tiddler title
            version_id_old: VersionId of older version
            version_id_new: VersionId of newer version

        Returns:
            dict with comparison results or error:
            {
                'old': {...},
                'new': {...},
                'text_changed': bool,
                'tags_changed': bool,
                'fields_changed': list[str]
            }
            or {'error': str} if S3 not enabled or versions not found
        """
        if not self._s3_manager:
            return {"error": "S3 sync not enabled"}

        try:
            # Convert title to hash
            title_hash = self._s3_manager.title_to_hash(title)

            # Compare versions
            result = self._s3_manager.compare_tiddler_versions(
                self.wiki_id, title_hash, version_id_old, version_id_new
            )

            if not result:
                return {"error": "One or both versions not found"}

            return result

        except Exception as e:
            print(f"[WikiWindowAPI] Error comparing versions for {title}: {e}")
            import traceback

            traceback.print_exc()
            return {"error": str(e)}

    def diff_tiddler_versions(
        self,
        title: str,
        version_id_old: str,
        version_id_new: str,
        diff_format: str = "unified",
    ) -> dict:
        """Generate a text diff between two versions of a tiddler.

        Args:
            title: Tiddler title
            version_id_old: VersionId of older version
            version_id_new: VersionId of newer version
            diff_format: 'unified' or 'html'

        Returns:
            dict with diff results or error
        """
        if not self._s3_manager:
            return {"error": "S3 sync not enabled"}

        try:
            title_hash = self._s3_manager.title_to_hash(title)
            result = self._s3_manager.diff_tiddler_versions(
                self.wiki_id, title_hash, version_id_old, version_id_new, diff_format
            )

            if not result:
                return {"error": "One or both versions not found"}

            return result

        except Exception as e:
            print(f"[WikiWindowAPI] Error diffing versions for {title}: {e}")
            import traceback

            traceback.print_exc()
            return {"error": str(e)}


class MultiWikiApp:
    """Main application class for multi-wiki TiddlyWiki manager."""

    def __init__(self):
        """Initialize the application."""
        # Get the directory where this script is located
        base_path = Path(__file__).parent

        # Store as strings to avoid PyWebView serialization issues with Path objects
        self._base_path_str = str(base_path)
        self._app_path_str = str(base_path / "app")

        # Initialize managers
        self.wiki_manager = WikiManager(self._base_path_str)

        # BagRecipeManager uses the same metadata file as WikiManager
        self._bag_recipe_manager = BagRecipeManager(
            Path(self._base_path_str) / "app" / "data" / "wikis.json"
        )

        # Read base TiddlyWiki HTML template (keep original relative paths)
        self._base_html = self.wiki_manager.get_base_html()

        # Wikis directory — temp HTML files are written here so that
        # relative paths like ../../assets/tiddlywikicore-5.3.8.js resolve correctly
        self._wikis_dir = str((base_path / "app" / "data" / "wikis").resolve())

        self.window_manager = WindowManager(
            base_html=self._base_html,
            wikis_dir=self._wikis_dir,
        )

        # Track current wiki for save operations (used on mobile)
        self._current_wiki_id = None

        # Mobile wiki API (used when navigating to wiki on mobile)
        self._mobile_wiki_api: Optional[WikiWindowAPI] = None

        # S3 sync components
        self._credential_manager = CredentialManager(
            Path(self._base_path_str) / "app" / "data" / "s3_config.db"
        )
        self._s3_manager: Optional[S3SyncManager] = None
        self._s3_unlocked = False  # True when master password has been entered

        # Auto-configure S3 from environment variables (for local development)
        self._init_s3_from_env()

    def _init_s3_from_env(self):
        """Initialize S3 manager from environment variables if available.

        This allows local development without needing to enter credentials
        through the UI. Environment variables take precedence.
        """
        bucket = os.environ.get("S3_BUCKET")
        region = os.environ.get("S3_REGION", "us-east-1")
        access_key = os.environ.get("AWS_ACCESS_KEY_ID")
        secret_key = os.environ.get("AWS_SECRET_ACCESS_KEY")
        master_password = os.environ.get("S3_MASTER_PASSWORD")

        if bucket and access_key and secret_key:
            print(f"[API] Auto-configuring S3 from environment variables")
            print(f"[API] Bucket: {bucket}, Region: {region}")
            try:
                # Store credentials in encrypted config if master password is provided
                if master_password:
                    print(f"[API] Storing credentials with master password")
                    self._credential_manager.store_credentials(
                        access_key, secret_key, bucket, region, master_password
                    )

                self._s3_manager = S3SyncManager(
                    access_key=access_key,
                    secret_key=secret_key,
                    bucket=bucket,
                    region=region,
                )
                self._s3_unlocked = True
                print(f"[API] S3 auto-configured successfully from .env")
            except Exception as e:
                print(f"[API] Failed to auto-configure S3: {e}")
        else:
            print(f"[API] S3 env vars not set, skipping auto-config")

    # API methods exposed to JavaScript
    def test_api(self) -> str:
        """Test method to verify API is working.

        Returns:
            str: Test message
        """
        print("[API] test_api called")
        return "API is working!"

    def create_wiki(self, name: str, description: str = "") -> dict:
        """Create a new wiki.

        Args:
            name: Name for the new wiki
            description: Optional description

        Returns:
            dict: Wiki metadata
        """
        try:
            print(
                f"[API] create_wiki called: name='{name}', description='{description}'"
            )
            wiki_data = self.wiki_manager.create_wiki(
                name, description, bag_recipe_manager=self._bag_recipe_manager
            )
            print(f"[API] Created wiki: {wiki_data['name']} (ID: {wiki_data['id']})")

            # Auto-enable S3 sync for new wikis if S3 is configured and unlocked
            if self._s3_unlocked and self._s3_manager:
                wiki_id = wiki_data["id"]
                print(f"[API] Auto-enabling S3 sync for new wiki: {wiki_id}")
                self._credential_manager.set_wiki_s3_enabled(wiki_id, True)

                # Push registry to S3 so other devices can see the new wiki
                # HTML upload deferred to first explicit save
                print(f"[API] Pushing registry to S3 after wiki creation")
                self.sync_registry_push()

            return wiki_data
        except Exception as e:
            print(f"[API] Error creating wiki: {e}")
            raise

    def delete_wiki(self, wiki_id: str) -> bool:
        """Delete a wiki.

        Args:
            wiki_id: UUID of the wiki to delete

        Returns:
            bool: True if successful
        """
        try:
            result = self.wiki_manager.delete_wiki(wiki_id)
            print(f"Deleted wiki: {wiki_id}")
            return result
        except Exception as e:
            print(f"Error deleting wiki: {e}")
            raise

    def update_wiki(
        self, wiki_id: str, name: str = None, description: str = None
    ) -> dict:
        """Update wiki metadata.

        Args:
            wiki_id: UUID of the wiki
            name: New name for the wiki (optional)
            description: New description for the wiki (optional)

        Returns:
            dict: Updated wiki metadata
        """
        try:
            print(f"[API] update_wiki called: wiki_id={wiki_id}, name={name}")
            result = self.wiki_manager.update_wiki(wiki_id, name, description)
            print(f"[API] Updated wiki: {wiki_id}")
            return result
        except Exception as e:
            print(f"[API] Error updating wiki: {e}")
            raise

    def list_wikis(self) -> list:
        """List all wikis.

        Returns:
            list: List of wiki metadata dictionaries
        """
        try:
            print(f"[API] list_wikis called")
            print(f"[API] Base path: {self._base_path_str}")
            print(f"[API] Data dir: {self.wiki_manager._data_dir_str}")
            print(f"[API] Metadata file: {self.wiki_manager._metadata_file_str}")
            wikis = self.wiki_manager.list_wikis()
            print(f"[API] Listed {len(wikis)} wikis")
            for wiki in wikis:
                print(f"[API]   - {wiki['name']} (ID: {wiki['id']})")
            return wikis
        except Exception as e:
            print(f"[API] Error listing wikis: {e}")
            import traceback

            traceback.print_exc()
            raise

    def open_wiki(self, wiki_id: str) -> dict:
        """Open a wiki in a new window (desktop) or navigate to it (mobile).

        Uses SQLite-cached HTML with hidden-window baking on cache miss.

        Args:
            wiki_id: UUID of the wiki to open

        Returns:
            dict: Status information
        """
        try:
            print(f"[API] open_wiki called: wiki_id='{wiki_id}'")
            wiki = self.wiki_manager.get_wiki(wiki_id)

            # Update last opened timestamp
            self.wiki_manager.update_last_opened(wiki_id)

            # Get baked wiki HTML (from cache or via hidden boot)
            wiki_html = self._get_or_bake_wiki_html(wiki_id)

            # Get recipe_id for this wiki
            recipe_id = wiki.get("recipe_id")

            # Detect platform
            is_android_env = (
                os.environ.get("ANDROID_ARGUMENT") is not None
                or os.environ.get("ANDROID_PRIVATE") is not None
                or os.environ.get("ANDROID_ROOT") is not None
            )
            is_mobile = is_android_env

            wikis_dir = str(self.wiki_manager._get_wikis_dir())

            if is_mobile:
                print(f"[API] Mobile platform detected")
                self._current_wiki_id = wiki_id

                self._mobile_wiki_api = WikiWindowAPI(
                    wiki_id,
                    wikis_dir,
                    self.wiki_manager,
                    self.window_manager,
                    s3_manager=self._s3_manager if self._s3_unlocked else None,
                    credential_manager=self._credential_manager,
                    bag_recipe_manager=self._bag_recipe_manager,
                    recipe_id=recipe_id,
                )

                self.window_manager.load_wiki_html_in_window(
                    self.window_manager.main_window,
                    wiki_html,
                    js_api=self._mobile_wiki_api,
                )

                return {
                    "status": "success",
                    "wiki_id": wiki_id,
                    "wiki_name": wiki["name"],
                    "is_mobile": True,
                    "navigated": True,
                }
            else:
                print(f"[API] Desktop platform, creating window for: {wiki['name']}")

                wiki_api = WikiWindowAPI(
                    wiki_id,
                    wikis_dir,
                    self.wiki_manager,
                    self.window_manager,
                    s3_manager=self._s3_manager if self._s3_unlocked else None,
                    credential_manager=self._credential_manager,
                    bag_recipe_manager=self._bag_recipe_manager,
                    recipe_id=recipe_id,
                )

                self.window_manager.create_wiki_window(
                    wiki_id, wiki_html, wiki["name"], js_api=wiki_api
                )
                print(f"[API] Opened wiki: {wiki['name']} (ID: {wiki_id})")
                return {"status": "success", "wiki_id": wiki_id, "is_mobile": False}

        except Exception as e:
            print(f"[API] Error opening wiki: {e}")
            import traceback

            traceback.print_exc()
            raise

    def _get_or_bake_wiki_html(self, wiki_id: str) -> str:
        """Get baked wiki HTML from cache or generate via hidden boot.

        HTML uses original relative paths (e.g. ../../assets/tiddlywikicore-5.3.8.js).
        These resolve correctly because the HTML is written to a temp file
        in the wikis directory and loaded via file URL.

        Args:
            wiki_id: UUID of the wiki

        Returns:
            str: Baked HTML content (relative paths intact)
        """
        wikis_dir = self.wiki_manager._get_wikis_dir()
        store = TiddlerStore(wiki_id, wikis_dir)

        try:
            plugin_hash = store.compute_plugin_hash()
            cached_html = store.get_cached_html(plugin_hash)

            if cached_html:
                print(
                    f"[API] Cache hit for wiki {wiki_id} (hash={plugin_hash[:12] if plugin_hash else 'empty'})"
                )
                return cached_html

            print(f"[API] Cache miss for wiki {wiki_id}, baking...")

            # Get plugin tiddlers for baking
            plugin_tiddlers = self._get_plugin_tiddlers_for_baking(store)

            if not plugin_tiddlers and not plugin_hash:
                # No plugins at all — use base HTML directly, cache it
                print(f"[API] No plugins, using base HTML directly")
                store.update_html_cache(self._base_html, plugin_hash)
                return self._base_html

            # Bake via hidden window
            baked_html = self.window_manager.bake_wiki_html(
                plugin_tiddlers=plugin_tiddlers,
                tiddler_store=store,
                plugin_hash=plugin_hash,
            )

            print(
                f"[API] Baked and cached HTML for wiki {wiki_id} ({len(baked_html)} bytes)"
            )

            return baked_html

        finally:
            store.close()

    def _get_plugin_tiddlers_for_baking(self, store: TiddlerStore) -> list:
        """Get plugin/theme/rawmarkup tiddlers for hidden boot baking.

        Args:
            store: TiddlerStore instance

        Returns:
            list: List of tiddler dicts suitable for $tw.preloadTiddlers
        """
        tiddlers = store.get_all_tiddlers_as_list()
        plugin_tiddlers = []

        for t in tiddlers:
            is_plugin = (
                t.get("plugin-type")
                or "$:/tags/RawMarkup" in (t.get("tags") or "")
                or (t.get("title") or "").startswith("$:/themes/")
            )
            if is_plugin:
                plugin_tiddlers.append(t)

        print(f"[API] Found {len(plugin_tiddlers)} plugin tiddlers for baking")
        return plugin_tiddlers

    def save(self, payload: dict) -> str:
        """Save wiki content (mobile proxy).

        Delegates to the mobile WikiWindowAPI instance which stores
        HTML in SQLite cache and uploads to S3.

        Args:
            payload: Dictionary with 'text' (HTML content)

        Returns:
            str: Success message
        """
        if self._mobile_wiki_api:
            return self._mobile_wiki_api.save(payload)
        raise ValueError("No wiki is currently open")

    def get_platform(self) -> str:
        """Get the current platform.

        Returns:
            str: Platform name (e.g., 'darwin', 'linux', 'win32', 'android')
        """
        return sys.platform

    # =========================================================================
    # Mobile Wiki API Proxy Methods
    # These methods delegate to _mobile_wiki_api for TiddlyWiki sync on mobile
    # =========================================================================

    def get_updated_tiddlers(
        self, since_timestamp: str = None, current_tiddlers: list = None
    ) -> dict:
        """Proxy to WikiWindowAPI.get_updated_tiddlers for mobile."""
        if self._mobile_wiki_api:
            return self._mobile_wiki_api.get_updated_tiddlers(
                since_timestamp, current_tiddlers
            )
        raise ValueError("No wiki is currently open on mobile")

    def get_tiddler(self, title: str) -> str:
        """Proxy to WikiWindowAPI.get_tiddler for mobile."""
        if self._mobile_wiki_api:
            return self._mobile_wiki_api.get_tiddler(title)
        raise ValueError("No wiki is currently open on mobile")

    def put_tiddler(self, title: str, tiddler_json: str) -> dict:
        """Proxy to WikiWindowAPI.put_tiddler for mobile."""
        if self._mobile_wiki_api:
            return self._mobile_wiki_api.put_tiddler(title, tiddler_json)
        raise ValueError("No wiki is currently open on mobile")

    def delete_tiddler(self, title: str) -> dict:
        """Proxy to WikiWindowAPI.delete_tiddler for mobile."""
        if self._mobile_wiki_api:
            return self._mobile_wiki_api.delete_tiddler(title)
        raise ValueError("No wiki is currently open on mobile")

    def get_s3_sync_status(self) -> dict:
        """Proxy to WikiWindowAPI.get_s3_sync_status for mobile."""
        if self._mobile_wiki_api:
            return self._mobile_wiki_api.get_s3_sync_status()
        return {"enabled": False, "message": "No wiki open"}

    def force_sync(self) -> dict:
        """Proxy to WikiWindowAPI.force_sync for mobile."""
        if self._mobile_wiki_api:
            return self._mobile_wiki_api.force_sync()
        return {"error": "No wiki open"}

    def get_sync_audit_log(
        self, limit: int = 100, offset: int = 0, action_filter: str = None
    ) -> dict:
        """Proxy to WikiWindowAPI.get_sync_audit_log for mobile."""
        if self._mobile_wiki_api:
            return self._mobile_wiki_api.get_sync_audit_log(
                limit, offset, action_filter
            )
        return {"error": "No wiki open"}

    def get_pending_notifications(self) -> dict:
        """Proxy to WikiWindowAPI.get_pending_notifications for mobile."""
        if self._mobile_wiki_api:
            return self._mobile_wiki_api.get_pending_notifications()
        return {"notifications": []}

    def acknowledge_notification(self, notification_id: str) -> dict:
        """Proxy to WikiWindowAPI.acknowledge_notification for mobile."""
        if self._mobile_wiki_api:
            return self._mobile_wiki_api.acknowledge_notification(notification_id)
        return {"success": False, "error": "No wiki open"}

    def acknowledge_all_notifications(self) -> dict:
        """Proxy to WikiWindowAPI.acknowledge_all_notifications for mobile."""
        if self._mobile_wiki_api:
            return self._mobile_wiki_api.acknowledge_all_notifications()
        return {"success": False, "error": "No wiki open"}

    def get_conflict_count(self) -> dict:
        """Proxy to WikiWindowAPI.get_conflict_count for mobile."""
        if self._mobile_wiki_api:
            return self._mobile_wiki_api.get_conflict_count()
        return {"notification_count": 0}

    # =========================================================================
    # Bag & Recipe API Methods
    # =========================================================================

    def list_bags(self) -> list:
        """List all bags.

        Returns:
            list: List of bag metadata dicts
        """
        return self._bag_recipe_manager.list_bags()

    def create_bag(self, name: str, description: str = "") -> dict:
        """Create a new bag.

        Args:
            name: Bag name
            description: Optional description

        Returns:
            dict: Bag metadata
        """
        try:
            return self._bag_recipe_manager.create_bag(name, description)
        except Exception as e:
            print(f"[API] Error creating bag: {e}")
            raise

    def delete_bag(self, bag_id: str) -> bool:
        """Delete a bag.

        Args:
            bag_id: UUID of the bag

        Returns:
            bool: True if deleted
        """
        try:
            return self._bag_recipe_manager.delete_bag(bag_id)
        except Exception as e:
            print(f"[API] Error deleting bag: {e}")
            raise

    def list_recipes(self) -> list:
        """List all recipes.

        Returns:
            list: List of recipe metadata dicts
        """
        return self._bag_recipe_manager.list_recipes()

    def create_recipe(self, name: str, description: str = "", bag_entries: list = None) -> dict:
        """Create a new recipe.

        Args:
            name: Recipe name
            description: Optional description
            bag_entries: Optional list of {"bag_id": str, "priority": int} dicts

        Returns:
            dict: Recipe metadata
        """
        try:
            return self._bag_recipe_manager.create_recipe(name, description, bag_entries)
        except Exception as e:
            print(f"[API] Error creating recipe: {e}")
            raise

    def delete_recipe(self, recipe_id: str) -> bool:
        """Delete a recipe.

        Args:
            recipe_id: UUID of the recipe

        Returns:
            bool: True if deleted
        """
        try:
            return self._bag_recipe_manager.delete_recipe(recipe_id)
        except Exception as e:
            print(f"[API] Error deleting recipe: {e}")
            raise

    def update_recipe(self, recipe_id: str, name: str = None, description: str = None) -> dict:
        """Update recipe metadata.

        Args:
            recipe_id: UUID of the recipe
            name: New name (optional)
            description: New description (optional)

        Returns:
            dict: Updated recipe metadata
        """
        try:
            return self._bag_recipe_manager.update_recipe(recipe_id, name, description)
        except Exception as e:
            print(f"[API] Error updating recipe: {e}")
            raise

    def add_bag_to_recipe(self, recipe_id: str, bag_id: str, priority: int) -> dict:
        """Add a bag to a recipe.

        Args:
            recipe_id: UUID of the recipe
            bag_id: UUID of the bag
            priority: Priority level (higher = wins cascade)

        Returns:
            dict: Updated recipe metadata
        """
        try:
            return self._bag_recipe_manager.add_bag_to_recipe(recipe_id, bag_id, priority)
        except Exception as e:
            print(f"[API] Error adding bag to recipe: {e}")
            raise

    def remove_bag_from_recipe(self, recipe_id: str, bag_id: str) -> dict:
        """Remove a bag from a recipe.

        Args:
            recipe_id: UUID of the recipe
            bag_id: UUID of the bag

        Returns:
            dict: Updated recipe metadata
        """
        try:
            return self._bag_recipe_manager.remove_bag_from_recipe(recipe_id, bag_id)
        except Exception as e:
            print(f"[API] Error removing bag from recipe: {e}")
            raise

    def get_recipe_details(self, recipe_id: str) -> dict:
        """Get detailed recipe info including bag details.

        Args:
            recipe_id: UUID of the recipe

        Returns:
            dict: Recipe with bag details
        """
        try:
            recipe = self._bag_recipe_manager.get_recipe(recipe_id)
            bags = self._bag_recipe_manager.get_recipe_bag_details(recipe_id)
            return {**recipe, "bag_details": bags}
        except Exception as e:
            print(f"[API] Error getting recipe details: {e}")
            raise

    # =========================================================================
    # S3 Configuration API Methods
    # =========================================================================

    def get_s3_config(self) -> dict:
        """Get current S3 configuration (without secrets).

        Returns:
            dict with S3 configuration status
        """
        config = self._credential_manager.get_config_without_secrets()
        config["unlocked"] = self._s3_unlocked
        return config

    def save_s3_config(
        self,
        bucket: str,
        region: str,
        access_key: str,
        secret_key: str,
        master_password: str,
    ) -> dict:
        """Save S3 configuration with encrypted credentials.

        Args:
            bucket: S3 bucket name
            region: AWS region
            access_key: AWS Access Key ID
            secret_key: AWS Secret Access Key
            master_password: Password to encrypt credentials

        Returns:
            dict with success status
        """
        try:
            print(f"[API] Saving S3 config for bucket: {bucket}")
            result = self._credential_manager.store_credentials(
                access_key, secret_key, bucket, region, master_password
            )

            # Automatically unlock after saving
            self._unlock_s3_internal(master_password)

            return result
        except Exception as e:
            print(f"[API] Error saving S3 config: {e}")
            return {"success": False, "error": str(e)}

    def unlock_s3(self, master_password: str) -> dict:
        """Unlock S3 sync by validating master password.

        This should be called at app startup if S3 is configured.

        Args:
            master_password: The master password

        Returns:
            dict with success status
        """
        try:
            return self._unlock_s3_internal(master_password)
        except Exception as e:
            print(f"[API] Error unlocking S3: {e}")
            return {"success": False, "error": str(e)}

    def _unlock_s3_internal(
        self, master_password: str, sync_registry: bool = True
    ) -> dict:
        """Internal method to unlock S3 sync.

        Args:
            master_password: The master password
            sync_registry: Whether to sync registry after unlocking (default: True)

        Returns:
            dict with success status
        """
        if not self._credential_manager.credentials_exist():
            return {"success": False, "error": "S3 not configured"}

        if not self._credential_manager.validate_password(master_password):
            return {"success": False, "error": "Invalid password"}

        # Get credentials and create S3 manager
        creds = self._credential_manager.get_credentials(master_password)

        self._s3_manager = S3SyncManager(
            access_key=creds["access_key"],
            secret_key=creds["secret_key"],
            bucket=creds["bucket"],
            region=creds["region"],
        )

        self._s3_unlocked = True
        print(f"[API] S3 sync unlocked successfully")

        # Automatically sync registry after unlocking
        if sync_registry:
            try:
                print("[API] Auto-syncing registry after unlock...")
                sync_result = self.sync_registry()
                print(f"[API] Registry sync result: {sync_result}")
                return {"success": True, "registry_sync": sync_result}
            except Exception as e:
                print(f"[API] Registry sync failed (non-fatal): {e}")
                return {"success": True, "registry_sync_error": str(e)}

        return {"success": True}

    def test_s3_connection(self, master_password: str = None) -> dict:
        """Test S3 connectivity.

        If S3 is already unlocked, uses the existing manager.
        Otherwise, requires master_password to decrypt credentials.

        Args:
            master_password: Optional password (required if not unlocked)

        Returns:
            dict with success status and error message
        """
        try:
            if self._s3_unlocked and self._s3_manager:
                result = self._s3_manager.test_connection()
                return {"success": True, "message": "Connection successful"}

            if not master_password:
                return {"success": False, "error": "S3 not unlocked"}

            # Try to unlock and test
            unlock_result = self._unlock_s3_internal(master_password)
            if not unlock_result.get("success"):
                return unlock_result

            result = self._s3_manager.test_connection()
            return {"success": True, "message": "Connection successful"}

        except NetworkError as e:
            return {"success": False, "error": "network", "message": str(e)}
        except AuthenticationError as e:
            return {"success": False, "error": "auth", "message": str(e)}
        except ConfigurationError as e:
            return {"success": False, "error": "config", "message": str(e)}
        except Exception as e:
            return {"success": False, "error": "unknown", "message": str(e)}

    def delete_s3_config(self) -> dict:
        """Delete S3 configuration.

        Returns:
            dict with success status
        """
        try:
            result = self._credential_manager.delete_credentials()
            self._s3_manager = None
            self._s3_unlocked = False
            print(f"[API] S3 config deleted")
            return result
        except Exception as e:
            print(f"[API] Error deleting S3 config: {e}")
            return {"success": False, "error": str(e)}

    def s3_credentials_exist(self) -> bool:
        """Check if S3 credentials are configured.

        Returns:
            bool: True if credentials exist
        """
        return self._credential_manager.credentials_exist()

    def get_wiki_s3_config(self, wiki_id: str) -> dict:
        """Get S3 configuration for a specific wiki.

        Args:
            wiki_id: Wiki identifier

        Returns:
            dict with wiki S3 settings
        """
        return self._credential_manager.get_wiki_s3_config(wiki_id)

    def set_wiki_s3_enabled(self, wiki_id: str, enabled: bool) -> dict:
        """Enable or disable S3 sync for a specific wiki.

        Args:
            wiki_id: Wiki identifier
            enabled: Whether to enable S3 sync

        Returns:
            dict with success status
        """
        try:
            result = self._credential_manager.set_wiki_s3_enabled(wiki_id, enabled)
            print(f"[API] Set S3 enabled={enabled} for wiki {wiki_id}")
            return result
        except Exception as e:
            print(f"[API] Error setting wiki S3 config: {e}")
            return {"success": False, "error": str(e)}

    def get_all_wikis_s3_config(self) -> list:
        """Get S3 configuration for all wikis.

        Returns:
            list of wiki configs with S3 status
        """
        wikis = self.wiki_manager.list_wikis()
        result = []

        for wiki in wikis:
            s3_config = self._credential_manager.get_wiki_s3_config(wiki["id"])
            result.append(
                {
                    **wiki,
                    "s3_enabled": s3_config.get("s3_enabled", False),
                    "last_sync": s3_config.get("last_registry_sync"),
                }
            )

        return result

    # =========================================================================
    # Registry Sync API Methods
    # =========================================================================

    def sync_registry(self) -> dict:
        """Sync wiki registry with S3.

        Downloads remote registry, merges with local, then uploads.
        Creates HTML files for any new wikis from S3.

        Returns:
            dict with sync results
        """
        if not self._s3_unlocked or not self._s3_manager:
            return {"success": False, "error": "S3 not unlocked"}

        try:
            print("[API] Starting registry sync...")

            # First, download and merge remote registry
            pull_result = self.wiki_manager.sync_registry_from_s3(self._s3_manager)

            # Create HTML files for new wikis and enable S3 for them
            for wiki_id in pull_result.get("needs_download", []):
                try:
                    self.wiki_manager.create_wiki_from_s3(wiki_id, self._s3_manager)
                    # Auto-enable S3 sync for wikis downloaded from S3
                    self._credential_manager.set_wiki_s3_enabled(wiki_id, True)
                    print(f"[API] Created and enabled S3 for wiki: {wiki_id}")
                except Exception as e:
                    print(f"[API] Error creating wiki from S3: {wiki_id}, {e}")

            # Get list of S3-enabled wikis to upload
            s3_enabled_wikis = self._credential_manager.get_all_s3_enabled_wikis()

            # Upload local registry (only S3-enabled wikis)
            push_result = self.wiki_manager.sync_registry_to_s3(
                self._s3_manager, wiki_ids=s3_enabled_wikis
            )

            return {"success": True, "pull": pull_result, "push": push_result}

        except Exception as e:
            print(f"[API] Error syncing registry: {e}")
            import traceback

            traceback.print_exc()
            return {"success": False, "error": str(e)}

    def sync_registry_pull(self) -> dict:
        """Pull wiki registry from S3 (download only).

        Downloads remote registry and merges with local.

        Returns:
            dict with sync results
        """
        if not self._s3_unlocked or not self._s3_manager:
            return {"success": False, "error": "S3 not unlocked"}

        try:
            result = self.wiki_manager.sync_registry_from_s3(self._s3_manager)

            # Create HTML files for new wikis
            for wiki_id in result.get("needs_download", []):
                try:
                    self.wiki_manager.create_wiki_from_s3(wiki_id, self._s3_manager)
                    self._credential_manager.set_wiki_s3_enabled(wiki_id, True)
                except Exception as e:
                    print(f"[API] Error creating wiki from S3: {wiki_id}, {e}")

            return {"success": True, **result}

        except Exception as e:
            print(f"[API] Error pulling registry: {e}")
            return {"success": False, "error": str(e)}

    def sync_registry_push(self) -> dict:
        """Push wiki registry to S3 (upload only).

        Uploads local wiki metadata for S3-enabled wikis.

        Returns:
            dict with sync results
        """
        if not self._s3_unlocked or not self._s3_manager:
            return {"success": False, "error": "S3 not unlocked"}

        try:
            # Only sync S3-enabled wikis
            s3_enabled_wikis = self._credential_manager.get_all_s3_enabled_wikis()
            result = self.wiki_manager.sync_registry_to_s3(
                self._s3_manager, wiki_ids=s3_enabled_wikis
            )
            return {"success": True, **result}

        except Exception as e:
            print(f"[API] Error pushing registry: {e}")
            return {"success": False, "error": str(e)}


def main():
    """Main entry point for the application."""
    app = MultiWikiApp()

    # Path to the React app index.html (built from react-app folder)
    react_index_path = Path(app._app_path_str) / "index.html"

    # Check if the React app has been built
    if not react_index_path.exists():
        print("=" * 60)
        print("ERROR: React app not built!")
        print("=" * 60)
        print(f"Expected path: {react_index_path}")
        print("\nPlease build the React app first:")
        print("  cd react-app")
        print("  npm install")
        print("  npm run build")
        print("=" * 60)
        sys.exit(1)

    # Create main window with React app
    window = webview.create_window(
        "TiddlyWiki Manager",
        str(react_index_path),
        width=1200,
        height=800,
        resizable=True,
        min_size=(800, 600),
        js_api=app,
        text_select=True,
    )

    app.window_manager.set_main_window(window)

    def on_loaded():
        """Called when the main window has loaded."""
        print("TiddlyWiki Manager started successfully!")
        print(f"Version: {__version__}")
        print(f"Base path: {app._base_path_str}")
        print(f"App directory: {app._app_path_str}")
        print(f"Data directory: {app.wiki_manager._data_dir_str}")

    # Start the application with SSL enabled for Android compatibility
    # This uses HTTPS with a self-signed certificate, which Android accepts
    webview.start(on_loaded, debug=True, ssl=True)
    # webview.start(on_loaded, ssl=True)


if __name__ == "__main__":
    main()
