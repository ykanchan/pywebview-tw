import React, { useState, useEffect } from 'react';
import '../styles/CreateWikiForm.css';

const ACCESS_OPTIONS = ['private', 'shared'];

const ACCESS_COLORS = {
  private: '#6366f1',
  template: '#f59e0b',
  shared: '#10b981',
};

const EditRecipeModal = ({ recipe, bags, templateUpdates, onSave, onUpdatePinnedVersion, onCancel }) => {
  const [formData, setFormData] = useState({
    name: '',
    description: '',
    local_only: false,
    bags: [],
  });
  const [errors, setErrors] = useState({});
  const [isSubmitting, setIsSubmitting] = useState(false);
  const [showAddBag, setShowAddBag] = useState(false);
  const [showAddTemplateBag, setShowAddTemplateBag] = useState(false);

  useEffect(() => {
    if (recipe) {
      setFormData({
        name: recipe.name || '',
        description: recipe.description || '',
        local_only: recipe.local_only || false,
        bags: (recipe.bags || []).map(b => ({ ...b })),
      });
    }
  }, [recipe]);

  const validateForm = () => {
    const newErrors = {};
    if (!formData.name.trim()) {
      newErrors.name = 'Recipe name is required';
    } else if (formData.name.length > 50) {
      newErrors.name = 'Name must be 50 characters or less';
    }
    if (formData.description.length > 200) {
      newErrors.description = 'Description must be 200 characters or less';
    }
    setErrors(newErrors);
    return Object.keys(newErrors).length === 0;
  };

  const handleSubmit = async (e) => {
    e.preventDefault();
    if (validateForm()) {
      setIsSubmitting(true);
      try {
        await onSave(recipe.id, formData);
      } catch (error) {
        setErrors({ submit: 'Failed to update recipe. Please try again.' });
      } finally {
        setIsSubmitting(false);
      }
    }
  };

  const handleInputChange = (field, value) => {
    setFormData(prev => ({ ...prev, [field]: value }));
    if (errors[field]) {
      setErrors(prev => ({ ...prev, [field]: '' }));
    }
  };

  const handleBagAccessChange = (bagId, access) => {
    setFormData(prev => ({
      ...prev,
      bags: prev.bags.map(b =>
        b.bag_id === bagId ? { ...b, access } : b
      ),
    }));
  };

  const handleRemoveBag = (bagId) => {
    setFormData(prev => ({
      ...prev,
      bags: prev.bags.filter(b => b.bag_id !== bagId),
    }));
  };

  const handleAddBag = (bagId, access = 'shared') => {
    const bag = bagMap[bagId];
    const bagRef = { bag_id: bagId, access };
    if (access === 'template' && bag && bag.is_template) {
      bagRef.pinned_version = bag.content_version || 1;
    }
    setFormData(prev => {
      const existingTemplates = prev.bags
        .filter(b => b.access === 'template')
        .sort((a, b) => a.priority - b.priority);
      const existingNonTemplates = prev.bags
        .filter(b => b.access !== 'template')
        .sort((a, b) => a.priority - b.priority);

      // Templates always at lowest priority, new bag at bottom of its section
      let ordered;
      if (access === 'template') {
        ordered = [bagRef, ...existingTemplates, ...existingNonTemplates];
      } else {
        ordered = [...existingTemplates, bagRef, ...existingNonTemplates];
      }

      ordered.forEach((b, i) => { b.priority = i; });
      return { ...prev, bags: ordered };
    });
    setShowAddBag(false);
    setShowAddTemplateBag(false);
  };

  const moveBag = (bagList, index, direction) => {
    const allBags = [...formData.bags];
    // Find actual indices in allBags
    const sorted = allBags.sort((a, b) => a.priority - b.priority);
    const bagId = bagList[index].bag_id;
    const targetBagId = bagList[index + direction]?.bag_id;
    if (!targetBagId) return;

    const idx1 = sorted.findIndex(b => b.bag_id === bagId);
    const idx2 = sorted.findIndex(b => b.bag_id === targetBagId);
    if (idx1 === -1 || idx2 === -1) return;

    [sorted[idx1], sorted[idx2]] = [sorted[idx2], sorted[idx1]];
    sorted.forEach((b, i) => { b.priority = i; });
    setFormData(prev => ({ ...prev, bags: sorted }));
  };

  const handleOverlayClick = (e) => {
    if (e.target === e.currentTarget) onCancel();
  };

  // Build bag lookup
  const bagMap = {};
  bags.forEach(b => { bagMap[b.id] = b; });

  // Split bags into template and normal
  const templateBags = formData.bags
    .filter(b => b.access === 'template')
    .sort((a, b) => b.priority - a.priority);

  const normalBags = formData.bags
    .filter(b => b.access !== 'template')
    .sort((a, b) => b.priority - a.priority);

  // Build template update lookup
  const updateMap = {};
  (templateUpdates || []).forEach(t => { updateMap[t.bag_id] = t; });

  // Available bags not yet in recipe
  const availableTemplateBags = bags.filter(b =>
    b.is_template && !formData.bags.some(rb => rb.bag_id === b.id)
  );
  const availableNormalBags = bags.filter(b =>
    !b.is_template && !formData.bags.some(rb => rb.bag_id === b.id)
  );

  if (!recipe) return null;

  return (
    <div className="modal-overlay" onClick={handleOverlayClick}>
      <div className="modal-content modal-wide">
        <form onSubmit={handleSubmit} className="create-wiki-form">
          <div className="form-header">
            <h2>Edit Recipe</h2>
            <button type="button" className="close-button" onClick={onCancel} aria-label="Close">
              &times;
            </button>
          </div>

          <div className="form-body">
            <div className="form-group">
              <label htmlFor="recipe-name">
                Recipe Name <span className="required">*</span>
              </label>
              <input
                id="recipe-name"
                type="text"
                value={formData.name}
                onChange={(e) => handleInputChange('name', e.target.value)}
                placeholder="Enter recipe name"
                className={errors.name ? 'error' : ''}
                disabled={isSubmitting}
                autoFocus
              />
              {errors.name && <span className="error-text">{errors.name}</span>}
              <span className="char-count">{formData.name.length}/50</span>
            </div>

            <div className="form-group">
              <label htmlFor="recipe-description">Description</label>
              <textarea
                id="recipe-description"
                value={formData.description}
                onChange={(e) => handleInputChange('description', e.target.value)}
                placeholder="Enter recipe description (optional)"
                rows="3"
                className={errors.description ? 'error' : ''}
                disabled={isSubmitting}
              />
              {errors.description && <span className="error-text">{errors.description}</span>}
              <span className="char-count">{formData.description.length}/200</span>
            </div>

            <div className="sync-toggle-group">
              <label className="toggle-label">
                <div className="toggle-info">
                  <span className="toggle-title">
                    <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2">
                      <path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z"/>
                    </svg>
                    Local Only
                  </span>
                  <span className="toggle-description">
                    {formData.local_only
                      ? 'No data is pushed to S3. Template/shared bags are downloaded only.'
                      : recipe.local_only
                        ? 'Enabling sync: all existing local tiddlers will be uploaded to S3 on next open.'
                        : 'Changes are synced to S3 when connected.'}
                  </span>
                </div>
                <div className="toggle-switch">
                  <input
                    type="checkbox"
                    checked={formData.local_only}
                    onChange={(e) => handleInputChange('local_only', e.target.checked)}
                    disabled={isSubmitting}
                  />
                  <span className="toggle-slider"></span>
                </div>
              </label>
            </div>

            {/* Template Bags Section */}
            <div className="form-group">
              <label style={{ color: ACCESS_COLORS.template }}>Template Bags</label>
              <p className="form-hint">
                Read-only bags with versioned content. Tiddlers from templates can be overridden in your private bag.
              </p>

              <div className="bag-composer">
                {templateBags.map((bagRef, index) => {
                  const bag = bagMap[bagRef.bag_id];
                  const update = updateMap[bagRef.bag_id];
                  return (
                    <div key={bagRef.bag_id} className="bag-composer-item">
                      <div className="bag-composer-order">
                        <button type="button" className="btn-icon-sm"
                          onClick={() => moveBag(templateBags, index, -1)}
                          disabled={index === 0 || isSubmitting} title="Move up">&#9650;</button>
                        <button type="button" className="btn-icon-sm"
                          onClick={() => moveBag(templateBags, index, 1)}
                          disabled={index === templateBags.length - 1 || isSubmitting} title="Move down">&#9660;</button>
                      </div>

                      <div className="bag-composer-info" style={{ flex: 1 }}>
                        <span className="bag-composer-name">{bag ? bag.name : bagRef.bag_id.slice(0, 8)}</span>
                        <span style={{ fontSize: '0.75rem', color: '#888', marginLeft: '8px' }}>
                          v{bagRef.pinned_version || '?'}
                          {update && update.has_update && (
                            <span style={{ color: '#f59e0b', marginLeft: '4px' }}>
                              → v{update.available_version}
                            </span>
                          )}
                        </span>
                      </div>

                      {update && update.has_update && onUpdatePinnedVersion && (
                        <button type="button" className="btn btn-secondary btn-sm"
                          onClick={() => onUpdatePinnedVersion(recipe.id, bagRef.bag_id)}
                          disabled={isSubmitting}
                          style={{ fontSize: '0.7rem', padding: '2px 8px', marginRight: '4px' }}>
                          Update
                        </button>
                      )}

                      <button type="button" className="btn-icon-sm btn-remove"
                        onClick={() => handleRemoveBag(bagRef.bag_id)}
                        disabled={isSubmitting} title="Remove template bag">&times;</button>
                    </div>
                  );
                })}

                {templateBags.length === 0 && (
                  <p className="no-bags-msg">No template bags.</p>
                )}
              </div>

              {availableTemplateBags.length > 0 && (
                <div className="add-bag-section">
                  {showAddTemplateBag ? (
                    <div className="add-bag-dropdown">
                      {availableTemplateBags.map(bag => (
                        <button key={bag.id} type="button" className="add-bag-option"
                          onClick={() => handleAddBag(bag.id, 'template')} disabled={isSubmitting}>
                          {bag.name}
                          <span style={{ fontSize: '0.7rem', color: '#888', marginLeft: '6px' }}>v{bag.content_version || 1}</span>
                        </button>
                      ))}
                      <button type="button" className="btn btn-secondary btn-sm"
                        onClick={() => setShowAddTemplateBag(false)}>Cancel</button>
                    </div>
                  ) : (
                    <button type="button" className="btn btn-secondary btn-sm"
                      onClick={() => setShowAddTemplateBag(true)} disabled={isSubmitting}>
                      + Add Template Bag
                    </button>
                  )}
                </div>
              )}
            </div>

            {/* Normal Bags Section */}
            <div className="form-group">
              <label>Bags</label>
              <p className="form-hint">
                Private and shared bags. Top bag has highest priority. New tiddlers are created in the top-most writable bag.
              </p>

              <div className="bag-composer">
                {normalBags.map((bagRef, index) => {
                  const bag = bagMap[bagRef.bag_id];
                  return (
                    <div key={bagRef.bag_id} className="bag-composer-item">
                      <div className="bag-composer-order">
                        <button type="button" className="btn-icon-sm"
                          onClick={() => moveBag(normalBags, index, -1)}
                          disabled={index === 0 || isSubmitting} title="Move up">&#9650;</button>
                        <button type="button" className="btn-icon-sm"
                          onClick={() => moveBag(normalBags, index, 1)}
                          disabled={index === normalBags.length - 1 || isSubmitting} title="Move down">&#9660;</button>
                      </div>

                      <div className="bag-composer-info">
                        <span className="bag-composer-name">{bag ? bag.name : bagRef.bag_id.slice(0, 8)}</span>
                      </div>

                      <button type="button" className="bag-access-btn"
                        onClick={() => {
                          const idx = ACCESS_OPTIONS.indexOf(bagRef.access);
                          handleBagAccessChange(bagRef.bag_id, ACCESS_OPTIONS[(idx + 1) % ACCESS_OPTIONS.length]);
                        }}
                        disabled={isSubmitting}
                        style={{ color: ACCESS_COLORS[bagRef.access], borderColor: ACCESS_COLORS[bagRef.access] }}
                        title="Click to cycle: private → shared">
                        {bagRef.access}
                      </button>

                      <button type="button" className="btn-icon-sm btn-remove"
                        onClick={() => handleRemoveBag(bagRef.bag_id)}
                        disabled={isSubmitting} title="Remove bag">&times;</button>
                    </div>
                  );
                })}

                {normalBags.length === 0 && (
                  <p className="no-bags-msg">No bags in this recipe.</p>
                )}
              </div>

              {availableNormalBags.length > 0 && (
                <div className="add-bag-section">
                  {showAddBag ? (
                    <div className="add-bag-dropdown">
                      {availableNormalBags.map(bag => (
                        <button key={bag.id} type="button" className="add-bag-option"
                          onClick={() => handleAddBag(bag.id, 'shared')} disabled={isSubmitting}>
                          {bag.name}
                          {bag.description && <span className="add-bag-desc">{bag.description}</span>}
                        </button>
                      ))}
                      <button type="button" className="btn btn-secondary btn-sm"
                        onClick={() => setShowAddBag(false)}>Cancel</button>
                    </div>
                  ) : (
                    <button type="button" className="btn btn-secondary btn-sm"
                      onClick={() => setShowAddBag(true)} disabled={isSubmitting}>
                      + Add Bag
                    </button>
                  )}
                </div>
              )}
            </div>

            {errors.submit && (
              <div className="error-message">{errors.submit}</div>
            )}
          </div>

          <div className="form-actions">
            <button type="button" className="btn btn-secondary" onClick={onCancel} disabled={isSubmitting}>
              Cancel
            </button>
            <button type="submit" className="btn btn-primary" disabled={isSubmitting}>
              {isSubmitting ? 'Saving...' : 'Save Changes'}
            </button>
          </div>
        </form>
      </div>
    </div>
  );
};

export default EditRecipeModal;
