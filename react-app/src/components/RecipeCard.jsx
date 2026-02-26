import React from 'react';
import '../styles/WikiCard.css';

const ACCESS_LABELS = {
  private: { label: 'Private', color: '#6366f1' },
  template: { label: 'Template', color: '#f59e0b' },
  shared: { label: 'Shared', color: '#10b981' },
};

const RecipeCard = ({ recipe, bagMap, templateUpdates, onOpen, onDelete, onEdit }) => {
  const formatDate = (dateString) => {
    if (!dateString) return 'Never';
    const date = new Date(dateString);
    return date.toLocaleDateString(undefined, {
      year: 'numeric',
      month: 'short',
      day: 'numeric',
      hour: '2-digit',
      minute: '2-digit'
    });
  };

  const formatFileSize = (bytes) => {
    if (!bytes || bytes === 0) return '0 KB';
    const sizes = ['Bytes', 'KB', 'MB', 'GB'];
    const i = Math.floor(Math.log(bytes) / Math.log(1024));
    return Math.round(bytes / Math.pow(1024, i) * 100) / 100 + ' ' + sizes[i];
  };

  const recipeBags = recipe.bags || [];

  return (
    <div className="wiki-card">
      <div className="wiki-card-header">
        <h3 className="wiki-title" title={recipe.name}>{recipe.name}</h3>
        <div className="wiki-badges">
          {recipe.local_only && (
            <span className="local-badge" title="Local only — no cloud sync">
              <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.5">
                <path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z"/>
              </svg>
              Local
            </span>
          )}
          {templateUpdates && templateUpdates.some(t => t.has_update) && (
            <span className="local-badge" style={{ background: '#f59e0b22', color: '#f59e0b', borderColor: '#f59e0b' }}
              title={templateUpdates.filter(t => t.has_update).map(t => `${t.bag_name}: v${t.pinned_version} → v${t.available_version}`).join('\n')}>
              Updates
            </span>
          )}
          {recipeBags.length > 0 && (
            <span className="bag-count-badge" title={`${recipeBags.length} bag(s)`}>
              {recipeBags.length} bag{recipeBags.length !== 1 ? 's' : ''}
            </span>
          )}
        </div>
      </div>

      <div className="wiki-card-body">
        {recipe.description && (
          <p className="wiki-description" title={recipe.description}>
            {recipe.description}
          </p>
        )}

        {recipeBags.length > 0 && (
          <div className="bag-chips">
            {recipeBags
              .sort((a, b) => a.priority - b.priority)
              .map(bagRef => {
                const bag = bagMap[bagRef.bag_id];
                const access = ACCESS_LABELS[bagRef.access] || ACCESS_LABELS.private;
                return (
                  <span
                    key={bagRef.bag_id}
                    className="bag-chip"
                    style={{ borderColor: access.color }}
                    title={`${bag ? bag.name : 'Unknown'} (${access.label})`}
                  >
                    <span className="bag-chip-dot" style={{ backgroundColor: access.color }}></span>
                    <span className="bag-chip-name">{bag ? bag.name : 'Unknown'}</span>
                  </span>
                );
              })}
          </div>
        )}

        <div className="wiki-meta">
          <div className="meta-item">
            <svg className="meta-icon" width="16" height="16" viewBox="0 0 16 16" fill="none">
              <path d="M13 2H3a1 1 0 0 0-1 1v10a1 1 0 0 0 1 1h10a1 1 0 0 0 1-1V3a1 1 0 0 0-1-1zM5 2v12M2 5h12M2 9h12" stroke="currentColor" strokeWidth="1.5"/>
            </svg>
            <span className="label">Created:</span>
            <span className="value">{formatDate(recipe.created_at)}</span>
          </div>

          <div className="meta-item">
            <svg className="meta-icon" width="16" height="16" viewBox="0 0 16 16" fill="none">
              <circle cx="8" cy="8" r="6" stroke="currentColor" strokeWidth="1.5"/>
              <path d="M8 4v4l3 2" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round"/>
            </svg>
            <span className="label">Last opened:</span>
            <span className="value">{formatDate(recipe.last_opened)}</span>
          </div>

          {recipe.file_size > 0 && (
            <div className="meta-item">
              <svg className="meta-icon" width="16" height="16" viewBox="0 0 16 16" fill="none">
                <path d="M9 2H4a1 1 0 0 0-1 1v10a1 1 0 0 0 1 1h8a1 1 0 0 0 1-1V6L9 2z" stroke="currentColor" strokeWidth="1.5"/>
                <path d="M9 2v4h4" stroke="currentColor" strokeWidth="1.5"/>
              </svg>
              <span className="label">Cache:</span>
              <span className="value">{formatFileSize(recipe.file_size)}</span>
            </div>
          )}
        </div>
      </div>

      <div className="wiki-card-footer">
        <button className="btn btn-primary btn-open" onClick={onOpen} title="Open recipe">
          <svg width="16" height="16" viewBox="0 0 16 16" fill="none">
            <path d="M1 8s3-5 7-5 7 5 7 5-3 5-7 5-7-5-7-5z" stroke="currentColor" strokeWidth="1.5"/>
            <circle cx="8" cy="8" r="2" stroke="currentColor" strokeWidth="1.5"/>
          </svg>
          Open
        </button>
        <button className="btn btn-secondary btn-edit" onClick={onEdit} title="Edit recipe">
          <svg width="16" height="16" viewBox="0 0 16 16" fill="none">
            <path d="M11.5 2.5l2 2M2 14l1-4 9-9 2 2-9 9-4 1z" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" strokeLinejoin="round"/>
          </svg>
          Edit
        </button>
        <button className="btn btn-danger btn-delete" onClick={onDelete} title="Delete recipe">
          <svg width="16" height="16" viewBox="0 0 16 16" fill="none">
            <path d="M2 4h12M5 4V3a1 1 0 0 1 1-1h4a1 1 0 0 1 1 1v1M13 4v9a1 1 0 0 1-1 1H4a1 1 0 0 1-1-1V4h10z" stroke="currentColor" strokeWidth="1.5"/>
          </svg>
          Delete
        </button>
      </div>
    </div>
  );
};

export default RecipeCard;
