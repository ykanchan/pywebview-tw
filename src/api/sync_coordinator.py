"""
Sync Coordinator for Bags & Recipes

Orchestrates synchronization between SQLite cache and S3 for bag-based storage.
Each writable bag (private/shared) syncs independently. Template bags are
reconciled on wiki open only.

Driven by TiddlyWiki's syncer — no background thread.
"""

import json
import uuid
from datetime import datetime
from typing import Optional, Callable

from .s3_sync_manager import S3SyncManager, NetworkError, S3SyncError


# Tiddlers that skip conflict detection (last-write-wins unconditionally)
CONFLICT_SKIP_TITLES = frozenset([
    '$:/StoryList',
])

# Binary content types that don't support text diff
BINARY_CONTENT_TYPES = frozenset([
    'image/png', 'image/jpeg', 'image/gif', 'image/svg+xml', 'image/webp',
    'image/bmp', 'image/tiff', 'image/x-icon',
    'audio/mpeg', 'audio/ogg', 'audio/wav', 'audio/webm',
    'video/mp4', 'video/ogg', 'video/webm',
    'application/pdf', 'application/zip', 'application/octet-stream',
    'application/x-font-ttf', 'application/font-woff', 'application/font-woff2',
])


class SyncCoordinator:
    """Bag-aware sync coordinator between SQLite and S3."""

    def __init__(
        self,
        recipe_id: str,
        tiddler_store,
        s3_manager: S3SyncManager,
        recipe_bags: list[dict] = None,
        local_only: bool = False,
        on_status_change: Callable = None,
        on_error: Callable = None,
        on_notification: Callable = None,
        on_sync_log: Callable = None,
    ):
        """
        Args:
            recipe_id: Recipe identifier
            tiddler_store: TiddlerStore instance
            s3_manager: S3SyncManager instance
            recipe_bags: List of dicts with bag_id, access, priority
            local_only: If True, only pull from template/shared bags, never push
            on_status_change: Callback for sync status updates
            on_error: Callback for error reporting
            on_notification: Callback for user notifications
            on_sync_log: Callback for sync log messages
        """
        self.recipe_id = recipe_id
        self.tiddler_store = tiddler_store
        self.s3_manager = s3_manager
        self.local_only = local_only

        # Default to single private bag if no recipe provided
        self.recipe_bags = recipe_bags or [
            {"bag_id": recipe_id, "access": "private", "priority": 0}
        ]

        self._on_status_change = on_status_change
        self._on_error = on_error
        self._on_notification = on_notification
        self._on_sync_log = on_sync_log

        self._online = False
        self._sync_in_progress = False
        self._last_sync = None
        self._overwrite_log_dirty = False
        self._restored_titles = []
        self._stopped = False  # Set by WikiWindowAPI.cleanup() to abort in-flight sync

    # =========================================================================
    # Writable Bag Helpers
    # =========================================================================

    def _get_writable_bags(self) -> list[dict]:
        """Get bags that this recipe can write to (private + shared)."""
        return [b for b in self.recipe_bags if b["access"] in ("private", "shared")]

    def _get_template_bags(self) -> list[dict]:
        """Get template bags in this recipe."""
        return [b for b in self.recipe_bags if b["access"] == "template"]

    def _get_shared_bags(self) -> list[dict]:
        """Get shared bags in this recipe."""
        return [b for b in self.recipe_bags if b["access"] == "shared"]

    # =========================================================================
    # Main Sync Entry Point
    # =========================================================================

    def sync_and_get_changes(self) -> dict:
        """Main sync method called by TiddlyWiki's syncer.

        Syncs each writable bag independently. Template bags are NOT synced here
        (use reconcile_templates() on wiki open instead).

        Returns:
            dict with sync results
        """
        result = {
            "online": False,
            "pushed": 0,
            "pulled": 0,
            "conflicts": 0,
            "errors": 0,
            "downloaded_titles": [],
            "deleted_titles": [],
        }

        if self._stopped or self._sync_in_progress:
            if self._sync_in_progress:
                self._log_sync("S3: Sync already in progress, skipping")
            return result

        self._sync_in_progress = True

        try:
            # Test connectivity
            try:
                self.s3_manager.test_connection()
                self._online = True
            except (NetworkError, S3SyncError):
                self._online = False

            result["online"] = self._online

            if not self._online or self._stopped:
                if not self._online:
                    self._log_sync("S3: Offline - skipping sync")
                return result

            if self.local_only:
                # Local-only: pull from template/shared bags only (download-only)
                for bag in self._get_template_bags() + self._get_shared_bags():
                    if self._stopped:
                        return result
                    bag_id = bag["bag_id"]
                    pull_result = self._pull_bag_from_s3(bag_id)
                    result["pulled"] += pull_result.get("pulled", 0)
                    result["errors"] += pull_result.get("errors", 0)
                    result["downloaded_titles"].extend(pull_result.get("downloaded_titles", []))
                    result["deleted_titles"].extend(pull_result.get("deleted_titles", []))
            else:
                # Normal: process offline queue and pull from writable bags
                if not self._stopped:
                    queue_result = self._process_offline_queue()
                    result["pushed"] += queue_result.get("pushed", 0)
                    result["errors"] += queue_result.get("errors", 0)

                for bag in self._get_writable_bags():
                    if self._stopped:
                        return result
                    bag_id = bag["bag_id"]
                    pull_result = self._pull_bag_from_s3(bag_id)
                    result["pulled"] += pull_result.get("pulled", 0)
                    result["conflicts"] += pull_result.get("conflicts", 0)
                    result["errors"] += pull_result.get("errors", 0)
                    result["downloaded_titles"].extend(pull_result.get("downloaded_titles", []))
                    result["deleted_titles"].extend(pull_result.get("deleted_titles", []))

            if not self._stopped:
                self._last_sync = datetime.utcnow().isoformat() + "Z"
                self._notify_status_change()

        except Exception as e:
            self._handle_error(f"Sync failed: {e}", alert=True)
            result["errors"] += 1

        finally:
            self._sync_in_progress = False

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
    # Push Operations
    # =========================================================================

    def queue_push(self, title: str, operation: str, tiddler_data: str = None, bag_id: str = None):
        """Queue a tiddler change for push to S3.

        Routes the write to the correct bag based on recipe rules.
        Local-only recipes never push to S3.

        Args:
            title: Tiddler title
            operation: 'put' or 'delete'
            tiddler_data: JSON string for put operations
            bag_id: Explicit bag ID override (used by move_tiddler)
        """
        if self.local_only or self._stopped:
            return

        # Skip drafts
        if tiddler_data:
            try:
                parsed = json.loads(tiddler_data)
                if parsed.get("draft.title") or parsed.get("draft.of"):
                    return
            except json.JSONDecodeError:
                pass

        # Determine target bag
        if bag_id is None:
            bag_id = self.tiddler_store.get_writable_bag_for_tiddler(title)
        if not bag_id:
            self._log_sync(f"S3: No writable bag for '{title}', skipping push")
            return

        item = {
            "bag_id": bag_id,
            "title": title,
            "operation": operation,
            "tiddler_data": tiddler_data,
        }

        if self._online:
            try:
                push_result = self._push_single(item)
                if push_result.get("success"):
                    self._log_sync(f"S3: Pushed '{title}' to bag '{bag_id}'")
                    self._notify_status_change()
                    return
            except NetworkError:
                self._online = False
                self._log_sync("S3: Went offline during push")
            except S3SyncError as e:
                self._handle_error(f"Push failed for '{title}': {e}")

        # Offline or push failed — queue for later
        self.tiddler_store.add_to_offline_queue(
            bag_id, title, operation, tiddler_data
        )
        self._log_sync(f"S3: Queued '{title}' for offline push to bag '{bag_id}'")
        self._notify_status_change()

    def _push_single(self, item: dict) -> dict:
        """Push a single tiddler to S3.

        Handles conflict detection and resolution.
        """
        bag_id = item["bag_id"]
        title = item["title"]
        operation = item["operation"]
        tiddler_data = item.get("tiddler_data")

        title_hash = self.s3_manager.title_to_hash(title)

        if operation == "put":
            if not tiddler_data:
                return {"success": False, "error": "No tiddler data for put"}

            # Get cached ETag for conflict detection
            cached = self.tiddler_store.get_etag_cache(bag_id, title)
            cached_remote_etag = cached["remote_etag"] if cached else None

            # Get current remote ETag
            current_remote_etag = None
            try:
                current_remote_etag = self.s3_manager.get_object_etag(bag_id, title_hash)
            except S3SyncError:
                pass

            # Scenario 2: Remote deleted, local modified → re-upload (local wins)
            if current_remote_etag is None and cached_remote_etag is not None:
                try:
                    has_marker = self.s3_manager.has_delete_marker(bag_id, title_hash)
                    if has_marker:
                        self._log_sync(f"S3: Remote deleted '{title}', re-uploading (local wins)")
                        self._handle_overwrite(bag_id, title, tiddler_data)
                        return {"success": True, "scenario": "reupload"}
                except S3SyncError:
                    pass

            # Scenario 1 & 3: Edit/create conflict → local wins
            if current_remote_etag and current_remote_etag != cached_remote_etag:
                if title not in CONFLICT_SKIP_TITLES:
                    self._log_sync(
                        f"S3: Conflict detected for '{title}' in bag '{bag_id}' "
                        f"(cached={cached_remote_etag}, remote={current_remote_etag}). Local wins."
                    )
                self._handle_overwrite(bag_id, title, tiddler_data)
                return {"success": True, "scenario": "overwrite"}

            # Normal push — no conflict
            etag = self.s3_manager.upload_tiddler(bag_id, title, tiddler_data)

            self.tiddler_store.update_etag_cache(
                bag_id, title,
                local_etag=etag, remote_etag=etag,
                sync_status="synced",
            )
            return {"success": True, "etag": etag}

        elif operation == "delete":
            # Scenario 4: Local deleted, remote modified → restore remote
            cached = self.tiddler_store.get_etag_cache(bag_id, title)
            cached_remote_etag = cached["remote_etag"] if cached else None

            current_remote_etag = None
            try:
                current_remote_etag = self.s3_manager.get_object_etag(bag_id, title_hash)
            except S3SyncError:
                pass

            if (current_remote_etag and cached_remote_etag
                    and current_remote_etag != cached_remote_etag
                    and title not in CONFLICT_SKIP_TITLES):
                # Remote was modified — restore remote version
                self._log_sync(
                    f"S3: Delete conflict for '{title}' — remote modified. Restoring remote."
                )
                remote = self.s3_manager.download_tiddler(bag_id, title_hash)
                if remote:
                    self.tiddler_store.put_tiddler(
                        title, remote["tiddler_json"], source="s3", bag_id=bag_id
                    )
                    self.tiddler_store.update_etag_cache(
                        bag_id, title,
                        remote_etag=remote["etag"],
                        sync_status="synced",
                    )
                    self._restored_titles.append(title)
                    self._notify_user(
                        f"Restored '{title}'",
                        "info",
                        f"Remote version was modified. Restored from S3.",
                    )
                return {"success": True, "scenario": "restored"}

            # Normal delete
            self.s3_manager.delete_tiddler(bag_id, title_hash)

            self.tiddler_store.delete_etag_cache(bag_id, title)
            return {"success": True}

        return {"success": False, "error": f"Unknown operation: {operation}"}

    def _handle_overwrite(self, bag_id: str, title: str, tiddler_json: str):
        """Handle conflict by uploading local version (local wins)."""
        etag = self.s3_manager.upload_tiddler(bag_id, title, tiddler_json)

        self.tiddler_store.update_etag_cache(
            bag_id, title,
            local_etag=etag, remote_etag=etag,
            sync_status="synced",
        )

        self._log_overwrite(title, f"Local version uploaded to bag '{bag_id}'")
        print(f"[SyncCoordinator] Overwrite (local wins): {title} in bag '{bag_id}'")

    def _log_overwrite(self, title: str, event: str):
        """Append an entry to the local-only $:/SyncOverwriteLog tiddler."""
        history_title = '$:/SyncOverwriteLog'
        timestamp = datetime.utcnow().strftime('%Y-%m-%d %H:%M:%S UTC')

        new_entry = f"* ''{timestamp}'': {title} — {event}\n"

        existing = self.tiddler_store.get_tiddler(history_title)
        if existing:
            try:
                parsed = json.loads(existing)
                current_text = parsed.get("text", "")
            except json.JSONDecodeError:
                current_text = ""
        else:
            current_text = ""

        history_json = json.dumps({
            "title": history_title,
            "text": new_entry + current_text,
            "type": "text/vnd.tiddlywiki",
            "modified": datetime.utcnow().strftime('%Y%m%d%H%M%S') + '000',
        })

        # Store locally only (source='conflict' prevents S3 sync)
        private_bag = self.tiddler_store._get_private_bag_id() or self.recipe_id
        self.tiddler_store.put_tiddler(history_title, history_json, source='conflict', bag_id=private_bag)
        self._overwrite_log_dirty = True
        print(f"[SyncCoordinator] Logged overwrite to $:/SyncOverwriteLog: {title}")

    # =========================================================================
    # Pull Operations (S3 → SQLite)
    # =========================================================================

    def _pull_bag_from_s3(self, bag_id: str) -> dict:
        """Pull changes for a single bag from S3."""
        result = {
            "pulled": 0,
            "conflicts": 0,
            "errors": 0,
            "downloaded_titles": [],
            "deleted_titles": [],
        }

        try:
            # Get remote ETags
            remote_etags = self.s3_manager.list_objects_with_etags(bag_id)

            # Get cached ETags
            cached_etags = self.tiddler_store.get_all_etag_cache(bag_id)

            # Find changes
            to_download = []  # title_hashes to download
            to_delete_local = []  # title_hashes to delete locally

            for title_hash, remote_etag in remote_etags.items():
                cached = cached_etags.get(title_hash)
                if not cached:
                    # New tiddler
                    to_download.append({"title_hash": title_hash, "is_new": True})
                elif cached["remote_etag"] != remote_etag:
                    # Modified tiddler
                    to_download.append({"title_hash": title_hash, "is_new": False})

            for title_hash, cached in cached_etags.items():
                if title_hash not in remote_etags:
                    # Deleted remotely
                    to_delete_local.append({"title_hash": title_hash, "title": cached["title"]})

            # Apply changes
            result = self._apply_remote_changes(bag_id, to_download, to_delete_local, remote_etags)

        except NetworkError:
            self._online = False
            self._log_sync(f"S3: Went offline during pull from bag '{bag_id}'")
        except S3SyncError as e:
            self._handle_error(f"Pull failed for bag '{bag_id}': {e}")
            result["errors"] += 1

        return result

    def _apply_remote_changes(
        self, bag_id: str, to_download: list, to_delete_local: list, remote_etags: dict
    ) -> dict:
        """Apply remote changes to local SQLite cache."""
        result = {
            "pulled": 0,
            "conflicts": 0,
            "errors": 0,
            "downloaded_titles": [],
            "deleted_titles": [],
        }

        # Download new/modified tiddlers
        for item in to_download:
            try:
                tiddler = self.s3_manager.download_tiddler(bag_id, item["title_hash"])
                if not tiddler:
                    continue

                tiddler_data = tiddler["tiddler_data"]
                title = tiddler_data.get("title", "")
                if not title:
                    continue

                # Check for local modifications (conflict detection)
                existing = self.tiddler_store.get_tiddler(title, bag_id=bag_id)
                if existing and not item["is_new"]:
                    cached = self.tiddler_store.get_etag_cache(bag_id, title)
                    if cached and cached.get("local_etag") and cached["local_etag"] != cached.get("remote_etag"):
                        # Local was modified too — but remote wins on pull
                        if title not in CONFLICT_SKIP_TITLES:
                            self._log_sync(
                                f"S3: Pull conflict for '{title}' in bag '{bag_id}' — remote wins"
                            )
                            result["conflicts"] += 1

                self.tiddler_store.put_tiddler(
                    title, tiddler["tiddler_json"], source="s3", bag_id=bag_id
                )
                self.tiddler_store.update_etag_cache(
                    bag_id, title,
                    remote_etag=tiddler["etag"],
                    sync_status="synced",
                )

                result["downloaded_titles"].append(title)
                result["pulled"] += 1

                action = "NEW" if item["is_new"] else "UPDATED"
                self._log_sync(f"S3: {action} '{title}' from bag '{bag_id}'")

            except S3SyncError as e:
                self._handle_error(f"Download failed for {item['title_hash']}: {e}")
                result["errors"] += 1

        # Handle remote deletions
        for item in to_delete_local:
            title = item["title"]
            title_hash = item["title_hash"]

            try:
                # Check for version history (phantom tiddler support)
                versions = self.s3_manager.get_tiddler_versions(bag_id, title_hash, limit=5)
                real_versions = [v for v in versions if not v["is_delete_marker"]]

                if real_versions:
                    # Has version history — create phantom tiddler
                    phantom_title = f"$:/DeletedTiddlers/{title}"
                    delete_markers = [v for v in versions if v["is_delete_marker"]]
                    deleted_at = delete_markers[0]["last_modified"] if delete_markers else datetime.utcnow().isoformat()

                    phantom_data = {
                        "title": phantom_title,
                        "original_title": title,
                        "deleted_at": deleted_at,
                        "version_count": len(real_versions),
                        "tags": ["$:/tags/DeletedTiddler"],
                        "text": f"This tiddler was deleted but has {len(real_versions)} version(s) in S3 history.\n\nYou can restore a previous version using the version history interface.",
                        "type": "text/vnd.tiddlywiki"
                    }

                    private_bag = self.tiddler_store._get_private_bag_id() or self.recipe_id
                    self.tiddler_store.put_tiddler(
                        phantom_title, json.dumps(phantom_data),
                        source="s3", bag_id=private_bag
                    )

                # Delete the actual tiddler
                self.tiddler_store.delete_tiddler(title, source="s3", bag_id=bag_id)
                self.tiddler_store.delete_etag_cache(bag_id, title)

                result["deleted_titles"].append(title)
                self._log_sync(f"S3: Deleted '{title}' from bag '{bag_id}'")

            except S3SyncError as e:
                self._handle_error(f"Delete handling failed for '{title}': {e}")
                result["errors"] += 1

        return result

    # =========================================================================
    # Template Reconciliation (called on wiki open)
    # =========================================================================

    def reconcile_templates(self) -> dict:
        """Check template bags for changes and update local cache.

        Called on wiki open (poll-on-open pattern). For each template bag:
        - Query S3 for current state
        - Compare against local cache
        - Download new/changed tiddlers
        - Remove tiddlers deleted from template

        Returns:
            dict with reconciliation stats
        """
        result = {
            "updated": 0,
            "deleted": 0,
            "drifted_overrides": [],
        }

        template_bags = self._get_template_bags()
        if not template_bags:
            return result

        for bag in template_bags:
            bag_id = bag["bag_id"]
            pinned_version = bag.get("pinned_version")

            # Version-aware fast path: check S3 metadata version before full reconcile
            if pinned_version is not None:
                try:
                    remote_meta = self.s3_manager.download_bag_metadata(bag_id)
                    if remote_meta:
                        remote_version = remote_meta.get("content_version", 1)
                        if remote_version <= pinned_version:
                            self._log_sync(
                                f"S3: Template bag '{bag_id}' at pinned v{pinned_version}, "
                                f"remote v{remote_version} — skipping reconciliation"
                            )
                            continue
                        self._log_sync(
                            f"S3: Template bag '{bag_id}' has update: "
                            f"pinned v{pinned_version} → remote v{remote_version}"
                        )
                except (NetworkError, S3SyncError):
                    pass  # Fall through to full reconcile

            self._log_sync(f"S3: Reconciling template bag '{bag_id}'")

            try:
                bag_result = self._reconcile_single_bag(bag_id)
                result["updated"] += bag_result.get("updated", 0)
                result["deleted"] += bag_result.get("deleted", 0)
                result["drifted_overrides"].extend(bag_result.get("drifted_overrides", []))
            except (NetworkError, S3SyncError) as e:
                self._handle_error(f"Template reconciliation failed for bag '{bag_id}': {e}")

        if result["updated"] or result["deleted"]:
            self._log_sync(
                f"S3: Template reconciliation complete — "
                f"{result['updated']} updated, {result['deleted']} deleted"
            )

        if result["drifted_overrides"]:
            self._notify_user(
                "Template updates detected",
                "info",
                f"{len(result['drifted_overrides'])} template tiddler(s) changed "
                f"that you have local overrides for: {', '.join(result['drifted_overrides'][:5])}"
            )

        return result

    def _reconcile_single_bag(self, bag_id: str) -> dict:
        """Reconcile a single template bag against S3."""
        result = {"updated": 0, "deleted": 0, "drifted_overrides": []}

        # Get remote state
        remote_etags = self.s3_manager.list_objects_with_etags(bag_id)

        # Get local cache state
        cached_etags = self.tiddler_store.get_all_etag_cache(bag_id)

        # Find new/modified tiddlers
        to_download = []
        for title_hash, remote_etag in remote_etags.items():
            cached = cached_etags.get(title_hash)
            if not cached or cached["remote_etag"] != remote_etag:
                to_download.append(title_hash)

        # Find deleted tiddlers
        to_delete = []
        for title_hash, cached in cached_etags.items():
            if title_hash not in remote_etags:
                to_delete.append(cached["title"])

        # Download new/changed
        for title_hash in to_download:
            try:
                tiddler = self.s3_manager.download_tiddler(bag_id, title_hash)
                if not tiddler:
                    continue

                title = tiddler["tiddler_data"].get("title", "")
                if not title:
                    continue

                self.tiddler_store.put_tiddler(
                    title, tiddler["tiddler_json"], source="s3", bag_id=bag_id
                )
                self.tiddler_store.update_etag_cache(
                    bag_id, title,
                    remote_etag=tiddler["etag"],
                    sync_status="synced",
                )
                result["updated"] += 1

                # Check if user has an override for this tiddler
                if self.tiddler_store.is_override(title):
                    result["drifted_overrides"].append(title)

            except S3SyncError as e:
                self._handle_error(f"Template download failed for {title_hash}: {e}")

        # Remove deleted tiddlers from local cache
        for title in to_delete:
            self.tiddler_store.delete_tiddler(title, source="s3", bag_id=bag_id)
            self.tiddler_store.delete_etag_cache(bag_id, title)
            result["deleted"] += 1

            # If user had an override, it becomes a regular local tiddler
            # (no action needed — the override in private bag persists,
            #  but it no longer shadows anything)

        return result

    # =========================================================================
    # Offline Queue Processing
    # =========================================================================

    def _process_offline_queue(self) -> dict:
        """Process pending offline queue items."""
        result = {"pushed": 0, "errors": 0}

        queue = self.tiddler_store.get_offline_queue()
        if not queue:
            return result

        self._log_sync(f"S3: Processing {len(queue)} offline queue items")

        for item in queue:
            if not self._online or self._stopped:
                break

            try:
                push_result = self._push_single(item)
                if push_result.get("success"):
                    self.tiddler_store.remove_from_offline_queue(item["id"])
                    result["pushed"] += 1
                else:
                    error = push_result.get("error", "Unknown error")
                    self.tiddler_store.update_offline_queue_error(item["id"], error)
                    result["errors"] += 1

            except NetworkError:
                self._online = False
                self._log_sync("S3: Went offline during queue processing")
                break
            except S3SyncError as e:
                self.tiddler_store.update_offline_queue_error(item["id"], str(e))
                result["errors"] += 1

        return result

    # =========================================================================
    # Initial Sync
    # =========================================================================

    def flush_unsynced_to_s3(self) -> dict:
        """Push all local tiddlers that have no remote ETag to S3.

        Called when a recipe transitions from local_only=True to local_only=False.
        Only operates on writable bags (private, shared). Idempotent — tiddlers
        already in S3 have a cached remote_etag and are skipped.
        """
        result = {"pushed": 0, "skipped": 0, "errors": 0}
        writable_accesses = {"private", "shared"}

        for bag in self.recipe_bags:
            if bag.get("access") not in writable_accesses:
                continue
            bag_id = bag["bag_id"]
            tiddlers = self.tiddler_store.get_bag_tiddlers(bag_id)
            self._log_sync(
                f"S3: Flushing {len(tiddlers)} local tiddlers from bag '{bag_id}' to S3"
            )

            for tiddler_data in tiddlers:
                if self._stopped:
                    return result
                title = tiddler_data.get("title", "")
                if not title:
                    result["skipped"] += 1
                    continue

                cached = self.tiddler_store.get_etag_cache(bag_id, title)
                if cached and cached.get("remote_etag"):
                    result["skipped"] += 1
                    continue

                try:
                    tiddler_json = json.dumps(tiddler_data)
                    etag = self.s3_manager.upload_tiddler(bag_id, title, tiddler_json)
                    self.tiddler_store.update_etag_cache(
                        bag_id, title,
                        local_etag=etag,
                        remote_etag=etag,
                        sync_status="synced",
                    )
                    result["pushed"] += 1
                    self._log_sync(f"S3: Flushed '{title}' → bag '{bag_id}'")
                except Exception as e:
                    self._handle_error(f"Flush failed for '{title}' in bag '{bag_id}': {e}")
                    result["errors"] += 1

        return result

    def initial_sync_from_s3(self) -> dict:
        """Download all tiddlers for all bags in the recipe.

        Called when opening a recipe for the first time or rebuilding cache.
        """
        result = {"downloaded": 0, "bags_synced": 0, "errors": 0}

        for bag in self.recipe_bags:
            bag_id = bag["bag_id"]
            self._log_sync(f"S3: Initial sync for bag '{bag_id}'")

            try:
                remote_etags = self.s3_manager.list_objects_with_etags(bag_id)
                title_hashes = list(remote_etags.keys())

                tiddlers = self.s3_manager.batch_download_tiddlers(bag_id, title_hashes)

                for tiddler in tiddlers:
                    title = tiddler["tiddler_data"].get("title", "")
                    if not title:
                        continue

                    self.tiddler_store.put_tiddler(
                        title, tiddler["tiddler_json"], source="initial", bag_id=bag_id
                    )
                    self.tiddler_store.update_etag_cache(
                        bag_id, title,
                        remote_etag=tiddler["etag"],
                        sync_status="synced",
                    )
                    result["downloaded"] += 1

                result["bags_synced"] += 1
                self._log_sync(
                    f"S3: Downloaded {len(tiddlers)} tiddlers from bag '{bag_id}'"
                )

            except (NetworkError, S3SyncError) as e:
                self._handle_error(f"Initial sync failed for bag '{bag_id}': {e}")
                result["errors"] += 1

        return result

    # =========================================================================
    # Status & Notifications
    # =========================================================================

    def get_sync_status(self) -> dict:
        """Get current sync status for UI."""
        return {
            "recipe_id": self.recipe_id,
            "enabled": True,
            "local_only": self.local_only,
            "online": self._online,
            "syncing": self._sync_in_progress,
            "last_sync": self._last_sync,
            "pending_push": 0 if self.local_only else self.tiddler_store.get_offline_queue_count(),
        }

    def force_sync(self) -> dict:
        """Manually trigger a full sync."""
        return self.sync_and_get_changes()

    def is_online(self) -> bool:
        return self._online

    def _notify_status_change(self):
        """Notify listeners of sync status change."""
        if self._on_status_change:
            try:
                self._on_status_change(self.get_sync_status())
            except Exception as e:
                print(f"[SyncCoordinator] Status callback error: {e}")

    def _handle_error(self, message: str, alert: bool = False):
        """Log error and optionally notify user."""
        print(f"[SyncCoordinator] ERROR: {message}")
        if self._on_error:
            try:
                self._on_error({"message": message, "alert": alert})
            except Exception as e:
                print(f"[SyncCoordinator] Error callback error: {e}")

    def _log_sync(self, message: str):
        """Log sync message."""
        print(f"[SyncCoordinator] {message}")
        if self._on_sync_log:
            try:
                self._on_sync_log(message)
            except Exception as e:
                print(f"[SyncCoordinator] Sync log callback error: {e}")

    def _notify_user(self, title: str, notification_type: str, message: str):
        """Send a notification to the user."""
        if self._on_notification:
            try:
                self._on_notification({
                    "id": str(uuid.uuid4()),
                    "title": title,
                    "type": notification_type,
                    "message": message,
                    "timestamp": datetime.utcnow().isoformat() + "Z",
                })
            except Exception as e:
                print(f"[SyncCoordinator] Notification callback error: {e}")
