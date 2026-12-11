import React, {useEffect, useId, useRef, useState} from 'react';
import {MessageSquarePlus, X} from 'lucide-react';
import {api, newClientKey} from '../../first_party/_shared/frontend/api.js';

export default function FeedbackButton({token}) {
  const dialog = useRef(null), titleId = useId();
  const textarea = useRef(null);
  const submitButton = useRef(null);
  const pending = useRef(null);
  const [draft, setDraft] = useState('');
  const [status, setStatus] = useState('idle');
  const sending = status === 'sending';
  const saved = status === 'saved';

  useEffect(() => {
    if (saved) submitButton.current.focus();
  }, [saved]);

  async function submit(event) {
    event.preventDefault();
    if (saved) {
      dialog.current.close();
      return;
    }
    const text = draft.trim();
    if (!text || sending) return;

    if (pending.current?.text !== text) {
      pending.current = {id: newClientKey(), text};
    }
    setStatus('sending');
    try {
      await api('feedback', {token, method: 'POST', body: pending.current});
      pending.current = null;
      setDraft('');
      setStatus('saved');
    } catch {
      setStatus('error');
    }
  }

  return <>
    <button type="button" aria-haspopup="dialog" onClick={() => {
      dialog.current.showModal();
      textarea.current.focus();
    }}><MessageSquarePlus size={15}/><span>一键反馈</span></button>
    <dialog ref={dialog} className="feedback-dialog" aria-labelledby={titleId}
      onClose={() => setStatus('idle')} onCancel={event => {if (sending) event.preventDefault();}}>
      <form onSubmit={submit}>
        <div className="modal-header">
          <h2 id={titleId}>一键反馈</h2>
          <button className="icon-button" type="button" aria-label="关闭反馈"
            disabled={sending} onClick={() => dialog.current.close()}><X size={18}/></button>
        </div>
        <div hidden={saved}>
          <label htmlFor={titleId+"-text"}>反馈内容</label>
          <textarea id={titleId+"-text"} ref={textarea} rows={5} maxLength={2000}
            placeholder="描述你遇到的问题或想提出的建议" value={draft}
            readOnly={sending} onChange={event => setDraft(event.target.value)}/>
        </div>
        {status === 'error' && <p className="feedback-error" role="alert">提交失败，请重试。</p>}
        <div className="feedback-status" role="status">{saved && '已收到你的反馈。'}</div>
        <button ref={submitButton} className="primary-button" type="submit"
          disabled={!saved && (sending || !draft.trim())}>
          {saved ? '完成' : sending ? '正在提交…' : '提交反馈'}
        </button>
      </form>
    </dialog>
  </>;
}
