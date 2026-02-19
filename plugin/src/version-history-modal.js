/*\
title: $:/plugins/ykanchan/TWikiAppPlugin/version-history-modal.js
type: application/javascript
module-type: library

Version History Modal - Shows tiddler version timeline
\*/

(function() {

"use strict";

/**
 * Show version history modal for a tiddler
 * @param {string} tiddlerTitle - Title of the tiddler to show history for
 */
exports.showVersionHistory = function(tiddlerTitle) {
    var modal = new VersionHistoryModal(tiddlerTitle);
    modal.show();
};

/**
 * Version History Modal Class
 */
function VersionHistoryModal(tiddlerTitle) {
    this.tiddlerTitle = tiddlerTitle;
    this.isPhantom = tiddlerTitle.startsWith('$:/DeletedTiddlers/');
    this.originalTitle = this.isPhantom ? tiddlerTitle.substring(18) : tiddlerTitle;
    this.versions = [];
    this.selectedVersion = null;
    this.diffChecked = []; // version IDs checked for diff comparison (max 2)
}

/**
 * Show the modal
 */
VersionHistoryModal.prototype.show = function() {
    var self = this;

    // Create modal overlay
    this.overlay = document.createElement('div');
    this.overlay.className = 'version-history-overlay';

    // Create modal container
    this.modal = document.createElement('div');
    this.modal.className = 'version-history-modal';

    // Build modal content
    this.modal.innerHTML = this.buildModalHTML();

    // Append to DOM
    this.overlay.appendChild(this.modal);
    document.body.appendChild(this.overlay);

    // Attach event listeners
    this.attachEventListeners();

    // Load version history
    this.loadVersionHistory();
};

/**
 * Build the modal HTML structure
 */
VersionHistoryModal.prototype.buildModalHTML = function() {
    var headerText = this.isPhantom
        ? 'Restore Deleted Tiddler: ' + this.originalTitle
        : 'Version History: ' + this.tiddlerTitle;

    var infoMessage = this.isPhantom
        ? '<div class="version-history-info">This tiddler was deleted. Select a version to restore.</div>'
        : '';

    return `
        <div class="version-history-header">
            <h3>${this.escapeHtml(headerText)}</h3>
            <button class="version-history-close" title="Close">&times;</button>
        </div>
        ${infoMessage}
        <div class="version-history-content">
            <div class="version-history-loading">
                <div class="spinner"></div>
                <p>Loading version history...</p>
            </div>
        </div>
    `;
};

/**
 * Load version history from S3
 */
VersionHistoryModal.prototype.loadVersionHistory = function() {
    var self = this;

    if (!$tw.syncadaptor) {
        this.showError('Sync adaptor not available');
        return;
    }

    // Fetch version history
    $tw.syncadaptor.getTiddlerVersionHistory(this.tiddlerTitle, 20)
        .then(function(versions) {
            self.versions = versions.filter(function(v) {
                // Exclude delete markers from display
                return !v.is_delete_marker;
            });

            if (self.versions.length === 0) {
                self.showEmptyState();
            } else {
                self.renderVersionList();
            }
        })
        .catch(function(error) {
            console.error('[VersionHistory] Error loading versions:', error);
            self.showError('Failed to load version history: ' + error.message);
        });
};

/**
 * Render the version list (normal mode)
 */
VersionHistoryModal.prototype.renderVersionList = function() {
    this.diffChecked = [];
    var content = this.modal.querySelector('.version-history-content');

    // Compare bar (hidden until 2 checked)
    var html = '<div class="diff-compare-bar" style="display:none;">';
    html += '<span class="diff-compare-bar-text">2 versions selected</span>';
    html += '<button class="version-btn version-diff-btn diff-compare-btn">Compare</button>';
    html += '</div>';

    html += '<div class="version-list">';
    for (var i = 0; i < this.versions.length; i++) {
        html += this.buildVersionItemHTML(this.versions[i]);
    }
    html += '</div>';
    content.innerHTML = html;

    this.attachVersionItemListeners();
};

/**
 * Build HTML for a single version item (normal mode)
 */
VersionHistoryModal.prototype.buildVersionItemHTML = function(version) {
    var timestamp = new Date(version.last_modified);
    var formattedTime = this.formatTimestamp(timestamp);
    var relativeTime = this.getRelativeTime(timestamp);
    var size = this.formatSize(version.size);
    var badge = version.is_latest ? '<span class="version-badge-current">Current</span>' : '';
    var restoreButtonText = this.isPhantom ? 'Restore Tiddler' : 'Restore';
    var disableCheckbox = this.versions.length < 2 ? ' disabled' : '';

    return `
        <div class="version-item" data-version-id="${this.escapeHtml(version.version_id)}">
            <label class="version-checkbox-label">
                <input type="checkbox" class="version-diff-checkbox" data-version-id="${this.escapeHtml(version.version_id)}"${disableCheckbox}>
            </label>
            <div class="version-info">
                <div class="version-time">
                    <strong>${this.escapeHtml(formattedTime)}</strong>
                    <span class="version-relative-time">${this.escapeHtml(relativeTime)}</span>
                </div>
                <div class="version-meta">
                    <span class="version-size">${this.escapeHtml(size)}</span>
                    ${badge}
                </div>
            </div>
            <div class="version-actions">
                <button class="version-btn version-view-btn" data-action="view">View</button>
                <button class="version-btn version-restore-btn" data-action="restore">${restoreButtonText}</button>
            </div>
        </div>
    `;
};

/**
 * Attach event listeners to version items (normal mode)
 */
VersionHistoryModal.prototype.attachVersionItemListeners = function() {
    var self = this;
    var versionItems = this.modal.querySelectorAll('.version-item');

    versionItems.forEach(function(item) {
        var versionId = item.getAttribute('data-version-id');

        // View button
        var viewBtn = item.querySelector('[data-action="view"]');
        if (viewBtn) {
            viewBtn.addEventListener('click', function() {
                self.viewVersion(versionId);
            });
        }

        // Restore button
        var restoreBtn = item.querySelector('[data-action="restore"]');
        if (restoreBtn) {
            restoreBtn.addEventListener('click', function() {
                self.restoreVersion(versionId);
            });
        }

        // Diff checkbox
        var checkbox = item.querySelector('.version-diff-checkbox');
        if (checkbox) {
            checkbox.addEventListener('change', function() {
                self.onDiffCheckboxChange(versionId, this.checked);
            });
        }
    });

    // Compare button
    var compareBtn = this.modal.querySelector('.diff-compare-btn');
    if (compareBtn) {
        compareBtn.addEventListener('click', function() {
            if (self.diffChecked.length === 2) {
                self.computeDiff(self.diffChecked[0], self.diffChecked[1]);
            }
        });
    }
};

/**
 * Handle diff checkbox change — enforce max 2 selections, toggle compare bar
 */
VersionHistoryModal.prototype.onDiffCheckboxChange = function(versionId, isChecked) {
    if (isChecked) {
        // If already at 2, uncheck the oldest selection
        if (this.diffChecked.length >= 2) {
            var removed = this.diffChecked.shift();
            var oldCheckbox = this.modal.querySelector('.version-diff-checkbox[data-version-id="' + removed + '"]');
            if (oldCheckbox) oldCheckbox.checked = false;
            // Remove highlight from old item
            var oldItem = oldCheckbox && oldCheckbox.closest('.version-item');
            if (oldItem) oldItem.classList.remove('diff-checked');
        }
        this.diffChecked.push(versionId);
    } else {
        this.diffChecked = this.diffChecked.filter(function(id) { return id !== versionId; });
    }

    // Highlight checked items
    var allItems = this.modal.querySelectorAll('.version-item');
    var checked = this.diffChecked;
    allItems.forEach(function(item) {
        var vid = item.getAttribute('data-version-id');
        if (checked.indexOf(vid) !== -1) {
            item.classList.add('diff-checked');
        } else {
            item.classList.remove('diff-checked');
        }
    });

    // Show/hide compare bar
    var bar = this.modal.querySelector('.diff-compare-bar');
    if (bar) {
        bar.style.display = this.diffChecked.length === 2 ? 'flex' : 'none';
    }
};

/**
 * View a specific version
 */
VersionHistoryModal.prototype.viewVersion = function(versionId) {
    var self = this;

    // Show loading indicator
    var content = this.modal.querySelector('.version-history-content');
    content.innerHTML = '<div class="version-history-loading"><div class="spinner"></div><p>Loading version...</p></div>';

    // Fetch version content
    $tw.syncadaptor.getTiddlerVersion(this.tiddlerTitle, versionId)
        .then(function(tiddler) {
            self.showVersionPreview(tiddler, versionId);
        })
        .catch(function(error) {
            console.error('[VersionHistory] Error loading version:', error);
            self.showError('Failed to load version: ' + error.message);
        });
};

/**
 * Show version preview
 */
VersionHistoryModal.prototype.showVersionPreview = function(tiddler, versionId) {
    var content = this.modal.querySelector('.version-history-content');
    var text = tiddler.text || '';
    var restoreButtonText = this.isPhantom ? 'Restore This Version' : 'Restore This Version';

    var html = `
        <div class="version-preview">
            <div class="version-preview-header">
                <button class="version-back-btn">&larr; Back to list</button>
                <button class="version-btn version-restore-btn" data-version-id="${this.escapeHtml(versionId)}">${restoreButtonText}</button>
            </div>
            <div class="version-preview-content">
                <h4>Version Preview</h4>
                <pre class="version-text">${this.escapeHtml(text)}</pre>
            </div>
        </div>
    `;

    content.innerHTML = html;

    // Attach back button listener
    var backBtn = content.querySelector('.version-back-btn');
    if (backBtn) {
        var self = this;
        backBtn.addEventListener('click', function() {
            self.renderVersionList();
        });
    }

    // Attach restore button listener
    var restoreBtn = content.querySelector('.version-restore-btn');
    if (restoreBtn) {
        var self = this;
        restoreBtn.addEventListener('click', function() {
            self.restoreVersion(versionId);
        });
    }
};

/**
 * Compute and display diff between two selected versions
 */
VersionHistoryModal.prototype.computeDiff = function(sourceVersionId, targetVersionId) {
    var self = this;

    // Show loading
    var content = this.modal.querySelector('.version-history-content');
    content.innerHTML = '<div class="version-history-loading"><div class="spinner"></div><p>Computing diff...</p></div>';

    // Widen modal for diff view
    this.modal.classList.add('version-history-modal-wide');

    // Determine which is older and which is newer based on position in the list (sorted newest-first)
    var sourceIdx = -1, targetIdx = -1;
    for (var i = 0; i < this.versions.length; i++) {
        if (this.versions[i].version_id === sourceVersionId) sourceIdx = i;
        if (this.versions[i].version_id === targetVersionId) targetIdx = i;
    }

    // Higher index = older version. Pass older as "old" and newer as "new" to the diff
    var oldVersionId, newVersionId;
    if (sourceIdx > targetIdx) {
        oldVersionId = sourceVersionId;
        newVersionId = targetVersionId;
    } else {
        oldVersionId = targetVersionId;
        newVersionId = sourceVersionId;
    }

    // Fetch inline diff (character-level highlighting)
    $tw.syncadaptor.diffTiddlerVersions(this.tiddlerTitle, oldVersionId, newVersionId, 'inline')
        .then(function(result) {
            self.showDiffView(result, sourceVersionId, targetVersionId);
        })
        .catch(function(error) {
            console.error('[VersionHistory] Error computing diff:', error);
            self.modal.classList.remove('version-history-modal-wide');
            self.showError('Failed to compute diff: ' + error.message);
        });
};

/**
 * Show the inline diff view with character-level highlighting
 */
VersionHistoryModal.prototype.showDiffView = function(diffResult, sourceVersionId, targetVersionId) {
    var self = this;
    var content = this.modal.querySelector('.version-history-content');

    // Build comparison header showing which versions are being compared
    var sourceLabel = '', targetLabel = '';
    for (var i = 0; i < this.versions.length; i++) {
        var v = this.versions[i];
        if (v.version_id === sourceVersionId) {
            sourceLabel = this.formatTimestamp(new Date(v.last_modified));
        }
        if (v.version_id === targetVersionId) {
            targetLabel = this.formatTimestamp(new Date(v.last_modified));
        }
    }

    var comparisonInfo = '<div class="diff-comparison-info">Comparing <strong>' +
        this.escapeHtml(sourceLabel) + '</strong> with <strong>' +
        this.escapeHtml(targetLabel) + '</strong></div>';

    if (!diffResult.text_changed) {
        content.innerHTML = `
            <div class="diff-view">
                <div class="version-preview-header">
                    <button class="version-back-btn">&larr; Back to list</button>
                </div>
                ${comparisonInfo}
                <div class="diff-no-changes">
                    <p>No text changes between these versions.</p>
                    <p class="diff-meta-hint">Other fields (tags, modified date, etc.) may differ.</p>
                </div>
            </div>
        `;
    } else {
        var diffHtml = this.renderInlineDiff(diffResult.diff);

        content.innerHTML = `
            <div class="diff-view">
                <div class="version-preview-header">
                    <button class="version-back-btn">&larr; Back to list</button>
                </div>
                ${comparisonInfo}
                <div class="diff-legend">
                    <span class="diff-legend-add">Added (newer)</span>
                    <span class="diff-legend-del">Removed (older)</span>
                </div>
                <div class="diff-inline-container">
                    ${diffHtml}
                </div>
            </div>
        `;
    }

    // Attach back button listener
    var backBtn = content.querySelector('.version-back-btn');
    if (backBtn) {
        backBtn.addEventListener('click', function() {
            self.modal.classList.remove('version-history-modal-wide');
            self.renderVersionList();
        });
    }
};

/**
 * Render inline diff lines (from Python backend) as styled HTML.
 * Each line has {type: 'context'|'add'|'delete'|'header', html: string}
 * The html field is pre-escaped with <span> tags for character-level highlights.
 */
VersionHistoryModal.prototype.renderInlineDiff = function(lines) {
    if (!lines || lines.length === 0) {
        return '<div class="diff-no-changes"><p>No differences found.</p></div>';
    }

    var html = '<div class="diff-inline">';

    for (var i = 0; i < lines.length; i++) {
        var line = lines[i];
        var lineClass = 'diff-line-ctx';
        var prefix = '&nbsp;';

        if (line.type === 'header') {
            lineClass = 'diff-line-hdr';
            prefix = '';
        } else if (line.type === 'delete') {
            lineClass = 'diff-line-del';
            prefix = '&minus;';
        } else if (line.type === 'add') {
            lineClass = 'diff-line-add';
            prefix = '+';
        }

        html += '<div class="' + lineClass + '">';
        html += '<span class="diff-line-prefix">' + prefix + '</span>';
        // html field is pre-escaped by Python with <span> tags for char-level highlights
        html += '<span class="diff-line-text">' + line.html + '</span>';
        html += '</div>';
    }

    html += '</div>';
    return html;
};

/**
 * Restore a version
 */
VersionHistoryModal.prototype.restoreVersion = function(versionId) {
    var self = this;
    var message = this.isPhantom
        ? 'Restore this version of the deleted tiddler?'
        : 'Restore this version? The current tiddler will be overwritten.';

    if (!confirm(message)) {
        return;
    }

    // Show loading
    var content = this.modal.querySelector('.version-history-content');
    content.innerHTML = '<div class="version-history-loading"><div class="spinner"></div><p>Restoring version...</p></div>';

    // Call restore
    $tw.syncadaptor.restoreTiddlerFromVersion(this.tiddlerTitle, versionId)
        .then(function(result) {
            if (result.success) {
                self.showSuccess('Version restored successfully!');

                // Navigate to restored tiddler if it was a phantom
                if (self.isPhantom) {
                    setTimeout(function() {
                        self.close();
                        // Navigate to the restored tiddler
                        $tw.wiki.addTiddler(new $tw.Tiddler({
                            title: "$:/temp/ForcedRefresh",
                            text: Math.random().toString()
                        }));
                        new $tw.Story().navigateTiddler(result.restored_title);
                    }, 1500);
                } else {
                    setTimeout(function() {
                        self.close();
                    }, 1500);
                }
            } else {
                self.showError('Restore failed: ' + (result.error || 'Unknown error'));
            }
        })
        .catch(function(error) {
            console.error('[VersionHistory] Error restoring version:', error);
            self.showError('Failed to restore version: ' + error.message);
        });
};

/**
 * Show error message
 */
VersionHistoryModal.prototype.showError = function(message) {
    var content = this.modal.querySelector('.version-history-content');
    content.innerHTML = `
        <div class="version-history-error">
            <p class="error-icon">⚠️</p>
            <p>${this.escapeHtml(message)}</p>
            <button class="version-btn version-close-btn">Close</button>
        </div>
    `;

    var closeBtn = content.querySelector('.version-close-btn');
    if (closeBtn) {
        var self = this;
        closeBtn.addEventListener('click', function() {
            self.close();
        });
    }
};

/**
 * Show empty state
 */
VersionHistoryModal.prototype.showEmptyState = function() {
    var content = this.modal.querySelector('.version-history-content');
    content.innerHTML = `
        <div class="version-history-empty">
            <p>No version history available</p>
        </div>
    `;
};

/**
 * Show success message
 */
VersionHistoryModal.prototype.showSuccess = function(message) {
    var content = this.modal.querySelector('.version-history-content');
    content.innerHTML = `
        <div class="version-history-success">
            <p class="success-icon">✓</p>
            <p>${this.escapeHtml(message)}</p>
        </div>
    `;
};

/**
 * Attach event listeners
 */
VersionHistoryModal.prototype.attachEventListeners = function() {
    var self = this;

    // Close button
    var closeBtn = this.modal.querySelector('.version-history-close');
    if (closeBtn) {
        closeBtn.addEventListener('click', function() {
            self.close();
        });
    }

    // Click overlay to close
    this.overlay.addEventListener('click', function(e) {
        if (e.target === self.overlay) {
            self.close();
        }
    });

    // ESC key to close
    this.escHandler = function(e) {
        if (e.key === 'Escape') {
            self.close();
        }
    };
    document.addEventListener('keydown', this.escHandler);
};

/**
 * Close the modal
 */
VersionHistoryModal.prototype.close = function() {
    // Remove ESC handler
    if (this.escHandler) {
        document.removeEventListener('keydown', this.escHandler);
    }

    // Remove from DOM
    if (this.overlay && this.overlay.parentNode) {
        this.overlay.parentNode.removeChild(this.overlay);
    }
};

/**
 * Format timestamp for display
 */
VersionHistoryModal.prototype.formatTimestamp = function(date) {
    return date.toLocaleString('en-US', {
        year: 'numeric',
        month: 'short',
        day: 'numeric',
        hour: '2-digit',
        minute: '2-digit',
        second: '2-digit'
    });
};

/**
 * Get relative time string
 */
VersionHistoryModal.prototype.getRelativeTime = function(date) {
    var now = new Date();
    var diff = now - date;
    var seconds = Math.floor(diff / 1000);
    var minutes = Math.floor(seconds / 60);
    var hours = Math.floor(minutes / 60);
    var days = Math.floor(hours / 24);

    if (seconds < 60) return 'just now';
    if (minutes < 60) return minutes + ' minute' + (minutes !== 1 ? 's' : '') + ' ago';
    if (hours < 24) return hours + ' hour' + (hours !== 1 ? 's' : '') + ' ago';
    if (days < 7) return days + ' day' + (days !== 1 ? 's' : '') + ' ago';
    if (days < 30) return Math.floor(days / 7) + ' week' + (Math.floor(days / 7) !== 1 ? 's' : '') + ' ago';
    if (days < 365) return Math.floor(days / 30) + ' month' + (Math.floor(days / 30) !== 1 ? 's' : '') + ' ago';
    return Math.floor(days / 365) + ' year' + (Math.floor(days / 365) !== 1 ? 's' : '') + ' ago';
};

/**
 * Format file size for display
 */
VersionHistoryModal.prototype.formatSize = function(bytes) {
    if (bytes < 1024) return bytes + ' B';
    if (bytes < 1024 * 1024) return (bytes / 1024).toFixed(1) + ' KB';
    return (bytes / (1024 * 1024)).toFixed(1) + ' MB';
};

/**
 * Escape HTML special characters
 */
VersionHistoryModal.prototype.escapeHtml = function(text) {
    var div = document.createElement('div');
    div.textContent = text;
    return div.innerHTML;
};

})();
