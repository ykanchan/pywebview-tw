import React from 'react';
import '../styles/WikiCard.css';

const ACCESS_COLORS = {
  private: '#6366f1',
  template: '#f59e0b',
  shared: '#10b981',
};

const BagCard = ({ bag, usage, onDelete, onEdit }) => {
  const formatDate = (dateString) => {
    if (!dateString) return 'Never';
    const date = new Date(dateString);
    return date.toLocaleDateString(undefined, {
      year: 'numeric',
      month: 'short',
      day: 'numeric',
    });
  };

  return (
    <div className="wiki-card bag-card">
      <div className="wiki-card-header">
        <h3 className="wiki-title" title={bag.name}>{bag.name}</h3>
        <div className="wiki-badges">
          {bag.is_template && (
            <span className="local-badge" style={{ background: '#f59e0b22', color: '#f59e0b', borderColor: '#f59e0b' }}
              title={`Template bag v${bag.content_version || 1}`}>
              Template v{bag.content_version || 1}
            </span>
          )}
          {usage.length > 0 && (
            <span className="bag-count-badge" title={`Used by ${usage.length} recipe(s)`}>
              {usage.length} recipe{usage.length !== 1 ? 's' : ''}
            </span>
          )}
        </div>
      </div>

      <div className="wiki-card-body">
        {bag.description && (
          <p className="wiki-description" title={bag.description}>
            {bag.description}
          </p>
        )}

        {usage.length > 0 && (
          <div className="bag-usage">
            <span className="usage-label">Used in:</span>
            {usage.map((u, i) => (
              <span
                key={i}
                className="bag-chip"
                style={{ borderColor: ACCESS_COLORS[u.access] || ACCESS_COLORS.private }}
              >
                <span className="bag-chip-dot" style={{ backgroundColor: ACCESS_COLORS[u.access] || ACCESS_COLORS.private }}></span>
                <span className="bag-chip-name">{u.name}</span>
                <span className="bag-chip-access">({u.access})</span>
              </span>
            ))}
          </div>
        )}

        <div className="wiki-meta">
          <div className="meta-item">
            <svg className="meta-icon" width="16" height="16" viewBox="0 0 16 16" fill="none">
              <path d="M13 2H3a1 1 0 0 0-1 1v10a1 1 0 0 0 1 1h10a1 1 0 0 0 1-1V3a1 1 0 0 0-1-1zM5 2v12M2 5h12M2 9h12" stroke="currentColor" strokeWidth="1.5"/>
            </svg>
            <span className="label">Created:</span>
            <span className="value">{formatDate(bag.created_at)}</span>
          </div>
        </div>
      </div>

      <div className="wiki-card-footer">
        {bag.is_template && onEdit && (
          <>
            <button className="btn btn-primary btn-open" onClick={onEdit} title="Open template bag">
              <svg width="16" height="16" viewBox="0 0 16 16" fill="none">
                <path d="M2 3h12v10H2z" stroke="currentColor" strokeWidth="1.5"/>
                <path d="M8 8l5-3M8 8l-5-3" stroke="currentColor" strokeWidth="1.5"/>
              </svg>
              Open
            </button>
            <span style={{ flex: 1 }} />
          </>
        )}
        <button
          className="btn btn-danger btn-delete"
          onClick={onDelete}
          title={usage.length > 0 ? 'Cannot delete: bag is in use' : 'Delete bag'}
          disabled={usage.length > 0}
        >
          <svg width="16" height="16" viewBox="0 0 16 16" fill="none">
            <path d="M2 4h12M5 4V3a1 1 0 0 1 1-1h4a1 1 0 0 1 1 1v1M13 4v9a1 1 0 0 1-1 1H4a1 1 0 0 1-1-1V4h10z" stroke="currentColor" strokeWidth="1.5"/>
          </svg>
          Delete
        </button>
      </div>
    </div>
  );
};

export default BagCard;
