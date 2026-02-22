import React, { useEffect } from 'react';
import '../styles/Toast.css';

const Toast = ({ message, duration = 10000, onDismiss }) => {
  useEffect(() => {
    if (duration > 0) {
      const timer = setTimeout(onDismiss, duration);
      return () => clearTimeout(timer);
    }
  }, [duration, onDismiss]);

  return (
    <div className="toast">
      <div className="toast-content">
        <svg className="toast-icon" width="20" height="20" viewBox="0 0 20 20" fill="none">
          <circle cx="10" cy="10" r="8" stroke="currentColor" strokeWidth="2"/>
          <path d="M10 6v4M10 14h.01" stroke="currentColor" strokeWidth="2" strokeLinecap="round"/>
        </svg>
        <span className="toast-message">{message}</span>
        <button className="toast-dismiss" onClick={onDismiss} aria-label="Dismiss">
          ×
        </button>
      </div>
    </div>
  );
};

export default Toast;
