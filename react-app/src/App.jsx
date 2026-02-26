import React, { useState, useEffect } from 'react';
import Header from './components/Header';
import RecipeList from './components/RecipeList';
import BagList from './components/BagList';
import CreateRecipeForm from './components/CreateRecipeForm';
import CreateBagForm from './components/CreateBagForm';
import EditRecipeModal from './components/EditRecipeModal';
import Footer from './components/Footer';
import S3Settings from './components/S3Settings';
import MasterPasswordModal from './components/MasterPasswordModal';
import './styles/App.css';

function App() {
  const [recipes, setRecipes] = useState([]);
  const [bags, setBags] = useState([]);
  const [activeView, setActiveView] = useState('recipes');
  const [showCreateRecipe, setShowCreateRecipe] = useState(false);
  const [showCreateBag, setShowCreateBag] = useState(false);
  const [showEditRecipe, setShowEditRecipe] = useState(false);
  const [editingRecipe, setEditingRecipe] = useState(null);
  const [showS3Settings, setShowS3Settings] = useState(false);
  const [showPasswordModal, setShowPasswordModal] = useState(false);
  const [s3Unlocked, setS3Unlocked] = useState(false);
  const [loading, setLoading] = useState(false);
  const [searchTerm, setSearchTerm] = useState('');
  const [error, setError] = useState(null);
  const [templateUpdates, setTemplateUpdates] = useState({});

  useEffect(() => {
    const handlePywebviewReady = async () => {
      console.log('[React] PyWebView ready');
      await loadData();
      await checkS3Config();
    };
    window.addEventListener('pywebviewready', handlePywebviewReady);

    // Refresh data when window regains focus (e.g., after template editor closes)
    // Use silent refresh — no loading spinner so cards stay visible/clickable
    const handleFocus = () => {
      console.log('[React] handleFocus fired at', performance.now().toFixed(0));
      if (window.pywebview && window.pywebview.api) {
        loadData(true);
      }
    };
    window.addEventListener('focus', handleFocus);

    return () => {
      window.removeEventListener('pywebviewready', handlePywebviewReady);
      window.removeEventListener('focus', handleFocus);
    };
  }, []);

  const checkS3Config = async () => {
    try {
      const hasCredentials = await window.pywebview.api.s3_credentials_exist();
      if (hasCredentials) {
        const config = await window.pywebview.api.get_s3_config();
        if (config.unlocked) {
          setS3Unlocked(true);
        } else {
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
    await loadData();
    checkTemplateUpdates();
  };

  const handleSkipS3 = () => {
    setShowPasswordModal(false);
    setS3Unlocked(false);
  };

  const loadData = async (silent = false) => {
    const t0 = performance.now();
    console.log('[React] loadData START (silent=' + silent + ') at', t0.toFixed(0));
    if (!silent) {
      setLoading(true);
    }
    setError(null);
    try {
      const [recipeList, bagList] = await Promise.all([
        window.pywebview.api.list_recipes(),
        window.pywebview.api.list_bags(),
      ]);
      const t1 = performance.now();
      console.log('[React] loadData API returned in', (t1 - t0).toFixed(0), 'ms');
      setRecipes(recipeList);
      setBags(bagList);
    } catch (err) {
      console.error('[React] Failed to load data:', err);
      if (!silent) {
        setError('Failed to load data. Please try again.');
      }
    } finally {
      setLoading(false);
      console.log('[React] loadData DONE in', (performance.now() - t0).toFixed(0), 'ms');
    }
  };

  const checkTemplateUpdates = async () => {
    try {
      const recipeList = await window.pywebview.api.list_recipes();
      const updates = {};
      for (const recipe of recipeList) {
        const hasTemplates = (recipe.bags || []).some(b => b.access === 'template');
        if (hasTemplates) {
          try {
            const status = await window.pywebview.api.check_template_updates(recipe.id);
            if (status && status.some(t => t.has_update)) {
              updates[recipe.id] = status;
            }
          } catch (e) {
            // Non-fatal
          }
        }
      }
      setTemplateUpdates(updates);
    } catch (err) {
      console.error('[React] Failed to check template updates:', err);
    }
  };

  // Recipe operations
  const handleCreateRecipe = async (data) => {
    try {
      setError(null);
      await window.pywebview.api.create_recipe(
        data.name, data.description, data.templateBagIds || [],
        data.localOnly || false
      );
      await loadData();
      setShowCreateRecipe(false);
    } catch (err) {
      console.error('Failed to create recipe:', err);
      setError('Failed to create recipe.');
      throw err;
    }
  };

  const handleEditRecipe = (recipe) => {
    setEditingRecipe(recipe);
    setShowEditRecipe(true);
  };

  const handleSaveRecipe = async (recipeId, formData) => {
    try {
      setError(null);
      await window.pywebview.api.update_recipe(recipeId, formData.name, formData.description, formData.local_only);
      if (formData.bags) {
        await window.pywebview.api.update_recipe_bags(recipeId, formData.bags);
      }
      await loadData();
      setShowEditRecipe(false);
      setEditingRecipe(null);
    } catch (err) {
      console.error('Failed to update recipe:', err);
      setError('Failed to update recipe.');
      throw err;
    }
  };

  const handleOpenRecipe = async (recipeId) => {
    try {
      setError(null);
      await window.pywebview.api.open_recipe(recipeId);
    } catch (err) {
      console.error('Failed to open recipe:', err);
      setError('Failed to open recipe.');
    }
  };

  const handleDeleteRecipe = async (recipeId) => {
    if (window.confirm('Delete this recipe? The bags it uses will not be deleted.')) {
      try {
        setError(null);
        await window.pywebview.api.delete_recipe(recipeId);
        await loadData();
      } catch (err) {
        console.error('Failed to delete recipe:', err);
        setError('Failed to delete recipe.');
      }
    }
  };

  // Bag operations
  const handleCreateBag = async (data) => {
    try {
      setError(null);
      if (data.is_template) {
        await window.pywebview.api.create_template_bag(data.name, data.description);
      } else {
        await window.pywebview.api.create_bag(data.name, data.description);
      }
      await loadData();
      setShowCreateBag(false);
    } catch (err) {
      console.error('Failed to create bag:', err);
      setError('Failed to create bag.');
      throw err;
    }
  };

  const handleEditTemplateBag = async (bagId) => {
    try {
      setError(null);
      await window.pywebview.api.open_template_bag(bagId);
    } catch (err) {
      console.error('Failed to open template bag:', err);
      setError('Failed to open template bag.');
    }
  };

  const handleDeleteBag = async (bagId) => {
    if (window.confirm('Delete this bag? This will fail if the bag is used by any recipe.')) {
      try {
        setError(null);
        await window.pywebview.api.delete_bag(bagId);
        await loadData();
      } catch (err) {
        console.error('Failed to delete bag:', err);
        setError(String(err).includes('used by recipe')
          ? 'Cannot delete: bag is in use by a recipe.'
          : 'Failed to delete bag.');
      }
    }
  };

  // Filtering
  const filteredRecipes = recipes.filter(r =>
    r.name.toLowerCase().includes(searchTerm.toLowerCase()) ||
    (r.description && r.description.toLowerCase().includes(searchTerm.toLowerCase()))
  );

  const filteredBags = bags.filter(b =>
    b.name.toLowerCase().includes(searchTerm.toLowerCase()) ||
    (b.description && b.description.toLowerCase().includes(searchTerm.toLowerCase()))
  );

  const handleCreateNew = () => {
    if (activeView === 'recipes') {
      setShowCreateRecipe(true);
    } else {
      setShowCreateBag(true);
    }
  };

  return (
    <div className="app">
      <Header
        activeView={activeView}
        onViewChange={setActiveView}
        onCreateNew={handleCreateNew}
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

      {showCreateRecipe && (
        <CreateRecipeForm
          bags={bags}
          onSubmit={handleCreateRecipe}
          onCancel={() => setShowCreateRecipe(false)}
        />
      )}

      {showCreateBag && (
        <CreateBagForm
          onSubmit={handleCreateBag}
          onCancel={() => setShowCreateBag(false)}
        />
      )}

      {showEditRecipe && editingRecipe && (
        <EditRecipeModal
          recipe={editingRecipe}
          bags={bags}
          templateUpdates={templateUpdates[editingRecipe.id] || []}
          onSave={handleSaveRecipe}
          onUpdatePinnedVersion={async (recipeId, bagId) => {
            try {
              await window.pywebview.api.update_pinned_version(recipeId, bagId);
              await loadData();
              checkTemplateUpdates();
            } catch (err) {
              console.error('Failed to update pinned version:', err);
            }
          }}
          onCancel={() => {
            setShowEditRecipe(false);
            setEditingRecipe(null);
          }}
        />
      )}

      {showS3Settings && (
        <S3Settings
          onClose={() => {
            setShowS3Settings(false);
            loadData();
          }}
          recipes={recipes}
          onRefreshData={loadData}
        />
      )}

      {showPasswordModal && (
        <MasterPasswordModal
          onUnlock={handleS3Unlocked}
          onSkip={handleSkipS3}
        />
      )}

      {activeView === 'recipes' ? (
        <RecipeList
          recipes={filteredRecipes}
          bags={bags}
          templateUpdates={templateUpdates}
          onOpenRecipe={handleOpenRecipe}
          onDeleteRecipe={handleDeleteRecipe}
          onEditRecipe={handleEditRecipe}
          loading={loading}
        />
      ) : (
        <BagList
          bags={filteredBags}
          recipes={recipes}
          onDeleteBag={handleDeleteBag}
          onEditTemplateBag={handleEditTemplateBag}
          loading={loading}
        />
      )}

      <Footer />
    </div>
  );
}

export default App;
