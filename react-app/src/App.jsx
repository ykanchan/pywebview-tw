import React, { useState, useEffect } from 'react';
import Header from './components/Header';
import WikiList from './components/WikiList';
import CreateWikiForm from './components/CreateWikiForm';
import EditWikiModal from './components/EditWikiModal';
import Footer from './components/Footer';
import S3Settings from './components/S3Settings';
import MasterPasswordModal from './components/MasterPasswordModal';
import './styles/App.css';

function App() {
  const [wikis, setWikis] = useState([]);
  const [showCreateForm, setShowCreateForm] = useState(false);
  const [showEditModal, setShowEditModal] = useState(false);
  const [editingWiki, setEditingWiki] = useState(null);
  const [showS3Settings, setShowS3Settings] = useState(false);
  const [showPasswordModal, setShowPasswordModal] = useState(false);
  const [s3Unlocked, setS3Unlocked] = useState(false);
  const [loading, setLoading] = useState(false);
  const [searchTerm, setSearchTerm] = useState('');
  const [error, setError] = useState(null);

  useEffect(() => {
    // Use pywebview event listener to wait for API to be ready
    const handlePywebviewReady = async () => {
      console.log('[React] PyWebView ready event fired');
      console.log('[React] API object:', window.pywebview.api);
      loadWikis();
      await checkS3Config();
    };

    // Listen for the pywebviewready event
    window.addEventListener('pywebviewready', handlePywebviewReady);

    // Cleanup event listener on unmount
    return () => {
      window.removeEventListener('pywebviewready', handlePywebviewReady);
    };
  }, []);

  const checkS3Config = async () => {
    try {
      const hasCredentials = await window.pywebview.api.s3_credentials_exist();
      if (hasCredentials) {
        // Check if already unlocked
        const config = await window.pywebview.api.get_s3_config();
        if (config.unlocked) {
          setS3Unlocked(true);
        } else {
          // Show password modal
          setShowPasswordModal(true);
        }
      }
    } catch (err) {
      console.error('[React] Failed to check S3 config:', err);
    }
  };

  const handleS3Unlocked = async () => {
    setShowPasswordModal(false);
    setS3Unlocked(true);
    console.log('[React] S3 sync unlocked');
    // Reload wikis to show any new wikis synced from S3
    await loadWikis();
  };

  const handleSkipS3 = () => {
    setShowPasswordModal(false);
    setS3Unlocked(false);
    console.log('[React] S3 sync skipped for this session');
  };

  const loadWikis = async () => {
    console.log('[React] loadWikis called');
    setLoading(true);
    setError(null);
    try {
      // Get wikis with S3 config info
      const wikiList = await window.pywebview.api.get_all_wikis_s3_config();
      console.log('[React] Received wiki list:', wikiList);
      setWikis(wikiList);
    } catch (error) {
      // Fallback to list_wikis if get_all_wikis_s3_config fails
      try {
        const wikiList = await window.pywebview.api.list_wikis();
        console.log('[React] Received wiki list (fallback):', wikiList);
        setWikis(wikiList);
      } catch (fallbackError) {
        console.error('[React] Failed to load wikis:', fallbackError);
        setError('Failed to load wikis. Please try again.');
      }
    } finally {
      setLoading(false);
    }
  };

  const handleCreateWiki = async (wikiData) => {
    try {
      setError(null);
      if (window.pywebview && window.pywebview.api) {
        // Create the wiki
        const newWiki = await window.pywebview.api.create_wiki(wikiData.name, wikiData.description);

        // Enable S3 sync if requested
        if (wikiData.s3Enabled && newWiki.id) {
          await window.pywebview.api.set_wiki_s3_enabled(newWiki.id, true);
        }

        await loadWikis(); // Refresh list
        setShowCreateForm(false);
      } else {
        throw new Error('PyWebView API not available');
      }
    } catch (error) {
      console.error('Failed to create wiki:', error);
      setError('Failed to create wiki. Please try again.');
      throw error; // Re-throw to let form handle it
    }
  };

  const handleEditWiki = (wiki) => {
    setEditingWiki(wiki);
    setShowEditModal(true);
  };

  const handleSaveWiki = async (wikiId, formData) => {
    try {
      setError(null);
      if (window.pywebview && window.pywebview.api) {
        // Update wiki metadata
        await window.pywebview.api.update_wiki(wikiId, formData.name, formData.description);

        // Update S3 sync setting
        await window.pywebview.api.set_wiki_s3_enabled(wikiId, formData.s3Enabled);

        await loadWikis(); // Refresh list
        setShowEditModal(false);
        setEditingWiki(null);
      } else {
        throw new Error('PyWebView API not available');
      }
    } catch (error) {
      console.error('Failed to update wiki:', error);
      setError('Failed to update wiki. Please try again.');
      throw error;
    }
  };

  const handleOpenWiki = async (wikiId) => {
    try {
      setError(null);
      if (window.pywebview && window.pywebview.api) {
        const result = await window.pywebview.api.open_wiki(wikiId);

        // On mobile, Python uses load_url() to navigate, so we don't need to do anything
        if (result.is_mobile) {
          if (result.navigated) {
            // Python already navigated using load_url(), nothing more to do
            console.log('[React] Mobile: Python navigated via load_url()');
          } else if (result.wiki_url) {
            // Fallback: navigate manually if Python didn't
            console.log('[React] Mobile: Navigating manually to:', result.wiki_url);
            const baseUrl = window.location.href.replace(/\/[^\/]*$/, '/');
            const fullUrl = baseUrl + result.wiki_url;
            window.location.href = fullUrl;
          }
        } else {
          console.log('[React] Desktop platform, wiki opened in new window');
        }
      } else {
        console.warn('PyWebView API not available');
      }
    } catch (error) {
      console.error('Failed to open wiki:', error);
      setError('Failed to open wiki. Please try again.');
    }
  };

  const handleDeleteWiki = async (wikiId) => {
    if (window.confirm('Are you sure you want to delete this wiki? This action cannot be undone.')) {
      try {
        setError(null);
        if (window.pywebview && window.pywebview.api) {
          await window.pywebview.api.delete_wiki(wikiId);
          await loadWikis(); // Refresh list
        } else {
          throw new Error('PyWebView API not available');
        }
      } catch (error) {
        console.error('Failed to delete wiki:', error);
        setError('Failed to delete wiki. Please try again.');
      }
    }
  };

  const filteredWikis = wikis.filter(wiki =>
    wiki.name.toLowerCase().includes(searchTerm.toLowerCase()) ||
    (wiki.description && wiki.description.toLowerCase().includes(searchTerm.toLowerCase()))
  );

  return (
    <div className="app">
      <Header
        onCreateNew={() => setShowCreateForm(true)}
        onOpenSettings={() => setShowS3Settings(true)}
        searchTerm={searchTerm}
        onSearchChange={setSearchTerm}
        s3Unlocked={s3Unlocked}
      />

      {error && (
        <div className="error-banner">
          <span>{error}</span>
          <button onClick={() => setError(null)}>&times;</button>
        </div>
      )}

      {showCreateForm && (
        <CreateWikiForm
          onSubmit={handleCreateWiki}
          onCancel={() => setShowCreateForm(false)}
          s3Configured={s3Unlocked}
        />
      )}

      {showEditModal && editingWiki && (
        <EditWikiModal
          wiki={editingWiki}
          onSave={handleSaveWiki}
          onCancel={() => {
            setShowEditModal(false);
            setEditingWiki(null);
          }}
          s3Configured={s3Unlocked}
        />
      )}

      {showS3Settings && (
        <S3Settings
          onClose={() => {
            setShowS3Settings(false);
            loadWikis(); // Refresh to get updated S3 status
          }}
          wikis={wikis}
          onRefreshWikis={loadWikis}
        />
      )}

      {showPasswordModal && (
        <MasterPasswordModal
          onUnlock={handleS3Unlocked}
          onSkip={handleSkipS3}
        />
      )}

      <WikiList
        wikis={filteredWikis}
        onOpenWiki={handleOpenWiki}
        onDeleteWiki={handleDeleteWiki}
        onEditWiki={handleEditWiki}
        loading={loading}
      />

      <Footer />
    </div>
  );
}

export default App;
