"""Multi-wiki TiddlyWiki Manager Application — Bags & Recipes Architecture."""

__version__ = "3.0.0"

import multiprocessing
import webview
import os
import sys
from pathlib import Path
from typing import Dict, Optional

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
from api.wiki_window_api import WikiWindowAPI
from api.wiki_process import run_wiki_in_process

###
framework_path = os.path.join(
    sys._MEIPASS if hasattr(sys, "_MEIPASS") else ".", "Frameworks"
)
os.environ["DYLD_LIBRARY_PATH"] = f"{framework_path}:/opt/homebrew/opt/sqlite3/lib"
###


class MultiWikiApp:
    """Main application class — manages bags, recipes, and windows."""

    def __init__(self):
        base_path = Path(__file__).parent
        self._base_path_str = str(base_path)
        self._app_path_str = str(base_path / "app")

        # Initialize managers
        self.wiki_manager = WikiManager(self._base_path_str)

        # Read base TiddlyWiki HTML template
        self._base_html = self.wiki_manager.get_base_html()

        # Wikis directory for temp files (relative asset paths resolve correctly)
        self._wikis_dir = str((base_path / "app" / "data" / "wikis").resolve())

        self.window_manager = WindowManager(
            base_html=self._base_html,
            wikis_dir=self._wikis_dir,
        )

        # Mobile wiki state
        self._current_recipe_id = None
        self._mobile_wiki_api: Optional[WikiWindowAPI] = None

        # Child wiki processes (desktop only)
        self._wiki_processes: Dict[str, multiprocessing.Process] = {}

        # S3
        self._credential_manager = CredentialManager(
            Path(self._base_path_str) / "app" / "data" / "s3_config.db"
        )
        self._s3_manager: Optional[S3SyncManager] = None
        self._s3_unlocked = False
        self._s3_creds: Optional[dict] = None

        self._init_s3_from_env()

    def _init_s3_from_env(self):
        """Initialize S3 from environment variables."""
        bucket = os.environ.get("S3_BUCKET")
        region = os.environ.get("S3_REGION", "us-east-1")
        access_key = os.environ.get("AWS_ACCESS_KEY_ID")
        secret_key = os.environ.get("AWS_SECRET_ACCESS_KEY")
        master_password = os.environ.get("S3_MASTER_PASSWORD")

        if bucket and access_key and secret_key:
            print(f"[API] Auto-configuring S3 from env: bucket={bucket}, region={region}")
            try:
                if master_password:
                    self._credential_manager.store_credentials(
                        access_key, secret_key, bucket, region, master_password,
                    )

                self._s3_manager = S3SyncManager(
                    access_key=access_key,
                    secret_key=secret_key,
                    bucket=bucket,
                    region=region,
                )

                self._s3_unlocked = True
                self._s3_creds = {
                    "access_key": access_key,
                    "secret_key": secret_key,
                    "bucket": bucket,
                    "region": region,
                }
                print(f"[API] S3 auto-configured from .env")
            except Exception as e:
                print(f"[API] Failed to auto-configure S3: {e}")

    # =========================================================================
    # Bag Management API
    # =========================================================================

    def create_bag(self, name: str, description: str = "") -> dict:
        try:
            bag = self.wiki_manager.create_bag(name, description)
            print(f"[API] Created bag: {bag['name']} ({bag['id']})")

            # Sync bag metadata to S3
            if self._s3_unlocked and self._s3_manager:
                try:
                    self._s3_manager.upload_bag_metadata(bag["id"], bag)
                except Exception as e:
                    print(f"[API] S3 bag metadata upload failed (non-fatal): {e}")

            return bag
        except Exception as e:
            print(f"[API] Error creating bag: {e}")
            raise

    def list_bags(self) -> list:
        try:
            return self.wiki_manager.list_bags()
        except Exception as e:
            print(f"[API] Error listing bags: {e}")
            raise

    def delete_bag(self, bag_id: str) -> bool:
        try:
            result = self.wiki_manager.delete_bag(bag_id)

            # Delete from S3
            if self._s3_unlocked and self._s3_manager:
                try:
                    self._s3_manager.delete_bag(bag_id)
                except Exception as e:
                    print(f"[API] S3 bag delete failed (non-fatal): {e}")

            return result
        except Exception as e:
            print(f"[API] Error deleting bag: {e}")
            raise

    def update_bag(self, bag_id: str, name: str = None, description: str = None) -> dict:
        try:
            result = self.wiki_manager.update_bag(bag_id, name, description)

            if self._s3_unlocked and self._s3_manager:
                try:
                    self._s3_manager.upload_bag_metadata(bag_id, result)
                except Exception:
                    pass

            return result
        except Exception as e:
            print(f"[API] Error updating bag: {e}")
            raise

    # =========================================================================
    # Template Bag API
    # =========================================================================

    def create_template_bag(self, name: str, description: str = "") -> dict:
        try:
            bag = self.wiki_manager.create_template_bag(name, description)
            print(f"[API] Created template bag: {bag['name']} ({bag['id']}) v{bag['content_version']}")

            if self._s3_unlocked and self._s3_manager:
                try:
                    self._s3_manager.upload_bag_metadata(bag["id"], bag)
                except Exception as e:
                    print(f"[API] S3 template bag metadata upload failed (non-fatal): {e}")

            return bag
        except Exception as e:
            print(f"[API] Error creating template bag: {e}")
            raise

    def release_template_version(self, bag_id: str) -> dict:
        """Increment version and upload updated metadata to S3."""
        try:
            bag = self.wiki_manager.release_template_version(bag_id)

            if self._s3_unlocked and self._s3_manager:
                try:
                    self._s3_manager.upload_bag_metadata(bag_id, bag)
                    print(f"[API] Uploaded template bag metadata v{bag['content_version']} to S3")
                except Exception as e:
                    print(f"[API] S3 metadata upload failed (non-fatal): {e}")

            return bag
        except Exception as e:
            print(f"[API] Error releasing template version: {e}")
            raise

    def check_template_updates(self, recipe_id: str) -> list:
        """Check if any template bags in a recipe have newer versions available.

        For each template bag, compares the S3 metadata content_version against
        the recipe's pinned_version. If S3 not available, falls back to local metadata.
        """
        try:
            recipe = self.wiki_manager.get_recipe(recipe_id)
            if not recipe:
                return []

            result = []
            for bag_ref in recipe.get("bags", []):
                if bag_ref.get("access") != "template":
                    continue

                bag_id = bag_ref["bag_id"]
                pinned = bag_ref.get("pinned_version", 1)

                # Try S3 first for most up-to-date version
                available = pinned
                if self._s3_unlocked and self._s3_manager:
                    try:
                        remote_meta = self._s3_manager.download_bag_metadata(bag_id)
                        if remote_meta:
                            available = remote_meta.get("content_version", 1)
                    except Exception:
                        pass

                # Fallback to local metadata
                if available == pinned:
                    bag_meta = self.wiki_manager.get_bag(bag_id)
                    if bag_meta:
                        available = bag_meta.get("content_version", 1)

                result.append({
                    "bag_id": bag_id,
                    "bag_name": self.wiki_manager.get_bag(bag_id).get("name", "Unknown") if self.wiki_manager.get_bag(bag_id) else "Unknown",
                    "pinned_version": pinned,
                    "available_version": available,
                    "has_update": available > pinned,
                })

            return result
        except Exception as e:
            print(f"[API] Error checking template updates: {e}")
            return []

    def update_pinned_version(self, recipe_id: str, bag_id: str, version: int = None) -> dict:
        """Update the pinned version of a template bag in a recipe.

        If version is None, pins to the latest available version.
        """
        try:
            if version is None:
                # Get latest version from S3 or local
                if self._s3_unlocked and self._s3_manager:
                    try:
                        remote_meta = self._s3_manager.download_bag_metadata(bag_id)
                        if remote_meta:
                            version = remote_meta.get("content_version", 1)
                    except Exception:
                        pass
                if version is None:
                    bag_meta = self.wiki_manager.get_bag(bag_id)
                    version = bag_meta.get("content_version", 1) if bag_meta else 1

            recipe = self.wiki_manager.update_bag_pinned_version(recipe_id, bag_id, version)

            # Sync updated recipe to S3
            if self._s3_unlocked and self._s3_manager:
                try:
                    self._s3_manager.upload_recipe(recipe_id, recipe)
                except Exception:
                    pass

            print(f"[API] Updated pinned version: bag {bag_id} → v{version} in recipe {recipe_id}")
            return {"success": True, "pinned_version": version}
        except Exception as e:
            print(f"[API] Error updating pinned version: {e}")
            raise

    # =========================================================================
    # Recipe Management API
    # =========================================================================

    def create_recipe(
        self, name: str, description: str = "", template_bag_ids: list = None,
        local_only: bool = False,
    ) -> dict:
        try:
            recipe = self.wiki_manager.create_recipe(
                name, description, template_bag_ids, local_only=local_only
            )
            print(f"[API] Created recipe: {recipe['name']} ({recipe['id']}) local_only={local_only}")

            # Auto-enable S3 sync for new recipes (skip for local_only)
            if not local_only and self._s3_unlocked and self._s3_manager:
                self._credential_manager.set_recipe_s3_enabled(recipe["id"], True)
                self.sync_registry_push()

            return recipe
        except Exception as e:
            print(f"[API] Error creating recipe: {e}")
            raise

    def list_recipes(self) -> list:
        try:
            return self.wiki_manager.list_recipes()
        except Exception as e:
            print(f"[API] Error listing recipes: {e}")
            raise

    def get_recipe(self, recipe_id: str) -> dict:
        try:
            recipe = self.wiki_manager.get_recipe(recipe_id)
            if not recipe:
                raise ValueError(f"Recipe '{recipe_id}' not found")

            # Enrich with bag details
            enriched_bags = []
            for bag_ref in recipe.get("bags", []):
                bag = self.wiki_manager.get_bag(bag_ref["bag_id"])
                enriched_bags.append({
                    **bag_ref,
                    "bag_name": bag["name"] if bag else "Unknown",
                    "bag_description": bag.get("description", "") if bag else "",
                })
            recipe_copy = dict(recipe)
            recipe_copy["bags"] = enriched_bags
            return recipe_copy
        except Exception as e:
            print(f"[API] Error getting recipe: {e}")
            raise

    def delete_recipe(self, recipe_id: str) -> bool:
        try:
            result = self.wiki_manager.delete_recipe(recipe_id)

            if self._s3_unlocked and self._s3_manager:
                try:
                    self._s3_manager.delete_recipe_data(recipe_id)
                except Exception as e:
                    print(f"[API] S3 recipe delete failed (non-fatal): {e}")

            return result
        except Exception as e:
            print(f"[API] Error deleting recipe: {e}")
            raise

    def update_recipe(
        self, recipe_id: str, name: str = None, description: str = None,
        local_only: bool = None
    ) -> dict:
        try:
            result = self.wiki_manager.update_recipe(recipe_id, name, description, local_only)

            if self._s3_unlocked and self._s3_manager:
                try:
                    self._s3_manager.upload_recipe(recipe_id, result)
                except Exception:
                    pass

                # Transitioning local_only → False: enable S3 and upload bag metadata
                if local_only is False:
                    try:
                        self._credential_manager.set_recipe_s3_enabled(recipe_id, True)
                        print(f"[API] Auto-enabled S3 for recipe {recipe_id} (local_only removed)")
                    except Exception as e:
                        print(f"[API] Warning: could not enable S3 for recipe: {e}")

                    try:
                        recipe_bags = result.get("bags", [])
                        bag_ids = {b["bag_id"] for b in recipe_bags}
                        all_bags = self.wiki_manager.list_bags()
                        for bag in all_bags:
                            if bag["id"] in bag_ids:
                                self._s3_manager.upload_bag_metadata(bag["id"], bag)
                        print(f"[API] Uploaded bag metadata for {len(bag_ids)} bags")
                    except Exception as e:
                        print(f"[API] Warning: could not upload bag metadata: {e}")

            return result
        except Exception as e:
            print(f"[API] Error updating recipe: {e}")
            raise

    def update_recipe_bags(self, recipe_id: str, bags: list) -> dict:
        """Update the bag composition of a recipe.

        Args:
            recipe_id: Recipe identifier
            bags: List of dicts with bag_id, access, priority
        """
        try:
            recipe = self.wiki_manager.get_recipe(recipe_id)
            if not recipe:
                raise ValueError(f"Recipe '{recipe_id}' not found")

            # Replace the bags list
            recipe["bags"] = bags
            self.wiki_manager._save_metadata()

            if self._s3_unlocked and self._s3_manager:
                try:
                    self._s3_manager.upload_recipe(recipe_id, recipe)
                except Exception:
                    pass

            return recipe
        except Exception as e:
            print(f"[API] Error updating recipe bags: {e}")
            raise

    def open_recipe(self, recipe_id: str) -> dict:
        """Open a recipe in a new window (desktop) or navigate to it (mobile)."""
        try:
            print(f"[API] open_recipe called: recipe_id='{recipe_id}'")
            recipe = self.wiki_manager.get_recipe(recipe_id)
            if not recipe:
                raise ValueError(f"Recipe '{recipe_id}' not found")

            self.wiki_manager.update_last_opened(recipe_id)

            # Get baked wiki HTML
            wiki_html = self._get_or_bake_recipe_html(recipe_id)

            # Detect platform
            is_android_env = (
                os.environ.get("ANDROID_ARGUMENT") is not None
                or os.environ.get("ANDROID_PRIVATE") is not None
                or os.environ.get("ANDROID_ROOT") is not None
            )
            is_mobile = is_android_env

            wikis_dir = str(self.wiki_manager._wikis_dir)

            if is_mobile:
                self._current_recipe_id = recipe_id

                self._mobile_wiki_api = WikiWindowAPI(
                    recipe_id,
                    wikis_dir,
                    self.wiki_manager,
                    self.window_manager,
                    s3_manager=self._s3_manager if self._s3_unlocked else None,
                    credential_manager=self._credential_manager,

                )

                self.window_manager.load_wiki_html_in_window(
                    self.window_manager.main_window,
                    wiki_html,
                    js_api=self._mobile_wiki_api,
                )

                return {
                    "status": "success",
                    "recipe_id": recipe_id,
                    "recipe_name": recipe["name"],
                    "is_mobile": True,
                    "navigated": True,
                }
            else:
                # Check if already open in a child process
                if recipe_id in self._wiki_processes:
                    proc = self._wiki_processes[recipe_id]
                    if proc.is_alive():
                        return {
                            "status": "already_open",
                            "message": f"'{recipe['name']}' is already open",
                        }
                    else:
                        proc.join(timeout=1)
                        del self._wiki_processes[recipe_id]

                print(f"[API] Desktop: spawning process for recipe '{recipe['name']}'")

                config = {
                    "recipe_id": recipe_id,
                    "wiki_name": recipe["name"],
                    "wiki_dir": wikis_dir,
                    "base_path": self._base_path_str,
                    "base_html": self._base_html,
                    "wiki_html": wiki_html,
                    "s3_credentials": self._s3_creds if self._s3_unlocked else None,
                    "recipe_s3_config": self._credential_manager.get_recipe_s3_config(recipe_id),
                    "is_template_editor": False,
                    "template_bag_id": None,
                    "ephemeral_recipe": None,
                }

                proc = multiprocessing.Process(
                    target=run_wiki_in_process,
                    args=(config,),
                    daemon=True,
                )
                proc.start()
                self._wiki_processes[recipe_id] = proc

                return {"status": "success", "recipe_id": recipe_id, "is_mobile": False}

        except Exception as e:
            print(f"[API] Error opening recipe: {e}")
            import traceback
            traceback.print_exc()
            raise

    def open_template_bag(self, bag_id: str) -> dict:
        """Open a template bag for editing in an ephemeral single-bag recipe."""
        try:
            bag = self.wiki_manager.get_bag(bag_id)
            if not bag:
                raise ValueError(f"Bag '{bag_id}' not found")
            if not bag.get("is_template"):
                raise ValueError(f"Bag '{bag_id}' is not a template bag")

            # Create ephemeral recipe ID (not saved to recipes.json)
            ephemeral_id = f"_template_{bag_id}"

            # Check if already open in a child process (before expensive baking)
            if ephemeral_id in self._wiki_processes:
                proc = self._wiki_processes[ephemeral_id]
                if proc.is_alive():
                    return {
                        "status": "already_open",
                        "message": f"Template editor for '{bag['name']}' is already open",
                    }
                else:
                    proc.join(timeout=1)
                    del self._wiki_processes[ephemeral_id]

            # Build ephemeral recipe bags — single bag with private access (writable)
            ephemeral_bags = [{
                "bag_id": bag_id,
                "access": "private",
                "priority": 0,
            }]

            # Get baked HTML for the ephemeral recipe
            wikis_dir = str(self.wiki_manager._wikis_dir)
            store = TiddlerStore(ephemeral_id, Path(wikis_dir))
            store.set_recipe(ephemeral_bags)

            try:
                plugin_hash = store.compute_plugin_hash()
                cached_html = store.get_cached_html(plugin_hash)
                if cached_html:
                    wiki_html = cached_html
                else:
                    plugin_tiddlers = self._get_plugin_tiddlers_for_baking(store)
                    if not plugin_tiddlers and not plugin_hash:
                        wiki_html = self._base_html
                    else:
                        wiki_html = self.window_manager.bake_wiki_html(
                            plugin_tiddlers=plugin_tiddlers,
                            tiddler_store=store,
                            plugin_hash=plugin_hash,
                        )
            finally:
                store.close()

            # Build ephemeral recipe dict (not saved to recipes.json)
            ephemeral_recipe = {
                "id": ephemeral_id,
                "name": f"Template: {bag['name']}",
                "bags": ephemeral_bags,
                "local_only": True,
            }

            window_title = f"Template: {bag['name']} (v{bag.get('content_version', 1)})"

            config = {
                "recipe_id": ephemeral_id,
                "wiki_name": window_title,
                "wiki_dir": wikis_dir,
                "base_path": self._base_path_str,
                "base_html": self._base_html,
                "wiki_html": wiki_html,
                "s3_credentials": self._s3_creds if self._s3_unlocked else None,
                "recipe_s3_config": self._credential_manager.get_recipe_s3_config(ephemeral_id),
                "is_template_editor": True,
                "template_bag_id": bag_id,
                "ephemeral_recipe": ephemeral_recipe,
            }

            proc = multiprocessing.Process(
                target=run_wiki_in_process,
                args=(config,),
                daemon=True,
            )
            proc.start()
            self._wiki_processes[ephemeral_id] = proc

            print(f"[API] Opened template bag '{bag['name']}' for editing (child process)")
            return {"status": "success", "bag_id": bag_id, "bag_name": bag["name"]}

        except Exception as e:
            print(f"[API] Error opening template bag: {e}")
            import traceback
            traceback.print_exc()
            raise

    def _get_or_bake_recipe_html(self, recipe_id: str) -> str:
        """Get baked recipe HTML from cache or generate via hidden boot."""
        wikis_dir = self.wiki_manager._wikis_dir
        store = TiddlerStore(recipe_id, wikis_dir)

        # Configure recipe in the store
        recipe = self.wiki_manager.get_recipe(recipe_id)
        if recipe:
            store.set_recipe(recipe.get("bags", []))

        try:
            plugin_hash = store.compute_plugin_hash()
            cached_html = store.get_cached_html(plugin_hash)

            if cached_html:
                print(f"[API] Cache hit for recipe {recipe_id}")
                return cached_html

            print(f"[API] Cache miss for recipe {recipe_id}, baking...")

            plugin_tiddlers = self._get_plugin_tiddlers_for_baking(store)

            if not plugin_tiddlers and not plugin_hash:
                print(f"[API] No plugins, using base HTML directly")
                store.update_html_cache(self._base_html, plugin_hash)
                return self._base_html

            baked_html = self.window_manager.bake_wiki_html(
                plugin_tiddlers=plugin_tiddlers,
                tiddler_store=store,
                plugin_hash=plugin_hash,
            )

            print(f"[API] Baked HTML for recipe {recipe_id} ({len(baked_html)} bytes)")
            return baked_html

        finally:
            store.close()

    def _get_plugin_tiddlers_for_baking(self, store: TiddlerStore) -> list:
        """Get plugin/theme/rawmarkup tiddlers for hidden boot baking."""
        tiddlers = store.get_all_tiddlers_as_list()
        plugin_tiddlers = [
            t for t in tiddlers
            if t.get("plugin-type")
            or "$:/tags/RawMarkup" in (t.get("tags") or "")
            or (t.get("title") or "").startswith("$:/themes/")
        ]
        print(f"[API] Found {len(plugin_tiddlers)} plugin tiddlers for baking")
        return plugin_tiddlers

    # =========================================================================
    # Utility / Platform
    # =========================================================================

    def test_api(self) -> str:
        return "API is working!"

    def get_platform(self) -> str:
        return sys.platform

    def save(self, payload: dict) -> str:
        """Save wiki content (mobile proxy)."""
        if self._mobile_wiki_api:
            return self._mobile_wiki_api.save(payload)
        raise ValueError("No recipe is currently open")

    # =========================================================================
    # Mobile Proxy Methods
    # =========================================================================

    def get_updated_tiddlers(
        self, since_timestamp: str = None, current_tiddlers: list = None
    ) -> dict:
        if self._mobile_wiki_api:
            return self._mobile_wiki_api.get_updated_tiddlers(
                since_timestamp, current_tiddlers
            )
        raise ValueError("No recipe is currently open on mobile")

    def get_tiddler(self, title: str) -> str:
        if self._mobile_wiki_api:
            return self._mobile_wiki_api.get_tiddler(title)
        raise ValueError("No recipe is currently open on mobile")

    def put_tiddler(self, title: str, tiddler_json: str) -> dict:
        if self._mobile_wiki_api:
            return self._mobile_wiki_api.put_tiddler(title, tiddler_json)
        raise ValueError("No recipe is currently open on mobile")

    def delete_tiddler(self, title: str) -> dict:
        if self._mobile_wiki_api:
            return self._mobile_wiki_api.delete_tiddler(title)
        raise ValueError("No recipe is currently open on mobile")

    def get_s3_sync_status(self) -> dict:
        if self._mobile_wiki_api:
            return self._mobile_wiki_api.get_s3_sync_status()
        return {"enabled": False, "message": "No recipe open"}

    def force_sync(self) -> dict:
        if self._mobile_wiki_api:
            return self._mobile_wiki_api.force_sync()
        return {"error": "No recipe open"}

    # =========================================================================
    # S3 Configuration API
    # =========================================================================

    def get_s3_config(self) -> dict:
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
        try:
            result = self._credential_manager.store_credentials(
                access_key, secret_key, bucket, region, master_password,
            )
            self._unlock_s3_internal(master_password)
            return result
        except Exception as e:
            print(f"[API] Error saving S3 config: {e}")
            return {"success": False, "error": str(e)}

    def unlock_s3(self, master_password: str) -> dict:
        try:
            return self._unlock_s3_internal(master_password)
        except Exception as e:
            print(f"[API] Error unlocking S3: {e}")
            return {"success": False, "error": str(e)}

    def _unlock_s3_internal(
        self, master_password: str, sync_registry: bool = True
    ) -> dict:
        if not self._credential_manager.credentials_exist():
            return {"success": False, "error": "S3 not configured"}

        if not self._credential_manager.validate_password(master_password):
            return {"success": False, "error": "Invalid password"}

        creds = self._credential_manager.get_credentials(master_password)

        self._s3_manager = S3SyncManager(
            access_key=creds["access_key"],
            secret_key=creds["secret_key"],
            bucket=creds["bucket"],
            region=creds["region"],
        )

        self._s3_unlocked = True
        self._s3_creds = creds
        print(f"[API] S3 sync unlocked")

        if sync_registry:
            try:
                sync_result = self.sync_registry()
                return {"success": True, "registry_sync": sync_result}
            except Exception as e:
                print(f"[API] Registry sync failed (non-fatal): {e}")
                return {"success": True, "registry_sync_error": str(e)}

        return {"success": True}

    def test_s3_connection(self, master_password: str = None) -> dict:
        try:
            if self._s3_unlocked and self._s3_manager:
                self._s3_manager.test_connection()
                return {"success": True, "message": "Connection successful"}

            if not master_password:
                return {"success": False, "error": "S3 not unlocked"}

            unlock_result = self._unlock_s3_internal(master_password, sync_registry=False)
            if not unlock_result.get("success"):
                return unlock_result

            self._s3_manager.test_connection()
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
        try:
            result = self._credential_manager.delete_credentials()
            self._s3_manager = None
            self._s3_unlocked = False
            return result
        except Exception as e:
            return {"success": False, "error": str(e)}

    def s3_credentials_exist(self) -> bool:
        return self._credential_manager.credentials_exist()

    def get_recipe_s3_config(self, recipe_id: str) -> dict:
        return self._credential_manager.get_recipe_s3_config(recipe_id)

    def set_recipe_s3_enabled(self, recipe_id: str, enabled: bool) -> dict:
        try:
            result = self._credential_manager.set_recipe_s3_enabled(recipe_id, enabled)
            print(f"[API] Set S3 enabled={enabled} for recipe {recipe_id}")
            return result
        except Exception as e:
            return {"success": False, "error": str(e)}

    def get_all_recipes_s3_config(self) -> list:
        recipes = self.wiki_manager.list_recipes()
        result = []
        for recipe in recipes:
            s3_config = self._credential_manager.get_recipe_s3_config(recipe["id"])
            result.append({
                **recipe,
                "s3_enabled": s3_config.get("s3_enabled", False),
                "local_only": recipe.get("local_only", False),
                "last_sync": s3_config.get("last_registry_sync"),
            })
        return result

    # =========================================================================
    # Registry Sync API
    # =========================================================================

    def sync_registry(self) -> dict:
        """Sync recipe/bag registry with S3 (pull then push)."""
        if not self._s3_unlocked or not self._s3_manager:
            return {"success": False, "error": "S3 not unlocked"}

        try:
            print("[API] Starting registry sync...")

            pull_result = self.wiki_manager.sync_registry_from_s3(self._s3_manager)

            # Create local entries for new recipes from S3
            for recipe in self.wiki_manager.list_recipes():
                recipe_id = recipe["id"]
                # Never auto-enable S3 for local_only recipes
                if recipe.get("local_only", False):
                    continue
                config = self._credential_manager.get_recipe_s3_config(recipe_id)
                if not config.get("s3_enabled") and pull_result.get("added_recipes", 0) > 0:
                    # New recipe from S3 — enable sync
                    self._credential_manager.set_recipe_s3_enabled(recipe_id, True)

            s3_enabled_recipes = self._credential_manager.get_all_s3_enabled_recipes()

            push_result = self.wiki_manager.sync_registry_to_s3(
                self._s3_manager, recipe_ids=s3_enabled_recipes
            )

            return {"success": True, "pull": pull_result, "push": push_result}

        except Exception as e:
            print(f"[API] Error syncing registry: {e}")
            import traceback
            traceback.print_exc()
            return {"success": False, "error": str(e)}

    def sync_registry_pull(self) -> dict:
        if not self._s3_unlocked or not self._s3_manager:
            return {"success": False, "error": "S3 not unlocked"}
        try:
            result = self.wiki_manager.sync_registry_from_s3(self._s3_manager)
            return {"success": True, **result}
        except Exception as e:
            return {"success": False, "error": str(e)}

    def sync_registry_push(self) -> dict:
        if not self._s3_unlocked or not self._s3_manager:
            return {"success": False, "error": "S3 not unlocked"}
        try:
            s3_enabled_recipes = self._credential_manager.get_all_s3_enabled_recipes()
            result = self.wiki_manager.sync_registry_to_s3(
                self._s3_manager, recipe_ids=s3_enabled_recipes
            )
            return {"success": True, **result}
        except Exception as e:
            return {"success": False, "error": str(e)}


def main():
    """Main entry point."""
    multiprocessing.freeze_support()

    app = MultiWikiApp()

    react_index_path = Path(app._app_path_str) / "index.html"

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
        print("TiddlyWiki Manager started successfully!")
        print(f"Version: {__version__}")

    webview.start(on_loaded, debug=False, ssl=True)

    # Manager window closed — clean up all child wiki processes
    for proc in app._wiki_processes.values():
        if proc.is_alive():
            proc.terminate()
    for proc in app._wiki_processes.values():
        proc.join(timeout=5)
        if proc.is_alive():
            proc.kill()


if __name__ == "__main__":
    main()
