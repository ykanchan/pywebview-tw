import React, { useState, useEffect } from 'react';
import '../styles/CreateWikiForm.css';

const EditWikiModal = ({ wiki, onSave, onCancel, s3Configured }) => {
  const [formData, setFormData] = useState({
    name: '',
    description: '',
    s3Enabled: false
  });
  const [errors, setErrors] = useState({});
  const [isSubmitting, setIsSubmitting] = useState(false);
  const [s3Available, setS3Available] = useState(false);

  useEffect(() => {
    if (wiki) {
      setFormData({
        name: wiki.name || '',
        description: wiki.description || '',
        s3Enabled: wiki.s3_enabled || false
      });
    }
    checkS3Status();
  }, [wiki, s3Configured]);

  const checkS3Status = async () => {
    try {
      if (window.pywebview?.api?.get_s3_config) {
        const config = await window.pywebview.api.get_s3_config();
        setS3Available(config.configured && config.unlocked);
      }
    } catch (err) {
      console.error('Failed to check S3 status:', err);
    }
  };

  const validateForm = () => {
    const newErrors = {};

    if (!formData.name.trim()) {
      newErrors.name = 'Wiki name is required';
    } else if (formData.name.length > 50) {
      newErrors.name = 'Wiki name must be 50 characters or less';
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
        await onSave(wiki.id, formData);
      } catch (error) {
        setErrors({ submit: 'Failed to update wiki. Please try again.' });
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
    if (e.target === e.currentTarget) {
      onCancel();
    }
  };

  if (!wiki) return null;

  return (
    <div className="modal-overlay" onClick={handleOverlayClick}>
      <div className="modal-content">
        <form onSubmit={handleSubmit} className="create-wiki-form">
          <div className="form-header">
            <h2>Edit Wiki</h2>
            <button
              type="button"
              className="close-button"
              onClick={onCancel}
              aria-label="Close"
            >
              &times;
            </button>
          </div>

          <div className="form-body">
            <div className="form-group">
              <label htmlFor="wiki-name">
                Wiki Name <span className="required">*</span>
              </label>
              <input
                id="wiki-name"
                type="text"
                value={formData.name}
                onChange={(e) => handleInputChange('name', e.target.value)}
                placeholder="Enter wiki name"
                className={errors.name ? 'error' : ''}
                disabled={isSubmitting}
                autoFocus
              />
              {errors.name && <span className="error-text">{errors.name}</span>}
              <span className="char-count">{formData.name.length}/50</span>
            </div>

            <div className="form-group">
              <label htmlFor="wiki-description">Description</label>
              <textarea
                id="wiki-description"
                value={formData.description}
                onChange={(e) => handleInputChange('description', e.target.value)}
                placeholder="Enter wiki description (optional)"
                rows="4"
                className={errors.description ? 'error' : ''}
                disabled={isSubmitting}
              />
              {errors.description && <span className="error-text">{errors.description}</span>}
              <span className="char-count">{formData.description.length}/200</span>
            </div>

            {s3Available && (
              <div className="form-group sync-toggle-group">
                <label className="toggle-label">
                  <div className="toggle-info">
                    <span className="toggle-title">
                      <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2">
                        <path d="M18 10h-1.26A8 8 0 1 0 9 20h9a5 5 0 0 0 0-10z"/>
                      </svg>
                      Enable Cloud Sync
                    </span>
                    <span className="toggle-description">Sync this wiki to S3 for backup and multi-device access</span>
                  </div>
                  <label className="toggle-switch">
                    <input
                      type="checkbox"
                      checked={formData.s3Enabled}
                      onChange={(e) => handleInputChange('s3Enabled', e.target.checked)}
                      disabled={isSubmitting}
                    />
                    <span className="toggle-slider"></span>
                  </label>
                </label>
              </div>
            )}

            {errors.submit && (
              <div className="error-message">
                {errors.submit}
              </div>
            )}
          </div>

          <div className="form-actions">
            <button
              type="button"
              className="btn btn-secondary"
              onClick={onCancel}
              disabled={isSubmitting}
            >
              Cancel
            </button>
            <button
              type="submit"
              className="btn btn-primary"
              disabled={isSubmitting}
            >
              {isSubmitting ? 'Saving...' : 'Save Changes'}
            </button>
          </div>
        </form>
      </div>
    </div>
  );
};

export default EditWikiModal;
