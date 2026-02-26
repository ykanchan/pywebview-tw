"""WikiWindowAPI — per-recipe window API for TiddlyWiki.

Each wiki window gets its own instance. Handles tiddler CRUD,
S3 sync, plugin rebaking, and TiddlyWiki JS integration.

Extracted from main.py to allow import from child processes
without pulling in the full MultiWikiApp.
"""

import json
import threading
from pathlib import Path
from typing import Optional

from api.tiddler_store import TiddlerStore
from api.sync_coordinator import SyncCoordinator


class WikiWindowAPI:
    """API for individual recipe windows — each window gets its own instance.

    Handles recipe-aware tiddler operations with bag-based write routing.
    """

    def __init__(
        self,
        recipe_id: str,
        wiki_dir: str,
        wiki_manager,
        window_manager,
        s3_manager=None,
        credential_manager=None,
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
        print(f"[WikiWindowAPI] TiddlerStore initialized for recipe {recipe_id} with {len(self._recipe_bags)} bag(s)")

        # Template editor flags (set externally for ephemeral template editing)
        self.is_template_editor = False
        self._template_bag_id = None

        # Closed flag — set by cleanup() to stop zombie threads
        self._closed = False

        # Debounced rebake state
        self._rebake_timer: Optional[threading.Timer] = None
        self._rebake_lock = threading.Lock()
        self._bake_ready = threading.Event()
        self._bake_ready.set()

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
            if self._closed:
                print(f"[WikiWindowAPI] Window closed, skipping initial state push")
                return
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
    # Tiddler Sync Adaptor Methods (called by TiddlyWiki syncer)
    # =========================================================================

    def get_updated_tiddlers(
        self, since_timestamp: str = None, current_tiddlers: list = None
    ) -> dict:
        """Get tiddlers modified since a given timestamp.

        When S3 sync is enabled, syncs with S3 first (push pending, pull remote)
        before returning SQLite changes.
        """
        import time as _t; _t0 = _t.monotonic()
        print(f"[WikiWindowAPI] get_updated_tiddlers START (closed={self._closed})")
        try:
            s3_sync_result = None
            if self._sync_coordinator and not self._closed:
                try:
                    s3_sync_result = self._sync_coordinator.sync_and_get_changes()
                    print(f"[WikiWindowAPI] S3 sync took {(_t.monotonic()-_t0)*1000:.0f}ms")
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

            print(f"[WikiWindowAPI] get_updated_tiddlers END in {(_t.monotonic()-_t0)*1000:.0f}ms")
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
        import time as _t; _t0 = _t.monotonic()
        try:
            # Determine target bag
            bag_id = self._tiddler_store.get_writable_bag_for_tiddler(title)
            if not bag_id:
                return {"success": False, "error": "Read-only recipe: no writable bag"}

            source = "conflict" if title == "$:/SyncOverwriteLog" else "tiddlywiki"
            result = self._tiddler_store.put_tiddler(
                title, tiddler_json, source=source, bag_id=bag_id
            )
            elapsed = (_t.monotonic()-_t0)*1000
            if elapsed > 100:
                print(f"[WikiWindowAPI] put_tiddler '{title}' SLOW: {elapsed:.0f}ms")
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
                    return {"success": False, "error": "Cannot delete from template bag"}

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
                    print(f"[WikiWindowAPI] HTML uploaded to S3 for recipe {self.recipe_id}")
                except Exception as s3_error:
                    print(f"[WikiWindowAPI] S3 HTML upload failed (non-fatal): {s3_error}")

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
                print(f"[WikiWindowAPI] Local-only recipe with no remote bags, skipping sync init")
                return

        mode = "pull-only (local)" if is_local_only else "full"
        print(f"[WikiWindowAPI] Initializing S3 sync ({mode}) for recipe {self.recipe_id}")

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
                    if self._closed:
                        return
                    flush_result = self._sync_coordinator.flush_unsynced_to_s3()
                    if flush_result["pushed"] > 0:
                        print(f"[WikiWindowAPI] Flushed {flush_result['pushed']} local tiddlers to S3")
                except Exception as e:
                    print(f"[WikiWindowAPI] Flush unsynced failed (non-fatal): {e}")
            threading.Thread(target=_flush, daemon=True).start()

    def _on_tiddler_change(self, event: str, title: str, data: Optional[str] = None):
        """Handle tiddler change events for S3 sync and plugin rebake."""
        if self._closed:
            return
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
            is_plugin = title.startswith("$:/plugins/") or title.startswith("$:/themes/")

        if is_plugin:
            print(f"[WikiWindowAPI] Plugin tiddler changed, scheduling rebake: {title}")
            self._schedule_rebake()

    def _get_bag_access(self, bag_id: str) -> str:
        """Get the access mode of a bag in this recipe."""
        for bag_ref in self._recipe_bags:
            if bag_ref["bag_id"] == bag_id:
                return bag_ref.get("access", "private")
        return "private"

    # =========================================================================
    # Debounced Rebake
    # =========================================================================

    def _schedule_rebake(self):
        """Schedule a debounced rebake (3s after last plugin change)."""
        self._bake_ready.clear()
        if self._rebake_timer:
            self._rebake_timer.cancel()
        self._rebake_timer = threading.Timer(3.0, self._do_rebake)
        self._rebake_timer.daemon = True
        self._rebake_timer.start()

    def _do_rebake(self):
        """Run hidden boot bake and update the wiki window temp file."""
        if self._closed:
            return
        with self._rebake_lock:
            try:
                print(f"[WikiWindowAPI] Rebake starting for recipe {self.recipe_id}")

                tiddlers = self._tiddler_store.get_all_tiddlers_as_list()
                plugin_tiddlers = [
                    t for t in tiddlers
                    if t.get("plugin-type")
                    or "$:/tags/RawMarkup" in (t.get("tags") or "")
                    or (t.get("title") or "").startswith("$:/themes/")
                ]

                plugin_hash = self._tiddler_store.compute_plugin_hash()

                baked_html = self._window_manager.bake_wiki_html(
                    plugin_tiddlers=plugin_tiddlers,
                    tiddler_store=self._tiddler_store,
                    plugin_hash=plugin_hash,
                )

                print(f"[WikiWindowAPI] Rebake complete ({len(baked_html)} bytes)")
                self._window_manager.update_wiki_temp_file(self.recipe_id, baked_html)

            except Exception as e:
                print(f"[WikiWindowAPI] Rebake failed: {e}")
                import traceback
                traceback.print_exc()
            finally:
                self._bake_ready.set()

    # =========================================================================
    # TiddlyWiki JS Integration
    # =========================================================================

    def _inject_tiddler_to_tiddlywiki(self, title: str):
        """Push a tiddler from SQLite into TiddlyWiki via evaluate_js."""
        if self._closed or not self._window:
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
        if self._closed or not self._window:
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
        if self._closed or not self._window:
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
        if self._closed or not self._window:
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
        """Inject TiddlyWiki tiddlers for the move-tiddler UI."""
        if self._closed or not self._window:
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
            bag_list.append({
                "bag_id": bag_ref["bag_id"],
                "bag_name": bag_meta["name"] if bag_meta else "Unknown",
                "access": bag_ref["access"],
            })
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
            print(f"[WikiWindowAPI] Move tiddler widget injected ({len(writable_bags)} writable bags)")
        except Exception as e:
            print(f"[WikiWindowAPI] Error injecting move widget: {e}")

    # =========================================================================
    # Sync Controls Injection
    # =========================================================================

    def _inject_sync_controls(self):
        """Inject TiddlyWiki tiddlers for sync polling interval and Sync Now button."""
        if self._closed or not self._window:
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
            print("[WikiWindowAPI] Sync controls injected (120s interval + Sync Now button)")
        except Exception as e:
            print(f"[WikiWindowAPI] Error injecting sync controls: {e}")

    # =========================================================================
    # Template Editor Controls Injection
    # =========================================================================

    def _inject_template_editor_controls(self):
        """Inject Release Version button into TiddlyWiki page controls."""
        if self._closed or not self._window or not self._template_bag_id:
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
            print(f"[WikiWindowAPI] Template editor controls injected (v{current_version})")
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

    def cleanup(self):
        """Full cleanup when the wiki window is closed.

        Stops sync, cancels timers, unregisters callbacks, and nulls the
        window reference so zombie threads cannot call evaluate_js on the
        destroyed window (which blocks the main thread on macOS).
        """
        print(f"[WikiWindowAPI] Cleanup starting for recipe {self.recipe_id}")
        self._closed = True

        # Null the window first — guards in evaluate_js helpers check this
        self._window = None

        # Cancel any pending rebake timer
        if self._rebake_timer:
            self._rebake_timer.cancel()
            self._rebake_timer = None
        self._bake_ready.set()  # Unblock anything waiting on rebake

        # Unregister tiddler change callback from TiddlerStore
        if self._tiddler_store:
            self._tiddler_store.unregister_sync_callback(self._on_tiddler_change)

        # Stop sync coordinator — set _stopped first to abort any in-flight sync,
        # then null callbacks so even if a running method reaches a callback it no-ops
        if self._sync_coordinator:
            self._sync_coordinator._stopped = True
            self._sync_coordinator._on_status_change = None
            self._sync_coordinator._on_notification = None
            self._sync_coordinator._on_sync_log = None
            self._sync_coordinator._on_error = None
            self._sync_coordinator = None

        print(f"[WikiWindowAPI] Cleanup complete for recipe {self.recipe_id}")

    def stop_sync(self):
        """Clean up sync coordinator (called when window closes)."""
        if self._sync_coordinator:
            print(f"[WikiWindowAPI] Cleaning up S3 sync for recipe {self.recipe_id}")
            self._sync_coordinator = None

    # =========================================================================
    # Template Bag Editor
    # =========================================================================

    def release_version(self) -> dict:
        """Release a new version of the template bag being edited."""
        if not getattr(self, 'is_template_editor', False):
            return {"error": "Not a template editor"}

        bag_id = getattr(self, '_template_bag_id', None)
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
                        etag = self._s3_manager.upload_tiddler(bag_id, title, tiddler_json)
                        self._tiddler_store.update_etag_cache(
                            bag_id, title,
                            local_etag=etag, remote_etag=etag,
                            sync_status="synced",
                        )
                        pushed += 1
                    except Exception as e:
                        print(f"[WikiWindowAPI] Failed to push tiddler '{title}': {e}")

                # Upload updated metadata
                self._s3_manager.upload_bag_metadata(bag_id, bag)
                print(f"[WikiWindowAPI] Released template v{new_version}: pushed {pushed} tiddlers")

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
            result.append({
                "bag_id": bag_ref["bag_id"],
                "bag_name": bag_meta["name"] if bag_meta else "Unknown",
                "access": bag_ref["access"],
                "priority": bag_ref["priority"],
            })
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
        """Move a tiddler from its current bag to a different bag."""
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

            result = self._tiddler_store.move_tiddler(title, source_bag_id, target_bag_id)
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
            print(f"[WikiWindowAPI] Moved '{title}' from '{source_meta['name'] if source_meta else source_bag_id}' to '{target_meta['name'] if target_meta else target_bag_id}'")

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
        self, title: str, version_id_old: str, version_id_new: str,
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
