import React, {useEffect, useState} from 'react';
import {Cpu, LoaderCircle, X} from 'lucide-react';
import {api} from '../../first_party/_shared/frontend/api.js';
import ModelBridgeGuide from './ModelBridgeGuide';

const empty = {enabled: true, api: 'openai-completions', base_url: '', model: '', api_key: '', context_window: ''};

// Personal OpenAI-compatible endpoint. The key is write-only: the server only
// reports whether one is stored, so an empty field means "keep the saved key".
export default function ModelSettings({token, onClose, onSaved}) {
  const [state, setState] = useState(null), [form, setForm] = useState(empty), [clearKey, setClearKey] = useState(false);
  const [busy, setBusy] = useState(''), [error, setError] = useState(''), [models, setModels] = useState([]), [notice, setNotice] = useState('');
  useEffect(() => {
    api('me/model-settings', {token}).then(value => {
      setState(value);
      if (value.configured) setForm({...empty, enabled: value.enabled, api: value.api, base_url: value.base_url, model: value.model,
        context_window: value.context_window || ''});
    }).catch(e => setError(e.message || '无法读取个人模型设置'));
  }, [token]);
  const update = (key, value) => { setForm(old => ({...old, [key]: value})); setNotice(''); };
  const keyField = () => clearKey ? '' : (form.api_key ? form.api_key : null);
  const probe = async () => {
    setBusy('probe'); setError(''); setNotice('');
    try {
      const value = await api('me/model-settings/models', {token, method: 'POST',
        body: {api: form.api, base_url: form.base_url.trim(), api_key: keyField()}});
      setModels(value.models);
      setNotice(value.models.length ? `服务器可以访问该端点，发现 ${value.models.length} 个模型。` : '服务器可以访问该端点，但未返回模型列表，请手动填写模型 ID。');
    } catch (e) { setModels([]); setError(e.message || '无法连接端点'); } finally { setBusy(''); }
  };
  const save = async event => {
    event.preventDefault(); setBusy('save'); setError('');
    try {
      const body = {enabled: form.enabled, api: form.api, base_url: form.base_url.trim(), model: form.model.trim(), api_key: keyField(),
        context_window: form.context_window ? Number(form.context_window) : null};
      const value = await api('me/model-settings', {token, method: 'PUT', body});
      setState(value); setClearKey(false); setForm(old => ({...old, api_key: ''}));
      setNotice(value.enabled ? '已保存。从下一轮起使用你的个人端点。' : '已停用。从下一轮起使用平台模型。');
      onSaved?.();
    } catch (e) { setError(e.message || '保存失败'); } finally { setBusy(''); }
  };
  const remove = async () => {
    setBusy('delete'); setError('');
    try {
      const value = await api('me/model-settings', {token, method: 'DELETE'});
      setState(value); setForm(empty); setModels([]); setNotice('已删除。从下一轮起使用平台模型。'); onSaved?.();
    } catch (e) { setError(e.message || '删除失败'); } finally { setBusy(''); }
  };
  return <div className="modal-overlay" onMouseDown={e => { if (e.target === e.currentTarget) onClose(); }}>
    <form className="connection-modal model-settings" onSubmit={save} aria-labelledby="model-settings-title">
      <div className="modal-header"><Cpu size={22}/><button className="icon-button" type="button" aria-label="关闭模型设置" onClick={onClose}><X size={18}/></button></div>
      <ModelBridgeGuide token={token}/>
      <h2 id="model-settings-title">个人模型端点</h2>
      <p>填写 Agent Base 服务器可访问的 OpenAI 兼容 API。设置从下一轮起影响你的所有对话。使用本机模型时，填写 Python 转发脚本的 HTTPS 地址和访问令牌。平台默认模型为 {state?.default?.model || '服务器配置的模型'}。</p>
      {!state && !error ? <div className="model-settings-loading"><LoaderCircle size={16} className="spin"/>正在读取…</div> : <>
        <label className="model-settings-toggle"><input type="checkbox" checked={form.enabled} onChange={e => update('enabled', e.target.checked)}/>启用个人端点</label>
        <label>协议<select value={form.api} onChange={e => update('api', e.target.value)}><option value="openai-completions">Chat Completions（/chat/completions）</option><option value="openai-responses">Responses（/responses）</option></select></label>
        <label>Base URL<input required placeholder="https://model-workstation.example.com:8443/v1" value={form.base_url} onChange={e => update('base_url', e.target.value)} autoComplete="off" spellCheck={false}/></label>
        <label>API Key<input type="password" autoComplete="new-password" disabled={clearKey}
          placeholder={state?.has_api_key && form.base_url.trim().replace(/\/+$/, '') === state.base_url ? '已保存（留空则不修改）' : '转发脚本的访问令牌或端点密钥'} value={form.api_key} onChange={e => update('api_key', e.target.value)}/></label>
        {state?.has_api_key && <label className="model-settings-toggle"><input type="checkbox" checked={clearKey} onChange={e => setClearKey(e.target.checked)}/>清除已保存的 API Key</label>}
        <label>模型 ID<div className="model-settings-row"><input required list="model-settings-models" placeholder="qwen2.5:14b" value={form.model} onChange={e => update('model', e.target.value)} spellCheck={false}/><button type="button" className="cron-secondary" onClick={probe} disabled={!form.base_url.trim() || !!busy}>{busy === 'probe' ? <LoaderCircle size={14} className="spin"/> : '获取模型'}</button></div></label>
        <datalist id="model-settings-models">{models.map(id => <option key={id} value={id}/>)}</datalist>
        <label>上下文窗口（可选）<input type="number" min="1" placeholder="例如 131072" value={form.context_window} onChange={e => update('context_window', e.target.value)}/></label>
        {error && <div className="error-banner" role="alert">{error}</div>}
        {notice && <div className="archived-note" role="status">{notice}</div>}
        <button className="primary-button" type="submit" disabled={!!busy}>{busy === 'save' ? '正在保存…' : '保存'}</button>
        {state?.configured && <button className="model-settings-delete" type="button" onClick={remove} disabled={!!busy}>删除个人端点，恢复平台默认</button>}
      </>}
    </form>
  </div>;
}
