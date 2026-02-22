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

// S3 sync - Python pushes updates via evaluate_js, no polling needed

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
    this.tiddlerBags = {}; // title -> bag_id mapping for bag-aware tracking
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
            // Result format: {modifications: [titles], deletions: [titles], s3_sync: {...}}
            self.logger.log("Retrieved updates: " + result.modifications.length + " modifications, " + result.deletions.length + " deletions");

            // Log S3 sync status to syncer.logger (shown in sync log modal)
            if (result.s3_sync && syncer.logger) {
                var s3 = result.s3_sync;
                if (s3.online) {
                    if (s3.pushed > 0 || s3.pulled > 0 || s3.conflicts > 0) {
                        syncer.logger.log("S3 sync: " + s3.pushed + " pushed, " + s3.pulled + " pulled" +
                            (s3.conflicts > 0 ? ", " + s3.conflicts + " conflicts" : ""));
                    }
                } else {
                    syncer.logger.log("S3 sync: offline (changes queued)");
                }
                if (s3.errors && s3.errors.length > 0) {
                    s3.errors.forEach(function(err) {
                        syncer.logger.log("S3 error: " + err);
                    });
                }
            }

            // Update last sync time
            syncer.lastSyncTime = new Date().toISOString();

            callback(null, result);
        })
        .catch(function (err) {
            self.logger.log("Error getting updated tiddlers:", err);
            if (syncer.logger) {
                syncer.logger.log("Sync error: " + err);
            }
            callback(err);
        });
};

PyWebViewSyncAdaptor.prototype.loadTiddler = function (title, callback) {
    var self = this;

    if (!this.isReady()) {
        return callback("PyWebView API not available");
    }

    pywebview.api.get_tiddler(title)
        .then(function (result) {
            if (result) {
                self.logger.log("Loaded tiddler:", title, "(bag:", result.bag_id + ")");
                var tiddler = JSON.parse(result.tiddler_json);
                self.tiddlerBags[title] = result.bag_id;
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
    var title = tiddler.fields.title;
    return {
        synced: true,
        bag_id: this.tiddlerBags[title] || null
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
            // Track bag assignment from response
            if (response && response.bag_id) {
                self.tiddlerBags[title] = response.bag_id;
            }
            self.logger.log("Saved tiddler:", title, response && response.bag_id ? "(bag: " + response.bag_id + ")" : "");

            // If system tiddler (excluding StoryList), trigger debounced HTML save
            if (shouldTriggerHtmlSave) {
                // Clear any existing timer
                if (htmlSaveTimer) {
                    clearTimeout(htmlSaveTimer);
                }

                // Set new timer - only triggers if no more saves within delay period
                htmlSaveTimer = setTimeout(function () {
                    self.logger.log("System tiddler(s) modified - triggering HTML save (debounced)");
                    //$tw.rootWidget.dispatchEvent({ type: "tm-save-wiki" });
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
            // Handle readonly bag rejection
            if (response && response.readonly_rejected) {
                self.logger.log("Delete rejected (readonly bag):", title);
                var notifications = require("$:/plugins/ykanchan/TWikiAppPlugin/conflict-notifications.js");
                notifications.showToast({
                    id: "readonly-" + Date.now(),
                    title: title,
                    type: "error",
                    message: "Cannot delete: tiddler is in a read-only bag"
                });
                return callback("Cannot delete from readonly bag");
            }

            // Clean up bag tracking
            delete self.tiddlerBags[title];

            // Handle cascade reveal: a lower-priority version surfaced
            if (response && response.revealed_from_bag) {
                self.logger.log("Cascade reveal:", title, "from bag", response.revealed_from_bag);
                // Re-fetch the now-visible version and inject it into TiddlyWiki
                pywebview.api.get_tiddler(title)
                    .then(function (result) {
                        if (result) {
                            var tiddler = JSON.parse(result.tiddler_json);
                            self.tiddlerBags[title] = result.bag_id;
                            $tw.wiki.addTiddler(new $tw.Tiddler(tiddler));
                            var notifications = require("$:/plugins/ykanchan/TWikiAppPlugin/conflict-notifications.js");
                            notifications.showToast({
                                id: "reveal-" + Date.now(),
                                title: title,
                                type: "undelete",
                                message: "Previous version revealed from a lower-priority bag"
                            });
                        }
                        callback(null);
                    })
                    .catch(function () {
                        callback(null);
                    });
                return;
            }

            self.logger.log("Deleted tiddler:", title);
            callback(null);
        })
        .catch(function (err) {
            self.logger.log("Error deleting tiddler:", title, err);
            callback(err);
        });
};

// =========================================================================
// S3 Sync Methods
// Note: Python pushes status updates via evaluate_js
// Uses last-write-wins - no conflict resolution needed
// =========================================================================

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
            // Python will push status update via evaluate_js
            return status;
        })
        .catch(function (err) {
            self.logger.log("Error in force sync:", err);
            throw err;
        });
};

// =========================================================================
// Version History Methods
// =========================================================================

/**
 * Get version history for a tiddler from S3
 * @param {string} title - Tiddler title
 * @param {number} limit - Maximum number of versions to return (default: 20)
 * @returns {Promise<Array>} Array of version metadata objects
 */
PyWebViewSyncAdaptor.prototype.getTiddlerVersionHistory = function (title, limit) {
    var self = this;
    limit = limit || 20;

    if (!this.isReady()) {
        return Promise.reject("PyWebView API not available");
    }

    if (typeof pywebview.api.get_tiddler_version_history !== "function") {
        return Promise.reject("get_tiddler_version_history API not available");
    }

    return pywebview.api.get_tiddler_version_history(title, limit)
        .then(function (result) {
            if (result.error) {
                throw new Error(result.error);
            }
            self.logger.log("Got version history for:", title, result.versions.length, "versions");
            return result.versions;
        })
        .catch(function (err) {
            self.logger.log("Error getting version history for:", title, err);
            throw err;
        });
};

/**
 * Get a specific version of a tiddler from S3
 * @param {string} title - Tiddler title
 * @param {string} versionId - S3 VersionId to retrieve
 * @returns {Promise<Object>} Tiddler object
 */
PyWebViewSyncAdaptor.prototype.getTiddlerVersion = function (title, versionId) {
    var self = this;

    if (!this.isReady()) {
        return Promise.reject("PyWebView API not available");
    }

    if (typeof pywebview.api.get_tiddler_version !== "function") {
        return Promise.reject("get_tiddler_version API not available");
    }

    return pywebview.api.get_tiddler_version(title, versionId)
        .then(function (result) {
            if (result.error) {
                throw new Error(result.error);
            }
            self.logger.log("Got version:", title, versionId);
            // Return the tiddler object directly
            return result.tiddler;
        })
        .catch(function (err) {
            self.logger.log("Error getting version:", title, versionId, err);
            throw err;
        });
};

/**
 * Compare two versions of a tiddler
 * @param {string} title - Tiddler title
 * @param {string} versionIdOld - VersionId of older version
 * @param {string} versionIdNew - VersionId of newer version
 * @returns {Promise<Object>} Comparison result with old, new, and change flags
 */
PyWebViewSyncAdaptor.prototype.compareTiddlerVersions = function (title, versionIdOld, versionIdNew) {
    var self = this;

    if (!this.isReady()) {
        return Promise.reject("PyWebView API not available");
    }

    if (typeof pywebview.api.compare_tiddler_versions !== "function") {
        return Promise.reject("compare_tiddler_versions API not available");
    }

    return pywebview.api.compare_tiddler_versions(title, versionIdOld, versionIdNew)
        .then(function (result) {
            if (result.error) {
                throw new Error(result.error);
            }
            self.logger.log("Compared versions for:", title);
            return result;
        })
        .catch(function (err) {
            self.logger.log("Error comparing versions for:", title, err);
            throw err;
        });
};

/**
 * Get a text diff between two versions of a tiddler
 * @param {string} title - Tiddler title
 * @param {string} versionIdOld - S3 VersionId of older version
 * @param {string} versionIdNew - S3 VersionId of newer version
 * @param {string} format - 'unified' or 'html'
 * @returns {Promise<Object>} Diff result with 'diff', 'format', 'text_changed'
 */
PyWebViewSyncAdaptor.prototype.diffTiddlerVersions = function (title, versionIdOld, versionIdNew, format) {
    var self = this;

    if (!this.isReady()) {
        return Promise.reject("PyWebView API not available");
    }

    if (typeof pywebview.api.diff_tiddler_versions !== "function") {
        return Promise.reject("diff_tiddler_versions API not available");
    }

    return pywebview.api.diff_tiddler_versions(title, versionIdOld, versionIdNew, format || 'unified')
        .then(function (result) {
            if (result.error) {
                throw new Error(result.error);
            }
            self.logger.log("Diffed versions for:", title, "format:", format);
            return result;
        })
        .catch(function (err) {
            self.logger.log("Error diffing versions for:", title, err);
            throw err;
        });
};

/**
 * Restore a tiddler to a specific version from S3
 * @param {string} title - Tiddler title (may be phantom tiddler)
 * @param {string} versionId - S3 VersionId to restore from
 * @returns {Promise<Object>} Result with restored tiddler
 */
PyWebViewSyncAdaptor.prototype.restoreTiddlerFromVersion = function (title, versionId) {
    var self = this;

    if (!this.isReady()) {
        return Promise.reject("PyWebView API not available");
    }

    if (typeof pywebview.api.get_tiddler_version !== "function") {
        return Promise.reject("get_tiddler_version API not available");
    }

    // Check if this is a phantom tiddler
    var isPhantom = title.startsWith('$:/DeletedTiddlers/');
    var restoreTitle = isPhantom ? title.substring(18) : title;

    return pywebview.api.get_tiddler_version(title, versionId)
        .then(function (result) {
            if (result.error) {
                throw new Error(result.error);
            }

            // Update the tiddler title to the restore title
            var tiddlerData = result.tiddler;
            tiddlerData.title = restoreTitle;

            // Add the restored tiddler to TiddlyWiki's store
            // This triggers: TiddlyWiki -> syncadaptor.saveTiddler -> SQLite -> S3
            $tw.wiki.addTiddler(new $tw.Tiddler(tiddlerData));
            self.logger.log("Restored tiddler to TiddlyWiki:", restoreTitle, "from version:", versionId);

            // If this was a phantom tiddler, delete it from TiddlyWiki
            if (isPhantom) {
                $tw.wiki.deleteTiddler(title);
                self.logger.log("Deleted phantom tiddler:", title);
            }

            // TiddlyWiki automatically refreshes UI after addTiddler/deleteTiddler
            // No manual refresh() call needed

            return {
                success: true,
                restored_title: restoreTitle,
                version_id: versionId
            };
        })
        .catch(function (err) {
            self.logger.log("Error restoring version:", title, versionId, err);
            throw err;
        });
};

if ($tw.browser) {
    exports.adaptorClass = PyWebViewSyncAdaptor;

    // Listen for version history message
    $tw.rootWidget.addEventListener("tm-show-version-history", function(event) {
        var tiddlerTitle = event.param || event.tiddlerTitle;
        if (tiddlerTitle) {
            var versionHistory = require("$:/plugins/ykanchan/TWikiAppPlugin/version-history-modal.js");
            versionHistory.showVersionHistory(tiddlerTitle);
        }
        return false;
    });

    // Listen for sync-notification custom event from Python
    document.addEventListener("sync-notification", function(event) {
        var notification = event.detail;
        if (notification) {
            var notificationHandler = require("$:/plugins/ykanchan/TWikiAppPlugin/conflict-notifications.js");
            // Use longer duration for overwrite notifications
            var duration = notification.type === "overwrite" ? 8000 : undefined;
            notificationHandler.showToast(notification, duration);
        }
    });
}
