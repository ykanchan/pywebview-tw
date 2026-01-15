import React, { useState, useEffect } from 'react';
import '../styles/S3Settings.css';

const AWS_REGIONS = [
  { value: 'us-east-1', label: 'US East (N. Virginia)' },
  { value: 'us-east-2', label: 'US East (Ohio)' },
  { value: 'us-west-1', label: 'US West (N. California)' },
  { value: 'us-west-2', label: 'US West (Oregon)' },
  { value: 'eu-west-1', label: 'EU (Ireland)' },
  { value: 'eu-west-2', label: 'EU (London)' },
  { value: 'eu-central-1', label: 'EU (Frankfurt)' },
  { value: 'ap-northeast-1', label: 'Asia Pacific (Tokyo)' },
  { value: 'ap-southeast-1', label: 'Asia Pacific (Singapore)' },
  { value: 'ap-southeast-2', label: 'Asia Pacific (Sydney)' },
];

const S3Settings = ({ onClose, wikis, onRefreshWikis }) => {
  const [config, setConfig] = useState({
    bucket: '',
    region: 'us-east-1',
    accessKey: '',
    secretKey: '',
    masterPassword: '',
    confirmPassword: ''
  });
  const [existingConfig, setExistingConfig] = useState(null);
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [testing, setTesting] = useState(false);
  const [syncing, setSyncing] = useState(false);
  const [testResult, setTestResult] = useState(null);
  const [syncResult, setSyncResult] = useState(null);
  const [error, setError] = useState(null);
  const [wikisWithS3, setWikisWithS3] = useState([]);

  useEffect(() => {
    loadConfig();
    loadWikisS3Config();
  }, []);

  const loadConfig = async () => {
    try {
      setLoading(true);
      const result = await window.pywebview.api.get_s3_config();
      setExistingConfig(result);
      if (result.configured) {
        setConfig(prev => ({
          ...prev,
          bucket: result.bucket || '',
          region: result.region || 'us-east-1'
        }));
      }
    } catch (err) {
      console.error('Failed to load S3 config:', err);
      setError('Failed to load S3 configuration');
    } finally {
      setLoading(false);
    }
  };

  const loadWikisS3Config = async () => {
    try {
      const result = await window.pywebview.api.get_all_wikis_s3_config();
      setWikisWithS3(result);
    } catch (err) {
      console.error('Failed to load wikis S3 config:', err);
    }
  };

  const handleSaveConfig = async (e) => {
    e.preventDefault();
    setError(null);

    // Validate passwords match if setting up new config
    if (!existingConfig?.configured) {
      if (config.masterPassword !== config.confirmPassword) {
        setError('Passwords do not match');
        return;
      }
      if (config.masterPassword.length < 8) {
        setError('Password must be at least 8 characters');
        return;
      }
    }

    // Validate required fields
    if (!config.bucket || !config.region || !config.accessKey || !config.secretKey) {
      setError('Please fill in all required fields');
      return;
    }

    try {
      setSaving(true);
      const result = await window.pywebview.api.save_s3_config(
        config.bucket,
        config.region,
        config.accessKey,
        config.secretKey,
        config.masterPassword
      );

      if (result.success) {
        setTestResult({ success: true, message: 'Configuration saved successfully!' });
        await loadConfig();
        // Clear sensitive fields
        setConfig(prev => ({
          ...prev,
          accessKey: '',
          secretKey: '',
          masterPassword: '',
          confirmPassword: ''
        }));
      } else {
        setError(result.error || 'Failed to save configuration');
      }
    } catch (err) {
      console.error('Failed to save S3 config:', err);
      setError('Failed to save configuration');
    } finally {
      setSaving(false);
    }
  };

  const handleTestConnection = async () => {
    setTestResult(null);
    setTesting(true);

    try {
      const result = await window.pywebview.api.test_s3_connection(config.masterPassword);
      setTestResult(result);
    } catch (err) {
      console.error('Failed to test connection:', err);
      setTestResult({ success: false, error: 'unknown', message: String(err) });
    } finally {
      setTesting(false);
    }
  };

  const handleToggleWikiS3 = async (wikiId, enabled) => {
    try {
      await window.pywebview.api.set_wiki_s3_enabled(wikiId, enabled);
      await loadWikisS3Config();
      if (onRefreshWikis) {
        onRefreshWikis();
      }
    } catch (err) {
      console.error('Failed to toggle wiki S3:', err);
      setError('Failed to update wiki S3 setting');
    }
  };

  const handleDeleteConfig = async () => {
    if (window.confirm('Are you sure you want to delete your S3 configuration? This will disable cloud sync for all wikis.')) {
      try {
        await window.pywebview.api.delete_s3_config();
        setExistingConfig(null);
        setConfig({
          bucket: '',
          region: 'us-east-1',
          accessKey: '',
          secretKey: '',
          masterPassword: '',
          confirmPassword: ''
        });
        await loadWikisS3Config();
      } catch (err) {
        console.error('Failed to delete S3 config:', err);
        setError('Failed to delete configuration');
      }
    }
  };

  const handleSyncRegistry = async () => {
    setSyncResult(null);
    setSyncing(true);

    try {
      const result = await window.pywebview.api.sync_registry();
      console.log('[S3Settings] Sync result:', result);

      if (result.success) {
        const pull = result.pull || {};
        const message = `Synced! Added: ${pull.added || 0}, Updated: ${pull.updated || 0}`;
        setSyncResult({ success: true, message });

        // Refresh wiki list
        await loadWikisS3Config();
        if (onRefreshWikis) {
          onRefreshWikis();
        }
      } else {
        setSyncResult({ success: false, message: result.error || 'Sync failed' });
      }
    } catch (err) {
      console.error('Failed to sync registry:', err);
      setSyncResult({ success: false, message: String(err) });
    } finally {
      setSyncing(false);
    }
  };

  if (loading) {
    return (
      <div className="s3-settings-overlay">
        <div className="s3-settings-modal">
          <div className="loading">Loading...</div>
        </div>
      </div>
    );
  }

  return (
    <div className="s3-settings-overlay" onClick={(e) => e.target === e.currentTarget && onClose()}>
      <div className="s3-settings-modal">
        <div className="s3-settings-header">
          <h2>Cloud Sync Settings</h2>
          <button className="close-btn" onClick={onClose}>&times;</button>
        </div>

        {error && (
          <div className="s3-error">
            <span>{error}</span>
            <button onClick={() => setError(null)}>&times;</button>
          </div>
        )}

        {testResult && (
          <div className={`s3-test-result ${testResult.success ? 'success' : 'error'}`}>
            <span>{testResult.message || (testResult.success ? 'Connection successful!' : 'Connection failed')}</span>
            <button onClick={() => setTestResult(null)}>&times;</button>
          </div>
        )}

        {syncResult && (
          <div className={`s3-test-result ${syncResult.success ? 'success' : 'error'}`}>
            <span>{syncResult.message}</span>
            <button onClick={() => setSyncResult(null)}>&times;</button>
          </div>
        )}

        <form onSubmit={handleSaveConfig} className="s3-config-form">
          <div className="form-section">
            <h3>S3 Configuration</h3>

            <div className="form-group">
              <label htmlFor="bucket">Bucket Name *</label>
              <input
                type="text"
                id="bucket"
                value={config.bucket}
                onChange={(e) => setConfig(prev => ({ ...prev, bucket: e.target.value }))}
                placeholder="my-tiddlywiki-bucket"
                required
              />
            </div>

            <div className="form-group">
              <label htmlFor="region">Region *</label>
              <select
                id="region"
                value={config.region}
                onChange={(e) => setConfig(prev => ({ ...prev, region: e.target.value }))}
              >
                {AWS_REGIONS.map(r => (
                  <option key={r.value} value={r.value}>{r.label}</option>
                ))}
              </select>
            </div>

            <div className="form-group">
              <label htmlFor="accessKey">Access Key ID *</label>
              <input
                type="text"
                id="accessKey"
                value={config.accessKey}
                onChange={(e) => setConfig(prev => ({ ...prev, accessKey: e.target.value }))}
                placeholder={existingConfig?.configured ? '(unchanged)' : 'AKIAIOSFODNN7EXAMPLE'}
                required={!existingConfig?.configured}
              />
            </div>

            <div className="form-group">
              <label htmlFor="secretKey">Secret Access Key *</label>
              <input
                type="password"
                id="secretKey"
                value={config.secretKey}
                onChange={(e) => setConfig(prev => ({ ...prev, secretKey: e.target.value }))}
                placeholder={existingConfig?.configured ? '(unchanged)' : ''}
                required={!existingConfig?.configured}
              />
            </div>
          </div>

          <div className="form-section">
            <h3>Master Password</h3>
            <p className="form-hint">
              {existingConfig?.configured
                ? 'Enter your master password to unlock S3 sync or update credentials.'
                : 'Create a master password to encrypt your S3 credentials. You\'ll need this password each time you start the app.'}
            </p>

            <div className="form-group">
              <label htmlFor="masterPassword">
                {existingConfig?.configured ? 'Master Password' : 'Create Password *'}
              </label>
              <input
                type="password"
                id="masterPassword"
                value={config.masterPassword}
                onChange={(e) => setConfig(prev => ({ ...prev, masterPassword: e.target.value }))}
                placeholder="Enter password"
                required
              />
            </div>

            {!existingConfig?.configured && (
              <div className="form-group">
                <label htmlFor="confirmPassword">Confirm Password *</label>
                <input
                  type="password"
                  id="confirmPassword"
                  value={config.confirmPassword}
                  onChange={(e) => setConfig(prev => ({ ...prev, confirmPassword: e.target.value }))}
                  placeholder="Confirm password"
                  required
                />
              </div>
            )}
          </div>

          <div className="form-actions">
            <button
              type="button"
              className="btn btn-secondary"
              onClick={handleTestConnection}
              disabled={testing || !config.masterPassword}
            >
              {testing ? 'Testing...' : 'Test Connection'}
            </button>
            <button
              type="submit"
              className="btn btn-primary"
              disabled={saving}
            >
              {saving ? 'Saving...' : 'Save Configuration'}
            </button>
            {existingConfig?.configured && (
              <button
                type="button"
                className="btn btn-danger"
                onClick={handleDeleteConfig}
              >
                Delete Config
              </button>
            )}
          </div>
        </form>

        {existingConfig?.configured && existingConfig?.unlocked && (
          <div className="form-section sync-actions">
            <h3>Sync Wiki List</h3>
            <p className="form-hint">
              Sync your wiki list across devices. This downloads wikis from S3 and uploads your local wikis.
            </p>
            <button
              type="button"
              className="btn btn-primary sync-btn"
              onClick={handleSyncRegistry}
              disabled={syncing}
            >
              {syncing ? (
                <>
                  <span className="spinner-small"></span>
                  Syncing...
                </>
              ) : (
                <>
                  <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2">
                    <path d="M21 12a9 9 0 01-9 9m9-9a9 9 0 00-9-9m9 9H3m9 9a9 9 0 01-9-9m9 9c1.66 0 3-4.03 3-9s-1.34-9-3-9m0 18c-1.66 0-3-4.03-3-9s1.34-9 3-9"/>
                  </svg>
                  Sync Wiki List
                </>
              )}
            </button>
          </div>
        )}

        {existingConfig?.configured && (
          <div className="form-section wiki-s3-settings">
            <h3>Per-Wiki Sync Settings</h3>
            <p className="form-hint">Enable or disable S3 sync for individual wikis.</p>

            <div className="wiki-s3-list">
              {wikisWithS3.length === 0 ? (
                <p className="no-wikis">No wikis found. Create a wiki first.</p>
              ) : (
                wikisWithS3.map(wiki => (
                  <div key={wiki.id} className="wiki-s3-item">
                    <div className="wiki-info">
                      <span className="wiki-name">{wiki.name}</span>
                      {wiki.last_sync && (
                        <span className="wiki-last-sync">
                          Last sync: {new Date(wiki.last_sync).toLocaleString()}
                        </span>
                      )}
                    </div>
                    <label className="toggle-switch">
                      <input
                        type="checkbox"
                        checked={wiki.s3_enabled}
                        onChange={(e) => handleToggleWikiS3(wiki.id, e.target.checked)}
                      />
                      <span className="toggle-slider"></span>
                    </label>
                  </div>
                ))
              )}
            </div>
          </div>
        )}

        <div className="s3-settings-footer">
          <p className="security-note">
            Your credentials are encrypted with AES-256 and stored locally.
            S3 bucket versioning is recommended for data recovery.
          </p>
        </div>
      </div>
    </div>
  );
};

export default S3Settings;
