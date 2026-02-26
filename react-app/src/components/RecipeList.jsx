import React from 'react';
import RecipeCard from './RecipeCard';
import '../styles/WikiList.css';

const RecipeList = ({ recipes, bags, templateUpdates, onOpenRecipe, onDeleteRecipe, onEditRecipe, loading }) => {
  if (loading) {
    return (
      <div className="loading-container">
        <div className="spinner"></div>
        <p>Loading recipes...</p>
      </div>
    );
  }

  if (recipes.length === 0) {
    return (
      <div className="empty-state">
        <svg className="empty-icon" width="64" height="64" viewBox="0 0 64 64" fill="none">
          <path d="M32 8v48M8 32h48" stroke="currentColor" strokeWidth="4" strokeLinecap="round"/>
          <circle cx="32" cy="32" r="28" stroke="currentColor" strokeWidth="4"/>
        </svg>
        <h2>No recipes found</h2>
        <p>Create your first recipe to get started!</p>
      </div>
    );
  }

  // Build a bag lookup map
  const bagMap = {};
  bags.forEach(b => { bagMap[b.id] = b; });

  return (
    <div className="wiki-list">
      <div className="wiki-count">
        {recipes.length} {recipes.length === 1 ? 'recipe' : 'recipes'}
      </div>
      <div className="wiki-grid">
        {recipes.map(recipe => (
          <RecipeCard
            key={recipe.id}
            recipe={recipe}
            bagMap={bagMap}
            templateUpdates={(templateUpdates || {})[recipe.id]}
            onOpen={() => onOpenRecipe(recipe.id)}
            onDelete={() => onDeleteRecipe(recipe.id)}
            onEdit={() => onEditRecipe(recipe)}
          />
        ))}
      </div>
    </div>
  );
};

export default RecipeList;
