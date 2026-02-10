/*\
title: $:/plugins/ykanchan/TWikiAppPlugin/sync-log-modal.js
type: application/javascript
module-type: startup

Sync Log Modal - Shows syncer.logger buffer with download option

\*/

"use strict";

exports.name = "sync-log-modal";
exports.platforms = ["browser"];
exports.after = ["startup"];
exports.synchronous = true;

exports.startup = function () {
    // Listen for message to show sync log modal
    $tw.rootWidget.addEventListener("tm-show-sync-log", function (event) {
        console.log("Showing sync log modal");
        showSyncLogModal();
        return false;
    });
};

function showSyncLogModal() {
    // Get log buffer from syncer.logger
    var logBuffer = [];
    if ($tw.syncer && $tw.syncer.logger && typeof $tw.syncer.logger.getBuffer === "function") {
        logBuffer = $tw.syncer.logger.getBuffer() || [];
    }

    // Create modal overlay
    var overlay = document.createElement("div");
    overlay.className = "tc-sync-log-modal-overlay";
    overlay.onclick = function (e) {
        if (e.target === overlay) {
            closeModal();
        }
    };

    // Create modal container
    var modal = document.createElement("div");
    modal.className = "tc-sync-log-modal";

    // Header
    var header = document.createElement("div");
    header.className = "tc-sync-log-modal-header";
    header.innerHTML = '<h3>Sync Log</h3>';

    // Close button
    var closeBtn = document.createElement("button");
    closeBtn.className = "tc-sync-log-modal-close tc-btn-invisible";
    closeBtn.innerHTML = "&times;";
    closeBtn.onclick = closeModal;
    header.appendChild(closeBtn);

    // Content area
    var content = document.createElement("div");
    content.className = "tc-sync-log-modal-content";

    if (logBuffer.length === 0) {
        content.innerHTML = '<div class="tc-sync-log-empty">No sync log entries yet.</div>';
    } else {
        var logHtml = '<div class="tc-sync-log-entries">';
        logBuffer.forEach(function (entry) {
            var timestamp = "";
            var message = entry;

            // Try to parse timestamp if entry is a string with timestamp
            if (typeof entry === "string") {
                message = escapeHtml(entry);
            } else if (entry && typeof entry === "object") {
                // If entry is an object with timestamp and message
                timestamp = entry.timestamp || "";
                message = escapeHtml(entry.message || String(entry));
            }

            logHtml += '<div class="tc-sync-log-entry">';
            if (timestamp) {
                logHtml += '<span class="tc-sync-log-timestamp">' + escapeHtml(timestamp) + '</span>';
            }
            logHtml += '<span class="tc-sync-log-message">' + message + '</span>';
            logHtml += '</div>';
        });
        logHtml += '</div>';
        content.innerHTML = logHtml;
    }

    // Footer with actions
    var footer = document.createElement("div");
    footer.className = "tc-sync-log-modal-footer";

    // Download button
    var downloadBtn = document.createElement("button");
    downloadBtn.className = "tc-btn-big-green";
    downloadBtn.textContent = "Download Log";
    downloadBtn.onclick = function () {
        downloadSyncLog(logBuffer);
    };

    // Clear button
    var clearBtn = document.createElement("button");
    clearBtn.className = "tc-btn-invisible";
    clearBtn.textContent = "Clear Log";
    clearBtn.onclick = function () {
        if ($tw.syncer && $tw.syncer.logger && typeof $tw.syncer.logger.clearBuffer === "function") {
            $tw.syncer.logger.clearBuffer();
        }
        content.innerHTML = '<div class="tc-sync-log-empty">Log cleared.</div>';
    };

    footer.appendChild(downloadBtn);
    footer.appendChild(clearBtn);

    // Assemble modal
    modal.appendChild(header);
    modal.appendChild(content);
    modal.appendChild(footer);
    overlay.appendChild(modal);
    document.body.appendChild(overlay);

    // Focus trap
    modal.focus();

    function closeModal() {
        if (overlay.parentNode) {
            overlay.parentNode.removeChild(overlay);
        }
    }

    // Close on escape
    var escapeHandler = function (e) {
        if (e.key === "Escape") {
            closeModal();
            document.removeEventListener("keydown", escapeHandler);
        }
    };
    document.addEventListener("keydown", escapeHandler);
}

function escapeHtml(str) {
    if (!str) return "";
    return String(str)
        .replace(/&/g, "&amp;")
        .replace(/</g, "&lt;")
        .replace(/>/g, "&gt;")
        .replace(/"/g, "&quot;");
}

function downloadSyncLog(logBuffer) {
    var logText = "TiddlyWiki Sync Log\n";
    logText += "Downloaded: " + new Date().toISOString() + "\n";
    logText += "=".repeat(50) + "\n\n";

    if (logBuffer.length === 0) {
        logText += "No log entries.\n";
    } else {
        logBuffer.forEach(function (entry, index) {
            if (typeof entry === "string") {
                logText += entry + "\n";
            } else if (entry && typeof entry === "object") {
                var timestamp = entry.timestamp || "";
                var message = entry.message || String(entry);
                logText += (timestamp ? "[" + timestamp + "] " : "") + message + "\n";
            } else {
                logText += String(entry) + "\n";
            }
        });
    }

    // Create download
    var blob = new Blob([logText], { type: "text/plain" });
    var url = URL.createObjectURL(blob);
    var a = document.createElement("a");
    a.href = url;
    a.download = "sync-log-" + new Date().toISOString().slice(0, 10) + ".txt";
    document.body.appendChild(a);
    a.click();
    document.body.removeChild(a);
    URL.revokeObjectURL(url);
}
