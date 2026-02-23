"""Bag and Recipe management for TiddlyWeb-style tiddler sharing.

Bags are named collections of uniquely-titled tiddlers — the unit of storage on S3.
Recipes are ordered lists of bags that define what a wiki contains.
Cascade resolution: higher-priority bag wins when the same title exists in multiple bags.

Hard rule: Only the highest-priority bag in a recipe is writable. All others are readonly.
"""

import json
import uuid
from datetime import datetime
from pathlib import Path
from typing import Optional


class BagRecipeManager:
    """Manages bags, recipes, and cascade resolution.

    Metadata is stored in the same registry file as wikis (registry.json on S3,
    wikis.json locally extended with bags/recipes sections).
    """

    def __init__(self, metadata_file: Path):
        """Initialize BagRecipeManager.

        Args:
            metadata_file: Path to the metadata JSON file (e.g., app/data/wikis.json)
        """
        self._metadata_file = Path(metadata_file)
        self._ensure_sections()

    def _load_metadata(self) -> dict:
        """Load the full metadata file."""
        try:
            with open(self._metadata_file, "r", encoding="utf-8") as f:
                return json.load(f)
        except (FileNotFoundError, json.JSONDecodeError):
            return {"wikis": [], "bags": [], "recipes": [], "settings": {}}

    def _save_metadata(self, data: dict):
        """Save the full metadata file."""
        with open(self._metadata_file, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)

    def _ensure_sections(self):
        """Ensure bags and recipes sections exist in the metadata file."""
        data = self._load_metadata()
        changed = False
        if "bags" not in data:
            data["bags"] = []
            changed = True
        if "recipes" not in data:
            data["recipes"] = []
            changed = True
        if changed:
            self._save_metadata(data)

    # =========================================================================
    # Bag CRUD
    # =========================================================================

    def create_bag(self, name: str, description: str = "") -> dict:
        """Create a new bag.

        Args:
            name: Bag name
            description: Optional description

        Returns:
            dict: Bag metadata
        """
        bag_id = str(uuid.uuid4())
        now = datetime.utcnow().isoformat() + "Z"

        bag = {
            "id": bag_id,
            "name": name.strip(),
            "description": description.strip(),
            "created_at": now,
            "updated_at": now,
        }

        data = self._load_metadata()
        data["bags"].append(bag)
        self._save_metadata(data)

        print(f"[BagRecipeManager] Created bag: {bag_id} ({name})")
        return bag

    def get_bag(self, bag_id: str) -> dict:
        """Get bag metadata by ID.

        Args:
            bag_id: UUID of the bag

        Returns:
            dict: Bag metadata

        Raises:
            ValueError: If bag not found
        """
        data = self._load_metadata()
        for bag in data["bags"]:
            if bag["id"] == bag_id:
                return bag
        raise ValueError(f"Bag not found: {bag_id}")

    def update_bag(
        self, bag_id: str, name: str = None, description: str = None
    ) -> dict:
        """Update bag metadata.

        Args:
            bag_id: UUID of the bag
            name: New name (optional)
            description: New description (optional)

        Returns:
            dict: Updated bag metadata

        Raises:
            ValueError: If bag not found
        """
        data = self._load_metadata()
        for bag in data["bags"]:
            if bag["id"] == bag_id:
                if name is not None:
                    bag["name"] = name.strip()
                if description is not None:
                    bag["description"] = description.strip()
                bag["updated_at"] = datetime.utcnow().isoformat() + "Z"
                self._save_metadata(data)
                return bag
        raise ValueError(f"Bag not found: {bag_id}")

    def delete_bag(self, bag_id: str) -> bool:
        """Delete a bag.

        Rejects deletion if the bag is used in any recipe.

        Args:
            bag_id: UUID of the bag

        Returns:
            bool: True if deleted

        Raises:
            ValueError: If bag not found or bag is in use
        """
        data = self._load_metadata()

        # Check if bag is in any recipe
        for recipe in data["recipes"]:
            for entry in recipe.get("bags", []):
                if entry["bag_id"] == bag_id:
                    raise ValueError(
                        f"Cannot delete bag '{bag_id}': used in recipe '{recipe['name']}'"
                    )

        # Find and remove the bag
        for i, bag in enumerate(data["bags"]):
            if bag["id"] == bag_id:
                data["bags"].pop(i)
                self._save_metadata(data)
                print(f"[BagRecipeManager] Deleted bag: {bag_id}")
                return True

        raise ValueError(f"Bag not found: {bag_id}")

    def list_bags(self) -> list:
        """List all bags.

        Returns:
            list: List of bag metadata dicts
        """
        data = self._load_metadata()
        return data.get("bags", [])

    # =========================================================================
    # Recipe CRUD
    # =========================================================================

    def create_recipe(
        self, name: str, description: str = "", bag_entries: list = None
    ) -> dict:
        """Create a new recipe.

        Args:
            name: Recipe name
            description: Optional description
            bag_entries: Optional list of {"bag_id": str, "priority": int} dicts.
                         The highest-priority bag becomes the writable bag.

        Returns:
            dict: Recipe metadata
        """
        recipe_id = str(uuid.uuid4())
        now = datetime.utcnow().isoformat() + "Z"

        if bag_entries is None:
            bag_entries = []

        # Validate bag_ids exist
        data = self._load_metadata()
        bag_ids = {b["id"] for b in data["bags"]}
        for entry in bag_entries:
            if entry["bag_id"] not in bag_ids:
                raise ValueError(f"Bag not found: {entry['bag_id']}")

        # Validate no duplicate priorities
        priorities = [e["priority"] for e in bag_entries]
        if len(priorities) != len(set(priorities)):
            raise ValueError("Duplicate priorities in recipe bag entries")

        recipe = {
            "id": recipe_id,
            "name": name.strip(),
            "description": description.strip(),
            "bags": bag_entries,
            "created_at": now,
            "updated_at": now,
        }

        data["recipes"].append(recipe)
        self._save_metadata(data)

        print(f"[BagRecipeManager] Created recipe: {recipe_id} ({name})")
        return recipe

    def get_recipe(self, recipe_id: str) -> dict:
        """Get recipe metadata by ID.

        Args:
            recipe_id: UUID of the recipe

        Returns:
            dict: Recipe metadata

        Raises:
            ValueError: If recipe not found
        """
        data = self._load_metadata()
        for recipe in data["recipes"]:
            if recipe["id"] == recipe_id:
                return recipe
        raise ValueError(f"Recipe not found: {recipe_id}")

    def update_recipe(
        self, recipe_id: str, name: str = None, description: str = None
    ) -> dict:
        """Update recipe metadata (name/description only).

        Args:
            recipe_id: UUID of the recipe
            name: New name (optional)
            description: New description (optional)

        Returns:
            dict: Updated recipe metadata

        Raises:
            ValueError: If recipe not found
        """
        data = self._load_metadata()
        for recipe in data["recipes"]:
            if recipe["id"] == recipe_id:
                if name is not None:
                    recipe["name"] = name.strip()
                if description is not None:
                    recipe["description"] = description.strip()
                recipe["updated_at"] = datetime.utcnow().isoformat() + "Z"
                self._save_metadata(data)
                return recipe
        raise ValueError(f"Recipe not found: {recipe_id}")

    def delete_recipe(self, recipe_id: str) -> bool:
        """Delete a recipe.

        Rejects deletion if the recipe is used by any wiki.

        Args:
            recipe_id: UUID of the recipe

        Returns:
            bool: True if deleted

        Raises:
            ValueError: If recipe not found or recipe is in use
        """
        data = self._load_metadata()

        # Check if recipe is used by any wiki
        for wiki in data.get("wikis", []):
            if wiki.get("recipe_id") == recipe_id:
                raise ValueError(
                    f"Cannot delete recipe '{recipe_id}': used by wiki '{wiki['name']}'"
                )

        for i, recipe in enumerate(data["recipes"]):
            if recipe["id"] == recipe_id:
                data["recipes"].pop(i)
                self._save_metadata(data)
                print(f"[BagRecipeManager] Deleted recipe: {recipe_id}")
                return True

        raise ValueError(f"Recipe not found: {recipe_id}")

    def list_recipes(self) -> list:
        """List all recipes.

        Returns:
            list: List of recipe metadata dicts
        """
        data = self._load_metadata()
        return data.get("recipes", [])

    def add_bag_to_recipe(
        self, recipe_id: str, bag_id: str, priority: int
    ) -> dict:
        """Add a bag to a recipe at a given priority.

        Args:
            recipe_id: UUID of the recipe
            bag_id: UUID of the bag to add
            priority: Priority level (higher = higher priority, wins cascade)

        Returns:
            dict: Updated recipe metadata

        Raises:
            ValueError: If recipe/bag not found, bag already in recipe, or priority conflict
        """
        data = self._load_metadata()

        # Validate bag exists
        bag_ids = {b["id"] for b in data["bags"]}
        if bag_id not in bag_ids:
            raise ValueError(f"Bag not found: {bag_id}")

        for recipe in data["recipes"]:
            if recipe["id"] == recipe_id:
                # Check bag not already in recipe
                for entry in recipe["bags"]:
                    if entry["bag_id"] == bag_id:
                        raise ValueError(
                            f"Bag '{bag_id}' already in recipe '{recipe_id}'"
                        )
                    if entry["priority"] == priority:
                        raise ValueError(
                            f"Priority {priority} already used in recipe '{recipe_id}'"
                        )

                recipe["bags"].append({"bag_id": bag_id, "priority": priority})
                recipe["updated_at"] = datetime.utcnow().isoformat() + "Z"
                self._save_metadata(data)
                print(
                    f"[BagRecipeManager] Added bag {bag_id} to recipe {recipe_id} at priority {priority}"
                )
                return recipe

        raise ValueError(f"Recipe not found: {recipe_id}")

    def remove_bag_from_recipe(self, recipe_id: str, bag_id: str) -> dict:
        """Remove a bag from a recipe.

        Args:
            recipe_id: UUID of the recipe
            bag_id: UUID of the bag to remove

        Returns:
            dict: Updated recipe metadata

        Raises:
            ValueError: If recipe not found or bag not in recipe
        """
        data = self._load_metadata()

        for recipe in data["recipes"]:
            if recipe["id"] == recipe_id:
                original_len = len(recipe["bags"])
                recipe["bags"] = [
                    e for e in recipe["bags"] if e["bag_id"] != bag_id
                ]
                if len(recipe["bags"]) == original_len:
                    raise ValueError(
                        f"Bag '{bag_id}' not found in recipe '{recipe_id}'"
                    )
                recipe["updated_at"] = datetime.utcnow().isoformat() + "Z"
                self._save_metadata(data)
                print(
                    f"[BagRecipeManager] Removed bag {bag_id} from recipe {recipe_id}"
                )
                return recipe

        raise ValueError(f"Recipe not found: {recipe_id}")

    # =========================================================================
    # Cascade Resolution
    # =========================================================================

    def get_writable_bag(self, recipe_id: str) -> str:
        """Get the writable bag for a recipe (highest-priority bag).

        Args:
            recipe_id: UUID of the recipe

        Returns:
            str: bag_id of the writable bag

        Raises:
            ValueError: If recipe not found or has no bags
        """
        recipe = self.get_recipe(recipe_id)
        if not recipe["bags"]:
            raise ValueError(f"Recipe '{recipe_id}' has no bags")

        sorted_bags = sorted(recipe["bags"], key=lambda e: e["priority"])
        return sorted_bags[-1]["bag_id"]

    def get_readonly_bags(self, recipe_id: str) -> list:
        """Get all readonly bags for a recipe (all except highest-priority).

        Args:
            recipe_id: UUID of the recipe

        Returns:
            list: List of bag_id strings
        """
        recipe = self.get_recipe(recipe_id)
        if len(recipe["bags"]) <= 1:
            return []

        sorted_bags = sorted(recipe["bags"], key=lambda e: e["priority"])
        return [e["bag_id"] for e in sorted_bags[:-1]]

    def is_writable_bag(self, recipe_id: str, bag_id: str) -> bool:
        """Check if a bag is the writable bag in a recipe.

        Args:
            recipe_id: UUID of the recipe
            bag_id: UUID of the bag

        Returns:
            bool: True if this is the highest-priority (writable) bag
        """
        try:
            return self.get_writable_bag(recipe_id) == bag_id
        except ValueError:
            return False

    def get_recipe_bags_ordered(self, recipe_id: str) -> list:
        """Get bags in a recipe ordered by priority (ascending).

        Args:
            recipe_id: UUID of the recipe

        Returns:
            list: List of {"bag_id": str, "priority": int} dicts,
                  sorted by priority ascending (lowest first, highest last)
        """
        recipe = self.get_recipe(recipe_id)
        return sorted(recipe["bags"], key=lambda e: e["priority"])

    def resolve_cascade(
        self, recipe_id: str, bag_contents: dict
    ) -> list:
        """Compute the cascade for a recipe given bag contents.

        Iterates bags from lowest to highest priority. For each bag,
        each tiddler either enters the result set or overwrites a
        lower-priority version with the same title.

        Args:
            recipe_id: UUID of the recipe
            bag_contents: {bag_id: {title: tiddler_json_str, ...}, ...}

        Returns:
            list of (bag_id, title, tiddler_json) tuples — the winning tiddlers
        """
        ordered_bags = self.get_recipe_bags_ordered(recipe_id)

        # title -> (bag_id, tiddler_json)
        winners = {}

        for entry in ordered_bags:
            bag_id = entry["bag_id"]
            tiddlers = bag_contents.get(bag_id, {})
            for title, tiddler_json in tiddlers.items():
                winners[title] = (bag_id, tiddler_json)

        return [
            (bag_id, title, tiddler_json)
            for title, (bag_id, tiddler_json) in winners.items()
        ]

    def resolve_cascade_for_title(
        self, recipe_id: str, title: str, bag_contents: dict
    ) -> Optional[tuple]:
        """Resolve cascade for a single title.

        Args:
            recipe_id: UUID of the recipe
            title: Tiddler title to resolve
            bag_contents: {bag_id: {title: tiddler_json_str, ...}, ...}

        Returns:
            (bag_id, tiddler_json) of the winning version, or None if title
            doesn't exist in any bag
        """
        ordered_bags = self.get_recipe_bags_ordered(recipe_id)

        winner = None
        for entry in ordered_bags:
            bag_id = entry["bag_id"]
            tiddlers = bag_contents.get(bag_id, {})
            if title in tiddlers:
                winner = (bag_id, tiddlers[title])

        return winner

    def get_recipe_bag_details(self, recipe_id: str) -> list:
        """Get detailed info about bags in a recipe.

        Returns bag metadata with priority and writable flag.

        Args:
            recipe_id: UUID of the recipe

        Returns:
            list of dicts: [{"bag_id", "name", "description", "priority", "writable"}, ...]
        """
        recipe = self.get_recipe(recipe_id)
        data = self._load_metadata()
        bags_by_id = {b["id"]: b for b in data["bags"]}

        writable_bag_id = self.get_writable_bag(recipe_id) if recipe["bags"] else None

        result = []
        for entry in sorted(recipe["bags"], key=lambda e: e["priority"]):
            bag = bags_by_id.get(entry["bag_id"])
            if bag:
                result.append({
                    "bag_id": bag["id"],
                    "name": bag["name"],
                    "description": bag.get("description", ""),
                    "priority": entry["priority"],
                    "writable": bag["id"] == writable_bag_id,
                })

        return result
