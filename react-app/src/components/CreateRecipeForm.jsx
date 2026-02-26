import React, { useState } from 'react';
import '../styles/CreateWikiForm.css';

const CreateRecipeForm = ({ bags, onSubmit, onCancel }) => {
  const [formData, setFormData] = useState({
    name: '',
    description: '',
    templateBagIds: [],
    localOnly: false,
  });
  const [errors, setErrors] = useState({});
  const [isSubmitting, setIsSubmitting] = useState(false);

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
        await onSubmit(formData);
      } catch (error) {
        setErrors({ submit: 'Failed to create recipe. Please try again.' });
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

  const toggleBag = (bagId) => {
    setFormData(prev => {
      const ids = prev.templateBagIds.includes(bagId)
        ? prev.templateBagIds.filter(id => id !== bagId)
        : [...prev.templateBagIds, bagId];
      return { ...prev, templateBagIds: ids };
    });
  };

  const handleOverlayClick = (e) => {
    if (e.target === e.currentTarget) onCancel();
  };

  return (
    <div className="modal-overlay" onClick={handleOverlayClick}>
      <div className="modal-content">
        <form onSubmit={handleSubmit} className="create-wiki-form">
          <div className="form-header">
            <h2>Create New Recipe</h2>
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

            <div className="form-group sync-toggle-group">
              <label className="toggle-label">
                <div className="toggle-info">
                  <span className="toggle-title">
                    <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2">
                      <path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z"/>
                    </svg>
                    Local Only
                  </span>
                  <span className="toggle-description">
                    No cloud sync — data stays on this device. Template/shared bags will download but never push.
                  </span>
                </div>
                <div className="toggle-switch">
                  <input
                    type="checkbox"
                    checked={formData.localOnly}
                    onChange={(e) => handleInputChange('localOnly', e.target.checked)}
                    disabled={isSubmitting}
                  />
                  <span className="toggle-slider"></span>
                </div>
              </label>
            </div>

            {bags.length > 0 && (
              <div className="form-group">
                <label>Include Template Bags (optional)</label>
                <p className="form-hint">
                  Select existing bags to include as read-only templates. A private bag will be auto-created.
                </p>
                <div className="bag-selector">
                  {bags.map(bag => (
                    <label key={bag.id} className="bag-option">
                      <input
                        type="checkbox"
                        checked={formData.templateBagIds.includes(bag.id)}
                        onChange={() => toggleBag(bag.id)}
                        disabled={isSubmitting}
                      />
                      <span className="bag-option-name">{bag.name}</span>
                      {bag.description && (
                        <span className="bag-option-desc">{bag.description}</span>
                      )}
                    </label>
                  ))}
                </div>
              </div>
            )}

            {errors.submit && (
              <div className="error-message">{errors.submit}</div>
            )}
          </div>

          <div className="form-actions">
            <button type="button" className="btn btn-secondary" onClick={onCancel} disabled={isSubmitting}>
              Cancel
            </button>
            <button type="submit" className="btn btn-primary" disabled={isSubmitting}>
              {isSubmitting ? 'Creating...' : 'Create Recipe'}
            </button>
          </div>
        </form>
      </div>
    </div>
  );
};

export default CreateRecipeForm;
