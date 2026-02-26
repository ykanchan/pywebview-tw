import React from 'react';
import BagCard from './BagCard';
import '../styles/WikiList.css';

const BagList = ({ bags, recipes, onDeleteBag, onEditTemplateBag, loading }) => {
  if (loading) {
    return (
      <div className="loading-container">
        <div className="spinner"></div>
        <p>Loading bags...</p>
      </div>
    );
  }

  if (bags.length === 0) {
    return (
      <div className="empty-state">
        <svg className="empty-icon" width="64" height="64" viewBox="0 0 64 64" fill="none">
          <rect x="12" y="16" width="40" height="36" rx="4" stroke="currentColor" strokeWidth="4"/>
          <path d="M20 16V12a4 4 0 0 1 4-4h16a4 4 0 0 1 4 4v4" stroke="currentColor" strokeWidth="4"/>
        </svg>
        <h2>No bags found</h2>
        <p>Bags are created automatically with recipes, or you can create one manually.</p>
      </div>
    );
  }

  // Build usage map: bag_id -> list of recipe names
  const usageMap = {};
  recipes.forEach(recipe => {
    (recipe.bags || []).forEach(bagRef => {
      if (!usageMap[bagRef.bag_id]) usageMap[bagRef.bag_id] = [];
      usageMap[bagRef.bag_id].push({ name: recipe.name, access: bagRef.access });
    });
  });

  return (
    <div className="wiki-list">
      <div className="wiki-count">
        {bags.length} {bags.length === 1 ? 'bag' : 'bags'}
      </div>
      <div className="wiki-grid">
        {bags.map(bag => (
          <BagCard
            key={bag.id}
            bag={bag}
            usage={usageMap[bag.id] || []}
            onDelete={() => onDeleteBag(bag.id)}
            onEdit={bag.is_template ? () => onEditTemplateBag(bag.id) : undefined}
          />
        ))}
      </div>
    </div>
  );
};

export default BagList;
