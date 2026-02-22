import React from 'react';
import '../styles/Header.css';

const Header = ({ onCreateNew, onOpenSettings, onOpenBagManager, searchTerm, onSearchChange, s3Unlocked }) => {
  return (
    <header className="header">
      <div className="header-content">
        <div className="header-left">
          <h1 className="app-title">TiddlyWiki Manager</h1>
          <p className="app-subtitle">Manage your personal wikis</p>
        </div>

        <div className="header-right">
          <div className="search-box">
            <input
              type="text"
              placeholder="Search wikis..."
              value={searchTerm}
              onChange={(e) => onSearchChange(e.target.value)}
              className="search-input"
            />
            <svg className="search-icon" width="20" height="20" viewBox="0 0 20 20" fill="none">
              <path d="M9 17A8 8 0 1 0 9 1a8 8 0 0 0 0 16zM19 19l-4.35-4.35" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"/>
            </svg>
          </div>

          <button
            className="btn btn-icon"
            onClick={onOpenBagManager}
            title="Manage Global Bags"
          >
            <svg width="22" height="22" viewBox="0 0 24 24" fill="none">
              <path d="M3 3h18v18H3V3z" stroke="currentColor" strokeWidth="2"/>
              <path d="M8 3V1h8v2M3 8h18M3 13h18" stroke="currentColor" strokeWidth="2"/>
            </svg>
          </button>

          <button
            className={`btn btn-icon settings-btn ${s3Unlocked ? 'synced' : ''}`}
            onClick={onOpenSettings}
            title={s3Unlocked ? 'Cloud Sync Active - Settings' : 'Cloud Sync Settings'}
          >
            <svg width="22" height="22" viewBox="0 0 24 24" fill="none">
              <path d="M18 10h-1.26A8 8 0 1 0 9 20h9a5 5 0 0 0 0-10z" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"/>
            </svg>
            {s3Unlocked && <span className="sync-indicator"></span>}
          </button>

          <button className="btn btn-primary" onClick={onCreateNew}>
            <svg width="20" height="20" viewBox="0 0 20 20" fill="none">
              <path d="M10 4v12M4 10h12" stroke="currentColor" strokeWidth="2" strokeLinecap="round"/>
            </svg>
            New Wiki
          </button>
        </div>
      </div>
    </header>
  );
};

export default Header;
