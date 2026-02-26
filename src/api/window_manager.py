"""Window management module for handling multiple pywebview windows."""

import webview
import json
import time
import tempfile
import threading
from typing import Dict, List, Optional


class WindowManager:
    """Manages multiple pywebview windows for wiki viewing."""

    def __init__(self, base_html: str = None, wikis_dir: str = None):
        """Initialize WindowManager.

        Args:
            base_html: Content of the base TiddlyWiki HTML template.
            wikis_dir: Absolute path to the wikis directory. Temp HTML files
                       are written here so relative asset paths resolve correctly.
        """
        self.wiki_windows: Dict[str, webview.Window] = {}
        self.main_window: Optional[webview.Window] = None
        self.base_html: Optional[str] = base_html
        self.wikis_dir: Optional[str] = wikis_dir
        self._temp_files: Dict[str, tempfile.NamedTemporaryFile] = {}

    def set_main_window(self, window: webview.Window):
        """Set the main application window.

        Args:
            window: The main pywebview window instance
        """
        self.main_window = window

    @staticmethod
    def _get_loading_screen_html() -> str:
        """Return a simple loading screen HTML page with spinner."""
        return """<!DOCTYPE html>
<html>
<head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"></head>
<body style="margin:0;display:flex;align-items:center;justify-content:center;height:100vh;
             font-family:-apple-system,BlinkMacSystemFont,sans-serif;background:#f8f8f8;">
<div style="text-align:center;">
  <h2 style="color:#333;">Loading Wiki...</h2>
  <p style="color:#666;">Building with plugins. This may take a moment.</p>
  <div style="margin:20px auto;width:40px;height:40px;border:4px solid #ddd;
              border-top-color:#666;border-radius:50%;animation:spin 1s linear infinite;"></div>
</div>
<style>@keyframes spin{to{transform:rotate(360deg)}}</style>
</body></html>"""

    def _inject_tiddlers_and_boot(self, window: webview.Window, js_api):
        """Inject tiddlers from SQLite into TiddlyWiki and trigger boot.

        This method is called after the window has loaded. It runs in a
        separate thread with a small delay to ensure the page is fully ready.

        Args:
            window: The webview window instance
            js_api: The API object with access to _tiddler_store
        """

        def do_injection():
            # Small delay to ensure the page DOM is fully ready
            time.sleep(0.5)

            try:
                print("[WindowManager] Injecting tiddlers and booting TiddlyWiki...")

                # Get tiddlers from SQLite
                if js_api and hasattr(js_api, "_tiddler_store"):
                    tiddlers = js_api._tiddler_store.get_all_tiddlers_as_list()
                    print(
                        f"[WindowManager] Retrieved {len(tiddlers)} tiddlers from SQLite"
                    )

                    # Convert tiddlers list to JSON string
                    tiddlers_json = json.dumps(tiddlers, ensure_ascii=False)

                    # JavaScript code to inject tiddlers and boot TiddlyWiki
                    # Includes check to prevent double boot
                    js_code = f"""
                    (function() {{
                        try {{
                            // Check if TiddlyWiki is already booted
                            if (window.$tw && $tw.wiki && $tw.wiki.getTiddlers) {{
                                console.log('[PyWebView] TiddlyWiki already booted, skipping');
                                return 'SKIPPED: TiddlyWiki already booted';
                            }}

                            // Parse tiddlers from JSON
                            var tiddlers = {tiddlers_json};

                            // Ensure $tw.preloadTiddlers exists
                            if (window.$tw && $tw.preloadTiddlers) {{
                                // Push each tiddler to preloadTiddlers array
                                tiddlers.forEach(function(tiddler) {{
                                    $tw.preloadTiddlers.push(tiddler);
                                }});

                                console.log('[PyWebView] Injected ' + tiddlers.length + ' tiddlers');

                                // Boot TiddlyWiki if not already booted
                                if ($tw.boot && typeof $tw.boot.boot === 'function') {{
                                    $tw.boot.boot();
                                    console.log('[PyWebView] TiddlyWiki booted successfully');
                                    return 'SUCCESS: Injected ' + tiddlers.length + ' tiddlers and booted TiddlyWiki';
                                }} else {{
                                    console.error('[PyWebView] $tw.boot.boot() not found');
                                    return 'ERROR: $tw.boot.boot() not found';
                                }}
                            }} else {{
                                console.error('[PyWebView] $tw.preloadTiddlers not found');
                                return 'ERROR: $tw.preloadTiddlers not found';
                            }}
                        }} catch (e) {{
                            console.error('[PyWebView] Error injecting tiddlers:', e);
                            return 'ERROR: ' + e.message;
                        }}
                    }})();
                    """

                    # Execute the JavaScript
                    result = window.evaluate_js(js_code)
                    print(f"[WindowManager] Injection result: {result}")
                else:
                    print(
                        "[WindowManager] No tiddler store available, booting TiddlyWiki without injection"
                    )
                    # Just boot TiddlyWiki without injecting tiddlers (with double-boot check)
                    window.evaluate_js(
                        """
                        if (window.$tw && $tw.wiki && $tw.wiki.getTiddlers) {
                            console.log('[PyWebView] TiddlyWiki already booted, skipping');
                        } else if (window.$tw && $tw.boot && $tw.boot.boot) {
                            $tw.boot.boot();
                        }
                        """
                    )

            except Exception as e:
                print(f"[WindowManager] Error during tiddler injection: {e}")
                import traceback

                traceback.print_exc()
                # Try to boot anyway with double-boot check
                try:
                    window.evaluate_js(
                        """
                        if (window.$tw && $tw.wiki && $tw.wiki.getTiddlers) {
                            console.log('[PyWebView] TiddlyWiki already booted, skipping');
                        } else if (window.$tw && $tw.boot && $tw.boot.boot) {
                            $tw.boot.boot();
                        }
                        """
                    )
                except Exception as boot_err:
                    print(f"[WindowManager] Boot fallback also failed: {boot_err}")

        # Run injection in a separate thread to avoid blocking
        injection_thread = threading.Thread(target=do_injection, daemon=True)
        injection_thread.start()

    # =========================================================================
    # Two-Phase Boot — Bake in Visible Window
    # =========================================================================

    def bake_in_visible_window(
        self,
        wiki_id: str,
        window: webview.Window,
        plugin_tiddlers: list,
        js_api,
    ):
        """Start baking wiki HTML using a visible window (two-phase boot).

        Writes base HTML + plugin boot JS to the wiki's temp file and navigates
        the window. When TiddlyWiki finishes baking, it calls
        js_api.receive_baked_html() which signals js_api._bake_event.

        This method is non-blocking. The caller should wait on
        js_api._bake_event or call js_api._complete_bake_and_load().

        Args:
            wiki_id: UUID (used as key into _temp_files)
            window: The visible pywebview window
            plugin_tiddlers: Plugin tiddlers to preload
            js_api: The WikiWindowAPI instance (has receive_baked_html, _bake_boot_js, etc.)
        """
        if not self.base_html:
            raise RuntimeError("WindowManager has no base_html configured")

        print(f"[WindowManager] Starting visible bake for wiki {wiki_id}")
        print(f"[WindowManager] Preloading {len(plugin_tiddlers)} plugin tiddlers")

        plugin_tiddlers_json = json.dumps(plugin_tiddlers, ensure_ascii=False)

        boot_js = f"""
        (function() {{
            try {{
                var plugins = {plugin_tiddlers_json};
                plugins.forEach(function(t) {{ $tw.preloadTiddlers.push(t); }});

                $tw.boot.boot(function() {{
                    try {{
                        var html = $tw.wiki.renderTiddler(
                            "text/plain",
                            "$:/plugins/ykanchan/TWikiAppPlugin/save/empty-external-js"
                        );
                        pywebview.api.receive_baked_html(html);
                    }} catch(e) {{
                        pywebview.api.receive_error("renderTiddler failed: " + e.message);
                    }}
                }});
            }} catch(e) {{
                pywebview.api.receive_error("boot failed: " + e.message);
            }}
        }})();
        """

        # Store boot JS on the API so on_loaded can inject it
        js_api._bake_boot_js = boot_js
        js_api._boot_phase = "baking"

        # Write base HTML to the existing temp file
        tmp = self._temp_files.get(wiki_id)
        if not tmp:
            print(f"[WindowManager] No temp file for wiki {wiki_id}, creating one")
            tmp = tempfile.NamedTemporaryFile(
                mode='w', suffix='.html', dir=self.wikis_dir, delete=True
            )
            self._temp_files[wiki_id] = tmp

        tmp.seek(0)
        tmp.truncate()
        tmp.write(self.base_html)
        tmp.flush()

        # Navigate — this triggers on_loaded with phase="baking"
        window.load_url(tmp.name)

    # =========================================================================
    # Wiki Window Management
    # =========================================================================

    def create_wiki_window(
        self, wiki_id: str, wiki_html: Optional[str], wiki_name: str, js_api=None
    ) -> webview.Window:
        """Create a new window for a wiki.

        If wiki_html is provided (cache hit), loads it directly.
        If wiki_html is None (cache miss), loads a loading screen.
        The on_loaded handler uses js_api._boot_phase to determine what to do.

        Args:
            wiki_id: UUID of the wiki
            wiki_html: Baked HTML content string, or None for loading screen
            wiki_name: Display name for the wiki
            js_api: Optional API object to expose to the wiki window

        Returns:
            webview.Window: The created window instance
        """
        if wiki_id in self.wiki_windows:
            existing_window = self.wiki_windows[wiki_id]
            try:
                return existing_window
            except:
                del self.wiki_windows[wiki_id]

        print(f"[WindowManager] Creating window for: {wiki_name}")

        # Determine initial HTML content
        initial_html = wiki_html if wiki_html is not None else self._get_loading_screen_html()

        # Write HTML to a temp file so relative paths (e.g. ../../assets/) resolve
        tmp = tempfile.NamedTemporaryFile(
            mode='w', suffix='.html', dir=self.wikis_dir, delete=True
        )
        tmp.write(initial_html)
        tmp.flush()
        self._temp_files[wiki_id] = tmp

        window = webview.create_window(
            title=f"TiddlyWiki - {wiki_name}",
            url=tmp.name,
            width=1200,
            height=800,
            resizable=True,
            js_api=js_api,
            text_select=True,
        )

        if hasattr(webview, "settings"):
            webview.settings["ALLOW_DOWNLOADS"] = True

        def on_closing():
            print(f"[WindowManager] Wiki window closing: {wiki_name} (ID: {wiki_id})")
            if wiki_id in self.wiki_windows:
                del self.wiki_windows[wiki_id]
                print(f"[WindowManager] Removed wiki {wiki_id} from tracking")
            # Close temp file — auto-deletes
            if wiki_id in self._temp_files:
                self._temp_files.pop(wiki_id).close()
                print(f"[WindowManager] Temp file closed for wiki {wiki_id}")

        window.events.closing += on_closing

        def on_loaded():
            phase = js_api._boot_phase if js_api and hasattr(js_api, '_boot_phase') else "ready"
            print(f"[WindowManager] Wiki window loaded: {wiki_name} (phase={phase})")

            if phase == "loading_screen":
                # Loading screen is showing. Bake thread will navigate next.
                pass

            elif phase == "baking":
                # Base HTML loaded. Inject boot JS to trigger baking.
                def inject_boot():
                    time.sleep(0.3)  # Brief pause for DOM readiness
                    try:
                        window.evaluate_js(js_api._bake_boot_js)
                    except Exception as e:
                        print(f"[WindowManager] Boot JS injection error: {e}")
                        js_api._bake_result['error'] = str(e)
                        js_api._bake_event.set()
                threading.Thread(target=inject_boot, daemon=True).start()

            elif phase == "baked":
                # Baked HTML loaded. Inject tiddlers and boot.
                js_api._boot_phase = "ready"
                self._inject_tiddlers_and_boot(window, js_api)
                if js_api and hasattr(js_api, "set_window"):
                    js_api.set_window(window)
                    print(f"[WindowManager] Window reference passed to WikiWindowAPI")

            elif phase == "ready":
                # Normal path (cache hit or subsequent reload)
                if js_api and getattr(js_api, '_needs_rebake', False):
                    # Plugin changed since last boot — start two-phase rebake
                    print(f"[WindowManager] Needs rebake, starting two-phase boot")
                    js_api._needs_rebake = False
                    js_api._bake_event.clear()
                    js_api._bake_result = {}
                    js_api._boot_phase = "loading_screen"

                    # Write loading screen to temp file and navigate
                    loading_html = self._get_loading_screen_html()
                    tmp_file = self._temp_files.get(wiki_id)
                    if tmp_file:
                        tmp_file.seek(0)
                        tmp_file.truncate()
                        tmp_file.write(loading_html)
                        tmp_file.flush()
                        window.load_url(tmp_file.name)

                    # Kick off bake in background thread
                    def do_rebake():
                        try:
                            tiddlers = js_api._tiddler_store.get_all_tiddlers_as_list()
                            plugin_tiddlers = [
                                t for t in tiddlers
                                if t.get("plugin-type")
                                or "$:/tags/RawMarkup" in (t.get("tags") or "")
                                or (t.get("title") or "").startswith("$:/themes/")
                            ]
                            self.bake_in_visible_window(
                                wiki_id=wiki_id,
                                window=window,
                                plugin_tiddlers=plugin_tiddlers,
                                js_api=js_api,
                            )
                            js_api._complete_bake_and_load()
                        except Exception as e:
                            print(f"[WindowManager] Rebake failed: {e}")
                            import traceback
                            traceback.print_exc()
                            js_api._boot_phase = "ready"
                    threading.Thread(target=do_rebake, daemon=True).start()
                    return

                self._inject_tiddlers_and_boot(window, js_api)
                if js_api and hasattr(js_api, "set_window"):
                    js_api.set_window(window)
                    print(f"[WindowManager] Window reference passed to WikiWindowAPI")

        window.events.loaded += on_loaded

        self.wiki_windows[wiki_id] = window
        print(f"[WindowManager] Window created and tracked for wiki: {wiki_name}")
        return window

    def load_wiki_html_in_window(
        self,
        window: webview.Window,
        wiki_html: Optional[str],
        js_api=None,
    ):
        """Load wiki HTML into an existing window (used on mobile).

        If wiki_html is None (cache miss), loads a loading screen.
        The on_loaded handler uses js_api._boot_phase state machine.

        Args:
            window: The pywebview window to load into.
            wiki_html: Baked HTML content string, or None for loading screen.
            js_api: API instance for tiddler injection after load.
        """
        # Close previous mobile temp file if any
        if "_mobile" in self._temp_files:
            self._temp_files.pop("_mobile").close()

        # Determine initial HTML content
        initial_html = wiki_html if wiki_html is not None else self._get_loading_screen_html()

        # Write HTML to a temp file so relative paths resolve
        tmp = tempfile.NamedTemporaryFile(
            mode='w', suffix='.html', dir=self.wikis_dir, delete=True
        )
        tmp.write(initial_html)
        tmp.flush()
        self._temp_files["_mobile"] = tmp

        # Use the same wiki_id key for mobile temp file access
        if js_api and hasattr(js_api, 'recipe_id'):
            self._temp_files[js_api.recipe_id] = tmp

        def on_wiki_loaded():
            phase = js_api._boot_phase if js_api and hasattr(js_api, '_boot_phase') else "ready"
            print(f"[WindowManager] Mobile wiki loaded (phase={phase})")

            if phase == "loading_screen":
                pass  # Bake thread will navigate next

            elif phase == "baking":
                def inject_boot():
                    time.sleep(0.3)
                    try:
                        window.evaluate_js(js_api._bake_boot_js)
                    except Exception as e:
                        print(f"[WindowManager] Mobile boot JS error: {e}")
                        js_api._bake_result['error'] = str(e)
                        js_api._bake_event.set()
                threading.Thread(target=inject_boot, daemon=True).start()

            elif phase == "baked":
                js_api._boot_phase = "ready"
                self._inject_tiddlers_and_boot(window, js_api)
                if js_api and hasattr(js_api, "set_window"):
                    js_api.set_window(window)

            elif phase == "ready":
                # Check if plugin changed since last boot → needs rebake
                if js_api and getattr(js_api, '_needs_rebake', False):
                    print(f"[WindowManager] Mobile needs rebake, starting two-phase boot")
                    wiki_id = js_api.recipe_id if hasattr(js_api, 'recipe_id') else "_mobile"
                    js_api._needs_rebake = False
                    js_api._bake_event.clear()
                    js_api._bake_result = {}
                    js_api._boot_phase = "loading_screen"

                    loading_html = self._get_loading_screen_html()
                    tmp_file = self._temp_files.get(wiki_id)
                    if tmp_file:
                        tmp_file.seek(0)
                        tmp_file.truncate()
                        tmp_file.write(loading_html)
                        tmp_file.flush()
                        window.load_url(tmp_file.name)

                    def do_rebake():
                        try:
                            tiddlers = js_api._tiddler_store.get_all_tiddlers_as_list()
                            plugin_tiddlers = [
                                t for t in tiddlers
                                if t.get("plugin-type")
                                or "$:/tags/RawMarkup" in (t.get("tags") or "")
                                or (t.get("title") or "").startswith("$:/themes/")
                            ]
                            self.bake_in_visible_window(
                                wiki_id=wiki_id,
                                window=window,
                                plugin_tiddlers=plugin_tiddlers,
                                js_api=js_api,
                            )
                            js_api._complete_bake_and_load()
                        except Exception as e:
                            print(f"[WindowManager] Mobile rebake failed: {e}")
                            import traceback
                            traceback.print_exc()
                            js_api._boot_phase = "ready"
                    threading.Thread(target=do_rebake, daemon=True).start()
                    return

                self._inject_tiddlers_and_boot(window, js_api)
                if js_api and hasattr(js_api, "set_window"):
                    js_api.set_window(window)

        window.events.loaded += on_wiki_loaded
        window.load_url(tmp.name)

    def update_wiki_temp_file(self, wiki_id: str, wiki_html: str):
        """Overwrite the temp file for a wiki window with new baked HTML.

        The file is updated in-place (same path) so that when the user
        triggers a browser reload (location.reload()), the new HTML is served.
        Does NOT force a window reload — the user controls when to reload.

        Args:
            wiki_id: UUID of the wiki
            wiki_html: New baked HTML content
        """
        tmp = self._temp_files.get(wiki_id)
        if not tmp:
            print(f"[WindowManager] No temp file found for wiki {wiki_id}")
            return

        tmp.seek(0)
        tmp.truncate()
        tmp.write(wiki_html)
        tmp.flush()
        print(f"[WindowManager] Temp file updated in-place for wiki {wiki_id}")

    def close_wiki_window(self, wiki_id: str) -> bool:
        """Close a wiki window.

        Args:
            wiki_id: UUID of the wiki

        Returns:
            bool: True if window was closed successfully
        """
        if wiki_id in self.wiki_windows:
            try:
                del self.wiki_windows[wiki_id]
                return True
            except:
                return False
        return False

    def list_open_windows(self) -> List[str]:
        """List currently open wiki windows.

        Returns:
            list: List of wiki IDs with open windows
        """
        return list(self.wiki_windows.keys())
