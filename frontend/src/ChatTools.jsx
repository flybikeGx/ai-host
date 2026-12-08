import React, {useState} from 'react';
import {Check, ChevronDown, Circle, CircleCheck, CircleDashed, ListTodo, LoaderCircle, Lock, MessageCircleQuestion, PowerOff, Send, X} from 'lucide-react';
import './chat-tools.css';

// Tools served by agent_base.interact_server; the UI renders them instead of
// listing them as raw tool calls.
export const INTERACT_PREFIX = 'mcp__interact__';
export const isInteractTool = name => typeof name === 'string' && name.startsWith(INTERACT_PREFIX);
const toolName = name => name.slice(INTERACT_PREFIX.length);

const parse = value => {
  if (value && typeof value === 'object') return value;
  try { return JSON.parse(value || '{}'); } catch { return null; }
};

// Interaction calls of one turn, in call order, with their parsed input.
export function interactCalls(events) {
  const calls = new Map();
  for (const event of events) {
    if (event.type === 'tool.call' && isInteractTool(event.data.tool)) {
      calls.set(event.data.call_id || event.seq, {...event.data, name: toolName(event.data.tool), args: parse(event.data.input), seq: event.seq});
    }
    if (event.type === 'tool.result' && calls.has(event.data.call_id)) Object.assign(calls.get(event.data.call_id), {status: event.data.status});
  }
  return [...calls.values()];
}

// The latest accepted todo_write in the conversation is the current list.
export function latestTodos(events) {
  let latest = null;
  for (const call of interactCalls(events)) {
    if (call.name === 'todo_write' && call.status !== 'failed' && Array.isArray(call.args?.todos)) latest = call;
  }
  return latest;
}

const optionLabels = options => (options || []).map(option => option.label);

function formatAnswer(questions, picked, other) {
  return questions.map((q, i) => {
    const answers = [...(picked[i] || [])];
    if ((other[i] || '').trim()) answers.push(other[i].trim());
    const subject = q.header ? `${q.header}：${q.question}` : q.question;
    return `【${subject}】\n回答：${answers.join('、')}`;
  }).join('\n\n');
}

export function QuestionCard({call, active, answered, onSubmit}) {
  const questions = Array.isArray(call.args?.questions) ? call.args.questions : [];
  const [picked, setPicked] = useState({}), [other, setOther] = useState({}), [submitted, setSubmitted] = useState(false);
  if (!questions.length) return null;
  const locked = !active || submitted;
  const toggle = (index, label, multi) => {
    if (locked) return;
    setPicked(current => {
      const set = new Set(current[index] || []);
      if (multi) { set.has(label) ? set.delete(label) : set.add(label); }
      else { set.clear(); set.add(label); setOther(o => ({...o, [index]: ''})); }
      return {...current, [index]: [...set]};
    });
  };
  const editOther = (index, value, multi) => {
    if (locked) return;
    setOther(o => ({...o, [index]: value}));
    if (!multi && value) setPicked(current => ({...current, [index]: []}));
  };
  const complete = questions.every((_, i) => (picked[i] || []).length || (other[i] || '').trim());
  const submit = async () => {
    if (locked || !complete) return;
    setSubmitted(true);
    if (await onSubmit(formatAnswer(questions, picked, other)) === false) setSubmitted(false);
  };
  return <section className={'ask-card ' + (locked ? 'locked' : '')} aria-label="Agent 的问题">
    <header><MessageCircleQuestion size={15}/><span>{answered ? '已回答' : active ? '需要你的选择' : '等待回答'}</span></header>
    {questions.map((q, i) => {
      const multi = !!q.multi_select;
      return <fieldset key={q.id || i} disabled={locked}>
        <legend>{q.header && <span className="ask-chip">{q.header}</span>}{q.question}{multi && <small>可多选</small>}</legend>
        <div className="ask-options">{(q.options || []).map(option => {
          const on = (picked[i] || []).includes(option.label);
          return <button type="button" key={option.label} className={'ask-option ' + (on ? 'on' : '')} aria-pressed={on} onClick={() => toggle(i, option.label, multi)}>
            <span className={'ask-mark ' + (multi ? 'square' : '')}>{on && <Check size={11}/>}</span>
            <span className="ask-option-text">{option.label}{option.description && <small>{option.description}</small>}</span>
          </button>;
        })}</div>
        <input className="ask-other" aria-label="其他回答" placeholder="其他（自由填写）" value={other[i] || ''} maxLength={500}
          onChange={e => editOther(i, e.target.value, multi)} onKeyDown={e => { if (e.key === 'Enter' && !e.nativeEvent.isComposing) { e.preventDefault(); submit(); } }}/>
      </fieldset>;
    })}
    {active && !answered && <div className="ask-actions">
      <span>{complete ? '回答会作为下一条消息发送给 Agent' : '每个问题至少选择一项或填写其他'}</span>
      <button type="button" className="ask-submit" disabled={!complete || submitted} onClick={submit}>{submitted ? <LoaderCircle size={13} className="spin"/> : <Send size={13}/>}提交回答</button>
    </div>}
  </section>;
}

const todoIcon = (status, running) => status === 'completed' ? <CircleCheck size={14}/>
  : status === 'in_progress' ? (running ? <LoaderCircle size={14} className="spin"/> : <CircleDashed size={14}/>) : <Circle size={14}/>;

export function TodoSummary({call}) {
  const todos = call.args?.todos || [];
  const done = todos.filter(t => t.status === 'completed').length;
  return <div className="todo-chip"><ListTodo size={13}/>更新了任务清单<span>{done}/{todos.length} 完成</span></div>;
}

export function TodoPanel({call, running}) {
  const [open, setOpen] = useState(true);
  const todos = call?.args?.todos || [];
  if (!todos.length) return null;
  const done = todos.filter(t => t.status === 'completed').length;
  const current = todos.find(t => t.status === 'in_progress');
  return <section className={'todo-panel ' + (open ? 'open' : '')} aria-label="任务清单">
    <button type="button" className="todo-head" aria-expanded={open} onClick={() => setOpen(!open)}>
      <ListTodo size={14}/><strong>任务清单</strong>
      <span className="todo-progress"><span style={{width: `${Math.round(done / todos.length * 100)}%`}}/></span>
      <span className="todo-count">{done}/{todos.length}</span>
      {!open && current && <span className="todo-current">{current.active_form || current.content}</span>}
      <ChevronDown className="todo-disclosure" size={14}/>
    </button>
    {open && <ol>{todos.map((todo, i) => <li key={i} className={todo.status}>
      {todoIcon(todo.status, running)}<span>{todo.status === 'in_progress' && todo.active_form ? todo.active_form : todo.content}</span>
    </li>)}</ol>}
  </section>;
}

// A clear "you are not allowed" message, visually distinct from a failure, so
// a locked Agent never looks like a broken page.
export function PermissionNotice({notice, onClose}) {
  if (!notice) return null;
  const Icon = notice.kind === 'unavailable' ? PowerOff : Lock;
  return <div className={'permission-notice ' + (notice.kind || 'permission')} role="alert">
    <span className="permission-icon"><Icon size={16}/></span>
    <div><strong>{notice.title}</strong><p>{notice.reason}</p>
      {notice.permission && <small>需要权限 <code>{notice.permission}</code> · 请联系平台或域管理员开通</small>}</div>
    {onClose && <button className="icon-button" aria-label="关闭提示" onClick={onClose}><X size={14}/></button>}
  </div>;
}
