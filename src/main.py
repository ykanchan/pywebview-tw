"""Multi-wiki TiddlyWiki Manager Application."""

__version__ = "2.0.0"

import webview
import os
import sys
from pathlib import Path
from typing import Optional

# Load .env file for local development
from dotenv import load_dotenv

load_dotenv()

from api.wiki_manager import WikiManager
from api.window_manager import WindowManager
from api.tiddler_store import TiddlerStore
from api.credential_manager import CredentialManager
from api.s3_sync_manager import (
    S3SyncManager,
    NetworkError,
    AuthenticationError,
    ConfigurationError,
)
from api.sync_coordinator import SyncCoordinator

###
import os
import sys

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
        wiki_path: str,
        wiki_manager: WikiManager,
        s3_manager: Optional[S3SyncManager] = None,
        credential_manager: Optional[CredentialManager] = None,
    ):
        """Initialize API for a specific wiki window.

        Args:
            wiki_id: UUID of the wiki
            wiki_path: Path to the wiki file
            wiki_manager: WikiManager instance for operations
            s3_manager: Optional S3SyncManager for cloud sync
            credential_manager: Optional CredentialManager for S3 config
        """
        self.wiki_id = wiki_id
        self.wiki_path = wiki_path
        self.wiki_manager = wiki_manager
        self._s3_manager = s3_manager
        self._credential_manager = credential_manager
        self._window = None  # Will be set after window creation

        # Initialize TiddlerStore for this wiki (private to avoid PyWebView serialization issues)
        wiki_dir = Path(wiki_path).parent
        self._tiddler_store = TiddlerStore(wiki_id, wiki_dir)
        print(f"[WikiWindowAPI] Initialized TiddlerStore for wiki {wiki_id}")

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

        This is used by the saver plugin for full HTML exports.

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
            print(f"[WikiWindowAPI] Saving to: {self.wiki_path}")

            # Write the content to the file
            with open(self.wiki_path, "w", encoding="utf-8") as f:
                f.write(html_content)

            # Record the HTML save timestamp for smart first-sync
            self._tiddler_store.record_html_save()

            # Upload HTML to S3 if sync is enabled
            if self._s3_manager:
                try:
                    print(f"[WikiWindowAPI] Uploading HTML to S3...")
                    self._s3_manager.upload_wiki_html(self.wiki_id, html_content)
                    print(f"[WikiWindowAPI] HTML uploaded to S3 successfully")
                except Exception as s3_error:
                    # Log but don't fail the save if S3 upload fails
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
                existing_mods = set(result.get('modifications', []))
                for title in s3_sync_result.get('downloaded_titles', []):
                    if title not in existing_mods:
                        result['modifications'].append(title)

                existing_dels = set(result.get('deletions', []))
                for title in s3_sync_result.get('deleted_titles', []):
                    if title not in existing_dels:
                        result['deletions'].append(title)

                result['s3_sync'] = s3_sync_result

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
        """Create or update a tiddler.

        Args:
            title: Tiddler title
            tiddler_json: Tiddler data as JSON string (from TiddlyWiki's getTiddlerAsJson)

        Returns:
            dict: Response indicating success
        """
        try:
            print(f"[WikiWindowAPI] put_tiddler called: {title}")

            # Sync history tiddler is local-only — skip sync callback
            source = 'conflict' if title == '$:/SyncOverwriteLog' else 'tiddlywiki'
            result = self._tiddler_store.put_tiddler(title, tiddler_json, source=source)

            return result
        except Exception as e:
            print(f"[WikiWindowAPI] Error putting tiddler: {e}")
            import traceback

            traceback.print_exc()
            raise

    def delete_tiddler(self, title: str) -> dict:
        """Delete a tiddler.

        Args:
            title: Tiddler title

        Returns:
            dict: Response indicating success
        """
        try:
            print(f"[WikiWindowAPI] delete_tiddler called: {title}")

            # Sync history tiddler is local-only — skip sync callback
            source = 'conflict' if title == '$:/SyncOverwriteLog' else 'tiddlywiki'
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

        # Create SyncCoordinator with callbacks
        # Note: No poll_interval - sync is driven by TiddlyWiki's syncer via get_updated_tiddlers()
        self._sync_coordinator = SyncCoordinator(
            wiki_id=self.wiki_id,
            tiddler_store=self._tiddler_store,
            s3_manager=self._s3_manager,
            on_status_change=self._push_status_to_tiddlywiki,
            on_notification=self._push_notification_to_tiddlywiki,
            on_sync_log=self._push_sync_log_to_tiddlywiki,
        )
        print(f"[WikiWindowAPI] SyncCoordinator created (driven by TiddlyWiki syncer)")

        # Register for tiddler changes (for immediate push on save)
        self._tiddler_store.register_sync_callback(
            self._on_tiddler_change, events=["put", "delete"]
        )
        print(f"[WikiWindowAPI] Sync callback registered for immediate push")

    def _on_tiddler_change(self, event: str, title: str, data: Optional[str] = None):
        """Handle tiddler change events for S3 sync.

        Args:
            event: 'put' or 'delete'
            title: Tiddler title
            data: Tiddler JSON data (for 'put')
        """
        print(
            f"[WikiWindowAPI] _on_tiddler_change called: event={event}, title={title}"
        )
        if self._sync_coordinator:
            print(f"[WikiWindowAPI] Queuing S3 push for: {title}")
            self._sync_coordinator.queue_push(title, event, data)

            # If an overwrite was logged, push the log tiddler to TiddlyWiki immediately
            if self._sync_coordinator._overwrite_log_dirty:
                self._inject_tiddler_to_tiddlywiki('$:/SyncOverwriteLog')
                self._sync_coordinator._overwrite_log_dirty = False
        else:
            print(f"[WikiWindowAPI] No sync coordinator - S3 sync not enabled")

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
            print(f"[WikiWindowAPI] Pushed notification to TiddlyWiki: {notification['type']}")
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
            escaped_message = message.replace("\\", "\\\\").replace("'", "\\'").replace("\n", "\\n")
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
        self, title: str, version_id_old: str, version_id_new: str, diff_format: str = 'unified'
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
        self.window_manager = WindowManager()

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
            wiki_data = self.wiki_manager.create_wiki(name, description)
            print(f"[API] Created wiki: {wiki_data['name']} (ID: {wiki_data['id']})")

            # Auto-enable S3 sync for new wikis if S3 is configured and unlocked
            if self._s3_unlocked and self._s3_manager:
                wiki_id = wiki_data["id"]
                print(f"[API] Auto-enabling S3 sync for new wiki: {wiki_id}")
                self._credential_manager.set_wiki_s3_enabled(wiki_id, True)

                # Upload the HTML file to S3
                try:
                    wiki_path = self.wiki_manager.get_wiki_path(wiki_id)
                    with open(wiki_path, "r", encoding="utf-8") as f:
                        html_content = f.read()
                    print(f"[API] Uploading HTML to S3 for new wiki: {wiki_id}")
                    self._s3_manager.upload_wiki_html(wiki_id, html_content)
                except Exception as e:
                    print(f"[API] Failed to upload HTML for new wiki: {e}")

                # Push registry to S3 so other devices can see the new wiki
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

        Args:
            wiki_id: UUID of the wiki to open

        Returns:
            dict: Status information with wiki_url for mobile navigation
        """
        try:
            print(f"[API] open_wiki called: wiki_id='{wiki_id}'")
            wiki = self.wiki_manager.get_wiki(wiki_id)
            wiki_path = self.wiki_manager.get_wiki_path(wiki_id)
            print(f"[API] Wiki path: {wiki_path}")
            print(f"[API] Wiki path exists: {wiki_path.exists()}")

            # Update last opened timestamp
            self.wiki_manager.update_last_opened(wiki_id)

            # Check if we're on Android (mobile)
            # Use multiple detection methods for reliability:
            # 1. Check sys.platform (Python-for-Android reports 'linux' but we check env vars)
            # 2. Check for Android-specific environment variables set by Python-for-Android
            is_android_env = (
                os.environ.get("ANDROID_ARGUMENT") is not None
                or os.environ.get("ANDROID_PRIVATE") is not None
                or os.environ.get("ANDROID_ROOT") is not None
            )

            # sys.platform on Android is 'linux', but we need env vars to confirm it's Android
            is_mobile = is_android_env

            if is_mobile:
                print(f"[API] Platform detection: Android detected (env vars present)")
            else:
                print(f"[API] Platform detection: Desktop platform")
                print(f"[API] sys.platform = {sys.platform}")

            if is_mobile:
                # On mobile, we navigate the main window to the wiki
                # We use PyWebView's load_url to ensure the API is properly injected
                print(f"[API] Mobile platform detected, navigating main window")

                # Set the current wiki ID for save operations
                self._current_wiki_id = wiki_id
                print(f"[API] Set current wiki ID to: {wiki_id}")

                # Create WikiWindowAPI for this wiki (stores tiddler_store for sync)
                abs_wiki_path = wiki_path.resolve()
                print(f"[API] Absolute wiki path: {abs_wiki_path}")

                # Store the wiki API as a mobile-specific instance
                # This will be used for tiddler operations on mobile
                self._mobile_wiki_api = WikiWindowAPI(
                    wiki_id,
                    str(abs_wiki_path),
                    self.wiki_manager,
                    s3_manager=self._s3_manager if self._s3_unlocked else None,
                    credential_manager=self._credential_manager,
                )

                # Navigate the main window to the wiki
                # PyWebView HTTP server root is app/, wikis are in app/data/wikis/
                wiki_filename = wiki["filename"]
                wiki_url = f"data/wikis/{wiki_filename}"
                print(f"[API] Wiki URL (relative to app/): {wiki_url}")

                # Use load_url to navigate - this ensures API injection
                if self.window_manager.main_window:
                    print(f"[API] Loading wiki URL in main window...")

                    # Register a one-time loaded event to inject tiddlers
                    def on_wiki_loaded():
                        print(f"[API] Wiki page loaded, injecting tiddlers...")
                        self.window_manager._inject_tiddlers_and_boot(
                            self.window_manager.main_window, self._mobile_wiki_api
                        )
                        # Remove this handler after it fires
                        try:
                            self.window_manager.main_window.events.loaded -= (
                                on_wiki_loaded
                            )
                        except:
                            pass

                    self.window_manager.main_window.events.loaded += on_wiki_loaded

                    self.window_manager.main_window.load_url(wiki_url)
                    print(f"[API] Wiki loaded via load_url()")
                else:
                    print(f"[API] ERROR: No main window available")

                return {
                    "status": "success",
                    "wiki_id": wiki_id,
                    "wiki_url": wiki_url,
                    "wiki_name": wiki["name"],
                    "is_mobile": True,
                    "navigated": True,  # Indicates Python already navigated
                }
            else:
                # On desktop, create new window
                print(
                    f"[API] Desktop platform, creating window for wiki: {wiki['name']}"
                )
                # Convert to absolute path for desktop
                abs_wiki_path = wiki_path.resolve()
                print(f"[API] Absolute wiki path: {abs_wiki_path}")

                # Create a dedicated API instance for this wiki window
                # Pass S3 components if configured and unlocked
                print(
                    f"[API] S3 status: unlocked={self._s3_unlocked}, s3_manager={self._s3_manager is not None}"
                )
                wiki_api = WikiWindowAPI(
                    wiki_id,
                    str(abs_wiki_path),
                    self.wiki_manager,
                    s3_manager=self._s3_manager if self._s3_unlocked else None,
                    credential_manager=self._credential_manager,
                )

                self.window_manager.create_wiki_window(
                    wiki_id, str(abs_wiki_path), wiki["name"], js_api=wiki_api
                )
                print(f"[API] Opened wiki: {wiki['name']} (ID: {wiki_id})")
                return {"status": "success", "wiki_id": wiki_id, "is_mobile": False}

        except Exception as e:
            print(f"[API] Error opening wiki: {e}")
            import traceback

            traceback.print_exc()
            raise

    def save(self, payload: dict) -> str:
        """Save wiki content.

        This is called by the TiddlyWiki saver plugin when the user saves changes.
        The payload contains the full HTML content of the wiki.

        Args:
            payload: Dictionary with 'text' (HTML content), 'action', 'timestamp'

        Returns:
            str: Success message
        """
        try:
            print(f"[API] save called")

            # Get the HTML content
            html_content = payload.get("text", "")
            if not html_content:
                raise ValueError("No content to save")

            print(f"[API] Content length: {len(html_content)} bytes")

            # Get the current wiki ID (set when wiki was opened)
            if not self._current_wiki_id:
                raise ValueError("No wiki is currently open")

            print(f"[API] Saving to wiki ID: {self._current_wiki_id}")

            # Get the wiki file path
            wiki_path = self.wiki_manager.get_wiki_path(self._current_wiki_id)
            print(f"[API] Wiki file path: {wiki_path}")

            # Write the content to the file
            with open(wiki_path, "w", encoding="utf-8") as f:
                f.write(html_content)

            print(f"[API] Save successful")
            return "Save successful"

        except Exception as e:
            print(f"[API] Error saving: {e}")
            import traceback

            traceback.print_exc()
            raise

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
            return self._mobile_wiki_api.get_sync_audit_log(limit, offset, action_filter)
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


if __name__ == "__main__":
    main()
