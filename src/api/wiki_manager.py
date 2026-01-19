"""Wiki management module for creating, deleting, and managing TiddlyWiki instances."""

import os
import json
import shutil
import uuid
from datetime import datetime
from pathlib import Path
from typing import Optional, TYPE_CHECKING

if TYPE_CHECKING:
    from api.s3_sync_manager import S3SyncManager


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

        # Ensure directories exist
        Path(self._wikis_dir_str).mkdir(parents=True, exist_ok=True)
        self._initialize_metadata()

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

    def _generate_unique_filename(self):
        """Generate unique filename for wiki.

        Returns:
            str: Unique filename with .html extension
        """
        return f"wiki_{uuid.uuid4().hex[:8]}.html"

    def _get_file_size(self, filepath):
        """Get file size in bytes.

        Args:
            filepath: Path to file

        Returns:
            int: File size in bytes, 0 if file doesn't exist
        """
        try:
            return os.path.getsize(filepath)
        except OSError:
            return 0

    def create_wiki(self, name: str, description: str = "") -> dict:
        """Create a new wiki from base template.

        Args:
            name: Name for the new wiki
            description: Optional description for the wiki

        Returns:
            dict: Wiki metadata dictionary

        Raises:
            FileNotFoundError: If base template doesn't exist
            Exception: If wiki creation fails
        """
        base_template = self._get_base_template()
        if not base_template.exists():
            raise FileNotFoundError(f"Base template not found: {base_template}")

        # Generate unique wiki data
        wiki_id = str(uuid.uuid4())
        filename = self._generate_unique_filename()
        wiki_path = self._get_wikis_dir() / filename

        try:
            # Copy base template to new wiki file
            # Use copy() instead of copy2() to avoid permission issues on Android
            # copy2() tries to preserve metadata which Android doesn't support
            shutil.copy(base_template, wiki_path)

            # Create wiki metadata
            wiki_data = {
                "id": wiki_id,
                "name": name.strip(),
                "description": description.strip(),
                "filename": filename,
                "created_at": datetime.utcnow().isoformat() + "Z",
                "last_opened": None,
                "file_size": self._get_file_size(wiki_path),
            }

            # Update metadata
            metadata = self._load_metadata()
            metadata["wikis"].append(wiki_data)
            metadata["settings"]["last_wiki_id"] += 1
            self._save_metadata(metadata)

            return wiki_data

        except Exception as e:
            # Clean up on failure
            if wiki_path.exists():
                wiki_path.unlink()
            # Don't delete the shared core JS file on wiki creation failure
            raise Exception(f"Failed to create wiki: {str(e)}")

    def delete_wiki(self, wiki_id: str) -> bool:
        """Delete a wiki by ID.

        Args:
            wiki_id: UUID of the wiki to delete

        Returns:
            bool: True if deletion was successful

        Raises:
            ValueError: If wiki not found
            Exception: If deletion fails
        """
        metadata = self._load_metadata()
        wiki_to_delete = None
        wiki_index = None

        # Find wiki in metadata
        for i, wiki in enumerate(metadata["wikis"]):
            if wiki["id"] == wiki_id:
                wiki_to_delete = wiki
                wiki_index = i
                break

        if wiki_to_delete is None:
            raise ValueError(f"Wiki not found: {wiki_id}")

        try:
            # Delete wiki file
            wiki_path = self._get_wikis_dir() / wiki_to_delete["filename"]
            if wiki_path.exists():
                wiki_path.unlink()

            # Don't delete the shared TiddlyWiki core JS file (tiddlywikicore-5.3.8.js)
            # It's shared across all wikis

            # Delete tiddlers SQLite database if it exists
            tiddlers_db_path = self._get_wikis_dir() / f"{wiki_id}_tiddlers.db"
            if tiddlers_db_path.exists():
                tiddlers_db_path.unlink()

            # Remove from metadata
            metadata["wikis"].pop(wiki_index)
            self._save_metadata(metadata)

            return True

        except Exception as e:
            raise Exception(f"Failed to delete wiki: {str(e)}")

    def list_wikis(self) -> list:
        """List all wikis with updated file sizes.

        Returns:
            list: List of wiki metadata dictionaries
        """
        metadata = self._load_metadata()

        # Update file sizes
        for wiki in metadata["wikis"]:
            wiki_path = self._get_wikis_dir() / wiki["filename"]
            wiki["file_size"] = self._get_file_size(wiki_path)

        # Save updated metadata
        self._save_metadata(metadata)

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
                # Update file size
                wiki_path = self._get_wikis_dir() / wiki["filename"]
                wiki["file_size"] = self._get_file_size(wiki_path)
                return wiki

        raise ValueError(f"Wiki not found: {wiki_id}")

    def get_wiki_path(self, wiki_id: str) -> Path:
        """Get file path for wiki.

        Args:
            wiki_id: UUID of the wiki

        Returns:
            Path: Full path to wiki file

        Raises:
            ValueError: If wiki not found
        """
        wiki = self.get_wiki(wiki_id)
        return self._get_wikis_dir() / wiki["filename"]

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
        locally will be added (without the HTML file - just metadata).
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
                # New wiki from S3 - add to local metadata
                # Generate a filename for it (HTML will be created from template)
                new_filename = self._generate_unique_filename()
                new_wiki = {
                    "id": wiki_id,
                    "name": remote_wiki.get("name", "Untitled Wiki"),
                    "description": remote_wiki.get("description", ""),
                    "filename": new_filename,
                    "created_at": remote_wiki.get("created_at", datetime.utcnow().isoformat() + "Z"),
                    "updated_at": remote_wiki.get("updated_at"),
                    "last_opened": None,
                    "file_size": 0,
                    "synced_from_s3": True  # Mark as needing HTML creation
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
        """Create a local wiki HTML file for a wiki synced from S3.

        This is called after sync_registry_from_s3 identifies new wikis.
        Downloads the HTML file from S3 if available, otherwise falls back to template.

        Args:
            wiki_id: UUID of the wiki
            s3_manager: Optional S3SyncManager to download HTML from S3

        Returns:
            dict with wiki metadata
        """
        metadata = self._load_metadata()

        for wiki in metadata["wikis"]:
            if wiki["id"] == wiki_id:
                wiki_path = self._get_wikis_dir() / wiki["filename"]

                # Create HTML file if it doesn't exist
                if not wiki_path.exists():
                    html_downloaded = False

                    # Try to download HTML from S3 first
                    if s3_manager:
                        try:
                            print(f"[WikiManager] Attempting to download HTML from S3 for wiki: {wiki_id}")
                            result = s3_manager.download_wiki_html(wiki_id)
                            if result and result.get("html_content"):
                                with open(wiki_path, "w", encoding="utf-8") as f:
                                    f.write(result["html_content"])
                                html_downloaded = True
                                print(f"[WikiManager] Downloaded HTML from S3 for wiki: {wiki_id}")
                        except Exception as e:
                            print(f"[WikiManager] Failed to download HTML from S3: {e}")

                    # Fall back to template if S3 download failed
                    if not html_downloaded:
                        base_template = self._get_base_template()
                        if base_template.exists():
                            shutil.copy(base_template, wiki_path)
                            print(f"[WikiManager] Created HTML from template for S3 wiki: {wiki_id}")

                    wiki["file_size"] = self._get_file_size(wiki_path)
                    wiki.pop("synced_from_s3", None)  # Remove the marker
                    self._save_metadata(metadata)

                return wiki

        raise ValueError(f"Wiki not found in create_wiki_from_s3: {wiki_id}")
