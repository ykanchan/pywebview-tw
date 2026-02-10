/*\
title: $:/plugins/ykanchan/TWikiAppPlugin/sidebar-conflicts.js
type: application/javascript
module-type: startup

Populates the Conflicts sidebar tab with conflict tiddlers

\*/

"use strict";

exports.name = "sidebar-conflicts";
exports.platforms = ["browser"];
exports.after = ["startup"];
exports.synchronous = false;

/**
 * Format timestamp for display
 */
function formatTimestamp(isoTimestamp) {
    if (!isoTimestamp) return "";

    var date = new Date(isoTimestamp);
    var now = new Date();
    var diffMs = now - date;
    var diffMins = Math.floor(diffMs / 60000);
    var diffHours = Math.floor(diffMs / 3600000);
    var diffDays = Math.floor(diffMs / 86400000);

    if (diffMins < 1) {
        return "Just now";
    } else if (diffMins < 60) {
        return diffMins + "m ago";
    } else if (diffHours < 24) {
        return diffHours + "h ago";
    } else if (diffDays < 7) {
        return diffDays + "d ago";
    } else {
        return date.toLocaleDateString();
    }
}

/**
 * Escape HTML
 */
function escapeHtml(str) {
    if (!str) return "";
    return str
        .replace(/&/g, "&amp;")
        .replace(/</g, "&lt;")
        .replace(/>/g, "&gt;")
        .replace(/"/g, "&quot;");
}

/**
 * Load and render conflict tiddlers
 */
function loadConflicts() {
    var container = document.getElementById("sidebar-conflicts");
    if (!container) return;

    // Find all tiddlers with $:/tags/SyncConflict tag
    var conflictTiddlers = $tw.wiki.filterTiddlers("[tag[$:/tags/SyncConflict]]");

    if (!conflictTiddlers || conflictTiddlers.length === 0) {
        container.innerHTML = '<div class="tc-sidebar-conflicts-empty">' +
            '<span class="tc-sidebar-conflicts-empty-icon">\u2713</span>' +
            '<span>No conflicts</span>' +
            '</div>';
        return;
    }

    var html = '<div class="tc-sidebar-conflicts-list">';
    conflictTiddlers.forEach(function(conflictTitle) {
        var tiddler = $tw.wiki.getTiddler(conflictTitle);
        if (!tiddler) return;

        var fields = tiddler.fields;
        var originalTitle = fields["conflict-original-title"] || "Unknown";
        var detectedAt = fields["conflict-detected"] || fields.modified;

        html += '<div class="tc-sidebar-conflict-item" data-conflict="' + escapeHtml(conflictTitle) + '" data-original="' + escapeHtml(originalTitle) + '">';
        html += '<span class="tc-sidebar-conflict-icon">\u26A0</span>';
        html += '<div class="tc-sidebar-conflict-content">';
        html += '<div class="tc-sidebar-conflict-title">' + escapeHtml(originalTitle) + '</div>';
        html += '<div class="tc-sidebar-conflict-meta">';
        html += '<span class="tc-sidebar-conflict-time">' + formatTimestamp(detectedAt) + '</span>';
        html += '</div>';
        html += '</div>';
        html += '</div>';
    });
    html += '</div>';

    // Add resolve all button if there are conflicts
    html += '<div class="tc-sidebar-conflicts-actions">';
    html += '<button class="tc-sidebar-conflicts-dashboard-btn">Open Dashboard</button>';
    html += '</div>';

    container.innerHTML = html;

    // Attach click handlers
    container.querySelectorAll(".tc-sidebar-conflict-item").forEach(function(item) {
        item.onclick = function() {
            var conflictTitle = item.getAttribute("data-conflict");
            var originalTitle = item.getAttribute("data-original");
            // Open both tiddlers for comparison
            $tw.wiki.addToStory(originalTitle);
            $tw.wiki.addToStory(conflictTitle);
            $tw.rootWidget.dispatchEvent({
                type: "tm-navigate",
                navigateTo: conflictTitle
            });
        };
    });

    var dashboardBtn = container.querySelector(".tc-sidebar-conflicts-dashboard-btn");
    if (dashboardBtn) {
        dashboardBtn.onclick = function() {
            $tw.rootWidget.dispatchEvent({
                type: "tm-show-conflict-dashboard"
            });
        };
    }
}

/**
 * Update the conflict count badge in the sidebar tab caption
 */
function updateConflictBadge() {
    var conflictTiddlers = $tw.wiki.filterTiddlers("[tag[$:/tags/SyncConflict]]");
    var count = conflictTiddlers ? conflictTiddlers.length : 0;

    // Update the caption tiddler with the count
    var captionTiddler = $tw.wiki.getTiddler("$:/plugins/ykanchan/TWikiAppPlugin/ui/SideBar/Conflicts/Caption");
    if (captionTiddler) {
        // The caption uses a filter to count, so it will auto-update
        // But we can also dispatch a refresh
        $tw.wiki.setText("$:/state/sidebar-conflicts-count", "text", null, String(count));
    }
}

/**
 * Initialize the sidebar conflicts
 */
exports.startup = function() {
    // Wait for DOM to be ready
    if (document.readyState === "loading") {
        document.addEventListener("DOMContentLoaded", init);
    } else {
        init();
    }
};

function init() {
    // Listen for refresh message
    $tw.rootWidget.addEventListener("tm-refresh-conflicts", function() {
        loadConflicts();
        updateConflictBadge();
        return false;
    });

    // Listen for wiki changes to update conflict list
    $tw.wiki.addEventListener("change", function(changes) {
        // Check if any conflict-related tiddlers changed
        var shouldRefresh = false;
        for (var title in changes) {
            if (title.indexOf("[CONFLICT]") !== -1 ||
                (changes[title].modified && $tw.wiki.getTiddler(title) &&
                 $tw.wiki.getTiddler(title).fields.tags &&
                 $tw.wiki.getTiddler(title).fields.tags.indexOf("$:/tags/SyncConflict") !== -1)) {
                shouldRefresh = true;
                break;
            }
        }
        if (shouldRefresh) {
            var container = document.getElementById("sidebar-conflicts");
            if (container && container.offsetParent !== null) {
                loadConflicts();
                updateConflictBadge();
            }
        }
    });

    // Use MutationObserver to detect when the tab becomes visible
    var observer = new MutationObserver(function(mutations) {
        var container = document.getElementById("sidebar-conflicts");
        if (container && container.offsetParent !== null) {
            loadConflicts();
        }
    });

    // Observe the sidebar for changes
    var sidebar = document.querySelector(".tc-sidebar-scrollable");
    if (sidebar) {
        observer.observe(sidebar, { childList: true, subtree: true });
    }

    // Initial load with a small delay
    setTimeout(function() {
        loadConflicts();
        updateConflictBadge();
    }, 1000);

    // Refresh periodically when tab is visible (every 30 seconds)
    setInterval(function() {
        var container = document.getElementById("sidebar-conflicts");
        if (container && container.offsetParent !== null) {
            loadConflicts();
            updateConflictBadge();
        }
    }, 30000);
}
