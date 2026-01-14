import React, { useState } from 'react';
import '../styles/MasterPasswordModal.css';

const MasterPasswordModal = ({ onUnlock, onSkip }) => {
  const [password, setPassword] = useState('');
  const [error, setError] = useState(null);
  const [loading, setLoading] = useState(false);

  const handleSubmit = async (e) => {
    e.preventDefault();
    setError(null);

    if (!password) {
      setError('Please enter your password');
      return;
    }

    try {
      setLoading(true);
      const result = await window.pywebview.api.unlock_s3(password);

      if (result.success) {
        onUnlock();
      } else {
        setError(result.error || 'Invalid password');
        setPassword('');
      }
    } catch (err) {
      console.error('Failed to unlock S3:', err);
      setError('Failed to unlock. Please try again.');
    } finally {
      setLoading(false);
    }
  };

  return (
    <div className="password-modal-overlay">
      <div className="password-modal">
        <div className="password-modal-header">
          <div className="password-icon">
            <svg width="48" height="48" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2">
              <rect x="3" y="11" width="18" height="11" rx="2" ry="2"/>
              <path d="M7 11V7a5 5 0 0 1 10 0v4"/>
            </svg>
          </div>
          <h2>Unlock Cloud Sync</h2>
          <p>Enter your master password to enable S3 synchronization</p>
        </div>

        {error && (
          <div className="password-error">
            {error}
          </div>
        )}

        <form onSubmit={handleSubmit} className="password-form">
          <div className="form-group">
            <label htmlFor="password">Master Password</label>
            <input
              type="password"
              id="password"
              value={password}
              onChange={(e) => setPassword(e.target.value)}
              placeholder="Enter your master password"
              autoFocus
              disabled={loading}
            />
          </div>

          <div className="password-actions">
            <button
              type="submit"
              className="btn btn-primary"
              disabled={loading}
            >
              {loading ? 'Unlocking...' : 'Unlock'}
            </button>
            <button
              type="button"
              className="btn btn-secondary"
              onClick={onSkip}
              disabled={loading}
            >
              Skip (Offline Mode)
            </button>
          </div>
        </form>

        <p className="password-hint">
          Your password is used to decrypt your S3 credentials stored locally.
          Skipping will disable cloud sync for this session.
        </p>
      </div>
    </div>
  );
};

export default MasterPasswordModal;
