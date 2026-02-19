"""
Sync Coordinator for S3 Sync

Orchestrates synchronization between SQLite and S3.
Driven by TiddlyWiki's syncer - no background thread.
Handles push/pull operations, conflict detection, and offline queue processing.
"""

import json
import uuid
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


# Tiddlers that change frequently on every device and should skip conflict detection.
# They still sync, but always use last-write-wins without logging/notifications.
CONFLICT_SKIP_TITLES = frozenset([
    '$:/StoryList',
])

# Binary content types that don't support text diff
BINARY_CONTENT_TYPES = frozenset([
    'image/png', 'image/jpeg', 'image/gif', 'image/webp', 'image/svg+xml',
    'image/bmp', 'image/tiff', 'image/x-icon',
    'application/pdf',
    'application/octet-stream',
    'audio/mpeg', 'audio/wav', 'audio/ogg',
    'video/mp4', 'video/webm', 'video/ogg',
    'application/zip', 'application/gzip', 'application/x-tar',
])


class SyncCoordinator:
    """Orchestrates synchronization between SQLite and S3.

    This coordinator is driven by TiddlyWiki's syncer via get_updated_tiddlers().
    No background thread - sync happens when TiddlyWiki polls for changes.
    """

    def __init__(
        self,
        wiki_id: str,
        tiddler_store: TiddlerStore,
        s3_manager: S3SyncManager,
        on_status_change: Optional[Callable] = None,
        on_error: Optional[Callable] = None,
        on_notification: Optional[Callable] = None,
        on_sync_log: Optional[Callable] = None
    ):
        """Initialize coordinator for a specific wiki.

        Args:
            wiki_id: Wiki identifier
            tiddler_store: TiddlerStore instance for SQLite operations
            s3_manager: S3SyncManager instance for S3 operations
            on_status_change: Callback when sync status changes
            on_error: Callback when errors occur
            on_notification: Callback when a notification should be shown to user
            on_sync_log: Callback to log sync events to TiddlyWiki's syncer.logger
        """
        self.wiki_id = wiki_id
        self.tiddler_store = tiddler_store
        self.s3_manager = s3_manager
        self.on_status_change = on_status_change
        self.on_error = on_error
        self.on_notification = on_notification
        self.on_sync_log = on_sync_log

        # Status tracking
        self._online = True
        self._last_sync: Optional[str] = None
        self._sync_in_progress = False
        self._overwrite_log_dirty = False
        self._restored_titles = []  # titles restored during immediate push (Scenario 4)

        print(f"[SyncCoordinator] Initialized for wiki {wiki_id}")

    # =========================================================================
    # Main Entry Point - Called by get_updated_tiddlers()
    # =========================================================================

    def sync_and_get_changes(self) -> dict:
        """Perform S3 sync and return sync statistics.

        Called by get_updated_tiddlers() before returning SQLite changes.

        Flow:
        1. Check connectivity
        2. Process offline queue (push pending local changes)
        3. Pull remote changes from S3

        Returns:
            dict with sync statistics:
            {
                'online': bool,
                'pushed': int,  # items pushed from offline queue
                'pulled': int,  # items pulled from S3
                'conflicts': int,  # conflicts detected
                'errors': list[str]  # any errors encountered
            }
        """
        result = {
            'online': False,
            'pushed': 0,
            'pulled': 0,
            'conflicts': 0,
            'errors': [],
            'downloaded_titles': [],
            'deleted_titles': []
        }

        self._sync_in_progress = True
        self._notify_status_change()

        try:
            # Check connectivity
            self._check_connectivity()
            result['online'] = self._online

            if not self._online:
                self._log_sync("S3: Offline - skipping sync")
                return result

            # Process offline queue first
            queue_result = self._process_offline_queue()
            result['pushed'] = queue_result.get('pushed', 0)
            result['conflicts'] += queue_result.get('conflicts', 0)
            if queue_result.get('errors'):
                result['errors'].extend(queue_result['errors'])

            # Pull remote changes
            pull_result = self._pull_from_s3()
            result['pulled'] = pull_result.get('pulled', 0)
            result['conflicts'] += pull_result.get('conflicts', 0)
            result['downloaded_titles'] = pull_result.get('downloaded_titles', [])
            result['deleted_titles'] = pull_result.get('deleted_titles', [])
            if pull_result.get('errors'):
                result['errors'].extend(pull_result['errors'])

            self._last_sync = datetime.utcnow().isoformat() + 'Z'

            # Log summary
            if result['pushed'] > 0 or result['pulled'] > 0 or result['conflicts'] > 0:
                self._log_sync(f"S3: Sync complete - pushed:{result['pushed']} pulled:{result['pulled']} conflicts:{result['conflicts']}")

        except Exception as e:
            error_msg = f"Sync error: {e}"
            result['errors'].append(error_msg)
            self._log_sync(f"S3: {error_msg}")
            print(f"[SyncCoordinator] {error_msg}")
            import traceback
            traceback.print_exc()

        finally:
            self._sync_in_progress = False
            self._notify_status_change()

        # If overwrite log was updated (this cycle or a previous immediate push),
        # include it so TiddlyWiki picks it up (system tiddlers are filtered by default)
        if self._overwrite_log_dirty:
            if '$:/SyncOverwriteLog' not in result['downloaded_titles']:
                result['downloaded_titles'].append('$:/SyncOverwriteLog')
            self._overwrite_log_dirty = False

        # If tiddlers were restored during immediate push (Scenario 4),
        # include them so TiddlyWiki picks them up on this sync cycle
        if self._restored_titles:
            for restored_title in self._restored_titles:
                if restored_title not in result['downloaded_titles']:
                    result['downloaded_titles'].append(restored_title)
            self._restored_titles = []

        return result

    def _check_connectivity(self):
        """Check if we can connect to S3."""
        try:
            self.s3_manager.test_connection()
            if not self._online:
                print(f"[SyncCoordinator] Back online")
                self._log_sync("S3: Connection restored")
                self._online = True
                self._notify_status_change()
        except NetworkError:
            if self._online:
                print(f"[SyncCoordinator] Offline - network unavailable")
                self._log_sync("S3: Network unavailable - offline")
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

        # Skip draft tiddlers — they are temporary and should not be synced
        if operation == 'put' and tiddler_data:
            try:
                data = json.loads(tiddler_data)
                if data.get('draft.title') or data.get('draft.of'):
                    print(f"[SyncCoordinator] Skipping draft tiddler: {title}")
                    return
            except (json.JSONDecodeError, TypeError):
                pass

        # Try to push immediately if online
        if self._online:
            try:
                push_result = self._push_single(item)
                if push_result.get('success'):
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

    def _push_single(self, item: dict) -> dict:
        """Push a single tiddler to S3 with conflict detection.

        Detects conflicts before uploading:
        - Scenario 1 & 2: Edit/Create conflict - remote ETag differs from cached
        - Scenario 4: Remote deleted - delete marker exists on S3

        Args:
            item: Queue item dict with title, operation, tiddler_data

        Returns:
            dict with 'success', 'conflict', 'action' keys
        """
        title = item['title']
        operation = item['operation']
        tiddler_data = item['tiddler_data']
        title_hash = self.s3_manager.title_to_hash(title)

        result = {'success': False, 'conflict': False, 'action': None}

        if operation == 'put':
            skip_conflict = title in CONFLICT_SKIP_TITLES

            if not skip_conflict:
                # Get cached ETag (what we last knew about remote)
                cached_etag = self.tiddler_store.get_cached_remote_etag(title)
                print(f"[SyncCoordinator] Push '{title}' - cached_etag={cached_etag}, title_hash={title_hash}")

                # Scenario 2: Remote was deleted, but we have local changes — local wins
                if self.s3_manager.has_delete_marker(self.wiki_id, title_hash):
                    # Re-upload local version (un-delete on S3)
                    new_etag = self.s3_manager.upload_tiddler(
                        self.wiki_id, title, tiddler_data
                    )
                    self.tiddler_store.update_etag_cache(
                        title, local_etag=new_etag, remote_etag=new_etag, sync_status='synced'
                    )

                    print(f"[SyncCoordinator] Re-upload '{title}' - new_etag={new_etag}")
                    self._log_sync(f"S3: OVERWRITE '{title}' - re-uploaded (was deleted remotely)")
                    self._log_overwrite(title, "Local version re-uploaded over remote deletion")
                    self._notify_user(
                        title, 'overwrite',
                        f"'{title}' was deleted on another device — your version was re-uploaded"
                    )
                    print(f"[SyncCoordinator] Re-uploaded over remote deletion: {title}")
                    result['success'] = True
                    result['action'] = 'OVERWRITE'
                    return result

                # Scenario 1 & 3: Edit/Create conflict — local wins
                current_remote_etag = self.s3_manager.get_object_etag(self.wiki_id, title_hash)

                print(f"[SyncCoordinator] Push '{title}' - remote_etag={current_remote_etag}")

                # Overwrite if:
                # - Remote exists AND cached etag differs (remote changed since last sync)
                # - Remote exists but we have NO cached etag (create conflict — both sides created it)
                if current_remote_etag and (not cached_etag or current_remote_etag != cached_etag):
                    # Remote changed since we last synced — overwrite with local version
                    self._handle_overwrite(title, tiddler_data)
                    result['success'] = True
                    result['action'] = 'OVERWRITE'
                    return result

            # No conflict (or conflict skipped) - normal upload
            new_etag = self.s3_manager.upload_tiddler(
                self.wiki_id, title, tiddler_data
            )

            # Update ETag cache
            self.tiddler_store.update_etag_cache(
                title, local_etag=new_etag, remote_etag=new_etag, sync_status='synced'
            )

            # Log the upload
            self._log_sync(f"S3: UPLOAD '{title}'")
            print(f"[SyncCoordinator] Pushed to S3: {title} - new_etag={new_etag}")
            result['success'] = True
            result['action'] = 'UPLOAD'

        elif operation == 'delete':
            # Scenario 4: Check if remote was modified since last sync before deleting
            cached_etag = self.tiddler_store.get_cached_remote_etag(title)
            if cached_etag and title not in CONFLICT_SKIP_TITLES:
                current_remote_etag = self.s3_manager.get_object_etag(self.wiki_id, title_hash)
                if current_remote_etag and current_remote_etag != cached_etag:
                    # Remote was modified — remote wins, restore locally instead of deleting
                    print(f"[SyncCoordinator] Scenario 4: '{title}' deleted locally but remote modified (cached={cached_etag}, remote={current_remote_etag})")
                    download_result = self.s3_manager.download_tiddler(self.wiki_id, title_hash)
                    if download_result and download_result.get('tiddler_json'):
                        self.tiddler_store.put_tiddler(
                            title, download_result['tiddler_json'], source='s3'
                        )
                        self.tiddler_store.update_etag_cache(
                            title,
                            remote_etag=download_result['etag'],
                            sync_status='synced'
                        )
                        self._log_sync(f"S3: RESTORED '{title}' (deleted locally, modified remotely)")
                        self._log_overwrite(title, "Remote version restored over local deletion")
                        self._notify_user(
                            title, 'overwrite',
                            f"'{title}' was deleted locally but modified on another device — restored"
                        )
                        self._restored_titles.append(title)
                        print(f"[SyncCoordinator] Restored (remote wins): {title}")
                        result['success'] = True
                        result['action'] = 'RESTORED'
                        return result

            # No remote modification — proceed with delete
            self.s3_manager.delete_tiddler(self.wiki_id, title_hash)
            self.tiddler_store.delete_etag_cache(title)

            # Log the deletion
            self._log_sync(f"S3: DELETE '{title}'")
            print(f"[SyncCoordinator] Deleted from S3: {title}")
            result['success'] = True
            result['action'] = 'DELETE'

        self._last_sync = datetime.utcnow().isoformat() + 'Z'
        return result

    def _handle_overwrite(self, title: str, local_tiddler_json: str):
        """Handle edit/create overwrite (Scenario 1 & 3) — local wins.

        Last-write-wins: upload local version over remote changes.
        S3 versioning preserves the overwritten remote version.

        Args:
            title: Tiddler title
            local_tiddler_json: Local version as JSON string
        """
        # Upload local version (overwrites remote)
        new_etag = self.s3_manager.upload_tiddler(
            self.wiki_id, title, local_tiddler_json
        )

        # Update ETag cache
        self.tiddler_store.update_etag_cache(
            title, local_etag=new_etag, remote_etag=new_etag, sync_status='synced'
        )

        # Log and notify
        self._log_sync(f"S3: OVERWRITE '{title}' - local version overwrote remote changes")
        self._log_overwrite(title, "Local version overwrote remote changes")
        self._notify_user(
            title, 'overwrite',
            f"'{title}' had remote changes — your local version was kept"
        )
        print(f"[SyncCoordinator] Overwrite (local wins): {title}")

    def _log_overwrite(self, title: str, event: str):
        """Append an entry to the local-only $:/SyncOverwriteLog tiddler.

        Args:
            title: Tiddler that was overwritten
            event: Human-readable description of what happened
        """
        history_title = '$:/SyncOverwriteLog'
        timestamp = datetime.utcnow().strftime('%Y-%m-%d %H:%M:%S UTC')

        # Build new entry in wikitext
        new_entry = f"| [[{title}]] | {event} | {timestamp} |\n"

        # Get existing content or start with header
        existing = self.tiddler_store.get_tiddler(history_title)
        if existing:
            existing_data = json.loads(existing)
            existing_text = existing_data.get('text', '')
        else:
            existing_text = '|!Tiddler|!Event|!Time|\n'

        # Append new entry
        updated_text = existing_text + new_entry

        history_tiddler = {
            'title': history_title,
            'text': updated_text,
            'type': 'text/vnd.tiddlywiki',
        }
        history_json = json.dumps(history_tiddler)

        # Store locally only (source='conflict' prevents S3 sync)
        self.tiddler_store.put_tiddler(history_title, history_json, source='conflict')
        self._overwrite_log_dirty = True
        print(f"[SyncCoordinator] Logged overwrite to $:/SyncOverwriteLog: {title}")

    # =========================================================================
    # Pull Operations (S3 -> SQLite)
    # =========================================================================

    def _pull_from_s3(self) -> dict:
        """Check S3 for remote changes and download them.

        Returns:
            dict with 'pulled', 'conflicts', 'errors' counts
        """
        result = {'pulled': 0, 'conflicts': 0, 'errors': [], 'downloaded_titles': [], 'deleted_titles': []}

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
                    # New tiddler from remote (never seen before)
                    to_download.append({'title_hash': title_hash, 'is_new': True})
                elif cached.get('remote_etag') != remote_etag:
                    # Remote changed (tiddler we've seen before was modified)
                    to_download.append({'title_hash': title_hash, 'is_new': False})

            # Check for tiddlers deleted from remote
            for title_hash, cached in cached_etags.items():
                if title_hash not in remote_etags:
                    to_delete_local.append(cached['title'])

            # Apply changes
            apply_result = self._apply_remote_changes(to_download, to_delete_local, remote_etags)
            result['pulled'] = apply_result.get('downloaded', 0) + apply_result.get('deleted', 0)
            result['conflicts'] = apply_result.get('conflicts', 0)
            result['downloaded_titles'] = apply_result.get('downloaded_titles', [])
            result['deleted_titles'] = apply_result.get('deleted_titles', [])
            if apply_result.get('errors'):
                result['errors'].extend(apply_result['errors'])

        except S3SyncError as e:
            error_msg = f"S3 pull error: {e}"
            result['errors'].append(error_msg)
            print(f"[SyncCoordinator] {error_msg}")

        return result

    def _apply_remote_changes(
        self,
        to_download: list[dict],
        to_delete_local: list[str],
        remote_etags: dict
    ) -> dict:
        """Apply remote changes to SQLite.

        Handles:
        - New tiddlers from remote → download and log as DOWNLOAD
        - Modified remote tiddlers → download and log as DOWNLOAD
        - Scenario 3: Remote exists, we had ETag cache, but not locally → restore + log

        Args:
            to_download: List of dicts with 'title_hash' and 'is_new' keys
            to_delete_local: List of titles to delete locally
            remote_etags: Remote ETag mapping

        Returns:
            dict with 'downloaded', 'deleted', 'conflicts', 'errors' counts
        """
        result = {'downloaded': 0, 'deleted': 0, 'conflicts': 0, 'errors': [], 'downloaded_titles': [], 'deleted_titles': []}

        # Download changed tiddlers
        for item in to_download:
            title_hash = item['title_hash']
            is_new_from_remote = item['is_new']

            try:
                download_result = self.s3_manager.download_tiddler(self.wiki_id, title_hash)
                if download_result:
                    tiddler_data = download_result['tiddler_data']
                    title = tiddler_data.get('title')

                    if title:
                        # Check if tiddler exists locally
                        existing = self.tiddler_store.get_tiddler(title)

                        # Determine the action type:
                        # - is_new_from_remote=True: Never seen this tiddler before → DOWNLOAD (new)
                        # - is_new_from_remote=False + existing=None: Had cache, but tiddler gone → RESTORED
                        # - is_new_from_remote=False + existing!=None: Normal remote update → DOWNLOAD
                        if is_new_from_remote:
                            action = 'DOWNLOAD'
                            log_message = f"S3: DOWNLOAD '{title}' (new from remote)"
                        elif existing is None:
                            # Scenario 4: deleted locally, modified remotely — remote wins (restore)
                            action = 'RESTORED'
                            log_message = f"S3: RESTORED '{title}' (deleted locally, modified remotely)"
                            self._log_overwrite(title, "Remote version restored over local deletion")
                            self._notify_user(
                                title, 'overwrite',
                                f"'{title}' was deleted locally but modified on another device — restored"
                            )
                            print(f"[SyncCoordinator] Restored (remote wins): {title}")
                        else:
                            action = 'DOWNLOAD'
                            log_message = f"S3: DOWNLOAD '{title}' (remote update)"

                        # Store the remote version
                        self.tiddler_store.put_tiddler(
                            title, download_result['tiddler_json'], source='s3'
                        )
                        self.tiddler_store.update_etag_cache(
                            title,
                            remote_etag=download_result['etag'],
                            sync_status='synced'
                        )

                        # Log the action
                        self._log_sync(log_message)
                        print(f"[SyncCoordinator] {action}: {title}")
                        result['downloaded'] += 1
                        result['downloaded_titles'].append(title)

            except S3SyncError as e:
                error_msg = f"Error downloading {title_hash}: {e}"
                result['errors'].append(error_msg)
                print(f"[SyncCoordinator] {error_msg}")

        # Handle deleted tiddlers (remote deleted, need to delete locally)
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

            # Log the remote deletion
            self._log_sync(f"S3: DELETE_REMOTE '{title}' (removed from S3)")
            print(f"[SyncCoordinator] Deleted locally (removed from S3): {title}")
            result['deleted'] += 1
            result['deleted_titles'].append(title)

        return result

    # =========================================================================
    # Offline Queue Processing
    # =========================================================================

    def _process_offline_queue(self) -> dict:
        """Process queued changes from offline period.

        Returns:
            dict with 'pushed', 'conflicts', 'errors' counts
        """
        result = {'pushed': 0, 'conflicts': 0, 'errors': []}

        queue = self.tiddler_store.get_offline_queue()

        if not queue:
            return result

        print(f"[SyncCoordinator] Processing {len(queue)} offline queue items")
        self._log_sync(f"S3: Processing {len(queue)} queued changes")

        for item in queue:
            try:
                push_result = self._push_single({
                    'title': item['title'],
                    'operation': item['operation'],
                    'tiddler_data': item['tiddler_data']
                })

                if push_result.get('success'):
                    result['pushed'] += 1
                if push_result.get('conflict'):
                    result['conflicts'] += 1

                # Remove from queue on success (even conflicts are "processed")
                self.tiddler_store.remove_from_offline_queue(item['id'])

            except NetworkError:
                print(f"[SyncCoordinator] Still offline, stopping queue processing")
                self._online = False
                break

            except S3SyncError as e:
                # Update error info
                self.tiddler_store.update_offline_queue_error(item['id'], str(e))
                error_msg = f"Queue item failed: {item['title']} - {e}"
                result['errors'].append(error_msg)
                print(f"[SyncCoordinator] {error_msg}")

        return result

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
        self._log_sync(f"S3: ERROR in {operation}: {message}")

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

    def force_sync(self) -> dict:
        """Force an immediate sync (called manually by user).

        Processes offline queue and polls S3 for remote changes.

        Returns:
            dict with sync statistics
        """
        return self.sync_and_get_changes()

    def initial_sync_from_s3(self):
        """Perform initial sync of all tiddlers from S3.

        Called when wiki is first opened with S3 sync enabled.
        Downloads all tiddlers from S3 to SQLite.
        """
        print(f"[SyncCoordinator] Starting initial sync from S3 for wiki {self.wiki_id}")
        self._log_sync(f"S3: Starting initial sync for wiki")

        try:
            # Get all tiddlers from S3
            remote_etags = self.s3_manager.list_objects_with_etags(self.wiki_id)

            if not remote_etags:
                print(f"[SyncCoordinator] No tiddlers in S3 for wiki {self.wiki_id}")
                self._log_sync("S3: No tiddlers found in S3")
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
            self._log_sync(f"S3: Initial sync complete - {downloaded} tiddlers downloaded")
            self._last_sync = datetime.utcnow().isoformat() + 'Z'
            return {"status": "success", "downloaded": downloaded}

        except NetworkError as e:
            self._log_sync(f"S3: Initial sync failed - network error")
            return {"status": "error", "error": "network", "message": str(e)}
        except AuthenticationError as e:
            self._log_sync(f"S3: Initial sync failed - auth error")
            return {"status": "error", "error": "auth", "message": str(e)}
        except S3SyncError as e:
            self._log_sync(f"S3: Initial sync failed - {e}")
            return {"status": "error", "error": "s3", "message": str(e)}

    # =========================================================================
    # Logging and Notification Methods
    # =========================================================================

    def _log_sync(self, message: str):
        """Log a sync event to TiddlyWiki's syncer.logger.

        Args:
            message: Log message (will be passed to JavaScript syncer.logger.log())
        """
        print(f"[SyncCoordinator] {message}")

        if self.on_sync_log:
            try:
                self.on_sync_log(message)
            except Exception as e:
                print(f"[SyncCoordinator] Sync log callback error: {e}")

    def _notify_user(self, title: str, notification_type: str, message: str):
        """Send a notification to the user.

        Triggers callback for immediate display (toast).

        Args:
            title: Related tiddler title
            notification_type: Type of notification (conflict, undelete, etc.)
            message: User-facing message
        """
        notification = {
            "id": str(uuid.uuid4()),
            "title": title,
            "type": notification_type,
            "message": message,
            "timestamp": datetime.utcnow().isoformat() + 'Z'
        }

        # Trigger callback for immediate display (toast)
        if self.on_notification:
            try:
                self.on_notification(notification)
            except Exception as e:
                print(f"[SyncCoordinator] Notification callback error: {e}")
