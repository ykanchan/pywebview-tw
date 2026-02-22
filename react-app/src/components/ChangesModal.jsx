import React from 'react';
import '../styles/ChangesModal.css';

const ChangesModal = ({ wiki, changes, onDismiss, onCancel }) => {
  return (
    <div className="modal-overlay" onClick={onCancel}>
      <div className="modal-content changes-modal" onClick={e => e.stopPropagation()}>
        <div className="modal-header">
          <h2>Changes in "{wiki.name}"</h2>
          <button className="close-button" onClick={onCancel} aria-label="Close">×</button>
        </div>

        <div className="modal-body">
          <div className="changes-summary">
            <p>Since you last opened this wiki:</p>
            <ul>
              {changes.tiddlers_added?.length > 0 && (
                <li className="change-item change-added">
                  <svg width="16" height="16" viewBox="0 0 16 16" fill="none">
                    <path d="M8 2v12M2 8h12" stroke="currentColor" strokeWidth="2" strokeLinecap="round"/>
                  </svg>
                  <strong>{changes.tiddlers_added.length}</strong> tiddler{changes.tiddlers_added.length !== 1 ? 's' : ''} added
                </li>
              )}
              {changes.tiddlers_modified?.length > 0 && (
                <li className="change-item change-modified">
                  <svg width="16" height="16" viewBox="0 0 16 16" fill="none">
                    <path d="M11.5 2.5l2 2M2 14l1-4 9-9 2 2-9 9-4 1z" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" strokeLinejoin="round"/>
                  </svg>
                  <strong>{changes.tiddlers_modified.length}</strong> tiddler{changes.tiddlers_modified.length !== 1 ? 's' : ''} modified
                </li>
              )}
              {changes.tiddlers_deleted?.length > 0 && (
                <li className="change-item change-deleted">
                  <svg width="16" height="16" viewBox="0 0 16 16" fill="none">
                    <path d="M2 4h12M5 4V3a1 1 0 0 1 1-1h4a1 1 0 0 1 1 1v1M13 4v9a1 1 0 0 1-1 1H4a1 1 0 0 1-1-1V4h10z" stroke="currentColor" strokeWidth="1.5"/>
                  </svg>
                  <strong>{changes.tiddlers_deleted.length}</strong> tiddler{changes.tiddlers_deleted.length !== 1 ? 's' : ''} deleted
                </li>
              )}
            </ul>
          </div>

          <p className="sync-log-note">
            💡 View detailed changelog in the <code>$:/SyncOverrideLogs</code> tiddler (Sync Changes tab in sidebar)
          </p>
        </div>

        <div className="modal-actions">
          <button className="btn btn-primary" onClick={onDismiss}>
            Dismiss and Open
          </button>
          <button className="btn btn-secondary" onClick={onCancel}>
            Cancel
          </button>
        </div>
      </div>
    </div>
  );
};

export default ChangesModal;
