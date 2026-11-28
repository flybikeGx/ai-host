import React from 'react';

/** 通用确认框：复用全局 .modal-overlay 样式，支持危险操作配色。 */
export default function ConfirmDialog({title,body,confirmLabel='确认',danger,onCancel,onConfirm,busy}){
  return <div className="modal-overlay" role="presentation">
    <section className="admin-confirm" role="dialog" aria-modal="true" aria-label={title}>
      <h3>{title}</h3>
      <div className="admin-confirm-body">{body}</div>
      <div className="admin-btn-row">
        <button className="admin-btn" onClick={onCancel} disabled={busy}>取消</button>
        <button className={'admin-btn '+(danger?'danger':'primary')} onClick={onConfirm} disabled={busy}>
          {busy?'处理中…':confirmLabel}
        </button>
      </div>
    </section>
  </div>;
}
