import React,{useEffect,useMemo,useState} from 'react';
import {Check,ChevronLeft,ChevronRight,Lock,RefreshCw} from 'lucide-react';
import {api} from '../../first_party/_shared/frontend/api.js';
import ConfirmDialog from './ConfirmDialog';

const PAGE_SIZE=20;

function accountOf(user){
  const id=user.huawei_w3account||user.username;
  return {name:user.display_name||id,id};
}

function directSet(entry){
  return new Set(entry.states.filter(state=>state.direct.length).map(state=>state.service_id));
}

function sameSet(left,right){
  const a=[...left].sort(),b=[...right].sort();
  return a.length===b.length&&a.every((value,index)=>value===b[index]);
}

function AccessRow({entry,services,onRequestSave}){
  const [draft,setDraft]=useState(null);
  const signature=entry.states.map(state=>`${state.service_id}:${state.direct.join('+')}:${state.locked?1:0}`).join('|');

  useEffect(()=>{setDraft(directSet(entry));},[entry.user.id,signature]);

  const states=useMemo(()=>new Map(entry.states.map(state=>[state.service_id,state])),[entry.states]);
  const dirty=draft&&!sameSet([...draft],[...directSet(entry)]);
  const account=accountOf(entry.user);

  const toggle=serviceId=>{
    if(states.get(serviceId)?.locked)return;
    setDraft(current=>{
      if(!current)return current;
      const next=new Set(current);
      next.has(serviceId)?next.delete(serviceId):next.add(serviceId);
      return next;
    });
  };

  const requestSave=()=>{
    if(!draft||!dirty)return;
    const current=directSet(entry);
    const added=[...draft].filter(id=>!current.has(id)).map(id=>services.find(s=>s.id===id)?.name||id);
    const removed=[...current].filter(id=>!draft.has(id)).map(id=>services.find(s=>s.id===id)?.name||id);
    onRequestSave(entry,{added,removed,draft});
  };

  if(!draft)return null;
  return <tr className={dirty?'dirty':''}>
    <th className="matrix-sticky matrix-role">
      <span>{account.name}{entry.user.protected&&<Lock size={11} aria-label="平台管理员"/>}</span>
      <small>{account.id}</small>
      <div className="matrix-role-actions">
        {dirty&&<button className="admin-link" onClick={requestSave}>保存</button>}
        {dirty&&<button className="admin-link" onClick={()=>setDraft(directSet(entry))}>撤销</button>}
      </div>
    </th>
    {services.map(service=>{
      const state=states.get(service.id)||{};
      const locked=!!state.locked;
      const checked=locked||draft.has(service.id);
      return <td key={service.id} className={'matrix-cell'+(checked?' on':'')}>
        <button type="button" role="checkbox" aria-checked={checked}
          aria-label={`${account.name} · ${service.name}${locked?'（继承自角色）':''}`}
          disabled={locked} onClick={()=>toggle(service.id)} className="matrix-check"
          title={locked?'权限继承自角色，不能单独修改':service.name}>
          {locked&&checked?<Lock size={11}/>:null}
          {!locked&&checked?<Check size={13}/>:null}
        </button>
      </td>;
    })}
  </tr>;
}

/**
 * 直授例外（P4）：行=用户，列=服务。角色已覆盖的格子锁定，只允许在角色之外追加。
 */
export default function DirectGrantPage({notice}){
  const [items,setItems]=useState([]);
  const [services,setServices]=useState([]);
  const [total,setTotal]=useState(0);
  const [page,setPage]=useState(0);
  const [query,setQuery]=useState('');
  const [applied,setApplied]=useState('');
  const [error,setError]=useState('');
  const [busy,setBusy]=useState(true);
  const [pending,setPending]=useState(null);
  const [saveBusy,setSaveBusy]=useState(false);

  const load=async()=>{
    setBusy(true);setError('');
    try{
      const params=new URLSearchParams({limit:String(PAGE_SIZE),offset:String(page*PAGE_SIZE)});
      if(applied.trim())params.set('q',applied.trim());
      const data=await api('v1/service-access?'+params.toString());
      setItems(data.items||[]);setServices(data.services||[]);
      setTotal(data.total??0);
    }catch(e){setError(e.message||'加载失败');}
    finally{setBusy(false);}
  };
  useEffect(()=>{load();},[page,applied]);

  const saveRow=async()=>{
    if(!pending)return;
    setSaveBusy(true);
    try{
      await api(`v1/users/${pending.entry.user.id}/service-permissions`,{method:'PUT',body:{
        service_ids:[...pending.draft],expected:[...directSet(pending.entry)],
      }});
      notice?.(`已更新「${accountOf(pending.entry.user).name}」的直授例外`);
      setPending(null);load();
    }catch(e){
      setError(e.status===409?'该用户的直授权限已被修改，已刷新':e.message||'保存失败');
      setPending(null);load();
    }finally{setSaveBusy(false);}
  };

  const pages=Math.max(1,Math.ceil(total/PAGE_SIZE));

  return <section className="admin-panel">
    <h2><Lock size={16}/>直授例外</h2>
    <p className="admin-hint">行=用户，列=服务。角色已经覆盖的格子显示锁，不能再单独修改；其余格子勾选后为该用户追加
      「读取 + 执行」权限。直授只做加法，没有拒绝。</p>
    {error&&<div className="error-banner page-level" role="alert"><span>{error}</span></div>}
    <div className="admin-card">
      <form className="member-toolbar" onSubmit={event=>{event.preventDefault();setPage(0);setApplied(query);}}>
        <input value={query} onChange={event=>setQuery(event.target.value)}
          placeholder="搜索姓名 / 工号" aria-label="搜索直授用户"/>
        <button className="admin-btn" type="submit">搜索</button>
        <button className="admin-btn" type="button" onClick={load}><RefreshCw size={13}/>刷新</button>
      </form>
      {services.length?<div className="matrix-scroll">
        <table className="matrix-table">
          <thead>
            <tr className="matrix-sections">
              <th className="matrix-sticky" rowSpan={2}>用户</th>
              <th colSpan={services.length}>服务</th>
            </tr>
            <tr className="matrix-columns">
              {services.map(service=><th key={service.id} title={service.name}>{service.name}</th>)}
            </tr>
          </thead>
          <tbody>
            {items.map(entry=><AccessRow key={entry.user.id} entry={entry} services={services}
              onRequestSave={(target,diff)=>setPending({entry:target,...diff})}/>)}
          </tbody>
        </table>
      </div>:<p className="admin-hint">还没有注册服务，先去「服务与分组」或「服务 / Gateway」注册。</p>}
      <div className="member-pager">
        <span>共 {total} 人 · 第 {page+1} / {pages} 页</span>
        <div>
          <button className="admin-btn" disabled={page===0} onClick={()=>setPage(current=>Math.max(0,current-1))}>
            <ChevronLeft size={13}/>上一页</button>
          <button className="admin-btn" disabled={page+1>=pages} onClick={()=>setPage(current=>current+1)}>
            下一页<ChevronRight size={13}/></button>
        </div>
      </div>
    </div>
    {pending&&<ConfirmDialog title={`保存「${accountOf(pending.entry.user).name}」的直授例外`}
      body={<>
        {pending.added.length?<p><strong>新增 {pending.added.length} 个服务：</strong>{pending.added.join('、')}</p>:null}
        {pending.removed.length?<p className="admin-danger-text"><strong>移除 {pending.removed.length} 个服务：</strong>{pending.removed.join('、')}</p>:null}
        <p className="admin-hint">直授只做加法，不会覆盖角色已覆盖的服务。</p>
      </>}
      confirmLabel="保存" busy={saveBusy} onCancel={()=>setPending(null)} onConfirm={saveRow}/>}
  </section>;
}
