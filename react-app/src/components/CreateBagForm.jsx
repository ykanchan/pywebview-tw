import React, { useState } from 'react';
import '../styles/CreateWikiForm.css';

const CreateBagForm = ({ onSubmit, onCancel }) => {
  const [formData, setFormData] = useState({
    name: '',
    description: '',
    is_template: false,
  });
  const [errors, setErrors] = useState({});
  const [isSubmitting, setIsSubmitting] = useState(false);

  const validateForm = () => {
    const newErrors = {};
    if (!formData.name.trim()) {
      newErrors.name = 'Bag name is required';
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
        setErrors({ submit: 'Failed to create bag. Please try again.' });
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

  const handleOverlayClick = (e) => {
    if (e.target === e.currentTarget) onCancel();
  };

  return (
    <div className="modal-overlay" onClick={handleOverlayClick}>
      <div className="modal-content">
        <form onSubmit={handleSubmit} className="create-wiki-form">
          <div className="form-header">
            <h2>Create New Bag</h2>
            <button type="button" className="close-button" onClick={onCancel} aria-label="Close">
              &times;
            </button>
          </div>

          <div className="form-body">
            <div className="form-group">
              <label htmlFor="bag-name">
                Bag Name <span className="required">*</span>
              </label>
              <input
                id="bag-name"
                type="text"
                value={formData.name}
                onChange={(e) => handleInputChange('name', e.target.value)}
                placeholder="Enter bag name"
                className={errors.name ? 'error' : ''}
                disabled={isSubmitting}
                autoFocus
              />
              {errors.name && <span className="error-text">{errors.name}</span>}
              <span className="char-count">{formData.name.length}/50</span>
            </div>

            <div className="form-group">
              <label htmlFor="bag-description">Description</label>
              <textarea
                id="bag-description"
                value={formData.description}
                onChange={(e) => handleInputChange('description', e.target.value)}
                placeholder="Enter bag description (optional)"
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
                  <span className="toggle-title">Template Bag</span>
                  <span className="toggle-description">
                    {formData.is_template
                      ? 'This bag will be read-only in recipes and supports versioned releases.'
                      : 'Regular bag — can be used as private or shared in recipes.'}
                  </span>
                </div>
                <div className="toggle-switch">
                  <input
                    type="checkbox"
                    checked={formData.is_template}
                    onChange={(e) => handleInputChange('is_template', e.target.checked)}
                    disabled={isSubmitting}
                  />
                  <span className="toggle-slider"></span>
                </div>
              </label>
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
              {isSubmitting ? 'Creating...' : 'Create Bag'}
            </button>
          </div>
        </form>
      </div>
    </div>
  );
};

export default CreateBagForm;
