import React, { useState, useEffect } from 'react';
import Header from './components/Header';
import WikiList from './components/WikiList';
import CreateWikiForm from './components/CreateWikiForm';
import EditWikiModal from './components/EditWikiModal';
import Footer from './components/Footer';
import S3Settings from './components/S3Settings';
import MasterPasswordModal from './components/MasterPasswordModal';
import BagManagementModal from './components/BagManagementModal';
import GlobalBagManager from './components/GlobalBagManager';
import ChangesModal from './components/ChangesModal';
import Toast from './components/Toast';
import './styles/App.css';

function App() {
  const [wikis, setWikis] = useState([]);
  const [showCreateForm, setShowCreateForm] = useState(false);
  const [showEditModal, setShowEditModal] = useState(false);
  const [editingWiki, setEditingWiki] = useState(null);
  const [showS3Settings, setShowS3Settings] = useState(false);
  const [showPasswordModal, setShowPasswordModal] = useState(false);
  const [showBagManagement, setShowBagManagement] = useState(false);
  const [managingWiki, setManagingWiki] = useState(null);
  const [showGlobalBagManager, setShowGlobalBagManager] = useState(false);
  const [s3Unlocked, setS3Unlocked] = useState(false);
  const [loading, setLoading] = useState(false);
  const [searchTerm, setSearchTerm] = useState('');
  const [error, setError] = useState(null);
  const [showChangesModal, setShowChangesModal] = useState(false);
  const [changeDetails, setChangeDetails] = useState(null);
  const [currentWiki, setCurrentWiki] = useState(null);
  const [toastMessage, setToastMessage] = useState(null);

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

      // Fetch unseen changes for each wiki
      const wikisWithChanges = await Promise.all(
        wikiList.map(async (wiki) => {
          try {
            const changes = await window.pywebview.api.get_unseen_changes(wiki.id);
            return { ...wiki, unseenChanges: changes.total_count || 0 };
          } catch (err) {
            console.error(`[React] Failed to get changes for ${wiki.id}:`, err);
            return { ...wiki, unseenChanges: 0 };
          }
        })
      );

      setWikis(wikisWithChanges);
    } catch (error) {
      // Fallback to list_wikis if get_all_wikis_s3_config fails
      try {
        const wikiList = await window.pywebview.api.list_wikis();
        console.log('[React] Received wiki list (fallback):', wikiList);

        // Try to fetch unseen changes even in fallback mode
        const wikisWithChanges = await Promise.all(
          wikiList.map(async (wiki) => {
            try {
              const changes = await window.pywebview.api.get_unseen_changes(wiki.id);
              return { ...wiki, unseenChanges: changes.total_count || 0 };
            } catch (err) {
              return { ...wiki, unseenChanges: 0 };
            }
          })
        );

        setWikis(wikisWithChanges);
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
        // Check for unseen changes
        const changes = await window.pywebview.api.get_unseen_changes(wikiId);

        if (changes.total_count > 0) {
          // Show changes modal
          const wiki = wikis.find(w => w.id === wikiId);
          setCurrentWiki(wiki);
          setChangeDetails(changes);
          setShowChangesModal(true);
        } else {
          // Open directly
          await openWikiDirect(wikiId);
        }
      } else {
        console.warn('PyWebView API not available');
      }
    } catch (error) {
      console.error('Failed to open wiki:', error);
      setError('Failed to open wiki. Please try again.');
    }
  };

  const openWikiDirect = async (wikiId) => {
    try {
      const result = await window.pywebview.api.open_wiki(wikiId);

      if (result.is_mobile) {
        // Python handles everything via load_html()
        console.log('[React] Mobile: Python loaded wiki via load_html()');
      } else {
        console.log('[React] Desktop: wiki opened in new window');
      }

      // Reload wikis to update unseen changes count
      await loadWikis();
    } catch (error) {
      console.error('Failed to open wiki:', error);
      setError('Failed to open wiki. Please try again.');
    }
  };

  const handleDismissChangesAndOpen = async () => {
    if (!currentWiki) return;

    try {
      // Mark changes as seen
      await window.pywebview.api.mark_changes_seen(currentWiki.id);

      // Close modal
      setShowChangesModal(false);

      // Show toast with notification
      const totalChanges = changeDetails.total_count;
      setToastMessage(
        `${totalChanges} change${totalChanges !== 1 ? 's' : ''} detected - View details in $:/SyncOverrideLogs tiddler`
      );

      // Open wiki
      await openWikiDirect(currentWiki.id);

      // Clear state
      setCurrentWiki(null);
      setChangeDetails(null);
    } catch (error) {
      console.error('Failed to dismiss changes:', error);
      setError('Failed to process changes. Please try again.');
    }
  };

  const handleCancelChanges = () => {
    setShowChangesModal(false);
    setCurrentWiki(null);
    setChangeDetails(null);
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

  const handleManageBags = (wiki) => {
    setManagingWiki(wiki);
    setShowBagManagement(true);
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
        onOpenBagManager={() => setShowGlobalBagManager(true)}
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

      {showBagManagement && managingWiki && (
        <BagManagementModal
          wiki={managingWiki}
          onClose={() => {
            setShowBagManagement(false);
            setManagingWiki(null);
          }}
        />
      )}

      {showGlobalBagManager && (
        <GlobalBagManager
          onClose={() => setShowGlobalBagManager(false)}
        />
      )}

      {showChangesModal && currentWiki && changeDetails && (
        <ChangesModal
          wiki={currentWiki}
          changes={changeDetails}
          onDismiss={handleDismissChangesAndOpen}
          onCancel={handleCancelChanges}
        />
      )}

      {toastMessage && (
        <Toast
          message={toastMessage}
          duration={10000}
          onDismiss={() => setToastMessage(null)}
        />
      )}

      <WikiList
        wikis={filteredWikis}
        onOpenWiki={handleOpenWiki}
        onDeleteWiki={handleDeleteWiki}
        onEditWiki={handleEditWiki}
        onManageBags={handleManageBags}
        loading={loading}
      />

      <Footer />
    </div>
  );
}

export default App;
