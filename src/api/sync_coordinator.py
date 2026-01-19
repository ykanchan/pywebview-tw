"""
Sync Coordinator for S3 Sync

Orchestrates background synchronization between SQLite and S3.
Handles push/pull operations, conflict detection, and offline queue processing.
"""

import json
import threading
import time
from datetime import datetime
from typing import Optional, Callable

from .s3_sync_manager import (
    S3SyncManager,
    S3SyncError,
    NetworkError,
    AuthenticationError,
    ConfigurationError
)
from .tiddler_store import TiddlerStore


class SyncCoordinator:
    """Orchestrates background synchronization between SQLite and S3."""

    def __init__(
        self,
        wiki_id: str,
        tiddler_store: TiddlerStore,
        s3_manager: S3SyncManager,
        poll_interval: int = 30,
        on_status_change: Optional[Callable] = None,
        on_error: Optional[Callable] = None
    ):
        """Initialize coordinator for a specific wiki.

        Args:
            wiki_id: Wiki identifier
            tiddler_store: TiddlerStore instance for SQLite operations
            s3_manager: S3SyncManager instance for S3 operations
            poll_interval: Seconds between S3 polling (default: 30)
            on_status_change: Callback when sync status changes
            on_error: Callback when errors occur
        """
        self.wiki_id = wiki_id
        self.tiddler_store = tiddler_store
        self.s3_manager = s3_manager
        self.poll_interval = poll_interval
        self.on_status_change = on_status_change
        self.on_error = on_error

        # Thread control
        self._running = False
        self._thread: Optional[threading.Thread] = None
        self._stop_event = threading.Event()

        # Status tracking
        self._online = True
        self._last_sync: Optional[str] = None
        self._sync_in_progress = False

        print(f"[SyncCoordinator] Initialized for wiki {wiki_id}")

    def start(self):
        """Start background sync thread."""
        if self._running:
            print(f"[SyncCoordinator] Already running for wiki {self.wiki_id}")
            return

        self._running = True
        self._stop_event.clear()

        # Process any offline queue from previous session
        self._process_startup_queue()

        # Start background thread
        self._thread = threading.Thread(
            target=self._sync_loop,
            name=f"SyncCoordinator-{self.wiki_id[:8]}",
            daemon=True
        )
        self._thread.start()
        print(f"[SyncCoordinator] Started background sync for wiki {self.wiki_id}")

    def stop(self):
        """Stop background sync thread gracefully."""
        if not self._running:
            return

        print(f"[SyncCoordinator] Stopping sync for wiki {self.wiki_id}")
        self._running = False
        self._stop_event.set()

        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=5.0)

        print(f"[SyncCoordinator] Stopped sync for wiki {self.wiki_id}")

    def _sync_loop(self):
        """Main sync loop running in background thread.

        Only polls S3 for remote changes. Local changes are pushed immediately
        via queue_push() when they occur.
        """
        print(f"[SyncCoordinator] Sync loop started for wiki {self.wiki_id}")
        while self._running:
            try:
                print(f"[SyncCoordinator] Sync loop iteration - checking connectivity...")
                # Check connectivity first
                self._check_connectivity()

                if self._online:
                    print(f"[SyncCoordinator] Online - processing queues and polling S3")
                    # Process offline queue first (from previous session)
                    self._process_offline_queue()

                    # Poll for remote changes (this is the only scheduled operation)
                    self._poll_for_changes()
                else:
                    print(f"[SyncCoordinator] Offline - skipping sync")

                # Wait for next poll interval or stop signal
                print(f"[SyncCoordinator] Waiting {self.poll_interval}s for next poll...")
                self._stop_event.wait(timeout=self.poll_interval)

            except Exception as e:
                print(f"[SyncCoordinator] Sync loop error: {e}")
                import traceback
                traceback.print_exc()
                self._handle_error('sync_loop', str(e))
                # Wait before retrying
                self._stop_event.wait(timeout=5.0)
        print(f"[SyncCoordinator] Sync loop exited for wiki {self.wiki_id}")

    def _process_startup_queue(self):
        """Process any offline queue items from previous session."""
        queue_count = self.tiddler_store.get_offline_queue_count()
        if queue_count > 0:
            print(f"[SyncCoordinator] Found {queue_count} pending offline changes from previous session")

    def _check_connectivity(self):
        """Check if we can connect to S3."""
        try:
            self.s3_manager.test_connection()
            if not self._online:
                print(f"[SyncCoordinator] Back online")
                self._online = True
                self._notify_status_change()
        except NetworkError:
            if self._online:
                print(f"[SyncCoordinator] Offline - network unavailable")
                self._online = False
                self._notify_status_change()
        except (AuthenticationError, ConfigurationError) as e:
            self._handle_error('connectivity', str(e), alert=True)
            self._online = False

    # =========================================================================
    # Push Operations (SQLite -> S3)
    # =========================================================================

    def queue_push(self, title: str, operation: str, tiddler_data: Optional[str] = None):
        """Queue a tiddler change for immediate S3 push.

        Called by TiddlerStore callbacks when a tiddler is modified.
        Pushes immediately if online, otherwise queues for later.

        Args:
            title: Tiddler title
            operation: 'put' or 'delete'
            tiddler_data: Tiddler JSON data (for 'put' operations)
        """
        item = {
            'title': title,
            'operation': operation,
            'tiddler_data': tiddler_data,
            'queued_at': datetime.utcnow().isoformat() + 'Z'
        }

        print(f"[SyncCoordinator] Client change detected: {operation} for: {title}")

        # Try to push immediately if online
        if self._online:
            try:
                self._push_single(item)
                print(f"[SyncCoordinator] Immediately pushed to S3: {title}")
                return
            except NetworkError:
                print(f"[SyncCoordinator] Push failed (offline), adding to offline queue")
                self.tiddler_store.add_to_offline_queue(title, operation, tiddler_data)
                self._online = False
                self._notify_status_change()
                return
            except (AuthenticationError, ConfigurationError) as e:
                print(f"[SyncCoordinator] Push failed (auth/config): {e}")
                self._handle_error('immediate_push', str(e), alert=True)
                return
            except S3SyncError as e:
                print(f"[SyncCoordinator] Push failed (S3 error): {e}, adding to offline queue")
                self.tiddler_store.add_to_offline_queue(title, operation, tiddler_data)
                return
        else:
            # Offline - add to persistent queue
            print(f"[SyncCoordinator] Offline - adding to offline queue: {title}")
            self.tiddler_store.add_to_offline_queue(title, operation, tiddler_data)

    def _push_single(self, item: dict):
        """Push a single tiddler to S3.

        Uses last-write-wins: local version always overwrites remote.

        Args:
            item: Queue item dict with title, operation, tiddler_data
        """
        title = item['title']
        operation = item['operation']
        tiddler_data = item['tiddler_data']

        if operation == 'put':
            # Last-write-wins: just upload local version to S3
            new_etag = self.s3_manager.upload_tiddler(
                self.wiki_id, title, tiddler_data
            )

            # Update ETag cache
            self.tiddler_store.update_etag_cache(
                title, local_etag=new_etag, remote_etag=new_etag, sync_status='synced'
            )
            print(f"[SyncCoordinator] Pushed to S3: {title}")

        elif operation == 'delete':
            title_hash = self.s3_manager.title_to_hash(title)
            self.s3_manager.delete_tiddler(self.wiki_id, title_hash)
            self.tiddler_store.delete_etag_cache(title)
            print(f"[SyncCoordinator] Deleted from S3: {title}")

        self._last_sync = datetime.utcnow().isoformat() + 'Z'

    # =========================================================================
    # Pull Operations (S3 -> SQLite)
    # =========================================================================

    def _poll_for_changes(self):
        """Check S3 for remote changes using ETag comparison."""
        self._sync_in_progress = True
        self._notify_status_change()

        try:
            # Get all remote ETags
            remote_etags = self.s3_manager.list_objects_with_etags(self.wiki_id)

            # Get cached ETags
            cached_etags = self.tiddler_store.get_all_etag_cache()

            # Find changes
            to_download = []
            to_delete_local = []

            # Check for new or modified remote tiddlers
            for title_hash, remote_etag in remote_etags.items():
                cached = cached_etags.get(title_hash)

                if not cached:
                    # New tiddler from remote
                    to_download.append(title_hash)
                elif cached.get('remote_etag') != remote_etag:
                    # Remote changed
                    to_download.append(title_hash)

            # Check for tiddlers deleted from remote
            for title_hash, cached in cached_etags.items():
                if title_hash not in remote_etags:
                    to_delete_local.append(cached['title'])

            # Apply changes
            self._apply_remote_changes(to_download, to_delete_local, remote_etags)

            self._last_sync = datetime.utcnow().isoformat() + 'Z'

        finally:
            self._sync_in_progress = False
            self._notify_status_change()

    def _apply_remote_changes(
        self,
        to_download: list[str],
        to_delete_local: list[str],
        remote_etags: dict
    ):
        """Apply remote changes to SQLite.

        Uses last-write-wins: remote version always overwrites local.

        Args:
            to_download: List of title_hashes to download
            to_delete_local: List of titles to delete locally
            remote_etags: Remote ETag mapping
        """
        # Download changed tiddlers
        for title_hash in to_download:
            try:
                result = self.s3_manager.download_tiddler(self.wiki_id, title_hash)
                if result:
                    tiddler_data = result['tiddler_data']
                    title = tiddler_data.get('title')

                    if title:
                        # Last-write-wins: remote overwrites local
                        self.tiddler_store.put_tiddler(
                            title, result['tiddler_json'], source='s3'
                        )
                        self.tiddler_store.update_etag_cache(
                            title,
                            remote_etag=result['etag'],
                            sync_status='synced'
                        )
                        print(f"[SyncCoordinator] Pulled from S3: {title}")

            except S3SyncError as e:
                print(f"[SyncCoordinator] Error downloading {title_hash}: {e}")

        # Handle deleted tiddlers
        for title in to_delete_local:
            # Check if tiddler has version history before deleting
            try:
                title_hash = self.s3_manager.title_to_hash(title)
                versions = self.s3_manager.get_tiddler_versions(
                    self.wiki_id, title_hash, limit=10
                )

                # Filter out delete markers to count real versions
                real_versions = [v for v in versions if not v['is_delete_marker']]

                if real_versions:
                    # Tiddler has version history - create phantom tiddler
                    phantom_title = f"$:/DeletedTiddlers/{title}"

                    # Get latest delete marker timestamp if available
                    delete_markers = [v for v in versions if v['is_delete_marker']]
                    deleted_at = delete_markers[0]['last_modified'] if delete_markers else datetime.utcnow().isoformat() + 'Z'

                    phantom_data = {
                        "title": phantom_title,
                        "original_title": title,
                        "deleted_at": deleted_at,
                        "version_count": len(real_versions),
                        "tags": ["$:/tags/DeletedTiddler"],
                        "text": f"This tiddler was deleted but has {len(real_versions)} version(s) in S3 history.\n\nYou can restore a previous version using the version history interface.",
                        "type": "text/vnd.tiddlywiki"
                    }
                    phantom_json = json.dumps(phantom_data)

                    # Store phantom (source='s3' to prevent sync)
                    self.tiddler_store.put_tiddler(phantom_title, phantom_json, source='s3')
                    print(f"[SyncCoordinator] Created phantom tiddler for deleted: {title} ({len(real_versions)} versions)")
                else:
                    print(f"[SyncCoordinator] Tiddler {title} has no version history, skipping phantom creation")

            except Exception as e:
                print(f"[SyncCoordinator] Error checking version history for {title}: {e}")

            # Delete the original tiddler
            self.tiddler_store.delete_tiddler(title, source='s3')
            self.tiddler_store.delete_etag_cache(title)
            print(f"[SyncCoordinator] Deleted locally (removed from S3): {title}")

    # =========================================================================
    # Offline Queue Processing
    # =========================================================================

    def _process_offline_queue(self):
        """Process queued changes from offline period."""
        queue = self.tiddler_store.get_offline_queue()

        if not queue:
            return

        print(f"[SyncCoordinator] Processing {len(queue)} offline queue items")

        for item in queue:
            try:
                self._push_single({
                    'title': item['title'],
                    'operation': item['operation'],
                    'tiddler_data': item['tiddler_data']
                })
                # Remove from queue on success
                self.tiddler_store.remove_from_offline_queue(item['id'])

            except NetworkError:
                print(f"[SyncCoordinator] Still offline, stopping queue processing")
                self._online = False
                break

            except S3SyncError as e:
                # Update error info
                self.tiddler_store.update_offline_queue_error(item['id'], str(e))
                print(f"[SyncCoordinator] Queue item failed: {item['title']} - {e}")

    # =========================================================================
    # Status and Error Handling
    # =========================================================================

    def get_sync_status(self) -> dict:
        """Get current sync status for UI display.

        Returns:
            dict with sync status information
        """
        return {
            "wiki_id": self.wiki_id,
            "enabled": True,
            "online": self._online,
            "syncing": self._sync_in_progress,
            "last_sync": self._last_sync,
            "pending_push": self.tiddler_store.get_offline_queue_count()
        }

    def _notify_status_change(self):
        """Notify status change callback."""
        if self.on_status_change:
            try:
                self.on_status_change(self.get_sync_status())
            except Exception as e:
                print(f"[SyncCoordinator] Status callback error: {e}")

    def _handle_error(self, operation: str, message: str, alert: bool = False):
        """Handle sync errors.

        Args:
            operation: What operation failed
            message: Error message
            alert: Whether to show alert to user
        """
        print(f"[SyncCoordinator] Error in {operation}: {message}")

        if self.on_error:
            try:
                self.on_error({
                    "operation": operation,
                    "message": message,
                    "alert": alert,
                    "timestamp": datetime.utcnow().isoformat() + 'Z'
                })
            except Exception as e:
                print(f"[SyncCoordinator] Error callback error: {e}")

    def is_online(self) -> bool:
        """Check if currently online.

        Returns:
            bool: True if online
        """
        return self._online

    def force_sync(self):
        """Force an immediate sync (called manually by user).

        Processes offline queue and polls S3 for remote changes.
        Note: New client changes are already pushed immediately via queue_push().
        """
        if not self._online:
            self._check_connectivity()

        if self._online:
            self._process_offline_queue()
            self._poll_for_changes()

    def initial_sync_from_s3(self):
        """Perform initial sync of all tiddlers from S3.

        Called when wiki is first opened with S3 sync enabled.
        Downloads all tiddlers from S3 to SQLite.
        """
        print(f"[SyncCoordinator] Starting initial sync from S3 for wiki {self.wiki_id}")

        try:
            # Get all tiddlers from S3
            remote_etags = self.s3_manager.list_objects_with_etags(self.wiki_id)

            if not remote_etags:
                print(f"[SyncCoordinator] No tiddlers in S3 for wiki {self.wiki_id}")
                return {"status": "success", "downloaded": 0}

            # Download all tiddlers
            downloaded = 0
            for title_hash in remote_etags:
                try:
                    result = self.s3_manager.download_tiddler(self.wiki_id, title_hash)
                    if result:
                        tiddler_data = result['tiddler_data']
                        title = tiddler_data.get('title')

                        if title:
                            # Store in SQLite (source='initial' prevents callback)
                            self.tiddler_store.put_tiddler(
                                title, result['tiddler_json'], source='initial'
                            )
                            self.tiddler_store.update_etag_cache(
                                title,
                                local_etag=result['etag'],
                                remote_etag=result['etag'],
                                sync_status='synced'
                            )
                            downloaded += 1

                except S3SyncError as e:
                    print(f"[SyncCoordinator] Error downloading {title_hash}: {e}")

            print(f"[SyncCoordinator] Initial sync complete: {downloaded} tiddlers")
            self._last_sync = datetime.utcnow().isoformat() + 'Z'
            return {"status": "success", "downloaded": downloaded}

        except NetworkError as e:
            return {"status": "error", "error": "network", "message": str(e)}
        except AuthenticationError as e:
            return {"status": "error", "error": "auth", "message": str(e)}
        except S3SyncError as e:
            return {"status": "error", "error": "s3", "message": str(e)}
