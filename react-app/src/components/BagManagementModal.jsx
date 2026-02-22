import React, { useState, useEffect } from 'react';
import '../styles/BagManagementModal.css';

const BagManagementModal = ({ wiki, onClose }) => {
  const [recipeBags, setRecipeBags] = useState([]);
  const [allBags, setAllBags] = useState([]);
  const [loading, setLoading] = useState(true);
  const [showCreateBag, setShowCreateBag] = useState(false);
  const [showAddBag, setShowAddBag] = useState(false);
  const [newBag, setNewBag] = useState({ name: '', description: '' });
  const [errors, setErrors] = useState({});
  const [isSubmitting, setIsSubmitting] = useState(false);
  const [draggedIndex, setDraggedIndex] = useState(null);

  useEffect(() => {
    loadData();
  }, [wiki.id]);

  const loadData = async () => {
    setLoading(true);
    try {
      const recipeInfo = await window.pywebview.api.get_recipe_info(wiki.id);
      const allBagsData = await window.pywebview.api.list_all_bags();

      setRecipeBags(recipeInfo.bags || []);
      setAllBags(allBagsData || []);
    } catch (error) {
      console.error('Error loading bag data:', error);
    } finally {
      setLoading(false);
    }
  };

  const isInRecipe = (bagId) => {
    return recipeBags.some(b => b.bag_id === bagId);
  };

  const validateBagName = (name) => {
    if (!name || name.trim() === '') {
      return 'Bag name is required';
    }
    if (name.length > 100) {
      return 'Bag name must be less than 100 characters';
    }
    if (allBags.some(b => b.name.toLowerCase() === name.trim().toLowerCase())) {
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
      await loadData();
    } catch (error) {
      console.error('Error creating bag:', error);
      setErrors({ general: 'Failed to create bag. Please try again.' });
    } finally {
      setIsSubmitting(false);
    }
  };

  const handleAddToRecipe = async (bagId) => {
    try {
      const maxPriority = recipeBags.length > 0
        ? Math.max(...recipeBags.map(b => b.priority))
        : 0;
      const newPriority = maxPriority + 1;

      await window.pywebview.api.add_bag_to_wiki(wiki.id, bagId, newPriority, true);
      await loadData();
    } catch (error) {
      console.error('Error adding bag to recipe:', error);
    }
  };

  const handleRemoveFromRecipe = async (bagId) => {
    if (!confirm('Remove this bag from the recipe? Tiddlers in the bag will still exist.')) {
      return;
    }

    try {
      await window.pywebview.api.remove_bag_from_wiki(wiki.id, bagId);
      await loadData();
    } catch (error) {
      console.error('Error removing bag from recipe:', error);
    }
  };

  const handleToggleWritable = async (bagId, isWritable) => {
    try {
      const bag = recipeBags.find(b => b.bag_id === bagId);
      if (!bag) return;

      await window.pywebview.api.add_bag_to_wiki(
        wiki.id,
        bagId,
        bag.priority,
        isWritable
      );
      await loadData();
    } catch (error) {
      console.error('Error toggling writable status:', error);
    }
  };

  const handleDragStart = (e, index) => {
    setDraggedIndex(index);
    e.dataTransfer.effectAllowed = 'move';
  };

  const handleDragOver = (e) => {
    e.preventDefault();
    e.dataTransfer.dropEffect = 'move';
  };

  const handleDrop = async (e, dropIndex) => {
    e.preventDefault();

    if (draggedIndex === null || draggedIndex === dropIndex) {
      setDraggedIndex(null);
      return;
    }

    const newRecipeBags = [...recipeBags];
    const [draggedBag] = newRecipeBags.splice(draggedIndex, 1);
    newRecipeBags.splice(dropIndex, 0, draggedBag);

    // Reassign priorities based on new order (highest priority = 1)
    const updatedBags = newRecipeBags.map((bag, idx) => ({
      ...bag,
      priority: newRecipeBags.length - idx
    }));

    setRecipeBags(updatedBags);
    setDraggedIndex(null);

    try {
      const bagOrder = updatedBags.map(b => ({
        bag_id: b.bag_id,
        priority: b.priority,
        is_writable: b.is_writable
      }));

      await window.pywebview.api.reorder_recipe_bags(wiki.id, bagOrder);
    } catch (error) {
      console.error('Error reordering bags:', error);
      await loadData(); // Reload on error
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
        <div className="modal-content bag-management-modal" onClick={e => e.stopPropagation()}>
          <div className="loading-spinner">Loading bag data...</div>
        </div>
      </div>
    );
  }

  return (
    <div className="modal-overlay" onClick={onClose}>
      <div className="modal-content bag-management-modal" onClick={e => e.stopPropagation()}>
        <div className="modal-header">
          <h2>Manage Bags &amp; Recipe</h2>
          <button className="close-button" onClick={onClose} aria-label="Close">×</button>
        </div>

        <div className="modal-body">
          {/* Section 1: Recipe Bags */}
          <section className="recipe-section">
            <div className="section-header">
              <h3>Recipe for "{wiki.name}"</h3>
              <span className="badge">{recipeBags.length} bags</span>
              <button
                className="btn-primary btn-sm"
                onClick={() => setShowAddBag(!showAddBag)}
              >
                + Add Existing Bag
              </button>
            </div>

            {showAddBag && (
              <div className="add-bag-section">
                <p>Select a bag to add to this recipe:</p>
                <div className="add-bag-list">
                  {allBags.filter(b => !isInRecipe(b.bag_id)).map(bag => (
                    <button
                      key={bag.bag_id}
                      className="add-bag-item"
                      onClick={() => {
                        handleAddToRecipe(bag.bag_id);
                        setShowAddBag(false);
                      }}
                    >
                      <strong>{bag.name}</strong>
                      {bag.description && <span> — {bag.description}</span>}
                    </button>
                  ))}
                  {allBags.filter(b => !isInRecipe(b.bag_id)).length === 0 && (
                    <p className="empty-state">All bags are already in this recipe.</p>
                  )}
                </div>
              </div>
            )}

            <div className="recipe-bags-list">
              {recipeBags.map((bag, index) => (
                <div
                  key={bag.bag_id}
                  className={`recipe-bag-row ${bag.is_writable ? 'writable' : 'readonly'} ${draggedIndex === index ? 'dragging' : ''}`}
                  draggable
                  onDragStart={e => handleDragStart(e, index)}
                  onDragOver={handleDragOver}
                  onDrop={e => handleDrop(e, index)}
                >
                  <span className="drag-handle" title="Drag to reorder">⋮⋮</span>
                  <span className="priority-badge">#{bag.priority}</span>
                  <div className="bag-info">
                    <strong>{bag.name}</strong>
                    {bag.description && <p>{bag.description}</p>}
                  </div>
                  {!bag.is_writable && <span className="readonly-badge">Read-only</span>}
                  <label className="checkbox-label">
                    <input
                      type="checkbox"
                      checked={bag.is_writable}
                      onChange={e => handleToggleWritable(bag.bag_id, e.target.checked)}
                    />
                    Writable
                  </label>
                  <button
                    className="btn-icon btn-danger"
                    onClick={() => handleRemoveFromRecipe(bag.bag_id)}
                    title="Remove from recipe"
                    aria-label="Remove from recipe"
                  >
                    ⊖
                  </button>
                </div>
              ))}
              {recipeBags.length === 0 && (
                <p className="empty-state">No bags in recipe. Add a bag to get started.</p>
              )}
            </div>
          </section>

          <hr className="section-divider" />

          {/* Section 2: All Bags */}
          <section className="all-bags-section">
            <div className="section-header">
              <h3>All Bags</h3>
              <span className="badge">{allBags.length} bags</span>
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
                    onChange={e => setNewBag({...newBag, name: e.target.value})}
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
                    onChange={e => setNewBag({...newBag, description: e.target.value})}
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

            <div className="all-bags-grid">
              {allBags.map(bag => (
                <div key={bag.bag_id} className="bag-card">
                  <h4>{bag.name}</h4>
                  {bag.description && <p className="bag-description">{bag.description}</p>}
                  <div className="bag-meta">
                    <span>Created: {formatDate(bag.created_at)}</span>
                    <span>Tiddlers: {bag.tiddler_count || 0}</span>
                    <span>Used in: {bag.wiki_count || 0} wikis</span>
                  </div>
                  {isInRecipe(bag.bag_id) ? (
                    <button className="btn-secondary btn-block" disabled>
                      ✓ In Recipe
                    </button>
                  ) : (
                    <button
                      className="btn-primary btn-block"
                      onClick={() => handleAddToRecipe(bag.bag_id)}
                    >
                      Add to Recipe
                    </button>
                  )}
                </div>
              ))}
              {allBags.length === 0 && (
                <p className="empty-state">No bags found. Create one to get started.</p>
              )}
            </div>
          </section>
        </div>

        <div className="modal-actions">
          <button className="btn-secondary" onClick={onClose}>Close</button>
        </div>
      </div>
    </div>
  );
};

export default BagManagementModal;
