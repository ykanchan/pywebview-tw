/*\
title: $:/plugins/ykanchan/TWikiAppPlugin/conflict-notifications.js
type: application/javascript
module-type: library

Toast notification system for sync conflicts and events

\*/

"use strict";

// Container for toast notifications
var toastContainer = null;

// Queue of active toasts
var activeToasts = [];

// Maximum number of visible toasts
var MAX_VISIBLE_TOASTS = 3;

// Default toast duration (ms)
var DEFAULT_DURATION = 5000;

/**
 * Initialize the toast container
 */
function initContainer() {
    if (toastContainer) {
        return toastContainer;
    }

    toastContainer = document.createElement("div");
    toastContainer.className = "sync-toast-container";
    toastContainer.setAttribute("role", "alert");
    toastContainer.setAttribute("aria-live", "polite");
    document.body.appendChild(toastContainer);

    return toastContainer;
}

/**
 * Get icon for notification type
 * @param {string} type - Notification type
 * @returns {string} Unicode icon character
 */
function getIcon(type) {
    switch (type) {
        case "conflict":
            return "\u26A0"; // Warning sign
        case "undelete":
            return "\u21B6"; // Undo arrow
        case "restored":
            return "\u2713"; // Check mark
        case "error":
            return "\u2716"; // X mark
        default:
            return "\u2139"; // Info
    }
}

/**
 * Get CSS class for notification type
 * @param {string} type - Notification type
 * @returns {string} CSS class name
 */
function getTypeClass(type) {
    switch (type) {
        case "conflict":
            return "sync-toast-warning";
        case "error":
            return "sync-toast-error";
        case "undelete":
        case "restored":
            return "sync-toast-info";
        default:
            return "sync-toast-default";
    }
}

/**
 * Show a toast notification
 * @param {Object} notification - Notification object with id, title, type, message, timestamp
 * @param {number} duration - Optional duration in ms (default: 5000)
 */
function showToast(notification, duration) {
    var container = initContainer();
    duration = duration || DEFAULT_DURATION;

    // Create toast element
    var toast = document.createElement("div");
    toast.className = "sync-toast " + getTypeClass(notification.type);
    toast.setAttribute("data-notification-id", notification.id);

    // Icon
    var icon = document.createElement("span");
    icon.className = "sync-toast-icon";
    icon.textContent = getIcon(notification.type);
    toast.appendChild(icon);

    // Content container
    var content = document.createElement("div");
    content.className = "sync-toast-content";

    // Title (tiddler name)
    if (notification.title) {
        var titleEl = document.createElement("div");
        titleEl.className = "sync-toast-title";
        titleEl.textContent = notification.title;
        content.appendChild(titleEl);
    }

    // Message
    var messageEl = document.createElement("div");
    messageEl.className = "sync-toast-message";
    messageEl.textContent = notification.message;
    content.appendChild(messageEl);

    toast.appendChild(content);

    // Close button
    var closeBtn = document.createElement("button");
    closeBtn.className = "sync-toast-close";
    closeBtn.textContent = "\u00D7"; // X
    closeBtn.setAttribute("aria-label", "Dismiss");
    closeBtn.onclick = function () {
        dismissToast(toast, notification.id);
    };
    toast.appendChild(closeBtn);

    // Click to view details (for conflicts)
    if (notification.type === "conflict") {
        toast.style.cursor = "pointer";
        toast.onclick = function (e) {
            if (e.target !== closeBtn) {
                // Navigate to conflict dashboard
                $tw.rootWidget.dispatchEvent({
                    type: "tm-show-conflict-dashboard"
                });
                dismissToast(toast, notification.id);
            }
        };
    }

    // Add to container
    container.appendChild(toast);
    activeToasts.push(toast);

    // Trigger animation
    requestAnimationFrame(function () {
        toast.classList.add("sync-toast-visible");
    });

    // Auto-dismiss after duration
    setTimeout(function () {
        dismissToast(toast, notification.id);
    }, duration);

    // Manage visible toasts
    while (activeToasts.length > MAX_VISIBLE_TOASTS) {
        var oldestToast = activeToasts.shift();
        if (oldestToast && oldestToast.parentNode) {
            oldestToast.parentNode.removeChild(oldestToast);
        }
    }

    console.log("[ConflictNotifications] Showed toast:", notification.type, notification.title);
}

/**
 * Dismiss a toast notification
 * @param {HTMLElement} toast - Toast element
 * @param {string} notificationId - Notification ID to acknowledge
 */
function dismissToast(toast, notificationId) {
    if (!toast || !toast.parentNode) {
        return;
    }

    // Fade out animation
    toast.classList.remove("sync-toast-visible");
    toast.classList.add("sync-toast-hidden");

    // Remove after animation
    setTimeout(function () {
        if (toast.parentNode) {
            toast.parentNode.removeChild(toast);
        }

        // Remove from active toasts
        var index = activeToasts.indexOf(toast);
        if (index > -1) {
            activeToasts.splice(index, 1);
        }
    }, 300);

    // Acknowledge notification in backend
    if (notificationId && typeof pywebview !== "undefined" && pywebview.api) {
        pywebview.api.acknowledge_notification(notificationId)
            .catch(function (err) {
                console.error("[ConflictNotifications] Error acknowledging notification:", err);
            });
    }
}

/**
 * Dismiss all toasts
 */
function dismissAllToasts() {
    activeToasts.forEach(function (toast) {
        if (toast && toast.parentNode) {
            toast.parentNode.removeChild(toast);
        }
    });
    activeToasts = [];

    // Acknowledge all in backend
    if (typeof pywebview !== "undefined" && pywebview.api && pywebview.api.acknowledge_all_notifications) {
        pywebview.api.acknowledge_all_notifications()
            .catch(function (err) {
                console.error("[ConflictNotifications] Error acknowledging all notifications:", err);
            });
    }
}

// Export functions
exports.showToast = showToast;
exports.dismissToast = dismissToast;
exports.dismissAllToasts = dismissAllToasts;
exports.initContainer = initContainer;
