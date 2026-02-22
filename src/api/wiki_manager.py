"""Wiki management module for creating, deleting, and managing TiddlyWiki instances."""

import os
import json
import uuid
from datetime import datetime
from pathlib import Path
from typing import Optional, TYPE_CHECKING

if TYPE_CHECKING:
    from api.s3_sync_manager import S3SyncManager

from api.tiddler_store import TiddlerStore


class WikiManager:
    """Manages TiddlyWiki instances including creation, deletion, and metadata."""

    def __init__(self, base_dir: str):
        """Initialize WikiManager with base directory.

        Args:
            base_dir: Base directory path for the application
        """
        # Store paths as strings to avoid PyWebView serialization issues
        base_path = Path(base_dir)
        self._base_dir_str = str(base_path)
        self._data_dir_str = str(base_path / "app" / "data")
        self._wikis_dir_str = str(base_path / "app" / "data" / "wikis")
        self._metadata_file_str = str(base_path / "app" / "data" / "wikis.json")
        self._base_template_str = str(base_path / "app" / "data" / "base-5.3.8.html")

        self._bags_registry_str = str(base_path / "app" / "data" / "bags_registry.json")

        # Ensure directories exist
        Path(self._wikis_dir_str).mkdir(parents=True, exist_ok=True)
        self._initialize_metadata()
        self._initialize_bags_registry()

    # Private methods to access paths as Path objects internally
    def _get_base_dir(self):
        return Path(self._base_dir_str)

    def _get_data_dir(self):
        return Path(self._data_dir_str)

    def _get_wikis_dir(self):
        return Path(self._wikis_dir_str)

    def _get_metadata_file(self):
        return Path(self._metadata_file_str)

    def _get_base_template(self):
        return Path(self._base_template_str)

    def _initialize_metadata(self):
        """Initialize metadata file if it doesn't exist."""
        if not self._get_metadata_file().exists():
            initial_data = {
                "wikis": [],
                "settings": {"last_wiki_id": 0, "default_wiki": None},
            }
            self._save_metadata(initial_data)

    def _load_metadata(self):
        """Load wiki metadata from JSON file.

        Returns:
            dict: Wiki metadata dictionary
        """
        try:
            with open(self._metadata_file_str, "r", encoding="utf-8") as f:
                return json.load(f)
        except (FileNotFoundError, json.JSONDecodeError):
            self._initialize_metadata()
            return self._load_metadata()

    def _save_metadata(self, data):
        """Save wiki metadata to JSON file.

        Args:
            data: Metadata dictionary to save
        """
        with open(self._metadata_file_str, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)

    def _initialize_bags_registry(self):
        """Initialize bags registry file if it doesn't exist."""
        if not Path(self._bags_registry_str).exists():
            self._save_bags_registry([])

    def _load_bags_registry(self) -> list:
        """Load standalone bags registry."""
        try:
            with open(self._bags_registry_str, "r", encoding="utf-8") as f:
                return json.load(f)
        except (FileNotFoundError, json.JSONDecodeError):
            return []

    def _save_bags_registry(self, bags: list):
        """Save standalone bags registry."""
        with open(self._bags_registry_str, "w", encoding="utf-8") as f:
            json.dump(bags, f, indent=2, ensure_ascii=False)

    def _remove_from_bags_registry(self, bag_id: str):
        """Remove a bag from the standalone registry."""
        bags = self._load_bags_registry()
        bags = [b for b in bags if b.get("bag_id") != bag_id]
        self._save_bags_registry(bags)

    def get_base_html(self) -> str:
        """Read and return the base TiddlyWiki HTML template.

        Returns:
            str: HTML content of the base template.

        Raises:
            FileNotFoundError: If the base template doesn't exist.
        """
        base_template = self._get_base_template()
        if not base_template.exists():
            raise FileNotFoundError(f"Base template not found: {base_template}")
        with open(str(base_template), "r", encoding="utf-8") as f:
            return f.read()

    def create_wiki(self, name: str, description: str = "") -> dict:
        """Create a new wiki with default bag and recipe.

        Creates:
        1. Wiki metadata in wikis.json
        2. A per-wiki SQLite DB with new schema and default recipe

        Args:
            name: Name for the new wiki
            description: Optional description for the wiki

        Returns:
            dict: Wiki metadata dictionary
        """
        wiki_id = str(uuid.uuid4())
        default_bag_id = str(uuid.uuid4())
        now = datetime.utcnow().isoformat() + "Z"

        wiki_data = {
            "id": wiki_id,
            "name": name.strip(),
            "description": description.strip(),
            "created_at": now,
            "last_opened": None,
        }

        # Save wiki metadata
        metadata = self._load_metadata()
        metadata["wikis"].append(wiki_data)
        metadata["settings"]["last_wiki_id"] += 1
        self._save_metadata(metadata)

        # Create per-wiki DB with new schema via TiddlerStore
        wikis_dir = self._get_wikis_dir()
        store = TiddlerStore(wiki_id, wikis_dir)

        # Set up default recipe with one writable bag
        default_recipe = {
            "bags": [
                {
                    "bag_id": default_bag_id,
                    "name": f"{name.strip()} Content",
                    "priority": 0,
                    "is_writable": True,
                }
            ],
            "plugins": [],
        }
        store.save_recipe(default_recipe)
        store.close()

        print(f"[WikiManager] Created wiki: {wiki_id} ({name}), default bag: {default_bag_id}")
        return wiki_data

    def delete_wiki(self, wiki_id: str) -> bool:
        """Delete a wiki by ID.

        Deletes the single per-wiki DB and removes metadata.
        S3 bags are NOT deleted (they may be shared).

        Args:
            wiki_id: UUID of the wiki to delete

        Returns:
            bool: True if deletion was successful

        Raises:
            ValueError: If wiki not found
        """
        metadata = self._load_metadata()
        wiki_index = None

        for i, wiki in enumerate(metadata["wikis"]):
            if wiki["id"] == wiki_id:
                wiki_index = i
                break

        if wiki_index is None:
            raise ValueError(f"Wiki not found: {wiki_id}")

        try:
            # Delete per-wiki DB
            wiki_db_path = self._get_wikis_dir() / f"{wiki_id}.db"
            if wiki_db_path.exists():
                wiki_db_path.unlink()
                print(f"[WikiManager] Deleted wiki DB: {wiki_id}")

            # Also clean up old-format recipe DB if it exists
            old_recipe_path = self._get_wikis_dir() / f"{wiki_id}_recipe.db"
            if old_recipe_path.exists():
                old_recipe_path.unlink()
                print(f"[WikiManager] Deleted old recipe DB: {wiki_id}")

            # Remove from metadata
            metadata["wikis"].pop(wiki_index)
            self._save_metadata(metadata)

            return True

        except Exception as e:
            raise Exception(f"Failed to delete wiki: {str(e)}")

    def list_wikis(self) -> list:
        """List all wikis with DB sizes.

        Returns:
            list: List of wiki metadata dictionaries
        """
        metadata = self._load_metadata()

        for wiki in metadata["wikis"]:
            # Single per-wiki DB size
            wiki_db_path = self._get_wikis_dir() / f"{wiki['id']}.db"
            try:
                wiki["file_size"] = os.path.getsize(str(wiki_db_path))
            except OSError:
                wiki["file_size"] = 0

        return metadata["wikis"]

    def get_wiki(self, wiki_id: str) -> dict:
        """Get wiki metadata by ID.

        Args:
            wiki_id: UUID of the wiki

        Returns:
            dict: Wiki metadata dictionary

        Raises:
            ValueError: If wiki not found
        """
        metadata = self._load_metadata()

        for wiki in metadata["wikis"]:
            if wiki["id"] == wiki_id:
                wiki_db_path = self._get_wikis_dir() / f"{wiki_id}.db"
                try:
                    wiki["file_size"] = os.path.getsize(str(wiki_db_path))
                except OSError:
                    wiki["file_size"] = 0
                return wiki

        raise ValueError(f"Wiki not found: {wiki_id}")

    def update_last_opened(self, wiki_id: str):
        """Update last opened timestamp for wiki.

        Args:
            wiki_id: UUID of the wiki

        Raises:
            ValueError: If wiki not found
        """
        metadata = self._load_metadata()

        for wiki in metadata["wikis"]:
            if wiki["id"] == wiki_id:
                wiki["last_opened"] = datetime.utcnow().isoformat() + "Z"
                self._save_metadata(metadata)
                return

        raise ValueError(f"Wiki not found: {wiki_id}")

    def update_wiki(self, wiki_id: str, name: str = None, description: str = None) -> dict:
        """Update wiki metadata.

        Args:
            wiki_id: UUID of the wiki
            name: New name for the wiki (optional)
            description: New description for the wiki (optional)

        Returns:
            dict: Updated wiki metadata

        Raises:
            ValueError: If wiki not found
        """
        metadata = self._load_metadata()

        for wiki in metadata["wikis"]:
            if wiki["id"] == wiki_id:
                if name is not None:
                    wiki["name"] = name.strip()
                if description is not None:
                    wiki["description"] = description.strip()
                wiki["updated_at"] = datetime.utcnow().isoformat() + "Z"
                self._save_metadata(metadata)
                return wiki

        raise ValueError(f"Wiki not found: {wiki_id}")

    # =========================================================================
    # Registry Sync Methods (S3)
    # =========================================================================

    def sync_registry_from_s3(self, s3_manager: "S3SyncManager") -> dict:
        """Sync wiki registry from S3 to local.

        Merges remote wikis with local wikis. Remote wikis that don't exist
        locally will be added (metadata only).
        Local wikis take precedence for conflicts (same wiki_id).

        Args:
            s3_manager: S3SyncManager instance

        Returns:
            dict with sync results: added, updated, unchanged counts
        """
        print("[WikiManager] Syncing registry from S3...")

        result = {
            "added": 0,
            "updated": 0,
            "unchanged": 0,
            "remote_wikis": [],
            "needs_download": []  # Wiki IDs that need tiddler download
        }

        # Get remote registry
        remote_data = s3_manager.get_registry()
        if not remote_data:
            print("[WikiManager] No registry found in S3")
            return result

        remote_registry = remote_data.get("registry", {})
        remote_wikis = remote_registry.get("wikis", [])
        print(f"[WikiManager] Found {len(remote_wikis)} wikis in S3 registry")

        # Load local metadata
        local_metadata = self._load_metadata()
        local_wikis_by_id = {w["id"]: w for w in local_metadata["wikis"]}

        for remote_wiki in remote_wikis:
            wiki_id = remote_wiki.get("id")
            if not wiki_id:
                continue

            result["remote_wikis"].append(wiki_id)

            if wiki_id in local_wikis_by_id:
                # Wiki exists locally - check if we need to update metadata
                local_wiki = local_wikis_by_id[wiki_id]
                remote_updated = remote_wiki.get("updated_at") or remote_wiki.get("created_at", "")
                local_updated = local_wiki.get("updated_at") or local_wiki.get("created_at", "")

                # Update local metadata if remote is newer
                if remote_updated > local_updated:
                    local_wiki["name"] = remote_wiki.get("name", local_wiki["name"])
                    local_wiki["description"] = remote_wiki.get("description", local_wiki.get("description", ""))
                    local_wiki["updated_at"] = remote_updated
                    result["updated"] += 1
                    print(f"[WikiManager] Updated wiki metadata: {wiki_id}")
                else:
                    result["unchanged"] += 1
            else:
                # New wiki from S3 - add metadata only
                new_wiki = {
                    "id": wiki_id,
                    "name": remote_wiki.get("name", "Untitled Wiki"),
                    "description": remote_wiki.get("description", ""),
                    "created_at": remote_wiki.get("created_at", datetime.utcnow().isoformat() + "Z"),
                    "updated_at": remote_wiki.get("updated_at"),
                    "last_opened": None,
                    "synced_from_s3": True
                }
                local_metadata["wikis"].append(new_wiki)
                result["added"] += 1
                result["needs_download"].append(wiki_id)
                print(f"[WikiManager] Added wiki from S3: {wiki_id} ({new_wiki['name']})")

        # Save updated metadata
        self._save_metadata(local_metadata)
        print(f"[WikiManager] Registry sync complete: added={result['added']}, updated={result['updated']}, unchanged={result['unchanged']}")

        return result

    def sync_registry_to_s3(self, s3_manager: "S3SyncManager", wiki_ids: Optional[list] = None) -> dict:
        """Sync wiki registry from local to S3.

        Uploads local wiki metadata to S3 registry. Only includes wikis
        that have S3 sync enabled (if wiki_ids is provided).

        Args:
            s3_manager: S3SyncManager instance
            wiki_ids: Optional list of wiki IDs to include. If None, all wikis are included.

        Returns:
            dict with sync results
        """
        print("[WikiManager] Syncing registry to S3...")

        local_metadata = self._load_metadata()
        local_wikis = local_metadata["wikis"]

        # Filter to only S3-enabled wikis if wiki_ids provided
        if wiki_ids is not None:
            wikis_to_sync = [w for w in local_wikis if w["id"] in wiki_ids]
        else:
            wikis_to_sync = local_wikis

        # Prepare registry for S3 (exclude local-only fields)
        registry_wikis = []
        for wiki in wikis_to_sync:
            registry_wikis.append({
                "id": wiki["id"],
                "name": wiki["name"],
                "description": wiki.get("description", ""),
                "created_at": wiki.get("created_at"),
                "updated_at": wiki.get("updated_at"),
            })

        registry = {
            "wikis": registry_wikis,
            "updated_at": datetime.utcnow().isoformat() + "Z"
        }

        # Get existing registry to merge
        remote_data = s3_manager.get_registry()
        if remote_data:
            remote_registry = remote_data.get("registry", {})
            remote_wikis = remote_registry.get("wikis", [])

            # Merge: keep remote wikis not in our sync list
            local_ids = {w["id"] for w in wikis_to_sync}
            for remote_wiki in remote_wikis:
                if remote_wiki.get("id") not in local_ids:
                    registry["wikis"].append(remote_wiki)

        # Upload registry
        etag = s3_manager.put_registry(registry)
        print(f"[WikiManager] Registry uploaded to S3, etag={etag}")

        return {
            "success": True,
            "wikis_synced": len(wikis_to_sync),
            "etag": etag
        }

    def create_wiki_from_s3(self, wiki_id: str, s3_manager: "S3SyncManager" = None) -> dict:
        """Handle a wiki synced from S3.

        Creates per-wiki DB if needed. Recipe and tiddlers will be populated
        by on_demand_sync when the wiki is first opened.

        Args:
            wiki_id: UUID of the wiki
            s3_manager: Optional S3SyncManager to download recipe from S3

        Returns:
            dict with wiki metadata
        """
        metadata = self._load_metadata()

        for wiki in metadata["wikis"]:
            if wiki["id"] == wiki_id:
                # Ensure per-wiki DB exists
                wiki_db_path = self._get_wikis_dir() / f"{wiki_id}.db"
                if not wiki_db_path.exists():
                    self._create_db_for_wiki(wiki_id, wiki.get("name", "Untitled"))

                # Try to download recipe from S3 (so on_demand_sync has bag info)
                if s3_manager:
                    try:
                        wikis_dir = self._get_wikis_dir()
                        store = TiddlerStore(wiki_id, wikis_dir)

                        recipe_result = s3_manager.download_recipe_metadata(wiki_id)
                        if recipe_result and recipe_result.get("recipe_data"):
                            store.save_recipe(
                                recipe_result["recipe_data"],
                                etag=recipe_result.get("etag"),
                            )
                            print(f"[WikiManager] Imported recipe from S3 for: {wiki_id}")

                        store.close()
                    except Exception as e:
                        print(f"[WikiManager] Recipe download failed (non-fatal): {e}")

                # Remove S3 marker flag
                wiki.pop("synced_from_s3", None)
                self._save_metadata(metadata)
                return wiki

        raise ValueError(f"Wiki not found in create_wiki_from_s3: {wiki_id}")

    def _create_db_for_wiki(self, wiki_id: str, wiki_name: str):
        """Create per-wiki DB with new schema for an existing wiki entry (e.g. from S3).

        Args:
            wiki_id: UUID of the wiki
            wiki_name: Name of the wiki
        """
        default_bag_id = str(uuid.uuid4())
        wikis_dir = self._get_wikis_dir()
        store = TiddlerStore(wiki_id, wikis_dir)

        # Set up default recipe
        default_recipe = {
            "bags": [
                {
                    "bag_id": default_bag_id,
                    "name": f"{wiki_name} Content",
                    "priority": 0,
                    "is_writable": True,
                }
            ],
            "plugins": [],
        }
        store.save_recipe(default_recipe)
        store.close()
        print(f"[WikiManager] Created DB for existing wiki: {wiki_id}")

    # =========================================================================
    # Bag Management Methods
    # =========================================================================

    def create_bag(self, name: str, description: str = "") -> dict:
        """Create a standalone bag.

        Generates a bag_id and persists to the local bags registry.
        The caller is responsible for S3 registration if needed.

        Args:
            name: Bag name
            description: Optional description

        Returns:
            dict: Bag metadata with bag_id
        """
        bag_id = str(uuid.uuid4())
        now = datetime.utcnow().isoformat() + "Z"

        bag_info = {
            "bag_id": bag_id,
            "name": name,
            "description": description,
            "created_at": now,
        }

        # Persist to local registry
        registry = self._load_bags_registry()
        registry.append(bag_info)
        self._save_bags_registry(registry)

        print(f"[WikiManager] Created bag: {bag_id} ({name})")
        return bag_info

    def list_all_bags(self) -> list[dict]:
        """List all unique bags (from recipes + standalone registry).

        Returns:
            list: Bag metadata dicts
        """
        wikis_dir = self._get_wikis_dir()
        seen_bags = {}  # bag_id → bag info

        # 1. Collect bags from all wikis' recipes
        metadata = self._load_metadata()
        for wiki in metadata["wikis"]:
            wiki_id = wiki["id"]
            try:
                store = TiddlerStore(wiki_id, wikis_dir)
                recipe = store.get_recipe()
                store.close()

                if recipe:
                    for bag in recipe.get("bags", []):
                        bag_id = bag.get("bag_id")
                        if bag_id and bag_id not in seen_bags:
                            seen_bags[bag_id] = {
                                "bag_id": bag_id,
                                "name": bag.get("name", bag_id),
                                "description": bag.get("description", ""),
                                "created_at": bag.get("created_at", ""),
                                "priority": bag.get("priority", 0),
                                "is_writable": bag.get("is_writable", True),
                            }
            except Exception as e:
                print(f"[WikiManager] Error reading recipe for wiki {wiki_id}: {e}")

        # 2. Merge standalone bags from registry (not yet added to any recipe)
        for bag in self._load_bags_registry():
            bag_id = bag.get("bag_id")
            if bag_id and bag_id not in seen_bags:
                seen_bags[bag_id] = bag

        return list(seen_bags.values())
