"""Multi-wiki TiddlyWiki Manager Application — Bags & Recipes Architecture."""

__version__ = "3.0.0"

import json
import webview
import os
import sys
import threading
from pathlib import Path
from typing import Optional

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
from api.sync_coordinator import SyncCoordinator

###
framework_path = os.path.join(
    sys._MEIPASS if hasattr(sys, "_MEIPASS") else ".", "Frameworks"
)
os.environ["DYLD_LIBRARY_PATH"] = f"{framework_path}:/opt/homebrew/opt/sqlite3/lib"
###


class WikiWindowAPI:
    """API for individual recipe windows — each window gets its own instance.

    Handles recipe-aware tiddler operations with bag-based write routing.
    """

    def __init__(
        self,
        recipe_id: str,
        wiki_dir: str,
        wiki_manager: WikiManager,
        window_manager: WindowManager,
        s3_manager: Optional[S3SyncManager] = None,
        credential_manager: Optional[CredentialManager] = None,
        ephemeral_recipe: Optional[dict] = None,
    ):
        self.recipe_id = recipe_id
        self.wiki_manager = wiki_manager
        self._window_manager = window_manager
        self._s3_manager = s3_manager
        self._credential_manager = credential_manager
        self._window = None

        # Load recipe definition (or use ephemeral recipe passed directly)
        if ephemeral_recipe:
            self._recipe = ephemeral_recipe
        else:
            self._recipe = wiki_manager.get_recipe(recipe_id)
            if not self._recipe:
                raise ValueError(f"Recipe '{recipe_id}' not found")

        self._recipe_bags = self._recipe.get("bags", [])

        # Initialize TiddlerStore and configure recipe
        self._tiddler_store = TiddlerStore(recipe_id, Path(wiki_dir))
        self._tiddler_store.set_recipe(self._recipe_bags)
        print(
            f"[WikiWindowAPI] TiddlerStore initialized for recipe {recipe_id} with {len(self._recipe_bags)} bag(s)"
        )

        # Template editor flags (set externally for ephemeral template editing)
        self.is_template_editor = False
        self._template_bag_id = None

        # Two-phase boot state
        self._boot_phase = "ready"  # "loading_screen" | "baking" | "baked" | "ready"
        self._bake_event = threading.Event()
        self._bake_result = {}  # {'html': ...} or {'error': ...}
        self._bake_boot_js = None  # Boot JS string, set by bake_in_visible_window
        self._needs_rebake = (
            False  # Set on plugin change, triggers rebake on next reload
        )

        # Register tiddler change callback
        self._tiddler_store.register_sync_callback(
            self._on_tiddler_change, events=["put", "delete"]
        )

        # Initialize SyncCoordinator if S3 is enabled
        self._sync_coordinator: Optional[SyncCoordinator] = None
        self._init_s3_sync()

    def set_window(self, window):
        """Set the window reference after window creation."""
        self._window = window
        print(f"[WikiWindowAPI] Window reference set for recipe {self.recipe_id}")

        def push_initial_state():
            import time

            time.sleep(2.0)
            print(f"[WikiWindowAPI] Pushing initial sync state")
            if self._sync_coordinator:
                self._push_status_to_tiddlywiki(
                    self._sync_coordinator.get_sync_status()
                )
            # Inject TiddlyWiki UI enhancements
            self._inject_move_tiddler_widget()
            self._inject_sync_controls()
            if self.is_template_editor:
                self._inject_template_editor_controls()

        threading.Thread(target=push_initial_state, daemon=True).start()

    # =========================================================================
    # Two-Phase Boot — Bake Callbacks (called from TiddlyWiki JS)
    # =========================================================================

    def receive_baked_html(self, html: str):
        """Called from TiddlyWiki JS after renderTiddler completes during baking."""
        print(f"[WikiWindowAPI] Received baked HTML ({len(html)} bytes)")
        self._bake_result["html"] = html
        self._bake_event.set()

    def receive_error(self, message: str):
        """Called from TiddlyWiki JS if baking failed."""
        print(f"[WikiWindowAPI] Baking error: {message}")
        self._bake_result["error"] = message
        self._bake_event.set()

    def _complete_bake_and_load(self):
        """Wait for bake result, cache it, update temp file, and navigate to baked HTML."""
        fired = self._bake_event.wait(timeout=45.0)
        if not fired:
            print(f"[WikiWindowAPI] Bake timeout for recipe {self.recipe_id}")
            self._boot_phase = "ready"
            return

        if "error" in self._bake_result:
            print(f"[WikiWindowAPI] Bake failed: {self._bake_result['error']}")
            self._boot_phase = "ready"
            return

        baked_html = self._bake_result["html"]

        # Cache in SQLite
        plugin_hash = self._tiddler_store.compute_plugin_hash()
        self._tiddler_store.update_html_cache(baked_html, plugin_hash)
        print(f"[WikiWindowAPI] Baking complete, {len(baked_html)} bytes cached")

        # Brief pause to let baking TiddlyWiki's pending operations settle.
        # During baking, TiddlyWiki's syncer may call API methods (e.g.
        # get_updated_tiddlers). If we navigate before those return callbacks
        # execute, pywebview throws a JavascriptException. This delay lets
        # those in-flight calls complete before we replace the page.
        import time

        time.sleep(1.0)

        # Transition to baked phase and navigate
        self._boot_phase = "baked"
        self._window_manager.update_wiki_temp_file(self.recipe_id, baked_html)
        if self._window:
            tmp = self._window_manager._temp_files.get(self.recipe_id)
            if tmp:
                self._window.load_url(tmp.name)

    # =========================================================================
    # Tiddler Sync Adaptor Methods (called by TiddlyWiki syncer)
    # =========================================================================

    def get_updated_tiddlers(
        self, since_timestamp: str = None, current_tiddlers: list = None
    ) -> dict:
        """Get tiddlers modified since a given timestamp.

        When S3 sync is enabled, syncs with S3 first (push pending, pull remote)
        before returning SQLite changes.
        """
        try:
            s3_sync_result = None
            if self._sync_coordinator:
                try:
                    s3_sync_result = self._sync_coordinator.sync_and_get_changes()
                except Exception as e:
                    print(f"[WikiWindowAPI] S3 sync error (continuing with local): {e}")
                    import traceback

                    traceback.print_exc()

            result = self._tiddler_store.get_updated_tiddlers(
                since_timestamp, current_tiddlers
            )

            if s3_sync_result:
                existing_mods = set(result.get("modifications", []))
                for title in s3_sync_result.get("downloaded_titles", []):
                    if title not in existing_mods:
                        result["modifications"].append(title)

                existing_dels = set(result.get("deletions", []))
                for title in s3_sync_result.get("deleted_titles", []):
                    if title not in existing_dels:
                        result["deletions"].append(title)

                result["s3_sync"] = s3_sync_result

            return result
        except Exception as e:
            print(f"[WikiWindowAPI] Error getting updated tiddlers: {e}")
            import traceback

            traceback.print_exc()
            raise

    def get_tiddler(self, title: str) -> str:
        """Get a tiddler by title (resolved across recipe bags)."""
        try:
            return self._tiddler_store.get_tiddler(title)
        except Exception as e:
            print(f"[WikiWindowAPI] Error getting tiddler '{title}': {e}")
            import traceback

            traceback.print_exc()
            raise

    def put_tiddler(self, title: str, tiddler_json: str) -> dict:
        """Create or update a tiddler.

        Routes the write to the correct bag:
        - Tiddler in shared bag → write to that shared bag
        - Tiddler in template bag → override in private bag
        - New tiddler → highest-priority writable bag
        - No writable bag → error (read-only recipe)
        """
        try:
            # Determine target bag
            bag_id = self._tiddler_store.get_writable_bag_for_tiddler(title)
            if not bag_id:
                return {"success": False, "error": "Read-only recipe: no writable bag"}

            source = "conflict" if title == "$:/SyncOverwriteLog" else "tiddlywiki"
            result = self._tiddler_store.put_tiddler(
                title, tiddler_json, source=source, bag_id=bag_id
            )
            return result
        except Exception as e:
            print(f"[WikiWindowAPI] Error putting tiddler '{title}': {e}")
            import traceback

            traceback.print_exc()
            raise

    def delete_tiddler(self, title: str) -> dict:
        """Delete a tiddler.

        If deleting an override in the private bag, the template version
        re-appears (returned as a modification so TiddlyWiki reloads it).
        """
        try:
            source = "conflict" if title == "$:/SyncOverwriteLog" else "tiddlywiki"

            # Check if this is an override — deleting it reveals the template version
            is_override = self._tiddler_store.is_override(title)

            if is_override:
                # Get the private bag and delete from it
                private_bag_id = self._tiddler_store._get_private_bag_id()
                if private_bag_id:
                    deleted = self._tiddler_store.delete_tiddler(
                        title, source=source, bag_id=private_bag_id
                    )
                    # The template version will now be resolved
                    template_tiddler = self._tiddler_store.get_resolved_tiddler(title)
                    return {
                        "status": "success",
                        "override_removed": True,
                        "template_restored": template_tiddler is not None,
                    }

            # Normal delete — find which bag owns it
            bag_id = self._tiddler_store.get_tiddler_bag(title)
            if bag_id:
                # Check if this bag is writable
                bag_access = self._get_bag_access(bag_id)
                if bag_access == "template":
                    return {
                        "success": False,
                        "error": "Cannot delete from template bag",
                    }

                deleted = self._tiddler_store.delete_tiddler(
                    title, source=source, bag_id=bag_id
                )
            else:
                deleted = False

            return {"status": "success", "deleted": deleted}
        except Exception as e:
            print(f"[WikiWindowAPI] Error deleting tiddler '{title}': {e}")
            import traceback

            traceback.print_exc()
            raise

    def save(self, payload: dict) -> str:
        """Save wiki content (full HTML save).

        Uploads baked HTML to S3 per recipe. Does NOT update local HTML cache.
        """
        try:
            html_content = payload.get("text", "")
            if not html_content:
                raise ValueError("No content to save")

            self._tiddler_store.record_html_save()

            if self._s3_manager:
                try:
                    self._s3_manager.upload_recipe_html(self.recipe_id, html_content)
                    print(
                        f"[WikiWindowAPI] HTML uploaded to S3 for recipe {self.recipe_id}"
                    )
                except Exception as s3_error:
                    print(
                        f"[WikiWindowAPI] S3 HTML upload failed (non-fatal): {s3_error}"
                    )

            return "Save successful"
        except Exception as e:
            print(f"[WikiWindowAPI] Error saving: {e}")
            import traceback

            traceback.print_exc()
            raise

    # =========================================================================
    # S3 Sync Methods
    # =========================================================================

    def _init_s3_sync(self):
        """Initialize S3 sync if enabled for this recipe.

        For local_only recipes with S3 available, creates a pull-only
        SyncCoordinator that downloads template/shared bag changes
        but never pushes.
        """
        if not self._s3_manager or not self._credential_manager:
            return

        is_local_only = self._recipe.get("local_only", False)
        recipe_config = self._credential_manager.get_recipe_s3_config(self.recipe_id)

        if not is_local_only and not recipe_config.get("s3_enabled"):
            print(f"[WikiWindowAPI] S3 sync not enabled for recipe {self.recipe_id}")
            return

        # For local_only recipes, only init sync if there are template/shared bags to pull from
        if is_local_only:
            has_remote_bags = any(
                b["access"] in ("template", "shared") for b in self._recipe_bags
            )
            if not has_remote_bags:
                print(
                    f"[WikiWindowAPI] Local-only recipe with no remote bags, skipping sync init"
                )
                return

        mode = "pull-only (local)" if is_local_only else "full"
        print(
            f"[WikiWindowAPI] Initializing S3 sync ({mode}) for recipe {self.recipe_id}"
        )

        self._sync_coordinator = SyncCoordinator(
            recipe_id=self.recipe_id,
            tiddler_store=self._tiddler_store,
            s3_manager=self._s3_manager,
            recipe_bags=self._recipe_bags,
            local_only=is_local_only,
            on_status_change=self._push_status_to_tiddlywiki,
            on_notification=self._push_notification_to_tiddlywiki,
            on_sync_log=self._push_sync_log_to_tiddlywiki,
        )

        # Reconcile template bags on wiki open
        try:
            template_result = self._sync_coordinator.reconcile_templates()
            print(f"[WikiWindowAPI] Template reconciliation: {template_result}")
        except Exception as e:
            print(f"[WikiWindowAPI] Template reconciliation failed (non-fatal): {e}")

        # If recipe was previously local_only, flush any unsynced local tiddlers to S3
        if not is_local_only:

            def _flush():
                try:
                    flush_result = self._sync_coordinator.flush_unsynced_to_s3()
                    if flush_result["pushed"] > 0:
                        print(
                            f"[WikiWindowAPI] Flushed {flush_result['pushed']} local tiddlers to S3"
                        )
                except Exception as e:
                    print(f"[WikiWindowAPI] Flush unsynced failed (non-fatal): {e}")

            threading.Thread(target=_flush, daemon=True).start()

    def _on_tiddler_change(self, event: str, title: str, data: Optional[str] = None):
        """Handle tiddler change events for S3 sync and plugin rebake."""
        if self._sync_coordinator:
            self._sync_coordinator.queue_push(title, event, data)

            if self._sync_coordinator._overwrite_log_dirty:
                self._inject_tiddler_to_tiddlywiki("$:/SyncOverwriteLog")
                self._sync_coordinator._overwrite_log_dirty = False

        # Check for plugin/theme/rawmarkup changes → schedule rebake
        is_plugin = False
        if event == "put" and data:
            try:
                parsed = json.loads(data)
                is_plugin = (
                    parsed.get("plugin-type")
                    or "$:/tags/RawMarkup" in (parsed.get("tags") or "")
                    or title.startswith("$:/themes/")
                )
            except (json.JSONDecodeError, Exception):
                pass
        elif event == "delete":
            is_plugin = title.startswith("$:/plugins/") or title.startswith(
                "$:/themes/"
            )

        if is_plugin:
            print(f"[WikiWindowAPI] Plugin tiddler changed, flagging rebake: {title}")
            self._flag_needs_rebake()

    def _get_bag_access(self, bag_id: str) -> str:
        """Get the access mode of a bag in this recipe."""
        for bag_ref in self._recipe_bags:
            if bag_ref["bag_id"] == bag_id:
                return bag_ref.get("access", "private")
        return "private"

    # =========================================================================
    # Plugin Rebake Flag
    # =========================================================================

    def _flag_needs_rebake(self):
        """Flag that a plugin changed and rebake is needed on next reload."""
        self._needs_rebake = True
        print(f"[WikiWindowAPI] Flagged needs_rebake for recipe {self.recipe_id}")

    # =========================================================================
    # TiddlyWiki JS Integration
    # =========================================================================

    def _inject_tiddler_to_tiddlywiki(self, title: str):
        """Push a tiddler from SQLite into TiddlyWiki via evaluate_js."""
        if not self._window:
            return
        try:
            tiddler_json = self._tiddler_store.get_tiddler(title)
            if not tiddler_json:
                return
            escaped = json.dumps(tiddler_json)
            js_code = f"""
            (function() {{
                if (window.$tw && $tw.wiki) {{
                    var data = JSON.parse({escaped});
                    $tw.wiki.addTiddler(new $tw.Tiddler(data));
                }}
            }})();
            """
            self._window.evaluate_js(js_code)
        except Exception as e:
            print(f"[WikiWindowAPI] Error injecting tiddler {title}: {e}")

    def _push_status_to_tiddlywiki(self, status: dict):
        """Push sync status update to TiddlyWiki."""
        if not self._window:
            return
        try:
            status_json = json.dumps(status)
            js_code = f"""
            (function() {{
                if (window.$tw && $tw.wiki) {{
                    $tw.wiki.addTiddler(new $tw.Tiddler({{
                        title: "$:/temp/S3SyncStatus",
                        text: '{status_json.replace("'", "\\'")}',
                        type: "application/json",
                        s3_enabled: "{str(status.get('enabled', False)).lower()}",
                        s3_online: "{str(status.get('online', False)).lower()}",
                        s3_syncing: "{str(status.get('syncing', False)).lower()}",
                        s3_last_sync: "{status.get('last_sync', '')}",
                        s3_pending_push: "{status.get('pending_push', 0)}"
                    }}));
                }}
            }})();
            """
            self._window.evaluate_js(js_code)
        except Exception as e:
            print(f"[WikiWindowAPI] Error pushing status: {e}")

    def _push_notification_to_tiddlywiki(self, notification: dict):
        """Push a notification to TiddlyWiki."""
        if not self._window:
            return
        try:
            notification_json = json.dumps(notification)
            js_code = f"""
            (function() {{
                if (window.$tw && $tw.wiki) {{
                    var event = new CustomEvent('sync-notification', {{
                        detail: {notification_json}
                    }});
                    document.dispatchEvent(event);
                }}
            }})();
            """
            self._window.evaluate_js(js_code)
        except Exception as e:
            print(f"[WikiWindowAPI] Error pushing notification: {e}")

    def _push_sync_log_to_tiddlywiki(self, message: str):
        """Push a sync log message to TiddlyWiki's syncer.logger."""
        if not self._window:
            return
        try:
            escaped_message = (
                message.replace("\\", "\\\\").replace("'", "\\'").replace("\n", "\\n")
            )
            js_code = f"""
            (function() {{
                if (window.$tw && $tw.syncer && $tw.syncer.logger) {{
                    $tw.syncer.logger.log('{escaped_message}');
                }}
            }})();
            """
            self._window.evaluate_js(js_code)
        except Exception as e:
            print(f"[WikiWindowAPI] Error pushing sync log: {e}")

    # =========================================================================
    # Move Tiddler Widget Injection
    # =========================================================================

    def _inject_move_tiddler_widget(self):
        """Inject TiddlyWiki tiddlers for the move-tiddler UI.

        Creates:
        - $:/temp/RecipeBags — JSON bag list for the recipe
        - $:/plugins/custom/move-tiddler — TiddlerInfo tab with move UI
        - Message handlers for tm-get-tiddler-bag and tm-move-tiddler
        """
        if not self._window:
            return

        # Only inject if there are multiple writable bags
        writable_bags = [
            b for b in self._recipe_bags if b["access"] in ("private", "shared")
        ]
        if len(writable_bags) < 2:
            return

        # Build bag list JSON
        bag_list = []
        for bag_ref in self._recipe_bags:
            bag_meta = self.wiki_manager.get_bag(bag_ref["bag_id"])
            bag_list.append(
                {
                    "bag_id": bag_ref["bag_id"],
                    "bag_name": bag_meta["name"] if bag_meta else "Unknown",
                    "access": bag_ref["access"],
                }
            )
        bag_list_json = json.dumps(bag_list)

        # Wikitext for the TiddlerInfo tab
        wikitext = r"""
<$let tiddlerTitle=<<currentTiddler>> stateTiddler={{{ [[$:/temp/TiddlerBagInfo/]addsuffix<currentTiddler>] }}}>

<$button class="tc-btn-invisible tc-tiddlylink" style="float:right;font-size:0.8em;">
<$action-sendmessage $message="tm-get-tiddler-bag" title=<<tiddlerTitle>>/>
&#8635; refresh
</$button>

<$list filter="[<stateTiddler>has[bag_name]]" emptyMessage="//Click refresh to load bag info//">

''Current bag:'' <$text text={{{ [<stateTiddler>get[bag_name]] }}}/> (<$text text={{{ [<stateTiddler>get[bag_access]] }}}/>)

<$let currentBagId={{{ [<stateTiddler>get[bag_id]] }}}>
<hr/>
''Move to:''

<$list filter="[[$:/temp/RecipeBags]get[text]jsonindexes[]]" variable="idx">
<$let bagId={{{ [[$:/temp/RecipeBags]get[text]jsonget<idx>,[bag_id]] }}} bagName={{{ [[$:/temp/RecipeBags]get[text]jsonget<idx>,[bag_name]] }}} bagAccess={{{ [[$:/temp/RecipeBags]get[text]jsonget<idx>,[access]] }}}>
<$list filter="[<bagAccess>!match[template]]" variable="ignored1">
<$list filter="[<bagId>!match<currentBagId>]" variable="ignored2">
<$button class="tc-btn-invisible tc-tiddlylink" style="display:block;padding:4px 8px;margin:2px 0;">
<$action-sendmessage $message="tm-move-tiddler" title=<<tiddlerTitle>> bag_id=<<bagId>>/>
&#10145; <$text text=<<bagName>>/> (<$text text=<<bagAccess>>/>)
</$button>
</$list>
</$list>
</$let>
</$list>
</$let>
</$list>
</$let>
""".strip()

        escaped_wikitext = json.dumps(wikitext)
        escaped_bags = json.dumps(bag_list_json)

        js_code = f"""
        (function() {{
            if (!window.$tw || !$tw.wiki) return;

            // Store bag list
            $tw.wiki.addTiddler(new $tw.Tiddler({{
                title: "$:/temp/RecipeBags",
                text: {escaped_bags},
                type: "application/json"
            }}));

            // Create TiddlerInfo tab
            $tw.wiki.addTiddler(new $tw.Tiddler({{
                title: "$:/plugins/custom/move-tiddler",
                text: {escaped_wikitext},
                tags: "$:/tags/TiddlerInfo",
                caption: "Bag"
            }}));

            // Register tm-get-tiddler-bag handler
            $tw.rootWidget.addEventListener("tm-get-tiddler-bag", function(event) {{
                var title = (event.paramObject && event.paramObject.title) || event.param || "";
                if (!title || !window.pywebview || !window.pywebview.api) return;
                window.pywebview.api.get_tiddler_bag_info(title).then(function(result) {{
                    if (result && !result.error) {{
                        $tw.wiki.addTiddler(new $tw.Tiddler({{
                            title: "$:/temp/TiddlerBagInfo/" + title,
                            text: result.bag_name || "Unknown",
                            bag_id: result.bag_id || "",
                            bag_name: result.bag_name || "Unknown",
                            bag_access: result.access || ""
                        }}));
                    }}
                }});
            }});

            // Register tm-move-tiddler handler
            $tw.rootWidget.addEventListener("tm-move-tiddler", function(event) {{
                var title = (event.paramObject && event.paramObject.title) || event.param || "";
                var targetBagId = event.paramObject && event.paramObject.bag_id;
                if (!title || !targetBagId || !window.pywebview || !window.pywebview.api) return;
                window.pywebview.api.move_tiddler(title, targetBagId).then(function(result) {{
                    if (result && result.success) {{
                        // Update bag info tiddler to reflect the move
                        $tw.wiki.addTiddler(new $tw.Tiddler({{
                            title: "$:/temp/TiddlerBagInfo/" + title,
                            text: result.to_bag_name || "Unknown",
                            bag_id: result.to_bag_id || "",
                            bag_name: result.to_bag_name || "Unknown",
                            bag_access: "moved"
                        }}));
                        $tw.notifier.display("$:/core/ui/Notifications/save");
                    }} else {{
                        alert("Move failed: " + (result ? result.error : "Unknown error"));
                    }}
                }});
            }});

            console.log("[move-tiddler] Widget injected with " + {escaped_bags}.length + " bytes of bag data");
        }})();
        """

        try:
            self._window.evaluate_js(js_code)
            print(
                f"[WikiWindowAPI] Move tiddler widget injected ({len(writable_bags)} writable bags)"
            )
        except Exception as e:
            print(f"[WikiWindowAPI] Error injecting move widget: {e}")

    # =========================================================================
    # Sync Controls Injection
    # =========================================================================

    def _inject_sync_controls(self):
        """Inject TiddlyWiki tiddlers for sync polling interval and Sync Now button.

        Creates:
        - $:/config/SyncPollingInterval — set to 120000ms (120s)
        - $:/plugins/custom/sync-now-button — page control button for manual sync
        """
        if not self._window:
            return

        # Sync Now button wikitext (page control button)
        button_wikitext = r"""<$button class="tc-btn-invisible" tooltip="Sync with S3 now" aria-label="Sync now">
<$action-sendmessage $message="tm-force-sync"/>
<svg class="tc-image-button" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
<path d="M21.5 2v6h-6"/>
<path d="M2.5 22v-6h6"/>
<path d="M2.67 15.95a10 10 0 0 0 17.32 2.46"/>
<path d="M21.33 8.05A10 10 0 0 0 4.01 5.59"/>
</svg>
</$button>""".strip()

        escaped_button = json.dumps(button_wikitext)

        js_code = f"""
        (function() {{
            if (!window.$tw || !$tw.wiki) return;

            // Set sync polling interval to 120 seconds
            $tw.wiki.addTiddler(new $tw.Tiddler({{
                title: "$:/config/SyncPollingInterval",
                text: "120000"
            }}));

            // Create Sync Now page control button
            $tw.wiki.addTiddler(new $tw.Tiddler({{
                title: "$:/plugins/custom/sync-now-button",
                text: {escaped_button},
                tags: "$:/tags/PageControls",
                caption: "Sync Now",
                description: "Trigger an immediate sync with S3"
            }}));

            // Register tm-force-sync handler
            $tw.rootWidget.addEventListener("tm-force-sync", function(event) {{
                if (!window.pywebview || !window.pywebview.api) return;
                window.pywebview.api.force_sync().then(function(result) {{
                    if (result && !result.error) {{
                        $tw.notifier.display("$:/core/ui/Notifications/save");
                    }}
                }});
            }});

            console.log("[sync-controls] Polling interval set to 120s, Sync Now button injected");
        }})();
        """

        try:
            self._window.evaluate_js(js_code)
            print(
                "[WikiWindowAPI] Sync controls injected (120s interval + Sync Now button)"
            )
        except Exception as e:
            print(f"[WikiWindowAPI] Error injecting sync controls: {e}")

    # =========================================================================
    # Template Editor Controls Injection
    # =========================================================================

    def _inject_template_editor_controls(self):
        """Inject Release Version button into TiddlyWiki page controls.

        Only called when this WikiWindowAPI is a template editor.
        Shows current version and a button to bump + publish.
        """
        if not self._window or not self._template_bag_id:
            return

        bag = self.wiki_manager.get_bag(self._template_bag_id)
        current_version = bag.get("content_version", 1) if bag else 1

        button_wikitext = r"""<$button class="tc-btn-invisible" tooltip="Release a new version of this template bag" aria-label="Release version">
<$action-sendmessage $message="tm-release-version"/>
<svg class="tc-image-button" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
<path d="M12 2v10l4-4"/>
<path d="M12 12l-4-4"/>
<path d="M4 18h16"/>
</svg>
</$button>""".strip()

        escaped_button = json.dumps(button_wikitext)

        js_code = f"""
        (function() {{
            if (!window.$tw || !$tw.wiki) return;

            // Store current template version
            $tw.wiki.addTiddler(new $tw.Tiddler({{
                title: "$:/temp/TemplateVersion",
                text: "{current_version}",
                bag_name: "{bag['name'] if bag else 'Unknown'}"
            }}));

            // Create Release Version page control button
            $tw.wiki.addTiddler(new $tw.Tiddler({{
                title: "$:/plugins/custom/release-version-button",
                text: {escaped_button},
                tags: "$:/tags/PageControls",
                caption: "Release Version",
                description: "Release a new version of this template bag"
            }}));

            // Create version display in page controls
            $tw.wiki.addTiddler(new $tw.Tiddler({{
                title: "$:/plugins/custom/template-version-display",
                text: '<span style="font-size:0.75em;opacity:0.7;padding:4px;">v<$text text={{{{$:/temp/TemplateVersion}}}}/></span>',
                tags: "$:/tags/PageControls",
                caption: "Template Version"
            }}));

            // Register tm-release-version handler
            $tw.rootWidget.addEventListener("tm-release-version", function(event) {{
                if (!window.pywebview || !window.pywebview.api) return;
                if (!confirm("Release a new version of this template bag?")) return;
                window.pywebview.api.release_version().then(function(result) {{
                    if (result && result.success) {{
                        // Update version display
                        $tw.wiki.addTiddler(new $tw.Tiddler({{
                            title: "$:/temp/TemplateVersion",
                            text: "" + result.version,
                            bag_name: result.bag_name || ""
                        }}));
                        $tw.notifier.display("$:/core/ui/Notifications/save");
                        alert("Released v" + result.version + " of " + (result.bag_name || "template bag"));
                    }} else {{
                        alert("Release failed: " + (result ? result.error : "Unknown error"));
                    }}
                }});
            }});

            console.log("[template-editor] Release Version button injected, current v{current_version}");
        }})();
        """

        try:
            self._window.evaluate_js(js_code)
            print(
                f"[WikiWindowAPI] Template editor controls injected (v{current_version})"
            )
        except Exception as e:
            print(f"[WikiWindowAPI] Error injecting template editor controls: {e}")

    # =========================================================================
    # S3 Sync Status & Control
    # =========================================================================

    def get_s3_sync_status(self) -> dict:
        if not self._sync_coordinator:
            return {"enabled": False, "recipe_id": self.recipe_id}
        return self._sync_coordinator.get_sync_status()

    def force_sync(self) -> dict:
        if not self._sync_coordinator:
            return {"error": "S3 sync not enabled"}
        try:
            self._sync_coordinator.force_sync()
            return self._sync_coordinator.get_sync_status()
        except Exception as e:
            return {"error": str(e)}

    def stop_sync(self):
        """Clean up sync coordinator (called when window closes)."""
        if self._sync_coordinator:
            print(f"[WikiWindowAPI] Cleaning up S3 sync for recipe {self.recipe_id}")
            self._sync_coordinator = None

    # =========================================================================
    # Template Bag Editor
    # =========================================================================

    def release_version(self) -> dict:
        """Release a new version of the template bag being edited.

        Only available when this WikiWindowAPI is a template editor.
        Increments content_version, syncs all bag tiddlers to S3, and
        uploads updated metadata.
        """
        if not getattr(self, "is_template_editor", False):
            return {"error": "Not a template editor"}

        bag_id = getattr(self, "_template_bag_id", None)
        if not bag_id:
            return {"error": "No template bag ID"}

        try:
            # Bump version
            bag = self.wiki_manager.release_template_version(bag_id)
            new_version = bag["content_version"]

            # Sync all bag tiddlers to S3
            if self._s3_manager:
                tiddlers = self._tiddler_store.get_bag_tiddlers(bag_id)
                pushed = 0
                for tiddler_data in tiddlers:
                    title = tiddler_data.get("title", "")
                    if not title:
                        continue
                    try:
                        tiddler_json = json.dumps(tiddler_data)
                        etag = self._s3_manager.upload_tiddler(
                            bag_id, title, tiddler_json
                        )
                        self._tiddler_store.update_etag_cache(
                            bag_id,
                            title,
                            local_etag=etag,
                            remote_etag=etag,
                            sync_status="synced",
                        )
                        pushed += 1
                    except Exception as e:
                        print(f"[WikiWindowAPI] Failed to push tiddler '{title}': {e}")

                # Upload updated metadata
                self._s3_manager.upload_bag_metadata(bag_id, bag)
                print(
                    f"[WikiWindowAPI] Released template v{new_version}: pushed {pushed} tiddlers"
                )

            return {
                "success": True,
                "version": new_version,
                "bag_name": bag["name"],
            }
        except Exception as e:
            print(f"[WikiWindowAPI] Error releasing version: {e}")
            return {"error": str(e)}

    def get_recipe_bags(self) -> list:
        """Return the recipe's bag list with names for UI display."""
        result = []
        for bag_ref in self._recipe_bags:
            bag_meta = self.wiki_manager.get_bag(bag_ref["bag_id"])
            result.append(
                {
                    "bag_id": bag_ref["bag_id"],
                    "bag_name": bag_meta["name"] if bag_meta else "Unknown",
                    "access": bag_ref["access"],
                    "priority": bag_ref["priority"],
                }
            )
        return result

    def get_tiddler_bag_info(self, title: str) -> dict:
        """Get bag information for a tiddler (which bag currently provides it)."""
        try:
            bag_id = self._tiddler_store.get_tiddler_bag(title)
            if not bag_id:
                return {"error": f"Tiddler '{title}' not found"}

            bag_meta = self.wiki_manager.get_bag(bag_id)
            access = self._get_bag_access(bag_id)

            return {
                "bag_id": bag_id,
                "bag_name": bag_meta["name"] if bag_meta else "Unknown",
                "access": access,
            }
        except Exception as e:
            return {"error": str(e)}

    def move_tiddler(self, title: str, target_bag_id: str) -> dict:
        """Move a tiddler from its current bag to a different bag.

        Performs atomic SQLite move and queues S3 sync operations.
        Cannot move from/to template bags.
        """
        try:
            source_bag_id = self._tiddler_store.get_tiddler_bag(title)
            if not source_bag_id:
                return {"error": f"Tiddler '{title}' not found"}

            if source_bag_id == target_bag_id:
                return {"error": "Already in that bag"}

            source_access = self._get_bag_access(source_bag_id)
            if source_access == "template":
                return {"error": "Cannot move from a template bag"}

            target_access = self._get_bag_access(target_bag_id)
            if target_access == "template":
                return {"error": "Cannot move to a template bag"}

            result = self._tiddler_store.move_tiddler(
                title, source_bag_id, target_bag_id
            )
            if not result.get("success"):
                return result

            # Queue S3 sync — explicit bag IDs for delete (source) and put (target)
            if self._sync_coordinator:
                self._sync_coordinator.queue_push(
                    title, "delete", None, bag_id=source_bag_id
                )
                self._sync_coordinator.queue_push(
                    title, "put", result["tiddler_data"], bag_id=target_bag_id
                )

            # Clean up ETag cache for source bag
            self._tiddler_store.delete_etag_cache(source_bag_id, title)

            source_meta = self.wiki_manager.get_bag(source_bag_id)
            target_meta = self.wiki_manager.get_bag(target_bag_id)
            print(
                f"[WikiWindowAPI] Moved '{title}' from '{source_meta['name'] if source_meta else source_bag_id}' to '{target_meta['name'] if target_meta else target_bag_id}'"
            )

            return {
                "success": True,
                "title": title,
                "from_bag_id": source_bag_id,
                "from_bag_name": source_meta["name"] if source_meta else "Unknown",
                "to_bag_id": target_bag_id,
                "to_bag_name": target_meta["name"] if target_meta else "Unknown",
            }
        except Exception as e:
            print(f"[WikiWindowAPI] Error moving tiddler: {e}")
            import traceback

            traceback.print_exc()
            return {"error": str(e)}

    # =========================================================================
    # Version History
    # =========================================================================

    def get_tiddler_version_history(self, title: str, limit: int = 20) -> dict:
        if not self._s3_manager:
            return {"error": "S3 sync not enabled"}
        try:
            # Determine which bag owns this tiddler
            bag_id = self._tiddler_store.get_tiddler_bag(title)
            if not bag_id:
                return {"error": f"Tiddler '{title}' not found"}

            title_hash = self._s3_manager.title_to_hash(title)
            versions = self._s3_manager.get_tiddler_versions(bag_id, title_hash, limit)
            return {"versions": versions, "bag_id": bag_id}
        except Exception as e:
            print(f"[WikiWindowAPI] Error getting version history for {title}: {e}")
            return {"error": str(e)}

    def get_tiddler_version(self, title: str, version_id: str) -> dict:
        if not self._s3_manager:
            return {"error": "S3 sync not enabled"}
        try:
            bag_id = self._tiddler_store.get_tiddler_bag(title)
            if not bag_id:
                return {"error": f"Tiddler '{title}' not found"}

            title_hash = self._s3_manager.title_to_hash(title)
            result = self._s3_manager.download_tiddler_version(
                bag_id, title_hash, version_id
            )
            if not result:
                return {"error": f"Version not found: {version_id}"}
            return {
                "tiddler": result["tiddler_data"],
                "version_id": result["version_id"],
                "last_modified": result["last_modified"],
                "is_latest": result["is_latest"],
            }
        except Exception as e:
            return {"error": str(e)}

    def compare_tiddler_versions(
        self, title: str, version_id_old: str, version_id_new: str
    ) -> dict:
        if not self._s3_manager:
            return {"error": "S3 sync not enabled"}
        try:
            bag_id = self._tiddler_store.get_tiddler_bag(title)
            if not bag_id:
                return {"error": f"Tiddler '{title}' not found"}
            title_hash = self._s3_manager.title_to_hash(title)
            result = self._s3_manager.compare_tiddler_versions(
                bag_id, title_hash, version_id_old, version_id_new
            )
            if not result:
                return {"error": "One or both versions not found"}
            return result
        except Exception as e:
            return {"error": str(e)}

    def diff_tiddler_versions(
        self,
        title: str,
        version_id_old: str,
        version_id_new: str,
        diff_format: str = "unified",
    ) -> dict:
        if not self._s3_manager:
            return {"error": "S3 sync not enabled"}
        try:
            bag_id = self._tiddler_store.get_tiddler_bag(title)
            if not bag_id:
                return {"error": f"Tiddler '{title}' not found"}
            title_hash = self._s3_manager.title_to_hash(title)
            result = self._s3_manager.diff_tiddler_versions(
                bag_id, title_hash, version_id_old, version_id_new, diff_format
            )
            if not result:
                return {"error": "One or both versions not found"}
            return result
        except Exception as e:
            return {"error": str(e)}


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

        # S3
        self._credential_manager = CredentialManager(
            Path(self._base_path_str) / "app" / "data" / "s3_config.db"
        )
        self._s3_manager: Optional[S3SyncManager] = None
        self._s3_unlocked = False

        self._init_s3_from_env()

    def _init_s3_from_env(self):
        """Initialize S3 from environment variables."""
        bucket = os.environ.get("S3_BUCKET")
        region = os.environ.get("S3_REGION", "us-east-1")
        access_key = os.environ.get("AWS_ACCESS_KEY_ID")
        secret_key = os.environ.get("AWS_SECRET_ACCESS_KEY")
        master_password = os.environ.get("S3_MASTER_PASSWORD")

        if bucket and access_key and secret_key:
            print(
                f"[API] Auto-configuring S3 from env: bucket={bucket}, region={region}"
            )
            try:
                if master_password:
                    self._credential_manager.store_credentials(
                        access_key,
                        secret_key,
                        bucket,
                        region,
                        master_password,
                    )

                self._s3_manager = S3SyncManager(
                    access_key=access_key,
                    secret_key=secret_key,
                    bucket=bucket,
                    region=region,
                )

                self._s3_unlocked = True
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

    def update_bag(
        self, bag_id: str, name: str = None, description: str = None
    ) -> dict:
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
            print(
                f"[API] Created template bag: {bag['name']} ({bag['id']}) v{bag['content_version']}"
            )

            if self._s3_unlocked and self._s3_manager:
                try:
                    self._s3_manager.upload_bag_metadata(bag["id"], bag)
                except Exception as e:
                    print(
                        f"[API] S3 template bag metadata upload failed (non-fatal): {e}"
                    )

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
                    print(
                        f"[API] Uploaded template bag metadata v{bag['content_version']} to S3"
                    )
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

                result.append(
                    {
                        "bag_id": bag_id,
                        "bag_name": (
                            self.wiki_manager.get_bag(bag_id).get("name", "Unknown")
                            if self.wiki_manager.get_bag(bag_id)
                            else "Unknown"
                        ),
                        "pinned_version": pinned,
                        "available_version": available,
                        "has_update": available > pinned,
                    }
                )

            return result
        except Exception as e:
            print(f"[API] Error checking template updates: {e}")
            return []

    def update_pinned_version(
        self, recipe_id: str, bag_id: str, version: int = None
    ) -> dict:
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

            recipe = self.wiki_manager.update_bag_pinned_version(
                recipe_id, bag_id, version
            )

            # Sync updated recipe to S3
            if self._s3_unlocked and self._s3_manager:
                try:
                    self._s3_manager.upload_recipe(recipe_id, recipe)
                except Exception:
                    pass

            print(
                f"[API] Updated pinned version: bag {bag_id} → v{version} in recipe {recipe_id}"
            )
            return {"success": True, "pinned_version": version}
        except Exception as e:
            print(f"[API] Error updating pinned version: {e}")
            raise

    # =========================================================================
    # Recipe Management API
    # =========================================================================

    def create_recipe(
        self,
        name: str,
        description: str = "",
        template_bag_ids: list = None,
        local_only: bool = False,
    ) -> dict:
        try:
            recipe = self.wiki_manager.create_recipe(
                name, description, template_bag_ids, local_only=local_only
            )
            print(
                f"[API] Created recipe: {recipe['name']} ({recipe['id']}) local_only={local_only}"
            )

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
                enriched_bags.append(
                    {
                        **bag_ref,
                        "bag_name": bag["name"] if bag else "Unknown",
                        "bag_description": bag.get("description", "") if bag else "",
                    }
                )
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
        self,
        recipe_id: str,
        name: str = None,
        description: str = None,
        local_only: bool = None,
    ) -> dict:
        try:
            result = self.wiki_manager.update_recipe(
                recipe_id, name, description, local_only
            )

            if self._s3_unlocked and self._s3_manager:
                try:
                    self._s3_manager.upload_recipe(recipe_id, result)
                except Exception:
                    pass

                # Transitioning local_only → False: enable S3 and upload bag metadata
                if local_only is False:
                    try:
                        self._credential_manager.set_recipe_s3_enabled(recipe_id, True)
                        print(
                            f"[API] Auto-enabled S3 for recipe {recipe_id} (local_only removed)"
                        )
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

            # Get baked wiki HTML (None on cache miss)
            wiki_html = self._get_or_bake_recipe_html(recipe_id)
            needs_bake = wiki_html is None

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

                if needs_bake:
                    self._mobile_wiki_api._boot_phase = "loading_screen"

                self.window_manager.load_wiki_html_in_window(
                    self.window_manager.main_window,
                    wiki_html,
                    js_api=self._mobile_wiki_api,
                )

                if needs_bake:
                    # Set _window directly (not set_window()) to avoid premature UI injection
                    self._mobile_wiki_api._window = self.window_manager.main_window
                    self._start_visible_bake(
                        recipe_id,
                        self._mobile_wiki_api,
                        self.window_manager.main_window,
                    )

                return {
                    "status": "success",
                    "recipe_id": recipe_id,
                    "recipe_name": recipe["name"],
                    "is_mobile": True,
                    "navigated": True,
                }
            else:
                print(f"[API] Desktop: creating window for recipe '{recipe['name']}'")

                wiki_api = WikiWindowAPI(
                    recipe_id,
                    wikis_dir,
                    self.wiki_manager,
                    self.window_manager,
                    s3_manager=self._s3_manager if self._s3_unlocked else None,
                    credential_manager=self._credential_manager,
                )

                if needs_bake:
                    wiki_api._boot_phase = "loading_screen"

                window = self.window_manager.create_wiki_window(
                    recipe_id, wiki_html, recipe["name"], js_api=wiki_api
                )

                if needs_bake:
                    # Set _window directly (not set_window()) to avoid premature UI injection
                    wiki_api._window = window
                    self._start_visible_bake(recipe_id, wiki_api, window)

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

            # Build ephemeral recipe bags — single bag with private access (writable)
            ephemeral_bags = [
                {
                    "bag_id": bag_id,
                    "access": "private",
                    "priority": 0,
                }
            ]

            # Get baked HTML for the ephemeral recipe
            wikis_dir = str(self.wiki_manager._wikis_dir)
            store = TiddlerStore(ephemeral_id, Path(wikis_dir))
            store.set_recipe(ephemeral_bags)

            wiki_html = None
            try:
                plugin_hash = store.compute_plugin_hash()
                cached_html = store.get_cached_html(plugin_hash)
                if cached_html:
                    wiki_html = cached_html
                else:
                    plugin_tiddlers = self._get_plugin_tiddlers_for_baking(store)
                    if not plugin_tiddlers and not plugin_hash:
                        wiki_html = self._base_html
                    # Otherwise wiki_html stays None — two-phase boot needed
            finally:
                store.close()

            needs_bake = wiki_html is None

            # Build ephemeral recipe dict (not saved to recipes.json)
            ephemeral_recipe = {
                "id": ephemeral_id,
                "name": f"Template: {bag['name']}",
                "bags": ephemeral_bags,
                "local_only": True,
            }

            # Create WikiWindowAPI for the ephemeral recipe
            wiki_api = WikiWindowAPI(
                ephemeral_id,
                wikis_dir,
                self.wiki_manager,
                self.window_manager,
                s3_manager=self._s3_manager if self._s3_unlocked else None,
                credential_manager=self._credential_manager,
                ephemeral_recipe=ephemeral_recipe,
            )
            wiki_api.is_template_editor = True
            wiki_api._template_bag_id = bag_id

            if needs_bake:
                wiki_api._boot_phase = "loading_screen"

            # Open in new window
            window_title = f"Template: {bag['name']} (v{bag.get('content_version', 1)})"
            window = self.window_manager.create_wiki_window(
                ephemeral_id, wiki_html, window_title, js_api=wiki_api
            )

            if needs_bake:
                # Set _window directly (not set_window()) to avoid premature UI injection
                wiki_api._window = window
                self._start_visible_bake(ephemeral_id, wiki_api, window)

            print(f"[API] Opened template bag '{bag['name']}' for editing")
            return {"status": "success", "bag_id": bag_id, "bag_name": bag["name"]}

        except Exception as e:
            print(f"[API] Error opening template bag: {e}")
            import traceback

            traceback.print_exc()
            raise

    def _get_or_bake_recipe_html(self, recipe_id: str) -> Optional[str]:
        """Get baked recipe HTML from cache. Returns None on cache miss.

        When None is returned, the caller must initiate a two-phase boot
        in the visible window.
        """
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

            print(f"[API] Cache miss for recipe {recipe_id}")

            plugin_tiddlers = self._get_plugin_tiddlers_for_baking(store)

            if not plugin_tiddlers and not plugin_hash:
                print(f"[API] No plugins, using base HTML directly")
                store.update_html_cache(self._base_html, plugin_hash)
                return self._base_html

            # Cache miss with plugins — caller must do two-phase boot
            return None

        finally:
            store.close()

    def _get_plugin_tiddlers_for_baking(self, store: TiddlerStore) -> list:
        """Get plugin/theme/rawmarkup tiddlers for baking."""
        tiddlers = store.get_all_tiddlers_as_list()
        plugin_tiddlers = [
            t
            for t in tiddlers
            if t.get("plugin-type")
            or "$:/tags/RawMarkup" in (t.get("tags") or "")
            or (t.get("title") or "").startswith("$:/themes/")
        ]
        print(f"[API] Found {len(plugin_tiddlers)} plugin tiddlers for baking")
        return plugin_tiddlers

    def _start_visible_bake(self, recipe_id: str, wiki_api, window):
        """Kick off two-phase boot bake in a background thread.

        Args:
            recipe_id: The recipe UUID
            wiki_api: WikiWindowAPI instance (has receive_baked_html, _bake_event, etc.)
            window: The visible pywebview window
        """

        def do_bake():
            try:
                # Use wiki_api's already-configured tiddler store
                store = wiki_api._tiddler_store
                plugin_tiddlers = self._get_plugin_tiddlers_for_baking(store)

                wiki_api._bake_event.clear()
                wiki_api._bake_result = {}

                self.window_manager.bake_in_visible_window(
                    wiki_id=recipe_id,
                    window=window,
                    plugin_tiddlers=plugin_tiddlers,
                    js_api=wiki_api,
                )

                # Wait for bake to complete and navigate to baked HTML
                wiki_api._complete_bake_and_load()
            except Exception as e:
                print(f"[API] Visible bake failed: {e}")
                import traceback

                traceback.print_exc()
                wiki_api._boot_phase = "ready"

        threading.Thread(target=do_bake, daemon=True).start()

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
                access_key,
                secret_key,
                bucket,
                region,
                master_password,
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

            unlock_result = self._unlock_s3_internal(
                master_password, sync_registry=False
            )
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
            result.append(
                {
                    **recipe,
                    "s3_enabled": s3_config.get("s3_enabled", False),
                    "local_only": recipe.get("local_only", False),
                    "last_sync": s3_config.get("last_registry_sync"),
                }
            )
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
                if (
                    not config.get("s3_enabled")
                    and pull_result.get("added_recipes", 0) > 0
                ):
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

    debug = os.environ.get("PYWEBVIEW_DEBUG", "").lower() in ("1", "true")

    def _patch_qt_inspector_crash():
        """Patch pywebview Qt backend to avoid KeyError on debug inspector close."""
        try:
            from webview.platforms import qt as qt_platform
            _orig_close = qt_platform.BrowserView.closeEvent

            def _safe_close(self, event):
                try:
                    _orig_close(self, event)
                except KeyError:
                    event.accept()

            qt_platform.BrowserView.closeEvent = _safe_close
        except Exception:
            pass

    webview.start(
        _patch_qt_inspector_crash if debug else None,
        gui="qt", debug=debug, ssl=False,
    )


if __name__ == "__main__":
    main()
