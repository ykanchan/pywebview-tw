"""
Sync Coordinator for S3 Sync

Orchestrates synchronization between per-wiki SQLite and S3 bags.
Two sync modes:
1. on_demand_sync(): Full sync when wiki opens (recipe → index bags → cascade → download)
2. sync_and_get_changes(): During active session (process offline queue only, no S3 pull)

No background sync thread. Push operations are immediate when online.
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

# Tiddler prefixes that are local-only and should not be touched by cascade sync.
LOCAL_ONLY_PREFIXES = (
    '$:/SyncOverwriteLog',
    '$:/SyncOverrideLogs',
    '$:/DeletedTiddlers/',
)


class SyncCoordinator:
    """Orchestrates synchronization between per-wiki SQLite and S3 bags."""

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
        self._restored_titles = []

        print(f"[SyncCoordinator] Initialized for wiki {wiki_id}")

    # =========================================================================
    # On-Demand Sync (called before wiki opens)
    # =========================================================================

    def on_demand_sync(self) -> dict:
        """Full sync when wiki opens.

        Flow:
        1. Check connectivity
        2. Sync recipe (last-write-wins from S3)
        3. Index bags from S3 (update bag_tiddler_index)
        4. Compute cascade winners, download changed tiddlers
        5. Process offline queue (push pending local changes)

        Returns:
            dict with sync statistics
        """
        result = {
            'online': False,
            'recipe_changed': False,
            'bags_indexed': 0,
            'tiddlers_downloaded': 0,
            'tiddlers_added': 0,
            'tiddlers_updated': 0,
            'tiddlers_removed': 0,
            'offline_pushed': 0,
            'errors': []
        }

        self._sync_in_progress = True
        self._notify_status_change()

        try:
            # Step 1: Check connectivity
            self._check_connectivity()
            result['online'] = self._online

            if not self._online:
                self._log_sync("S3: Offline - skipping on-demand sync")
                return result

            # Step 2: Sync recipe (last-write-wins)
            try:
                recipe_result = self._sync_recipe()
                result['recipe_changed'] = recipe_result.get('changed', False)
                if recipe_result.get('error'):
                    result['errors'].append(recipe_result['error'])
                if recipe_result.get('plugins_changed'):
                    self._log_sync("S3: Recipe plugin list changed - HTML cache cleared")
            except Exception as e:
                error_msg = f"Recipe sync failed: {e}"
                result['errors'].append(error_msg)
                print(f"[SyncCoordinator] {error_msg}")
                import traceback
                traceback.print_exc()

            # Step 3: Index bags from S3
            downloaded_cache = {}
            changed_set = set()
            try:
                index_result = self._index_bags_from_s3()
                result['bags_indexed'] = index_result.get('bags_indexed', 0)
                result['tiddlers_downloaded'] = index_result.get('downloaded', 0)
                downloaded_cache = index_result.get('cache', {})
                changed_set = index_result.get('changed_set', set())
                if index_result.get('errors'):
                    result['errors'].extend(index_result['errors'])
            except Exception as e:
                error_msg = f"Bag indexing failed: {e}"
                result['errors'].append(error_msg)
                print(f"[SyncCoordinator] {error_msg}")
                import traceback
                traceback.print_exc()

            # Step 4: Apply cascade changes
            try:
                cascade_result = self._apply_cascade_changes(downloaded_cache, changed_set)
                result['tiddlers_added'] = cascade_result.get('added', 0)
                result['tiddlers_updated'] = cascade_result.get('updated', 0)
                result['tiddlers_removed'] = cascade_result.get('removed', 0)
                if cascade_result.get('errors'):
                    result['errors'].extend(cascade_result['errors'])
            except Exception as e:
                error_msg = f"Cascade application failed: {e}"
                result['errors'].append(error_msg)
                print(f"[SyncCoordinator] {error_msg}")
                import traceback
                traceback.print_exc()

            # Step 5: Process offline queue
            try:
                queue_result = self._process_offline_queue()
                result['offline_pushed'] = queue_result.get('pushed', 0)
                if queue_result.get('errors'):
                    result['errors'].extend(queue_result['errors'])
            except Exception as e:
                error_msg = f"Offline queue processing failed: {e}"
                result['errors'].append(error_msg)
                print(f"[SyncCoordinator] {error_msg}")

            self._last_sync = datetime.utcnow().isoformat() + 'Z'

            # Log summary
            self._log_sync(
                f"S3: On-demand sync complete - "
                f"bags:{result['bags_indexed']} "
                f"added:{result['tiddlers_added']} "
                f"updated:{result['tiddlers_updated']} "
                f"removed:{result['tiddlers_removed']} "
                f"pushed:{result['offline_pushed']}"
            )

        except Exception as e:
            error_msg = f"On-demand sync error: {e}"
            result['errors'].append(error_msg)
            self._log_sync(f"S3: {error_msg}")
            print(f"[SyncCoordinator] {error_msg}")
            import traceback
            traceback.print_exc()

        finally:
            self._sync_in_progress = False
            self._notify_status_change()

        return result

    def _sync_recipe(self) -> dict:
        """Sync recipe with S3 using last-write-wins.

        Downloads recipe.json from S3 and replaces local if different.
        If no remote recipe exists, uploads local.

        Returns:
            dict: {changed, plugins_changed, error}
        """
        try:
            local_recipe = self.tiddler_store.get_recipe()
            remote = self.s3_manager.download_recipe_metadata(self.wiki_id)

            if not remote:
                # No remote recipe - upload local
                if local_recipe:
                    recipe_data = {
                        **local_recipe,
                        "updated_at": datetime.utcnow().isoformat() + "Z"
                    }
                    etag = self.s3_manager.upload_recipe_metadata(self.wiki_id, recipe_data)
                    self.tiddler_store.save_recipe(local_recipe, etag=etag)
                    print("[SyncCoordinator] No remote recipe - uploaded local")
                return {'changed': False, 'plugins_changed': False}

            remote_data = remote['recipe_data']
            remote_etag = remote.get('etag')

            # Compare with local
            if local_recipe == remote_data:
                print("[SyncCoordinator] Recipe unchanged")
                return {'changed': False, 'plugins_changed': False}

            # Check if plugins changed (affects HTML cache)
            old_plugins = set(local_recipe.get('plugins', [])) if local_recipe else set()
            new_plugins = set(remote_data.get('plugins', []))
            plugins_changed = old_plugins != new_plugins

            # Last-write-wins: replace local with remote
            self.tiddler_store.save_recipe(remote_data, etag=remote_etag)

            if plugins_changed:
                self.tiddler_store.clear_html_cache()
                print("[SyncCoordinator] Plugin list changed, cleared HTML cache")

            print(
                f"[SyncCoordinator] Recipe synced (last-write-wins): "
                f"{len(remote_data.get('bags', []))} bags, "
                f"{len(remote_data.get('plugins', []))} plugins"
            )

            return {'changed': True, 'plugins_changed': plugins_changed}

        except Exception as e:
            error_msg = f"Recipe sync error: {e}"
            print(f"[SyncCoordinator] {error_msg}")
            import traceback
            traceback.print_exc()
            return {'changed': False, 'plugins_changed': False, 'error': error_msg}

    def _index_bags_from_s3(self) -> dict:
        """Index all recipe bags from S3.

        For each bag in the recipe:
        1. List tiddlers from S3 (title_hash + etag)
        2. Compare with local bag_tiddler_index
        3. Download new tiddlers (to discover titles) and changed tiddlers
        4. Update bag_tiddler_index

        Returns:
            dict: {
                bags_indexed, downloaded, errors,
                cache: {(bag_id, title): tiddler_json_str},
                changed_set: set of (bag_id, title) with content changes
            }
        """
        result = {
            'bags_indexed': 0,
            'downloaded': 0,
            'errors': [],
            'cache': {},
            'changed_set': set()
        }

        bags = self.tiddler_store.get_recipe_bags_sorted()

        for bag in bags:
            bag_id = bag['bag_id']

            try:
                # 1. List S3 bag
                s3_listing = self.s3_manager.list_bag_tiddlers(bag_id)
                s3_hash_map = {}
                for item in s3_listing:
                    s3_hash_map[item['title_hash']] = {
                        'etag': item['etag'],
                        'last_modified': str(item.get('last_modified', ''))
                    }

                # 2. Get local index for this bag
                local_index = self.tiddler_store.get_bag_tiddler_index(bag_id)
                local_hash_to_title = {
                    info['title_hash']: title
                    for title, info in local_index.items()
                }

                # 3. Build new entries and identify downloads needed
                new_entries = []
                to_download = []

                for title_hash, s3_info in s3_hash_map.items():
                    if title_hash in local_hash_to_title:
                        # Known tiddler - check for etag change
                        title = local_hash_to_title[title_hash]
                        local_etag = local_index[title].get('etag')

                        new_entries.append({
                            'title': title,
                            'title_hash': title_hash,
                            'etag': s3_info['etag'],
                            'last_modified': s3_info['last_modified']
                        })

                        if local_etag != s3_info['etag']:
                            to_download.append({
                                'title_hash': title_hash,
                                'title': title,
                                'bag_id': bag_id
                            })
                    else:
                        # New tiddler - need to download to discover title
                        to_download.append({
                            'title_hash': title_hash,
                            'title': None,
                            'bag_id': bag_id,
                            's3_info': s3_info
                        })

                # 4. Download new/changed tiddlers
                for dl_item in to_download:
                    try:
                        dl_result = self.s3_manager.download_bag_tiddler(
                            bag_id, dl_item['title_hash']
                        )
                        if dl_result and dl_result.get('tiddler_data'):
                            tiddler_json = dl_result['tiddler_data']
                            parsed = json.loads(tiddler_json)
                            title = parsed.get('title')

                            if title:
                                # Cache for cascade step
                                result['cache'][(bag_id, title)] = tiddler_json
                                result['changed_set'].add((bag_id, title))
                                result['downloaded'] += 1

                                # If new tiddler, add to index entries
                                if dl_item['title'] is None:
                                    s3_info = dl_item.get(
                                        's3_info',
                                        s3_hash_map.get(dl_item['title_hash'], {})
                                    )
                                    new_entries.append({
                                        'title': title,
                                        'title_hash': dl_item['title_hash'],
                                        'etag': dl_result.get('etag', s3_info.get('etag')),
                                        'last_modified': s3_info.get('last_modified', '')
                                    })

                    except Exception as e:
                        print(
                            f"[SyncCoordinator] Error downloading "
                            f"{dl_item['title_hash']} from bag {bag_id}: {e}"
                        )
                        result['errors'].append(f"Download error in bag {bag_id}: {e}")

                # 5. Update bag_tiddler_index (handles removals of deleted tiddlers)
                self.tiddler_store.update_bag_tiddler_index(bag_id, new_entries)
                result['bags_indexed'] += 1

            except Exception as e:
                error_msg = f"Error indexing bag {bag_id}: {e}"
                result['errors'].append(error_msg)
                print(f"[SyncCoordinator] {error_msg}")
                import traceback
                traceback.print_exc()

        print(
            f"[SyncCoordinator] Indexed {result['bags_indexed']} bags, "
            f"downloaded {result['downloaded']} tiddlers"
        )

        return result

    def _apply_cascade_changes(self, downloaded_cache: dict, changed_set: set) -> dict:
        """Apply cascade winner changes to the tiddlers table.

        Compares new cascade winners (from updated bag_tiddler_index) with
        current tiddlers table. Downloads and stores any changes.

        Args:
            downloaded_cache: {(bag_id, title): tiddler_json} from indexing step
            changed_set: set of (bag_id, title) with S3 content changes

        Returns:
            dict: {added, updated, removed, errors}
        """
        result = {'added': 0, 'updated': 0, 'removed': 0, 'errors': []}

        new_winners = self.tiddler_store.compute_cascade_winners()
        current = self.tiddler_store.get_current_tiddler_sources()

        # Apply additions and updates
        for title, winner in new_winners.items():
            bag_id = winner['bag_id']
            title_hash = winner['title_hash']

            try:
                if title not in current:
                    # New tiddler (not in local DB)
                    tiddler_json = self._get_tiddler_content(
                        bag_id, title, title_hash, downloaded_cache
                    )
                    if tiddler_json:
                        self.tiddler_store.put_tiddler(
                            title, tiddler_json, source='sync', bag_id=bag_id
                        )
                        self.tiddler_store.record_change(bag_id, title, 'added')
                        result['added'] += 1
                        print(f"[SyncCoordinator] Added: {title} from bag {bag_id}")

                elif current[title] != bag_id:
                    # Winner changed (different bag now wins)
                    tiddler_json = self._get_tiddler_content(
                        bag_id, title, title_hash, downloaded_cache
                    )
                    if tiddler_json:
                        self.tiddler_store.put_tiddler(
                            title, tiddler_json, source='sync', bag_id=bag_id
                        )
                        self.tiddler_store.record_change(bag_id, title, 'modified')
                        result['updated'] += 1
                        print(f"[SyncCoordinator] Updated (new winner): {title}")

                elif (bag_id, title) in changed_set:
                    # Same bag, but content changed on S3
                    tiddler_json = self._get_tiddler_content(
                        bag_id, title, title_hash, downloaded_cache
                    )
                    if tiddler_json:
                        self.tiddler_store.put_tiddler(
                            title, tiddler_json, source='sync', bag_id=bag_id
                        )
                        self.tiddler_store.record_change(bag_id, title, 'modified')
                        result['updated'] += 1
                        print(f"[SyncCoordinator] Updated (content changed): {title}")

            except Exception as e:
                error_msg = f"Error applying cascade for {title}: {e}"
                result['errors'].append(error_msg)
                print(f"[SyncCoordinator] {error_msg}")

        # Remove tiddlers no longer in cascade winners
        for title, source_bag in current.items():
            if title not in new_winners:
                # Skip local-only tiddlers (not from S3 bags)
                if any(title.startswith(prefix) for prefix in LOCAL_ONLY_PREFIXES):
                    continue

                try:
                    self.tiddler_store.delete_tiddler(title, source='sync')
                    self.tiddler_store.record_change(source_bag, title, 'deleted')
                    result['removed'] += 1
                    print(f"[SyncCoordinator] Removed (no longer in cascade): {title}")
                except Exception as e:
                    error_msg = f"Error removing {title}: {e}"
                    result['errors'].append(error_msg)
                    print(f"[SyncCoordinator] {error_msg}")

        return result

    def _get_tiddler_content(
        self, bag_id: str, title: str, title_hash: str, cache: dict
    ) -> Optional[str]:
        """Get tiddler JSON string from download cache or S3.

        Args:
            bag_id: Bag identifier
            title: Tiddler title
            title_hash: SHA256 hash of title
            cache: Download cache from _index_bags_from_s3

        Returns:
            str: Tiddler JSON string, or None if unavailable
        """
        cache_key = (bag_id, title)
        if cache_key in cache:
            return cache[cache_key]

        # Download from S3
        try:
            result = self.s3_manager.download_bag_tiddler(bag_id, title_hash)
            if result and result.get('tiddler_data'):
                return result['tiddler_data']
        except Exception as e:
            print(f"[SyncCoordinator] Error downloading {title} from bag {bag_id}: {e}")

        return None

    # =========================================================================
    # Active Session Sync (called by TW syncer polling)
    # =========================================================================

    def sync_and_get_changes(self) -> dict:
        """Process offline queue during active session.

        Called by get_updated_tiddlers() before returning SQLite changes.
        No S3 pull during active session - that only happens in on_demand_sync().

        Returns:
            dict with sync statistics
        """
        result = {
            'online': self._online,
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
                return result

            # Process offline queue only
            queue_result = self._process_offline_queue()
            result['pushed'] = queue_result.get('pushed', 0)
            if queue_result.get('errors'):
                result['errors'].extend(queue_result['errors'])

        except Exception as e:
            error_msg = f"Sync error: {e}"
            result['errors'].append(error_msg)
            print(f"[SyncCoordinator] {error_msg}")

        finally:
            self._sync_in_progress = False
            self._notify_status_change()

        # Include overwrite log if updated
        if self._overwrite_log_dirty:
            if '$:/SyncOverwriteLog' not in result['downloaded_titles']:
                result['downloaded_titles'].append('$:/SyncOverwriteLog')
            self._overwrite_log_dirty = False

        # Include restored titles
        if self._restored_titles:
            for title in self._restored_titles:
                if title not in result['downloaded_titles']:
                    result['downloaded_titles'].append(title)
            self._restored_titles = []

        return result

    # =========================================================================
    # Push Operations (Local → S3 Bags)
    # =========================================================================

    def queue_push(
        self,
        title: str,
        operation: str,
        tiddler_data: Optional[str] = None,
        bag_id: Optional[str] = None
    ):
        """Queue a tiddler change for immediate S3 push.

        Called by TiddlerStore callbacks when a tiddler is modified.
        Pushes immediately if online, otherwise queues for later.

        Args:
            title: Tiddler title
            operation: 'put' or 'delete'
            tiddler_data: Tiddler JSON data (for 'put' operations)
            bag_id: Target bag ID (determined from tiddler's source_bag_id)
        """
        # Determine bag_id if not provided
        if bag_id is None:
            try:
                bag_id = self.tiddler_store.get_write_target_bag(title)
            except ValueError:
                print(f"[SyncCoordinator] No writable bag for {title}, skipping push")
                return

        print(f"[SyncCoordinator] Client change: {operation} '{title}' → bag {bag_id}")

        # Skip draft tiddlers
        if operation == 'put' and tiddler_data:
            try:
                data = json.loads(tiddler_data)
                if data.get('draft.title') or data.get('draft.of'):
                    print(f"[SyncCoordinator] Skipping draft: {title}")
                    return
            except (json.JSONDecodeError, TypeError):
                pass

        # Try to push immediately if online
        if self._online:
            try:
                push_result = self._push_single({
                    'title': title,
                    'operation': operation,
                    'tiddler_data': tiddler_data,
                    'bag_id': bag_id
                })
                if push_result.get('success'):
                    print(f"[SyncCoordinator] Immediately pushed to S3: {title}")
                    return
            except NetworkError:
                print(f"[SyncCoordinator] Push failed (offline), adding to queue")
                self.tiddler_store.add_to_offline_queue(title, operation, bag_id, tiddler_data)
                self._online = False
                self._notify_status_change()
                return
            except (AuthenticationError, ConfigurationError) as e:
                print(f"[SyncCoordinator] Push failed (auth/config): {e}")
                self._handle_error('immediate_push', str(e), alert=True)
                return
            except S3SyncError as e:
                print(f"[SyncCoordinator] Push failed (S3 error): {e}, adding to queue")
                self.tiddler_store.add_to_offline_queue(title, operation, bag_id, tiddler_data)
                return
        else:
            # Offline - add to persistent queue
            print(f"[SyncCoordinator] Offline - adding to queue: {title}")
            self.tiddler_store.add_to_offline_queue(title, operation, bag_id, tiddler_data)

    def _push_single(self, item: dict) -> dict:
        """Push a single tiddler change to S3 bag.

        For PUT: uploads to bag with conflict detection.
        For DELETE: deletes from bag.

        Args:
            item: {title, operation, tiddler_data, bag_id}

        Returns:
            dict: {success, action}
        """
        title = item['title']
        operation = item['operation']
        tiddler_data = item['tiddler_data']
        bag_id = item['bag_id']
        title_hash = self.s3_manager.title_to_hash(title)

        result = {'success': False, 'action': None}

        if operation == 'put':
            skip_conflict = title in CONFLICT_SKIP_TITLES

            if not skip_conflict:
                # Check for conflict: compare local index etag vs current S3 etag
                local_index = self.tiddler_store.get_bag_tiddler_index(bag_id)
                cached_etag = local_index.get(title, {}).get('etag')

                if cached_etag:
                    # We have a known etag - check if remote changed since last sync
                    try:
                        s3_key = f"bags/{bag_id}/tiddlers/{title_hash}.json"
                        response = self.s3_manager._client.head_object(
                            Bucket=self.s3_manager.bucket, Key=s3_key
                        )
                        current_remote_etag = response.get('ETag', '').strip('"')

                        if current_remote_etag != cached_etag:
                            # Remote changed - overwrite with local (local wins)
                            self._handle_overwrite(title, tiddler_data, bag_id)
                            result['success'] = True
                            result['action'] = 'OVERWRITE'
                            return result
                    except Exception:
                        # HEAD failed - proceed with normal upload
                        pass

            # Normal upload to S3 bag
            new_etag = self.s3_manager.upload_bag_tiddler(bag_id, title, tiddler_data)

            # Update bag_tiddler_index with new etag
            self.tiddler_store.update_single_bag_tiddler_etag(bag_id, title, new_etag)

            self._log_sync(f"S3: UPLOAD '{title}' → bag {bag_id}")
            print(f"[SyncCoordinator] Pushed: {title} → bag {bag_id} (etag: {new_etag})")
            result['success'] = True
            result['action'] = 'UPLOAD'

        elif operation == 'delete':
            # Delete from S3 bag
            self.s3_manager.delete_bag_tiddler(bag_id, title_hash)

            self._log_sync(f"S3: DELETE '{title}' from bag {bag_id}")
            print(f"[SyncCoordinator] Deleted from S3: {title} (bag {bag_id})")
            result['success'] = True
            result['action'] = 'DELETE'

        return result

    def _handle_overwrite(self, title: str, local_tiddler_json: str, bag_id: str):
        """Handle overwrite (local wins) — upload local version.

        S3 versioning preserves the overwritten remote version.

        Args:
            title: Tiddler title
            local_tiddler_json: Local version as JSON string
            bag_id: Target bag ID
        """
        new_etag = self.s3_manager.upload_bag_tiddler(bag_id, title, local_tiddler_json)
        self.tiddler_store.update_single_bag_tiddler_etag(bag_id, title, new_etag)

        self._log_sync(f"S3: OVERWRITE '{title}' in bag {bag_id}")
        self._log_overwrite(title, "Local version overwrote remote changes")
        self._notify_user(
            title, 'overwrite',
            f"'{title}' had remote changes — your local version was kept"
        )
        print(f"[SyncCoordinator] Overwrite (local wins): {title}")

    def _log_overwrite(self, title: str, event: str):
        """Append entry to $:/SyncOverwriteLog tiddler.

        Args:
            title: Tiddler that was overwritten
            event: Human-readable description of what happened
        """
        history_title = '$:/SyncOverwriteLog'
        timestamp = datetime.utcnow().strftime('%Y-%m-%d %H:%M:%S UTC')
        new_entry = f"| [[{title}]] | {event} | {timestamp} |\n"

        existing = self.tiddler_store.get_tiddler(history_title)
        if existing:
            existing_data = json.loads(existing)
            existing_text = existing_data.get('text', '')
        else:
            existing_text = '|!Tiddler|!Event|!Time|\n'

        updated_text = existing_text + new_entry
        history_tiddler = {
            'title': history_title,
            'text': updated_text,
            'type': 'text/vnd.tiddlywiki',
        }
        history_json = json.dumps(history_tiddler)

        # Store locally only (source='conflict' prevents S3 sync and index update)
        self.tiddler_store.put_tiddler(history_title, history_json, source='conflict')
        self._overwrite_log_dirty = True
        print(f"[SyncCoordinator] Logged overwrite: {title}")

    # =========================================================================
    # Offline Queue Processing
    # =========================================================================

    def _process_offline_queue(self) -> dict:
        """Process queued changes from offline period.

        Returns:
            dict: {pushed, errors}
        """
        result = {'pushed': 0, 'errors': []}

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
                    'bag_id': item['bag_id']
                })

                if push_result.get('success'):
                    result['pushed'] += 1

                # Remove from queue on success
                self.tiddler_store.remove_from_offline_queue(item['id'])

            except NetworkError:
                print(f"[SyncCoordinator] Still offline, stopping queue processing")
                self._online = False
                break

            except S3SyncError as e:
                self.tiddler_store.update_offline_queue_error(item['id'], str(e))
                error_msg = f"Queue item failed: {item['title']} - {e}"
                result['errors'].append(error_msg)
                print(f"[SyncCoordinator] {error_msg}")

        return result

    # =========================================================================
    # Status and Error Handling
    # =========================================================================

    def get_sync_status(self) -> dict:
        """Get current sync status for UI display."""
        return {
            "wiki_id": self.wiki_id,
            "enabled": True,
            "online": self._online,
            "syncing": self._sync_in_progress,
            "last_sync": self._last_sync,
            "pending_push": self.tiddler_store.get_offline_queue_count()
        }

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

    def _notify_status_change(self):
        """Notify status change callback."""
        if self.on_status_change:
            try:
                self.on_status_change(self.get_sync_status())
            except Exception as e:
                print(f"[SyncCoordinator] Status callback error: {e}")

    def _handle_error(self, operation: str, message: str, alert: bool = False):
        """Handle sync errors."""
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
        """Check if currently online."""
        return self._online

    def force_sync(self) -> dict:
        """Force a full on-demand sync (called manually by user)."""
        return self.on_demand_sync()

    # =========================================================================
    # Logging and Notification
    # =========================================================================

    def _log_sync(self, message: str):
        """Log a sync event."""
        print(f"[SyncCoordinator] {message}")

        if self.on_sync_log:
            try:
                self.on_sync_log(message)
            except Exception as e:
                print(f"[SyncCoordinator] Sync log callback error: {e}")

    def _notify_user(self, title: str, notification_type: str, message: str):
        """Send a notification to the user."""
        notification = {
            "id": str(uuid.uuid4()),
            "title": title,
            "type": notification_type,
            "message": message,
            "timestamp": datetime.utcnow().isoformat() + 'Z'
        }

        if self.on_notification:
            try:
                self.on_notification(notification)
            except Exception as e:
                print(f"[SyncCoordinator] Notification callback error: {e}")
