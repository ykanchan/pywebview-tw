"""Child process entry point for wiki windows.

Each wiki window runs in its own OS process to avoid blocking the
manager's Cocoa event loop when WKWebView is destroyed on macOS.
"""

import os
import sys
import webview


class ChildCredentialProxy:
    """Lightweight proxy returning pre-fetched S3 config for a recipe.

    Avoids opening the encrypted credential DB in child processes.
    """

    def __init__(self, recipe_s3_config: dict):
        self._config = recipe_s3_config

    def get_recipe_s3_config(self, recipe_id: str) -> dict:
        return self._config


def run_wiki_in_process(config: dict):
    """Entry point for a child wiki process.

    Receives a picklable config dict, creates all necessary managers,
    opens a wiki window, and blocks on webview.start() until the
    window is closed.
    """
    # Ensure api/ is importable
    base_path = config["base_path"]
    if base_path not in sys.path:
        sys.path.insert(0, base_path)

    # Set up framework path (same as parent process)
    framework_path = os.path.join(
        sys._MEIPASS if hasattr(sys, "_MEIPASS") else ".", "Frameworks"
    )
    os.environ["DYLD_LIBRARY_PATH"] = f"{framework_path}:/opt/homebrew/opt/sqlite3/lib"

    from api.wiki_manager import WikiManager
    from api.window_manager import WindowManager
    from api.s3_sync_manager import S3SyncManager
    from api.wiki_window_api import WikiWindowAPI

    recipe_id = config["recipe_id"]
    wiki_name = config["wiki_name"]
    wiki_dir = config["wiki_dir"]
    wiki_html = config["wiki_html"]
    s3_credentials = config.get("s3_credentials")
    recipe_s3_config = config.get("recipe_s3_config")
    is_template_editor = config.get("is_template_editor", False)
    template_bag_id = config.get("template_bag_id")
    ephemeral_recipe = config.get("ephemeral_recipe")

    print(f"[WikiProcess] Starting for {'template: ' + wiki_name if is_template_editor else wiki_name}")

    # Create managers
    wiki_manager = WikiManager(base_path)
    window_manager = WindowManager(
        base_html=config.get("base_html"),
        wikis_dir=wiki_dir,
        is_child_process=True,
    )

    # Create S3 manager if credentials were provided
    s3_manager = None
    if s3_credentials:
        s3_manager = S3SyncManager(
            access_key=s3_credentials["access_key"],
            secret_key=s3_credentials["secret_key"],
            bucket=s3_credentials["bucket"],
            region=s3_credentials["region"],
        )

    # Create credential proxy
    credential_proxy = ChildCredentialProxy(recipe_s3_config) if recipe_s3_config else None

    # Create WikiWindowAPI
    wiki_api = WikiWindowAPI(
        recipe_id,
        wiki_dir,
        wiki_manager,
        window_manager,
        s3_manager=s3_manager,
        credential_manager=credential_proxy,
        ephemeral_recipe=ephemeral_recipe,
    )

    if is_template_editor and template_bag_id:
        wiki_api.is_template_editor = True
        wiki_api._template_bag_id = template_bag_id

    # Create the wiki window
    window_manager.create_wiki_window(
        recipe_id, wiki_html, wiki_name, js_api=wiki_api
    )

    # Block until window closes — this IS the child's event loop
    webview.start(debug=False, ssl=True)

    print(f"[WikiProcess] Exiting for {wiki_name}")
