"""
Wiki Manager for Bags & Recipes

Manages bags (tiddler containers) and recipes (ordered bag compositions
that define wikis). Persists metadata locally in recipes.json and
syncs to S3 registry.
"""

import json
import uuid
from datetime import datetime
from pathlib import Path
from typing import Optional


class WikiManager:
    """Manages bag and recipe metadata."""

    def __init__(self, base_dir: str):
        self._base_dir = Path(base_dir)
        self._app_dir = self._base_dir / "app"
        self._data_dir = self._app_dir / "data"
        self._wikis_dir = self._data_dir / "wikis"
        self._templates_dir = self._app_dir / "templates"

        # Ensure directories exist
        self._data_dir.mkdir(parents=True, exist_ok=True)
        self._wikis_dir.mkdir(parents=True, exist_ok=True)

        self._metadata_path = self._data_dir / "recipes.json"
        self._metadata = self._load_metadata()

    # =========================================================================
    # Metadata Persistence
    # =========================================================================

    def _load_metadata(self) -> dict:
        """Load or create recipes.json."""
        if self._metadata_path.exists():
            try:
                with open(str(self._metadata_path), "r", encoding="utf-8") as f:
                    data = json.load(f)
                # Ensure required keys
                if "recipes" not in data:
                    data["recipes"] = []
                if "bags" not in data:
                    data["bags"] = []
                return data
            except (json.JSONDecodeError, IOError) as e:
                print(f"[WikiManager] Error loading metadata: {e}")

        return {"recipes": [], "bags": []}

    def _save_metadata(self):
        """Save metadata to recipes.json."""
        try:
            with open(str(self._metadata_path), "w", encoding="utf-8") as f:
                json.dump(self._metadata, f, indent=2, ensure_ascii=False)
        except IOError as e:
            print(f"[WikiManager] Error saving metadata: {e}")

    # =========================================================================
    # Bag CRUD
    # =========================================================================

    def create_bag(self, name: str, description: str = "") -> dict:
        """Create a new bag.

        Args:
            name: Bag display name
            description: Optional description

        Returns:
            dict with bag metadata
        """
        bag_id = str(uuid.uuid4())
        now = datetime.utcnow().isoformat() + "Z"

        bag = {
            "id": bag_id,
            "name": name.strip(),
            "description": description.strip(),
            "created_at": now,
        }

        self._metadata["bags"].append(bag)
        self._save_metadata()

        print(f"[WikiManager] Created bag '{name}' ({bag_id})")
        return bag

    def delete_bag(self, bag_id: str) -> bool:
        """Delete a bag. Refuses if the bag is used by any recipe.

        Args:
            bag_id: Bag identifier

        Returns:
            True if deleted

        Raises:
            ValueError: If bag is in use by a recipe
        """
        # Check if bag is used by any recipe
        for recipe in self._metadata["recipes"]:
            for bag_ref in recipe.get("bags", []):
                if bag_ref["bag_id"] == bag_id:
                    raise ValueError(
                        f"Cannot delete bag '{bag_id}': used by recipe '{recipe['name']}'"
                    )

        # Remove from metadata
        self._metadata["bags"] = [
            b for b in self._metadata["bags"] if b["id"] != bag_id
        ]
        self._save_metadata()

        # Delete SQLite cache file if it exists
        db_path = self._wikis_dir / f"{bag_id}_tiddlers.db"
        if db_path.exists():
            db_path.unlink()

        print(f"[WikiManager] Deleted bag {bag_id}")
        return True

    def list_bags(self) -> list[dict]:
        """List all bags."""
        return list(self._metadata["bags"])

    def get_bag(self, bag_id: str) -> Optional[dict]:
        """Get a bag by ID."""
        for bag in self._metadata["bags"]:
            if bag["id"] == bag_id:
                return bag
        return None

    def update_bag(self, bag_id: str, name: str = None, description: str = None) -> dict:
        """Update bag metadata."""
        for bag in self._metadata["bags"]:
            if bag["id"] == bag_id:
                if name is not None:
                    bag["name"] = name.strip()
                if description is not None:
                    bag["description"] = description.strip()
                bag["updated_at"] = datetime.utcnow().isoformat() + "Z"
                self._save_metadata()
                return bag

        raise ValueError(f"Bag '{bag_id}' not found")

    # =========================================================================
    # Template Bag Operations
    # =========================================================================

    def create_template_bag(self, name: str, description: str = "") -> dict:
        """Create a new template bag with versioning.

        Args:
            name: Bag display name
            description: Optional description

        Returns:
            dict with bag metadata including is_template and content_version
        """
        bag_id = str(uuid.uuid4())
        now = datetime.utcnow().isoformat() + "Z"

        bag = {
            "id": bag_id,
            "name": name.strip(),
            "description": description.strip(),
            "is_template": True,
            "content_version": 1,
            "created_at": now,
        }

        self._metadata["bags"].append(bag)
        self._save_metadata()

        print(f"[WikiManager] Created template bag '{name}' ({bag_id}) v1")
        return bag

    def release_template_version(self, bag_id: str) -> dict:
        """Increment content_version for a template bag.

        Args:
            bag_id: Template bag identifier

        Returns:
            dict with updated bag metadata

        Raises:
            ValueError: If bag not found or not a template bag
        """
        for bag in self._metadata["bags"]:
            if bag["id"] == bag_id:
                if not bag.get("is_template"):
                    raise ValueError(f"Bag '{bag_id}' is not a template bag")
                bag["content_version"] = bag.get("content_version", 1) + 1
                bag["updated_at"] = datetime.utcnow().isoformat() + "Z"
                self._save_metadata()
                print(f"[WikiManager] Released template bag '{bag['name']}' v{bag['content_version']}")
                return bag

        raise ValueError(f"Bag '{bag_id}' not found")

    def get_template_version(self, bag_id: str) -> int:
        """Get the current content_version of a template bag.

        Returns:
            Current version number, or 0 if bag is not a template
        """
        bag = self.get_bag(bag_id)
        if not bag:
            raise ValueError(f"Bag '{bag_id}' not found")
        return bag.get("content_version", 0)

    # =========================================================================
    # Recipe CRUD
    # =========================================================================

    def create_recipe(
        self, name: str, description: str = "", template_bag_ids: list[str] = None,
        local_only: bool = False,
    ) -> dict:
        """Create a new recipe with an auto-created private bag.

        Args:
            name: Recipe display name
            description: Optional description
            template_bag_ids: Optional list of bag IDs to include as templates
            local_only: If True, recipe never syncs to S3 (pull-only for
                        template/shared bags, no push, excluded from registry)

        Returns:
            dict with recipe metadata
        """
        recipe_id = str(uuid.uuid4())
        now = datetime.utcnow().isoformat() + "Z"

        # Auto-create a private bag for this recipe
        private_bag = self.create_bag(f"{name} (private)", f"Private bag for {name}")

        # Build bag list
        bags = []
        priority = 0

        # Add template bags first (lowest priority), pinning to current version
        if template_bag_ids:
            for tmpl_bag_id in template_bag_ids:
                bag_meta = self.get_bag(tmpl_bag_id)
                pinned = bag_meta.get("content_version", 1) if bag_meta and bag_meta.get("is_template") else None
                bag_ref = {
                    "bag_id": tmpl_bag_id,
                    "access": "template",
                    "priority": priority,
                }
                if pinned is not None:
                    bag_ref["pinned_version"] = pinned
                bags.append(bag_ref)
                priority += 1

        # Add private bag last (highest priority)
        bags.append({
            "bag_id": private_bag["id"],
            "access": "private",
            "priority": priority,
        })

        recipe = {
            "id": recipe_id,
            "name": name.strip(),
            "description": description.strip(),
            "created_at": now,
            "last_opened": None,
            "local_only": local_only,
            "bags": bags,
        }

        self._metadata["recipes"].append(recipe)
        self._save_metadata()

        print(f"[WikiManager] Created recipe '{name}' ({recipe_id}) with {len(bags)} bag(s)")
        return recipe

    def delete_recipe(self, recipe_id: str) -> bool:
        """Delete a recipe. Does NOT delete the bags it references.

        Args:
            recipe_id: Recipe identifier

        Returns:
            True if deleted
        """
        self._metadata["recipes"] = [
            r for r in self._metadata["recipes"] if r["id"] != recipe_id
        ]
        self._save_metadata()

        # Delete SQLite cache file
        db_path = self._wikis_dir / f"{recipe_id}_tiddlers.db"
        if db_path.exists():
            db_path.unlink()

        print(f"[WikiManager] Deleted recipe {recipe_id}")
        return True

    def list_recipes(self) -> list[dict]:
        """List all recipes with file sizes."""
        recipes = []
        for recipe in self._metadata["recipes"]:
            recipe_copy = dict(recipe)
            # Add file size info
            db_path = self._wikis_dir / f"{recipe['id']}_tiddlers.db"
            recipe_copy["file_size"] = db_path.stat().st_size if db_path.exists() else 0
            recipes.append(recipe_copy)
        return recipes

    def get_recipe(self, recipe_id: str) -> Optional[dict]:
        """Get a recipe by ID."""
        for recipe in self._metadata["recipes"]:
            if recipe["id"] == recipe_id:
                return recipe
        return None

    def update_recipe(
        self, recipe_id: str, name: str = None, description: str = None,
        local_only: bool = None
    ) -> dict:
        """Update recipe metadata (name, description, local_only)."""
        for recipe in self._metadata["recipes"]:
            if recipe["id"] == recipe_id:
                if name is not None:
                    recipe["name"] = name.strip()
                if description is not None:
                    recipe["description"] = description.strip()
                if local_only is not None:
                    recipe["local_only"] = local_only
                recipe["updated_at"] = datetime.utcnow().isoformat() + "Z"
                self._save_metadata()
                return recipe

        raise ValueError(f"Recipe '{recipe_id}' not found")

    def update_last_opened(self, recipe_id: str):
        """Update the last_opened timestamp for a recipe."""
        for recipe in self._metadata["recipes"]:
            if recipe["id"] == recipe_id:
                recipe["last_opened"] = datetime.utcnow().isoformat() + "Z"
                self._save_metadata()
                return
        print(f"[WikiManager] Warning: recipe '{recipe_id}' not found for update_last_opened")

    # =========================================================================
    # Recipe Bag Management
    # =========================================================================

    def add_bag_to_recipe(
        self, recipe_id: str, bag_id: str, access: str, priority: int
    ) -> dict:
        """Add a bag to a recipe."""
        recipe = self.get_recipe(recipe_id)
        if not recipe:
            raise ValueError(f"Recipe '{recipe_id}' not found")

        # Check bag exists
        if not self.get_bag(bag_id):
            raise ValueError(f"Bag '{bag_id}' not found")

        # Check not already in recipe
        for bag_ref in recipe.get("bags", []):
            if bag_ref["bag_id"] == bag_id:
                raise ValueError(f"Bag '{bag_id}' already in recipe")

        bag_ref = {
            "bag_id": bag_id,
            "access": access,
            "priority": priority,
        }

        # Auto-pin version for template bags
        if access == "template":
            bag_meta = self.get_bag(bag_id)
            if bag_meta and bag_meta.get("is_template"):
                bag_ref["pinned_version"] = bag_meta.get("content_version", 1)

        recipe.setdefault("bags", []).append(bag_ref)

        self._save_metadata()
        return recipe

    def remove_bag_from_recipe(self, recipe_id: str, bag_id: str) -> dict:
        """Remove a bag from a recipe."""
        recipe = self.get_recipe(recipe_id)
        if not recipe:
            raise ValueError(f"Recipe '{recipe_id}' not found")

        recipe["bags"] = [
            b for b in recipe.get("bags", []) if b["bag_id"] != bag_id
        ]
        self._save_metadata()
        return recipe

    def reorder_recipe_bags(self, recipe_id: str, bag_ids_in_order: list[str]) -> dict:
        """Reorder bags in a recipe by setting priorities.

        Args:
            recipe_id: Recipe identifier
            bag_ids_in_order: List of bag IDs in desired priority order
                              (first = lowest priority, last = highest)
        """
        recipe = self.get_recipe(recipe_id)
        if not recipe:
            raise ValueError(f"Recipe '{recipe_id}' not found")

        bag_map = {b["bag_id"]: b for b in recipe.get("bags", [])}

        new_bags = []
        for i, bag_id in enumerate(bag_ids_in_order):
            if bag_id in bag_map:
                bag_ref = bag_map[bag_id]
                bag_ref["priority"] = i
                new_bags.append(bag_ref)

        recipe["bags"] = new_bags
        self._save_metadata()
        return recipe

    def set_bag_access(self, recipe_id: str, bag_id: str, access: str) -> dict:
        """Change the access mode of a bag within a recipe."""
        recipe = self.get_recipe(recipe_id)
        if not recipe:
            raise ValueError(f"Recipe '{recipe_id}' not found")

        for bag_ref in recipe.get("bags", []):
            if bag_ref["bag_id"] == bag_id:
                bag_ref["access"] = access
                self._save_metadata()
                return recipe

        raise ValueError(f"Bag '{bag_id}' not found in recipe '{recipe_id}'")

    def update_bag_pinned_version(self, recipe_id: str, bag_id: str, version: int) -> dict:
        """Update the pinned version of a template bag in a recipe.

        Args:
            recipe_id: Recipe identifier
            bag_id: Template bag identifier
            version: New pinned version number

        Returns:
            Updated recipe dict
        """
        recipe = self.get_recipe(recipe_id)
        if not recipe:
            raise ValueError(f"Recipe '{recipe_id}' not found")

        for bag_ref in recipe.get("bags", []):
            if bag_ref["bag_id"] == bag_id:
                bag_ref["pinned_version"] = version
                self._save_metadata()
                return recipe

        raise ValueError(f"Bag '{bag_id}' not found in recipe '{recipe_id}'")

    def get_recipe_template_status(self, recipe_id: str) -> list[dict]:
        """Get version status for all template bags in a recipe.

        Returns:
            List of dicts: [{bag_id, bag_name, pinned_version, available_version, has_update}]
        """
        recipe = self.get_recipe(recipe_id)
        if not recipe:
            raise ValueError(f"Recipe '{recipe_id}' not found")

        result = []
        for bag_ref in recipe.get("bags", []):
            if bag_ref.get("access") != "template":
                continue
            bag_meta = self.get_bag(bag_ref["bag_id"])
            if not bag_meta:
                continue
            pinned = bag_ref.get("pinned_version", 1)
            available = bag_meta.get("content_version", 1)
            result.append({
                "bag_id": bag_ref["bag_id"],
                "bag_name": bag_meta.get("name", "Unknown"),
                "pinned_version": pinned,
                "available_version": available,
                "has_update": available > pinned,
            })
        return result

    # =========================================================================
    # Base HTML Template
    # =========================================================================

    def get_base_html(self) -> str:
        """Read the base TiddlyWiki HTML template."""
        base_template = self._get_base_template()
        with open(str(base_template), "r", encoding="utf-8") as f:
            return f.read()

    def _get_base_template(self) -> Path:
        """Find the base HTML template file."""
        # Search directories in priority order
        search_dirs = [
            self._app_dir / "assets",
            self._data_dir,
            self._templates_dir,
        ]
        for search_dir in search_dirs:
            if search_dir.exists():
                for f in search_dir.iterdir():
                    if f.name.startswith("base-") and f.name.endswith(".html"):
                        return f

        # Fallback: any .html in templates directory
        if self._templates_dir.exists():
            for f in self._templates_dir.iterdir():
                if f.name.endswith(".html"):
                    return f

        raise FileNotFoundError("No base TiddlyWiki template found")

    # =========================================================================
    # S3 Registry Sync
    # =========================================================================

    def sync_registry_to_s3(self, s3_manager, recipe_ids: list[str] = None) -> dict:
        """Upload local registry to S3.

        Args:
            s3_manager: S3SyncManager instance
            recipe_ids: Optional list of recipe IDs to include.
                        If None, includes all S3-enabled recipes.

        Local-only recipes are always excluded from registry sync.
        """
        # Build registry data, excluding local_only recipes
        recipes_to_sync = []
        if recipe_ids:
            recipes_to_sync = [
                r for r in self._metadata["recipes"]
                if r["id"] in recipe_ids and not r.get("local_only", False)
            ]
        else:
            recipes_to_sync = [
                r for r in self._metadata["recipes"]
                if not r.get("local_only", False)
            ]

        # Only include bags that are referenced by synced recipes
        synced_bag_ids = set()
        for recipe in recipes_to_sync:
            for bag_ref in recipe.get("bags", []):
                synced_bag_ids.add(bag_ref["bag_id"])

        bags_to_sync = [b for b in self._metadata["bags"] if b["id"] in synced_bag_ids]

        registry = {
            "recipes": recipes_to_sync,
            "bags": bags_to_sync,
            "updated_at": datetime.utcnow().isoformat() + "Z",
        }

        # Merge with remote to avoid losing other devices' data
        try:
            remote = s3_manager.get_registry()
            if remote and remote.get("registry"):
                remote_data = remote["registry"]
                local_recipe_ids = {r["id"] for r in recipes_to_sync}
                local_bag_ids = {b["id"] for b in bags_to_sync}

                # Add remote-only recipes
                for remote_recipe in remote_data.get("recipes", []):
                    if remote_recipe["id"] not in local_recipe_ids:
                        registry["recipes"].append(remote_recipe)

                # Add remote-only bags
                for remote_bag in remote_data.get("bags", []):
                    if remote_bag["id"] not in local_bag_ids:
                        registry["bags"].append(remote_bag)
        except Exception as e:
            print(f"[WikiManager] Warning: could not merge with remote registry: {e}")

        etag = s3_manager.put_registry(registry)

        # Upload individual recipe and bag definitions for synced items
        for recipe in recipes_to_sync:
            try:
                s3_manager.upload_recipe(recipe["id"], recipe)
            except Exception as e:
                print(f"[WikiManager] Warning: failed to upload recipe '{recipe['id']}': {e}")

        for bag in bags_to_sync:
            try:
                s3_manager.upload_bag_metadata(bag["id"], bag)
            except Exception as e:
                print(f"[WikiManager] Warning: failed to upload bag metadata '{bag['id']}': {e}")

        return {
            "success": True,
            "recipes_synced": len(recipes_to_sync),
            "etag": etag,
        }

    def sync_registry_from_s3(self, s3_manager) -> dict:
        """Download registry from S3 and merge with local.

        Local recipes/bags take precedence. New remote entries are added.
        Remote recipes are never marked local_only (that's a local-only decision).
        """
        result = {
            "added_recipes": 0,
            "added_bags": 0,
            "unchanged": 0,
        }

        remote = s3_manager.get_registry()
        if not remote or not remote.get("registry"):
            return result

        remote_data = remote["registry"]

        # Merge bags
        local_bag_ids = {b["id"] for b in self._metadata["bags"]}
        for remote_bag in remote_data.get("bags", []):
            if remote_bag["id"] not in local_bag_ids:
                self._metadata["bags"].append(remote_bag)
                result["added_bags"] += 1

        # Merge recipes
        local_recipe_ids = {r["id"] for r in self._metadata["recipes"]}
        for remote_recipe in remote_data.get("recipes", []):
            if remote_recipe["id"] not in local_recipe_ids:
                self._metadata["recipes"].append(remote_recipe)
                result["added_recipes"] += 1
            else:
                result["unchanged"] += 1

        if result["added_recipes"] > 0 or result["added_bags"] > 0:
            self._save_metadata()

        return result

    def create_recipe_from_s3(self, recipe_id: str, s3_manager) -> dict:
        """Download a recipe definition and its HTML from S3.

        Used when discovering a new recipe during registry sync.
        """
        # Download recipe definition
        recipe_data = s3_manager.download_recipe(recipe_id)
        if not recipe_data:
            raise ValueError(f"Recipe '{recipe_id}' not found on S3")

        # Check if recipe already exists locally
        if not self.get_recipe(recipe_id):
            self._metadata["recipes"].append(recipe_data)

        # Ensure all referenced bags exist in local metadata
        for bag_ref in recipe_data.get("bags", []):
            bag_id = bag_ref["bag_id"]
            if not self.get_bag(bag_id):
                # Try to download bag metadata
                bag_meta = s3_manager.download_bag_metadata(bag_id)
                if bag_meta:
                    self._metadata["bags"].append(bag_meta)
                else:
                    # Create minimal bag entry
                    self._metadata["bags"].append({
                        "id": bag_id,
                        "name": f"Bag {bag_id[:8]}",
                        "description": "Downloaded from S3",
                        "created_at": datetime.utcnow().isoformat() + "Z",
                    })

        self._save_metadata()

        # Download and cache HTML if available
        from .tiddler_store import TiddlerStore

        store = TiddlerStore(recipe_id, self._wikis_dir)
        html_result = s3_manager.download_recipe_html(recipe_id)
        if html_result:
            store.update_html_cache(html_result["html_content"], "s3_downloaded")

        store.close()
        return recipe_data
