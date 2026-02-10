/*\
title: $:/plugins/ykanchan/TWikiAppPlugin/conflict-dashboard-modal.js
type: application/javascript
module-type: library

Conflict Dashboard Modal - shows and manages sync conflicts

\*/

"use strict";

// Modal state
var modalElement = null;

/**
 * Format timestamp for display
 * @param {string} isoTimestamp - ISO format timestamp
 * @returns {string} Formatted timestamp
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
 * Create the modal HTML structure
 * @returns {HTMLElement} Modal element
 */
function createModal() {
    var modal = document.createElement("div");
    modal.className = "conflict-modal-overlay";
    modal.innerHTML = [
        '<div class="conflict-modal">',
        '  <div class="conflict-header">',
        '    <h2>Sync Conflicts</h2>',
        '    <button class="conflict-close" aria-label="Close">\u00D7</button>',
        '  </div>',
        '  <div class="conflict-description">',
        '    <p>These tiddlers have sync conflicts. Your local changes were saved as [CONFLICT] tiddlers.</p>',
        '    <p>Compare versions and resolve each conflict by keeping one version or merging manually.</p>',
        '  </div>',
        '  <div class="conflict-content">',
        '    <div class="conflict-loading">Loading conflicts...</div>',
        '  </div>',
        '  <div class="conflict-footer">',
        '    <button class="conflict-view-log">View Sync Log</button>',
        '    <button class="conflict-close-btn">Close</button>',
        '  </div>',
        '</div>'
    ].join("\n");

    // Close button handlers
    modal.querySelector(".conflict-close").onclick = function () {
        closeModal();
    };

    modal.querySelector(".conflict-close-btn").onclick = function () {
        closeModal();
    };

    // Click outside to close
    modal.onclick = function (e) {
        if (e.target === modal) {
            closeModal();
        }
    };

    // View sync log button
    modal.querySelector(".conflict-view-log").onclick = function () {
        closeModal();
        $tw.rootWidget.dispatchEvent({
            type: "tm-show-sync-audit-log"
        });
    };

    // Escape key to close
    document.addEventListener("keydown", function (e) {
        if (e.key === "Escape" && modalElement) {
            closeModal();
        }
    });

    return modal;
}

/**
 * Load and display conflicts
 */
function loadConflicts() {
    if (!modalElement) return;

    var content = modalElement.querySelector(".conflict-content");

    // Find all tiddlers with $:/tags/SyncConflict tag
    var conflictTiddlers = $tw.wiki.filterTiddlers("[tag[$:/tags/SyncConflict]]");

    if (!conflictTiddlers || conflictTiddlers.length === 0) {
        content.innerHTML = [
            '<div class="conflict-empty">',
            '  <div class="conflict-empty-icon">\u2713</div>',
            '  <div class="conflict-empty-text">No sync conflicts!</div>',
            '  <div class="conflict-empty-subtext">All your tiddlers are in sync.</div>',
            '</div>'
        ].join("\n");
        return;
    }

    // Build conflict list
    var html = '<div class="conflict-list">';

    conflictTiddlers.forEach(function (conflictTitle) {
        var tiddler = $tw.wiki.getTiddler(conflictTitle);
        if (!tiddler) return;

        var fields = tiddler.fields;
        var originalTitle = fields["conflict-original-title"] || "Unknown";
        var detectedAt = fields["conflict-detected"] || fields.modified;

        html += '<div class="conflict-item">';
        html += '  <div class="conflict-item-header">';
        html += '    <span class="conflict-item-icon">\u26A0</span>';
        html += '    <span class="conflict-item-title">' + escapeHtml(originalTitle) + '</span>';
        html += '    <span class="conflict-item-time">' + formatTimestamp(detectedAt) + '</span>';
        html += '  </div>';
        html += '  <div class="conflict-item-body">';
        html += '    <div class="conflict-item-info">';
        html += '      <strong>Conflict tiddler:</strong> ' + escapeHtml(conflictTitle);
        html += '    </div>';
        html += '    <div class="conflict-item-actions">';
        html += '      <button class="conflict-btn conflict-btn-view" data-conflict="' + escapeHtml(conflictTitle) + '" data-original="' + escapeHtml(originalTitle) + '">Compare</button>';
        html += '      <button class="conflict-btn conflict-btn-keep-remote" data-conflict="' + escapeHtml(conflictTitle) + '" data-original="' + escapeHtml(originalTitle) + '">Keep Remote</button>';
        html += '      <button class="conflict-btn conflict-btn-keep-local" data-conflict="' + escapeHtml(conflictTitle) + '" data-original="' + escapeHtml(originalTitle) + '">Keep Local</button>';
        html += '    </div>';
        html += '  </div>';
        html += '</div>';
    });

    html += '</div>';
    content.innerHTML = html;

    // Attach event handlers
    content.querySelectorAll(".conflict-btn-view").forEach(function (btn) {
        btn.onclick = function () {
            var conflictTitle = btn.getAttribute("data-conflict");
            var originalTitle = btn.getAttribute("data-original");
            openBothTiddlers(originalTitle, conflictTitle);
        };
    });

    content.querySelectorAll(".conflict-btn-keep-remote").forEach(function (btn) {
        btn.onclick = function () {
            var conflictTitle = btn.getAttribute("data-conflict");
            keepRemote(conflictTitle);
        };
    });

    content.querySelectorAll(".conflict-btn-keep-local").forEach(function (btn) {
        btn.onclick = function () {
            var conflictTitle = btn.getAttribute("data-conflict");
            var originalTitle = btn.getAttribute("data-original");
            keepLocal(conflictTitle, originalTitle);
        };
    });
}

/**
 * Open both tiddlers for comparison
 * @param {string} originalTitle - Original tiddler title
 * @param {string} conflictTitle - Conflict tiddler title
 */
function openBothTiddlers(originalTitle, conflictTitle) {
    // Close modal
    closeModal();

    // Open both tiddlers in story river
    $tw.wiki.addToStory(originalTitle);
    $tw.wiki.addToStory(conflictTitle);

    // Navigate to the conflict tiddler
    $tw.rootWidget.dispatchEvent({
        type: "tm-navigate",
        navigateTo: conflictTitle
    });
}

/**
 * Keep remote version (discard conflict tiddler)
 * @param {string} conflictTitle - Conflict tiddler to delete
 */
function keepRemote(conflictTitle) {
    if (!confirm("Delete the conflict tiddler and keep the remote version?")) {
        return;
    }

    // Delete the conflict tiddler
    $tw.wiki.deleteTiddler(conflictTitle);

    // Refresh the conflict list
    loadConflicts();
}

/**
 * Keep local version (copy conflict to original, delete conflict)
 * @param {string} conflictTitle - Conflict tiddler
 * @param {string} originalTitle - Original tiddler to overwrite
 */
function keepLocal(conflictTitle, originalTitle) {
    if (!confirm("Overwrite the remote version with your local changes?")) {
        return;
    }

    var conflictTiddler = $tw.wiki.getTiddler(conflictTitle);
    if (!conflictTiddler) {
        alert("Conflict tiddler not found");
        return;
    }

    // Copy conflict content to original (excluding conflict metadata)
    var newFields = {};
    Object.keys(conflictTiddler.fields).forEach(function (key) {
        if (!key.startsWith("conflict-") && key !== "title") {
            newFields[key] = conflictTiddler.fields[key];
        }
    });
    newFields.title = originalTitle;

    // Remove $:/tags/SyncConflict from tags
    if (newFields.tags) {
        var tags = $tw.utils.parseStringArray(newFields.tags);
        tags = tags.filter(function (t) {
            return t !== "$:/tags/SyncConflict";
        });
        newFields.tags = tags;
    }

    // Add tiddler (this will trigger sync to S3)
    $tw.wiki.addTiddler(new $tw.Tiddler(newFields));

    // Delete the conflict tiddler
    $tw.wiki.deleteTiddler(conflictTitle);

    // Refresh the conflict list
    loadConflicts();
}

/**
 * Escape HTML special characters
 * @param {string} str - Input string
 * @returns {string} Escaped string
 */
function escapeHtml(str) {
    if (!str) return "";
    return str
        .replace(/&/g, "&amp;")
        .replace(/</g, "&lt;")
        .replace(/>/g, "&gt;")
        .replace(/"/g, "&quot;")
        .replace(/'/g, "&#039;");
}

/**
 * Show the conflict dashboard modal
 */
function showConflictDashboard() {
    if (modalElement) {
        return; // Already open
    }

    modalElement = createModal();
    document.body.appendChild(modalElement);

    // Trigger animation
    requestAnimationFrame(function () {
        modalElement.classList.add("conflict-modal-visible");
    });

    loadConflicts();

    console.log("[ConflictDashboard] Modal opened");
}

/**
 * Close the modal
 */
function closeModal() {
    if (!modalElement) return;

    modalElement.classList.remove("conflict-modal-visible");

    setTimeout(function () {
        if (modalElement && modalElement.parentNode) {
            modalElement.parentNode.removeChild(modalElement);
        }
        modalElement = null;
    }, 300);

    console.log("[ConflictDashboard] Modal closed");
}

// Export functions
exports.showConflictDashboard = showConflictDashboard;
exports.closeModal = closeModal;
