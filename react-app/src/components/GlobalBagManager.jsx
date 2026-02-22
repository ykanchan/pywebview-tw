import React, { useState, useEffect } from 'react';
import '../styles/GlobalBagManager.css';

const GlobalBagManager = ({ onClose }) => {
  const [bags, setBags] = useState([]);
  const [loading, setLoading] = useState(true);
  const [showCreateBag, setShowCreateBag] = useState(false);
  const [newBag, setNewBag] = useState({ name: '', description: '' });
  const [errors, setErrors] = useState({});
  const [isSubmitting, setIsSubmitting] = useState(false);

  useEffect(() => {
    loadBags();
  }, []);

  const loadBags = async () => {
    setLoading(true);
    try {
      const allBags = await window.pywebview.api.list_all_bags();
      setBags(allBags || []);
    } catch (error) {
      console.error('Error loading bags:', error);
    } finally {
      setLoading(false);
    }
  };

  const validateBagName = (name) => {
    if (!name || name.trim() === '') {
      return 'Bag name is required';
    }
    if (name.length > 100) {
      return 'Bag name must be less than 100 characters';
    }
    if (bags.some(b => b.name.toLowerCase() === name.trim().toLowerCase())) {
      return 'A bag with this name already exists';
    }
    return null;
  };

  const handleCreateBag = async () => {
    const nameError = validateBagName(newBag.name);
    if (nameError) {
      setErrors({ name: nameError });
      return;
    }

    setIsSubmitting(true);
    setErrors({});

    try {
      await window.pywebview.api.create_bag(newBag.name.trim(), newBag.description.trim());
      setNewBag({ name: '', description: '' });
      setShowCreateBag(false);
      await loadBags();
    } catch (error) {
      console.error('Error creating bag:', error);
      setErrors({ general: 'Failed to create bag. Please try again.' });
    } finally {
      setIsSubmitting(false);
    }
  };

  const handleDeleteBag = async (bagId, bagName) => {
    const message = `Delete bag "${bagName}"?\n\nThis will:\n• Remove the bag from all wikis that use it\n• Delete all tiddlers in the bag\n\nThis action cannot be undone.`;

    if (!window.confirm(message)) {
      return;
    }

    try {
      await window.pywebview.api.delete_bag_global(bagId);
      await loadBags();
    } catch (error) {
      console.error('Error deleting bag:', error);
      alert(`Failed to delete bag: ${error.message || 'Unknown error'}`);
    }
  };

  const formatDate = (dateStr) => {
    if (!dateStr) return 'N/A';
    try {
      return new Date(dateStr).toLocaleDateString();
    } catch {
      return dateStr;
    }
  };

  if (loading) {
    return (
      <div className="modal-overlay" onClick={onClose}>
        <div className="modal-content global-bag-manager" onClick={e => e.stopPropagation()}>
          <div className="loading-spinner">Loading bags...</div>
        </div>
      </div>
    );
  }

  return (
    <div className="modal-overlay" onClick={onClose}>
      <div className="modal-content global-bag-manager" onClick={e => e.stopPropagation()}>
        <div className="modal-header">
          <h2>Global Bag Manager</h2>
          <button className="close-button" onClick={onClose} aria-label="Close">×</button>
        </div>

        <div className="modal-body">
          <div className="section-header">
            <h3>All Bags</h3>
            <span className="badge">{bags.length} bags</span>
            <button
              className="btn-primary btn-sm"
              onClick={() => setShowCreateBag(!showCreateBag)}
            >
              + Create New Bag
            </button>
          </div>

          {showCreateBag && (
            <div className="inline-form">
              <h4>Create New Bag</h4>
              {errors.general && <div className="error-message">{errors.general}</div>}
              <div className="form-group">
                <label htmlFor="bag-name">Bag Name *</label>
                <input
                  id="bag-name"
                  type="text"
                  value={newBag.name}
                  onChange={e => setNewBag({ ...newBag, name: e.target.value })}
                  placeholder="Shared Templates"
                  className={errors.name ? 'input-error' : ''}
                />
                {errors.name && <span className="error-message">{errors.name}</span>}
              </div>
              <div className="form-group">
                <label htmlFor="bag-description">Description (optional)</label>
                <textarea
                  id="bag-description"
                  value={newBag.description}
                  onChange={e => setNewBag({ ...newBag, description: e.target.value })}
                  placeholder="A collection of reusable templates"
                  rows={3}
                />
              </div>
              <div className="form-actions">
                <button
                  className="btn-secondary"
                  onClick={() => {
                    setShowCreateBag(false);
                    setNewBag({ name: '', description: '' });
                    setErrors({});
                  }}
                >
                  Cancel
                </button>
                <button
                  className="btn-primary"
                  onClick={handleCreateBag}
                  disabled={isSubmitting}
                >
                  {isSubmitting ? 'Creating...' : 'Create Bag'}
                </button>
              </div>
            </div>
          )}

          <div className="bags-grid">
            {bags.map(bag => (
              <div key={bag.bag_id} className="bag-card">
                <div className="bag-card-header">
                  <h4>{bag.name}</h4>
                  {bag.wiki_count > 0 && (
                    <span className="usage-badge" title={`Used in ${bag.wiki_count} wikis`}>
                      {bag.wiki_count} wiki{bag.wiki_count !== 1 ? 's' : ''}
                    </span>
                  )}
                </div>
                {bag.description && <p className="bag-description">{bag.description}</p>}
                <div className="bag-meta">
                  <span>Created: {formatDate(bag.created_at)}</span>
                  <span>Tiddlers: {bag.tiddler_count || 0}</span>
                </div>
                <div className="bag-actions">
                  <button
                    className="btn-danger btn-sm btn-block"
                    onClick={() => handleDeleteBag(bag.bag_id, bag.name)}
                    title="Delete bag"
                  >
                    <svg width="14" height="14" viewBox="0 0 16 16" fill="none">
                      <path d="M2 4h12M5 4V3a1 1 0 0 1 1-1h4a1 1 0 0 1 1 1v1M13 4v9a1 1 0 0 1-1 1H4a1 1 0 0 1-1-1V4h10z" stroke="currentColor" strokeWidth="1.5"/>
                    </svg>
                    Delete
                  </button>
                </div>
              </div>
            ))}
            {bags.length === 0 && (
              <p className="empty-state">No bags found. Create one to get started.</p>
            )}
          </div>
        </div>

        <div className="modal-actions">
          <button className="btn-secondary" onClick={onClose}>Close</button>
        </div>
      </div>
    </div>
  );
};

export default GlobalBagManager;
