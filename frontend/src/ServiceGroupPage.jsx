import React,{useEffect,useMemo,useState} from 'react';
import {LoaderCircle,Plus,RefreshCw,Server,Trash2} from 'lucide-react';
import {api} from '../../first_party/_shared/frontend/api.js';
import ConfirmDialog from './ConfirmDialog';

const kindText={service:'服务组',agent:'Agent 组'};

function agentName(agent){
  return agent.manifest?.package?.name||agent.repo_id||agent.id;
}

/**
 * 服务与分组（P2）：主表行=服务/Agent，列=所属组；侧栏管理分组本身。
 * 一个资源只能属于一个组；域内组只能挂本域资源，跨域组仅平台管理员可建。
 */
export default function ServiceGroupPage({identity,notice}){
  const [kind,setKind]=useState('service');
  const [services,setServices]=useState([]);
  const [agents,setAgents]=useState([]);
  const [groups,setGroups]=useState([]);
  const [domains,setDomains]=useState([]);
  const [name,setName]=useState('');
  const [cross,setCross]=useState(false);
  const [groupDomain,setGroupDomain]=useState('');
  const [pendingDelete,setPendingDelete]=useState(null);
  const [editing,setEditing]=useState(null);
  const [busy,setBusy]=useState(true);
  const [error,setError]=useState('');
  const [savingId,setSavingId]=useState('');
  const platformAdmin=!!identity?.platformAdmin;
  const showDomains=domains.length>1;

  const load=async()=>{
    setError('');
    try{
      const [serviceList,agentList,groupList,domainList]=await Promise.all([
        api('v1/registry/services'),api('v1/agents'),api('v1/groups'),api('v1/domains'),
      ]);
      setServices(serviceList);
      setAgents(agentList.filter(agent=>agent.status==='ready'));
      setGroups(groupList);
      setDomains(domainList);
    }catch(e){setError(e.message||'加载失败');}
    finally{setBusy(false);}
  };
  useEffect(()=>{load();},[]);

  const domainName=id=>id?domains.find(domain=>domain.id===id)?.name||id:'跨域';
  const visibleGroups=useMemo(()=>groups.filter(group=>group.kind===kind),[groups,kind]);
  const rows=kind==='service'?services:agents;

  const groupsFor=row=>groups.filter(group=>group.kind===kind
    &&(group.domain_id===null||group.domain_id===row.domain_id));

  const openEditor=row=>setEditing({row,selected:new Set(row.group_ids||[])});

  const toggleEditing=groupId=>setEditing(current=>{
    const selected=new Set(current.selected);
    selected.has(groupId)?selected.delete(groupId):selected.add(groupId);
    return {...current,selected};
  });

  const saveEditing=async()=>{
    if(!editing)return;
    try{
      await api(`v1/registry/services/${editing.row.id}`,{method:'PATCH',body:{group_ids:[...editing.selected]}});
      notice?.(`已更新「${editing.row.name}」的分组`);setEditing(null);load();
    }catch(e){setError(e.message||'保存分组失败');}
  };

  const changeGroup=async(row,value)=>{
    setSavingId(row.id);setError('');
    try{
      if(kind==='service'){
        await api(`v1/registry/services/${row.id}`,{method:'PATCH',body:{group_ids:value?[value]:[]}});
      }else if(value){
        await api(`v1/groups/${value}/members/${row.id}`,{method:'PUT'});
      }else if(row.group_id){
        await api(`v1/groups/${row.group_id}/members/${row.id}`,{method:'DELETE'});
      }
      notice?.(`已更新「${kind==='service'?row.name:agentName(row)}」的所属组`);
      await load();
    }catch(e){setError(e.message||'改组失败');}
    finally{setSavingId('');}
  };

  const createGroup=async()=>{
    if(!name.trim())return;
    try{
      await api('v1/groups',{method:'POST',body:{kind,name:name.trim(),
        ...(showDomains&&!cross?{domain_id:groupDomain||domains[0]?.id}:{domain_id:domains[0]?.id})}});
      setName('');setCross(false);
      notice?.(`${kindText[kind]}「${name.trim()}」已创建`);load();
    }catch(e){setError(e.message||'创建失败');}
  };

  const removeGroup=async()=>{
    if(!pendingDelete)return;
    try{
      await api(`v1/groups/${pendingDelete.id}`,{method:'DELETE'});
      notice?.(`${kindText[kind]}「${pendingDelete.name}」已删除`);
      setPendingDelete(null);load();
    }catch(e){setError(e.message||'删除失败');setPendingDelete(null);}
  };

  if(busy)return <section className="admin-panel"><div className="loading-state"><LoaderCircle size={20} className="spin"/>正在加载服务与分组…</div></section>;

  return <section className="admin-panel">
    <h2><Server size={16}/>服务与分组</h2>
    <p className="admin-hint">服务可以同时属于多个组；Agent 目前只能属于一个组。组开关在「角色权限」里授予使用权限。</p>
    {error&&<div className="error-banner page-level" role="alert"><span>{error}</span></div>}
    <nav className="admin-tabs">{['service','agent'].map(value=><button key={value}
      className={kind===value?'active':''} onClick={()=>setKind(value)}>{kindText[value]}</button>)}</nav>
    <div className="admin-grid">
      <div className="admin-card">
        <h3>资源 <span>{rows.length}</span></h3>
        <table className="admin-table">
          <thead><tr><th>名称</th><th>所属组</th>{showDomains&&<th>域</th>}{kind==='service'&&<th>传输</th>}<th>状态</th></tr></thead>
          <tbody>
            {rows.map(row=><tr key={row.id}>
              <td>{kind==='service'?row.name:agentName(row)}</td>
              <td>
                {kind==='service'
                  ? <div className="service-group-cell">
                      {(row.group_ids||[]).map(groupId=><span key={groupId} className="role-chip">
                        {groups.find(group=>group.id===groupId)?.name||groupId}</span>)}
                      {!(row.group_ids||[]).length&&<span className="muted">未分组</span>}
                      <button className="admin-link" onClick={()=>openEditor(row)}>编辑</button>
                    </div>
                  : <select value={row.group_id||''} disabled={savingId===row.id}
                      onChange={event=>changeGroup(row,event.target.value)} aria-label={`${agentName(row)} 的所属组`}>
                      <option value="">未分组</option>
                      {groupsFor(row).map(group=><option key={group.id} value={group.id}>
                        {group.name}{group.domain_id===null?'（跨域）':''}
                      </option>)}
                    </select>}
              </td>
              {showDomains&&<td>{domainName(row.domain_id)}</td>}
              {kind==='service'&&<td>{row.transport}</td>}
              <td>{kind==='service'?row.status:row.status==='ready'?'就绪':row.status}</td>
            </tr>)}
            {!rows.length&&<tr><td colSpan={(kind==='service'?3:2)+(showDomains?1:0)} className="muted">暂无{kindText[kind]}资源</td></tr>}
          </tbody>
        </table>
      </div>
      <div className="admin-card admin-actions">
        <h3>{kindText[kind]} <span>{visibleGroups.length}</span></h3>
        <ul className="admin-member-list">
          {visibleGroups.map(group=><li key={group.id}>
            <span><strong>{group.name}</strong>
              <small>{showDomains?`${group.domain_id?domainName(group.domain_id):'跨域'} · `:''}{group.member_count||0} 个成员</small>
            </span>
            <button onClick={()=>setPendingDelete(group)} title="删除分组"><Trash2 size={12}/></button>
          </li>)}
          {!visibleGroups.length&&<li className="muted">暂无分组</li>}
        </ul>
        <h3>新建{kindText[kind]}</h3>
        <label>名称<input value={name} onChange={event=>setName(event.target.value)} placeholder={`${kindText[kind]}名称`}/></label>
        {showDomains&&<>
          <label>归属域<select value={cross?'':(groupDomain||domains[0]?.id||'')} disabled={cross}
            onChange={event=>setGroupDomain(event.target.value)}>
            {domains.map(domain=><option key={domain.id} value={domain.id}>{domain.name}</option>)}
          </select></label>
          <label className="admin-check"><input type="checkbox" checked={cross}
            disabled={!platformAdmin} onChange={event=>setCross(event.target.checked)}/>
            跨域组（仅平台管理员可建）</label>
        </>}
        <div className="admin-btn-row">
          <button className="admin-btn" onClick={createGroup} disabled={!name.trim()}><Plus size={13}/>创建</button>
          <button className="admin-btn" onClick={load}><RefreshCw size={13}/>刷新</button>
        </div>
      </div>
    </div>
    {editing&&<ConfirmDialog title={`编辑「${editing.row.name}」的分组`}
      body={<div className="member-options">
        {groupsFor(editing.row).map(group=><label key={group.id} className="member-option">
          <input type="checkbox" checked={editing.selected.has(group.id)}
            onChange={()=>toggleEditing(group.id)}/>
          <span>{group.name}{group.domain_id===null?'（跨域）':''}</span>
        </label>)}
        {!groupsFor(editing.row).length&&<span className="muted">暂无可用分组</span>}
      </div>}
      confirmLabel="保存" onCancel={()=>setEditing(null)} onConfirm={saveEditing}/>}
    {pendingDelete&&<ConfirmDialog title={`删除${kindText[kind]}「${pendingDelete.name}」`}
      body={<p>组内资源会回到未分组；靠该组获得的角色权限将立即失效。此操作不可撤销。</p>}
      confirmLabel="删除" danger onCancel={()=>setPendingDelete(null)} onConfirm={removeGroup}/>}
  </section>;
}
