"""
Sync Coordinator for S3 Sync

Orchestrates synchronization between SQLite and S3.
Driven by TiddlyWiki's syncer - no background thread.
Handles push/pull operations, conflict detection, and offline queue processing.

Bag-aware: pushes to writable bag, pulls from all bags in recipe,
recomputes cascade after each pull cycle.
"""

import json
import uuid
from datetime import datetime
from typing import Optional, Callable, TYPE_CHECKING

from .s3_sync_manager import (
    S3SyncManager,
    S3SyncError,
    NetworkError,
    AuthenticationError,
    ConfigurationError
)
from .tiddler_store import TiddlerStore

if TYPE_CHECKING:
    from .bag_recipe_manager import BagRecipeManager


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
        bag_recipe_manager: Optional["BagRecipeManager"] = None,
        recipe_id: Optional[str] = None,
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
            bag_recipe_manager: BagRecipeManager for cascade resolution
            recipe_id: Recipe ID associated with this wiki
            on_status_change: Callback when sync status changes
            on_error: Callback when errors occur
            on_notification: Callback when a notification should be shown to user
            on_sync_log: Callback to log sync events to TiddlyWiki's syncer.logger
        """
        self.wiki_id = wiki_id
        self.tiddler_store = tiddler_store
        self.s3_manager = s3_manager
        self.bag_recipe_manager = bag_recipe_manager
        self.recipe_id = recipe_id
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

        # Readonly bag sync throttling (5 minute interval)
        self._readonly_sync_interval = 300  # seconds
        self._last_readonly_sync: Optional[datetime] = None

        # Cache writable bag ID for quick lookup
        self._writable_bag_id: Optional[str] = None
        if bag_recipe_manager and recipe_id:
            try:
                self._writable_bag_id = bag_recipe_manager.get_writable_bag(recipe_id)
            except ValueError:
                pass

        print(f"[SyncCoordinator] Initialized for wiki {wiki_id}, recipe={recipe_id}, writable_bag={self._writable_bag_id}")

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

    def queue_push(self, title: str, operation: str, tiddler_data: Optional[str] = None, bag_id: Optional[str] = None):
        """Queue a tiddler change for immediate S3 push.

        Called by TiddlerStore callbacks when a tiddler is modified.
        Pushes immediately if online, otherwise queues for later.

        Args:
            title: Tiddler title
            operation: 'put' or 'delete'
            tiddler_data: Tiddler JSON data (for 'put' operations)
            bag_id: Bag UUID to push to (uses writable bag if not provided)
        """
        # Resolve bag_id — use writable bag if not explicitly provided
        resolved_bag_id = bag_id or self._writable_bag_id or ''

        item = {
            'title': title,
            'operation': operation,
            'tiddler_data': tiddler_data,
            'bag_id': resolved_bag_id,
            'queued_at': datetime.utcnow().isoformat() + 'Z'
        }

        print(f"[SyncCoordinator] Client change detected: {operation} for: {title} (bag={resolved_bag_id[:8] if resolved_bag_id else 'none'})")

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
                self.tiddler_store.add_to_offline_queue(title, operation, tiddler_data, bag_id=resolved_bag_id)
                self._online = False
                self._notify_status_change()
                return
            except (AuthenticationError, ConfigurationError) as e:
                print(f"[SyncCoordinator] Push failed (auth/config): {e}")
                self._handle_error('immediate_push', str(e), alert=True)
                return
            except S3SyncError as e:
                print(f"[SyncCoordinator] Push failed (S3 error): {e}, adding to offline queue")
                self.tiddler_store.add_to_offline_queue(title, operation, tiddler_data, bag_id=resolved_bag_id)
                return
        else:
            # Offline - add to persistent queue
            print(f"[SyncCoordinator] Offline - adding to offline queue: {title}")
            self.tiddler_store.add_to_offline_queue(title, operation, tiddler_data, bag_id=resolved_bag_id)

    def _push_single(self, item: dict) -> dict:
        """Push a single tiddler to S3 with conflict detection.

        Uses bag-scoped S3 paths (bags/{bag_id}/tiddlers/).

        Args:
            item: Queue item dict with title, operation, tiddler_data, bag_id

        Returns:
            dict with 'success', 'conflict', 'action' keys
        """
        title = item['title']
        operation = item['operation']
        tiddler_data = item['tiddler_data']
        bag_id = item.get('bag_id') or self._writable_bag_id or ''
        title_hash = self.s3_manager.title_to_hash(title)

        result = {'success': False, 'conflict': False, 'action': None}

        if operation == 'put':
            skip_conflict = title in CONFLICT_SKIP_TITLES

            if not skip_conflict:
                # Get cached ETag (what we last knew about remote)
                cached_etag = self.tiddler_store.get_cached_remote_etag(title, bag_id=bag_id)
                print(f"[SyncCoordinator] Push '{title}' bag={bag_id[:8]} - cached_etag={cached_etag}")

                # Scenario 2: Remote was deleted, but we have local changes — local wins
                if self.s3_manager.has_bag_delete_marker(bag_id, title_hash):
                    new_etag = self.s3_manager.upload_bag_tiddler(
                        bag_id, title, tiddler_data
                    )
                    self.tiddler_store.update_etag_cache(
                        title, local_etag=new_etag, remote_etag=new_etag,
                        sync_status='synced', bag_id=bag_id
                    )

                    self._log_sync(f"S3: OVERWRITE '{title}' - re-uploaded (was deleted remotely)")
                    self._log_overwrite(title, "Local version re-uploaded over remote deletion")
                    self._notify_user(
                        title, 'overwrite',
                        f"'{title}' was deleted on another device — your version was re-uploaded"
                    )
                    result['success'] = True
                    result['action'] = 'OVERWRITE'
                    return result

                # Scenario 1 & 3: Edit/Create conflict — local wins
                current_remote_etag = self.s3_manager.get_bag_object_etag(bag_id, title_hash)

                if current_remote_etag and (not cached_etag or current_remote_etag != cached_etag):
                    self._handle_overwrite(title, tiddler_data, bag_id=bag_id)
                    result['success'] = True
                    result['action'] = 'OVERWRITE'
                    return result

            # No conflict (or conflict skipped) - normal upload
            new_etag = self.s3_manager.upload_bag_tiddler(
                bag_id, title, tiddler_data
            )

            self.tiddler_store.update_etag_cache(
                title, local_etag=new_etag, remote_etag=new_etag,
                sync_status='synced', bag_id=bag_id
            )

            self._log_sync(f"S3: UPLOAD '{title}'")
            print(f"[SyncCoordinator] Pushed to S3: {title} bag={bag_id[:8]} etag={new_etag}")
            result['success'] = True
            result['action'] = 'UPLOAD'

        elif operation == 'delete':
            cached_etag = self.tiddler_store.get_cached_remote_etag(title, bag_id=bag_id)
            if cached_etag and title not in CONFLICT_SKIP_TITLES:
                current_remote_etag = self.s3_manager.get_bag_object_etag(bag_id, title_hash)
                if current_remote_etag and current_remote_etag != cached_etag:
                    # Remote was modified — remote wins, restore locally
                    print(f"[SyncCoordinator] Scenario 4: '{title}' deleted locally but remote modified")
                    download_result = self.s3_manager.download_bag_tiddler(bag_id, title_hash)
                    if download_result and download_result.get('tiddler_json'):
                        self.tiddler_store.put_bag_tiddler(
                            bag_id, title, download_result['tiddler_json'], source='s3'
                        )
                        self.tiddler_store.update_etag_cache(
                            title, remote_etag=download_result['etag'],
                            sync_status='synced', bag_id=bag_id
                        )
                        self._log_sync(f"S3: RESTORED '{title}' (deleted locally, modified remotely)")
                        self._log_overwrite(title, "Remote version restored over local deletion")
                        self._notify_user(
                            title, 'overwrite',
                            f"'{title}' was deleted locally but modified on another device — restored"
                        )
                        self._restored_titles.append(title)
                        result['success'] = True
                        result['action'] = 'RESTORED'
                        return result

            # No remote modification — proceed with delete
            self.s3_manager.delete_bag_tiddler(bag_id, title_hash)
            self.tiddler_store.delete_etag_cache(title, bag_id=bag_id)

            self._log_sync(f"S3: DELETE '{title}'")
            print(f"[SyncCoordinator] Deleted from S3: {title} bag={bag_id[:8]}")
            result['success'] = True
            result['action'] = 'DELETE'

        self._last_sync = datetime.utcnow().isoformat() + 'Z'
        return result

    def _handle_overwrite(self, title: str, local_tiddler_json: str, bag_id: str = ''):
        """Handle edit/create overwrite (Scenario 1 & 3) — local wins.

        Last-write-wins: upload local version over remote changes.
        S3 versioning preserves the overwritten remote version.

        Args:
            title: Tiddler title
            local_tiddler_json: Local version as JSON string
            bag_id: Bag UUID to push to
        """
        new_etag = self.s3_manager.upload_bag_tiddler(
            bag_id, title, local_tiddler_json
        )

        self.tiddler_store.update_etag_cache(
            title, local_etag=new_etag, remote_etag=new_etag,
            sync_status='synced', bag_id=bag_id
        )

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
        """Pull remote changes from S3 for all bags in the recipe.

        For each bag: list S3 objects, compare ETags, download changes
        into bag_tiddlers table. Then recompute cascade and diff against
        the tiddlers table to find what TiddlyWiki needs to update.

        Returns:
            dict with 'pulled', 'conflicts', 'errors', 'downloaded_titles', 'deleted_titles'
        """
        result = {'pulled': 0, 'conflicts': 0, 'errors': [], 'downloaded_titles': [], 'deleted_titles': []}

        if not self.bag_recipe_manager or not self.recipe_id:
            # No bag/recipe context — skip pull
            return result

        try:
            # Get recipe bags ordered by priority
            ordered_bags = self.bag_recipe_manager.get_recipe_bags_ordered(self.recipe_id)
            writable_bag_id = self._writable_bag_id

            # Determine which bags to pull this cycle
            now = datetime.utcnow()
            pull_readonly = True
            if self._last_readonly_sync:
                elapsed = (now - self._last_readonly_sync).total_seconds()
                pull_readonly = elapsed >= self._readonly_sync_interval

            # Snapshot current tiddlers table for diffing after cascade
            old_tiddlers = {}
            with self.tiddler_store.db_lock:
                cursor = self.tiddler_store.db_conn.cursor()
                cursor.execute("SELECT title, tiddler_data FROM tiddlers")
                for row in cursor.fetchall():
                    old_tiddlers[row[0]] = row[1]

            bag_changed = False

            for entry in ordered_bags:
                bag_id = entry['bag_id']
                is_writable = (bag_id == writable_bag_id)

                # Skip readonly bags if not due for sync
                if not is_writable and not pull_readonly:
                    continue

                try:
                    bag_result = self._pull_bag_from_s3(bag_id)
                    if bag_result.get('changed'):
                        bag_changed = True
                    result['pulled'] += bag_result.get('pulled', 0)
                    if bag_result.get('errors'):
                        result['errors'].extend(bag_result['errors'])
                except S3SyncError as e:
                    error_msg = f"S3 pull error for bag {bag_id[:8]}: {e}"
                    result['errors'].append(error_msg)
                    print(f"[SyncCoordinator] {error_msg}")

            if pull_readonly:
                self._last_readonly_sync = now

            # Recompute cascade if any bag changed
            if bag_changed:
                cascade_diff = self._recompute_cascade_and_diff(old_tiddlers)
                result['downloaded_titles'] = cascade_diff.get('modified_titles', [])
                result['deleted_titles'] = cascade_diff.get('deleted_titles', [])

        except S3SyncError as e:
            error_msg = f"S3 pull error: {e}"
            result['errors'].append(error_msg)
            print(f"[SyncCoordinator] {error_msg}")

        return result

    def _pull_bag_from_s3(self, bag_id: str) -> dict:
        """Pull changes for a single bag from S3.

        Downloads new/modified tiddlers into bag_tiddlers table.

        Args:
            bag_id: Bag UUID

        Returns:
            dict with 'pulled', 'changed', 'errors'
        """
        result = {'pulled': 0, 'changed': False, 'errors': []}

        # Get remote ETags for this bag
        remote_etags = self.s3_manager.list_bag_objects_with_etags(bag_id)

        # Get cached ETags for this bag
        cached_etags = self.tiddler_store.get_all_etag_cache(bag_id=bag_id)

        to_download = []
        to_delete = []

        # Check for new or modified remote tiddlers
        for title_hash, remote_etag in remote_etags.items():
            cached = cached_etags.get(title_hash)
            if not cached:
                to_download.append(title_hash)
            elif cached.get('remote_etag') != remote_etag:
                to_download.append(title_hash)

        # Check for remotely deleted tiddlers
        for title_hash, cached in cached_etags.items():
            if title_hash not in remote_etags:
                to_delete.append(cached)

        # Download new/modified tiddlers
        for title_hash in to_download:
            try:
                download_result = self.s3_manager.download_bag_tiddler(bag_id, title_hash)
                if download_result:
                    tiddler_data = download_result['tiddler_data']
                    title = tiddler_data.get('title')

                    if title:
                        # Store in bag_tiddlers
                        self.tiddler_store.put_bag_tiddler(
                            bag_id, title, download_result['tiddler_json'], source='s3'
                        )
                        self.tiddler_store.update_etag_cache(
                            title, remote_etag=download_result['etag'],
                            sync_status='synced', bag_id=bag_id
                        )

                        self._log_sync(f"S3: DOWNLOAD '{title}' from bag {bag_id[:8]}")
                        result['pulled'] += 1
                        result['changed'] = True

            except S3SyncError as e:
                result['errors'].append(f"Error downloading {title_hash} from bag {bag_id[:8]}: {e}")

        # Handle remotely deleted tiddlers
        for cached in to_delete:
            title = cached['title']
            self.tiddler_store.delete_bag_tiddler(bag_id, title, source='s3')
            self.tiddler_store.delete_etag_cache(title, bag_id=bag_id)
            self._log_sync(f"S3: DELETE_REMOTE '{title}' from bag {bag_id[:8]}")
            result['pulled'] += 1
            result['changed'] = True

        return result

    def _recompute_cascade_and_diff(self, old_tiddlers: dict) -> dict:
        """Recompute cascade from bag_tiddlers and diff against previous state.

        Args:
            old_tiddlers: {title: tiddler_json} snapshot from before pull

        Returns:
            dict with 'modified_titles' and 'deleted_titles'
        """
        result = {'modified_titles': [], 'deleted_titles': []}

        if not self.bag_recipe_manager or not self.recipe_id:
            return result

        # Get bag contents for cascade
        ordered_bags = self.bag_recipe_manager.get_recipe_bags_ordered(self.recipe_id)
        bag_ids = [entry['bag_id'] for entry in ordered_bags]
        bag_contents = self.tiddler_store.get_bag_contents_for_recipe(bag_ids)

        # Resolve cascade
        cascade_result = self.bag_recipe_manager.resolve_cascade(self.recipe_id, bag_contents)

        # Apply cascade to tiddlers table
        self.tiddler_store.apply_cascade(cascade_result)

        # Build new tiddlers map from cascade
        new_tiddlers = {title: tiddler_json for (bag_id, title, tiddler_json) in cascade_result}

        # Diff: find modified titles
        for title, new_json in new_tiddlers.items():
            old_json = old_tiddlers.get(title)
            if old_json is None or old_json != new_json:
                result['modified_titles'].append(title)

        # Diff: find deleted titles (in old but not in new)
        for title in old_tiddlers:
            if title not in new_tiddlers:
                result['deleted_titles'].append(title)

        if result['modified_titles'] or result['deleted_titles']:
            print(f"[SyncCoordinator] Cascade diff: {len(result['modified_titles'])} modified, {len(result['deleted_titles'])} deleted")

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
                    'tiddler_data': item['tiddler_data'],
                    'bag_id': item.get('bag_id', '')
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
        """Perform initial sync of all tiddlers from S3 for all bags in recipe.

        Called when wiki is first opened with S3 sync enabled.
        Downloads all tiddlers from each bag's S3 path into bag_tiddlers,
        then computes cascade to populate the tiddlers table.
        """
        print(f"[SyncCoordinator] Starting initial sync from S3 for wiki {self.wiki_id}")
        self._log_sync(f"S3: Starting initial sync for wiki")

        if not self.bag_recipe_manager or not self.recipe_id:
            print(f"[SyncCoordinator] No recipe configured, skipping initial sync")
            return {"status": "success", "downloaded": 0}

        try:
            ordered_bags = self.bag_recipe_manager.get_recipe_bags_ordered(self.recipe_id)
            total_downloaded = 0

            for entry in ordered_bags:
                bag_id = entry['bag_id']

                remote_etags = self.s3_manager.list_bag_objects_with_etags(bag_id)
                if not remote_etags:
                    print(f"[SyncCoordinator] No tiddlers in S3 for bag {bag_id[:8]}")
                    continue

                for title_hash, remote_etag in remote_etags.items():
                    try:
                        result = self.s3_manager.download_bag_tiddler(bag_id, title_hash)
                        if result:
                            tiddler_data = result['tiddler_data']
                            title = tiddler_data.get('title')

                            if title:
                                # Store in bag_tiddlers (source='initial')
                                self.tiddler_store.put_bag_tiddler(
                                    bag_id, title, result['tiddler_json'], source='initial'
                                )
                                self.tiddler_store.update_etag_cache(
                                    title,
                                    local_etag=result['etag'],
                                    remote_etag=result['etag'],
                                    sync_status='synced',
                                    bag_id=bag_id
                                )
                                total_downloaded += 1

                    except S3SyncError as e:
                        print(f"[SyncCoordinator] Error downloading {title_hash} from bag {bag_id[:8]}: {e}")

            # Compute cascade and populate tiddlers table
            bag_ids = [entry['bag_id'] for entry in ordered_bags]
            bag_contents = self.tiddler_store.get_bag_contents_for_recipe(bag_ids)
            cascade_result = self.bag_recipe_manager.resolve_cascade(self.recipe_id, bag_contents)
            self.tiddler_store.apply_cascade(cascade_result)

            print(f"[SyncCoordinator] Initial sync complete: {total_downloaded} tiddlers, cascade={len(cascade_result)} active")
            self._log_sync(f"S3: Initial sync complete - {total_downloaded} tiddlers downloaded, {len(cascade_result)} active")
            self._last_sync = datetime.utcnow().isoformat() + 'Z'
            return {"status": "success", "downloaded": total_downloaded}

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
