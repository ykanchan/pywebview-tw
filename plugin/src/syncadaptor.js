/*\
title: $:/plugins/ykanchan/TWikiAppPlugin/syncadaptor.js
type: application/javascript
module-type: syncadaptor

PyWebView Sync Adaptor - stores tiddlers in SQLite via Python bridge

\*/

"use strict";

// Track PyWebView ready state
var pywebviewReady = false;
var pywebviewReadyTimeout = null;

// Debounce timer for HTML saves (prevents rapid saves during imports)
var htmlSaveTimer = null;
var HTML_SAVE_DELAY = 2000; // 2 seconds delay

// S3 sync status polling
var s3StatusTimer = null;
var S3_STATUS_POLL_INTERVAL = 30000; // 30 seconds

// Check if PyWebView is already available (event may have fired before listener registered)
if (typeof pywebview !== "undefined" && pywebview.api && typeof pywebview.api.get_updated_tiddlers === "function") {
    pywebviewReady = true;
    console.log("[PyWebViewSyncAdaptor] PyWebView already available at script load");
}

// Listen for pywebviewready event
if (typeof window !== "undefined" && !pywebviewReady) {
    window.addEventListener("pywebviewready", function () {
        pywebviewReady = true;
        if (pywebviewReadyTimeout) {
            clearTimeout(pywebviewReadyTimeout);
            pywebviewReadyTimeout = null;
        }
        console.log("[PyWebViewSyncAdaptor] PyWebView is ready (event fired)");
    });

    // Set a timeout in case the event doesn't fire (5 seconds)
    pywebviewReadyTimeout = setTimeout(function () {
        if (!pywebviewReady) {
            console.warn("[PyWebViewSyncAdaptor] pywebviewready event timeout - checking if PyWebView is available anyway");
            // Check if PyWebView is actually available despite no event
            if (typeof pywebview !== "undefined" && pywebview.api && typeof pywebview.api.get_updated_tiddlers === "function") {
                pywebviewReady = true;
                console.log("[PyWebViewSyncAdaptor] PyWebView is available (fallback check)");
            } else {
                console.error("[PyWebViewSyncAdaptor] PyWebView API not available after timeout");
            }
        }
        pywebviewReadyTimeout = null;
    }, 5000);
}

function PyWebViewSyncAdaptor(options) {
    this.wiki = options.wiki;
    this.logger = new $tw.utils.Logger("PyWebViewSyncAdaptor");
}

PyWebViewSyncAdaptor.prototype.name = "pywebview";

PyWebViewSyncAdaptor.prototype.supportsLazyLoading = true;

PyWebViewSyncAdaptor.prototype.isReady = function () {
    return pywebviewReady &&
        typeof pywebview !== "undefined" &&
        pywebview.api &&
        typeof pywebview.api.get_updated_tiddlers === "function";
};

PyWebViewSyncAdaptor.prototype.getUpdatedTiddlers = function (syncer, callback) {
    var self = this;

    if (!this.isReady()) {
        return callback("PyWebView API not available");
    }

    // Get the last sync time from the syncer
    var lastSyncTime = syncer.lastSyncTime || null;

    // Get list of currently loaded tiddler titles from TiddlyWiki
    // This is used for deletion detection - any tiddler in SQLite but not in this list was deleted
    // getTiddlers() returns all non-shadow, non-system tiddlers by default
    var currentTiddlers = $tw.wiki.getTiddlers();

    pywebview.api.get_updated_tiddlers(lastSyncTime, currentTiddlers)
        .then(function (result) {
            // Result format: {modifications: [titles], deletions: [titles]}
            self.logger.log("Retrieved updates: " + result.modifications.length + " modifications, " + result.deletions.length + " deletions");

            // Update last sync time
            syncer.lastSyncTime = new Date().toISOString();

            callback(null, result);
        })
        .catch(function (err) {
            self.logger.log("Error getting updated tiddlers:", err);
            callback(err);
        });
};

PyWebViewSyncAdaptor.prototype.loadTiddler = function (title, callback) {
    var self = this;

    if (!this.isReady()) {
        return callback("PyWebView API not available");
    }

    pywebview.api.get_tiddler(title)
        .then(function (tiddlerJson) {
            if (tiddlerJson) {
                self.logger.log("Loaded tiddler:", title);
                // Parse JSON string to object for TiddlyWiki
                var tiddler = JSON.parse(tiddlerJson);
                callback(null, tiddler);
            } else {
                self.logger.log("Tiddler not found:", title);
                callback(null, null);
            }
        })
        .catch(function (err) {
            self.logger.log("Error loading tiddler:", title, err);
            callback(err);
        });
};

PyWebViewSyncAdaptor.prototype.getTiddlerInfo = function (tiddler) {
    // Return metadata for all tiddlers to track what's been synced
    // This helps with deletion detection
    return {
        synced: true
    };
};

PyWebViewSyncAdaptor.prototype.saveTiddler = function (tiddler, callback, options) {
    var self = this;

    if (!this.isReady()) {
        return callback("PyWebView API not available");
    }

    options = options || {};
    var title = tiddler.fields.title;
    var isSystemTiddler = title.startsWith("$:/");

    // Skip HTML save for StoryList (UI state that changes during navigation)
    var shouldTriggerHtmlSave = isSystemTiddler && title !== "$:/StoryList";

    // Use TiddlyWiki's built-in JSON serialization
    // Send as JSON string directly - no need to parse and re-serialize
    var tiddlerJson = this.wiki.getTiddlerAsJson(title);

    self.logger.log("Saving tiddler:", title, isSystemTiddler ? "(system)" : "");

    pywebview.api.put_tiddler(title, tiddlerJson)
        .then(function (response) {
            self.logger.log("Saved tiddler:", title);

            // If system tiddler (excluding StoryList), trigger debounced HTML save
            if (shouldTriggerHtmlSave) {
                // Clear any existing timer
                if (htmlSaveTimer) {
                    clearTimeout(htmlSaveTimer);
                }

                // Set new timer - only triggers if no more saves within delay period
                htmlSaveTimer = setTimeout(function () {
                    self.logger.log("System tiddler(s) modified - triggering HTML save (debounced)");
                    $tw.rootWidget.dispatchEvent({ type: "tm-save-wiki" });
                    htmlSaveTimer = null;
                }, HTML_SAVE_DELAY);
            }

            callback(null);
        })
        .catch(function (err) {
            self.logger.log("Error saving tiddler:", title, err);
            callback(err);
        });
};

PyWebViewSyncAdaptor.prototype.deleteTiddler = function (title, callback, options) {
    var self = this;

    if (!this.isReady()) {
        return callback("PyWebView API not available");
    }

    pywebview.api.delete_tiddler(title)
        .then(function (response) {
            self.logger.log("Deleted tiddler:", title);
            callback(null);
        })
        .catch(function (err) {
            self.logger.log("Error deleting tiddler:", title, err);
            callback(err);
        });
};

// =========================================================================
// S3 Sync Status and Conflict Handling
// =========================================================================

/**
 * Start polling for S3 sync status
 */
PyWebViewSyncAdaptor.prototype.startS3StatusPolling = function () {
    var self = this;

    if (s3StatusTimer) {
        clearInterval(s3StatusTimer);
    }

    // Initial check
    this.checkS3Status();

    // Start polling
    s3StatusTimer = setInterval(function () {
        self.checkS3Status();
    }, S3_STATUS_POLL_INTERVAL);

    this.logger.log("Started S3 status polling");
};

/**
 * Stop S3 status polling
 */
PyWebViewSyncAdaptor.prototype.stopS3StatusPolling = function () {
    if (s3StatusTimer) {
        clearInterval(s3StatusTimer);
        s3StatusTimer = null;
    }
    this.logger.log("Stopped S3 status polling");
};

/**
 * Check S3 sync status and update status tiddler
 */
PyWebViewSyncAdaptor.prototype.checkS3Status = function () {
    var self = this;

    if (!this.isReady()) {
        return;
    }

    // Check if get_s3_sync_status API exists
    if (typeof pywebview.api.get_s3_sync_status !== "function") {
        return;
    }

    pywebview.api.get_s3_sync_status()
        .then(function (status) {
            // Update status tiddler
            $tw.wiki.addTiddler(new $tw.Tiddler({
                title: "$:/temp/S3SyncStatus",
                text: JSON.stringify(status),
                type: "application/json",
                s3_enabled: status.enabled ? "true" : "false",
                s3_online: status.online ? "true" : "false",
                s3_syncing: status.syncing ? "true" : "false",
                s3_last_sync: status.last_sync || "",
                s3_pending_push: String(status.pending_push || 0),
                s3_conflicts: String(status.conflicts || 0)
            }));

            // Check for conflicts
            if (status.conflicts > 0) {
                self.checkConflicts();
            }
        })
        .catch(function (err) {
            self.logger.log("Error checking S3 status:", err);
        });
};

/**
 * Check for unresolved conflicts
 */
PyWebViewSyncAdaptor.prototype.checkConflicts = function () {
    var self = this;

    if (!this.isReady()) {
        return;
    }

    // Check if get_conflicts API exists
    if (typeof pywebview.api.get_conflicts !== "function") {
        return;
    }

    pywebview.api.get_conflicts()
        .then(function (conflicts) {
            if (conflicts && conflicts.length > 0) {
                self.notifyConflicts(conflicts);
            }
        })
        .catch(function (err) {
            self.logger.log("Error checking conflicts:", err);
        });
};

/**
 * Notify user about sync conflicts
 * @param {Array} conflicts - Array of conflict objects
 */
PyWebViewSyncAdaptor.prototype.notifyConflicts = function (conflicts) {
    var self = this;

    // Update conflicts tiddler
    $tw.wiki.addTiddler(new $tw.Tiddler({
        title: "$:/temp/S3SyncConflicts",
        text: JSON.stringify(conflicts),
        type: "application/json",
        conflict_count: String(conflicts.length),
        conflict_titles: conflicts.map(function (c) { return c.title; }).join(", ")
    }));

    // Create individual conflict tiddlers for each conflict
    conflicts.forEach(function (conflict) {
        $tw.wiki.addTiddler(new $tw.Tiddler({
            title: "$:/temp/S3Conflict/" + conflict.title,
            text: "Sync conflict detected for: " + conflict.title,
            type: "text/vnd.tiddlywiki",
            conflict_title: conflict.title,
            local_modified: conflict.local_modified,
            remote_modified: conflict.remote_modified,
            detected_at: conflict.detected_at,
            local_version: JSON.stringify(conflict.local_version),
            remote_version: JSON.stringify(conflict.remote_version)
        }));
    });

    // Show notification if conflicts were just detected
    var prevConflicts = $tw.wiki.getTiddlerText("$:/temp/S3SyncConflicts.previous_count") || "0";
    if (parseInt(prevConflicts) < conflicts.length) {
        self.logger.log("New sync conflicts detected:", conflicts.length);

        // Store count to avoid repeated notifications
        $tw.wiki.addTiddler(new $tw.Tiddler({
            title: "$:/temp/S3SyncConflicts.previous_count",
            text: String(conflicts.length)
        }));

        // Dispatch notification event
        if ($tw.rootWidget) {
            $tw.rootWidget.dispatchEvent({
                type: "tm-notify",
                param: "$:/temp/S3SyncConflictNotification"
            });
        }
    }
};

/**
 * Resolve a sync conflict
 * @param {string} title - Tiddler title
 * @param {string} resolution - 'keep_local', 'keep_remote', or 'merge'
 */
PyWebViewSyncAdaptor.prototype.resolveConflict = function (title, resolution) {
    var self = this;

    if (!this.isReady()) {
        return Promise.reject("PyWebView API not available");
    }

    if (typeof pywebview.api.resolve_conflict !== "function") {
        return Promise.reject("resolve_conflict API not available");
    }

    return pywebview.api.resolve_conflict(title, resolution)
        .then(function (result) {
            self.logger.log("Resolved conflict for:", title, "resolution:", resolution);

            // Remove conflict tiddler
            $tw.wiki.deleteTiddler("$:/temp/S3Conflict/" + title);

            // Refresh status
            self.checkS3Status();

            // If keeping remote, update the actual tiddler
            if (resolution === "keep_remote" && result.chosen_version) {
                $tw.wiki.addTiddler(new $tw.Tiddler(result.chosen_version));
            }

            return result;
        })
        .catch(function (err) {
            self.logger.log("Error resolving conflict:", title, err);
            throw err;
        });
};

/**
 * Force immediate S3 sync
 */
PyWebViewSyncAdaptor.prototype.forceSync = function () {
    var self = this;

    if (!this.isReady()) {
        return Promise.reject("PyWebView API not available");
    }

    if (typeof pywebview.api.force_sync !== "function") {
        return Promise.reject("force_sync API not available");
    }

    return pywebview.api.force_sync()
        .then(function (status) {
            self.logger.log("Force sync completed");
            self.checkS3Status();
            return status;
        })
        .catch(function (err) {
            self.logger.log("Error in force sync:", err);
            throw err;
        });
};

if ($tw.browser) {
    exports.adaptorClass = PyWebViewSyncAdaptor;

    // Start S3 status polling when wiki is loaded
    $tw.hooks.addHook("th-boot-tiddlers-loaded", function () {
        // Delay to ensure PyWebView is ready
        setTimeout(function () {
            if (pywebviewReady && typeof pywebview !== "undefined" && pywebview.api) {
                var adaptor = new PyWebViewSyncAdaptor({ wiki: $tw.wiki });
                adaptor.startS3StatusPolling();

                // Expose adaptor globally for conflict resolution UI
                $tw.s3SyncAdaptor = adaptor;
            }
        }, 1000);
    });
}
