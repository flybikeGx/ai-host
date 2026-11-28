import React,{useEffect,useMemo,useState} from 'react';
import {Check,LoaderCircle,Plus,RefreshCw,Server,Trash2} from 'lucide-react';
import {api} from '../../first_party/_shared/frontend/api.js';
import ConfirmDialog from './ConfirmDialog';

const kindText={service:'服务组',agent:'Agent 组'};

function agentName(agent){
  return agent.manifest?.package?.name||agent.repo_id||agent.id;
}

/**
 * 服务与分组（P2/P7）：
 * - 服务：二维勾选表，行=服务、列=组（一个服务可属多组）。
 * - Agent：单组，保持行内下拉。
 * 侧栏管理分组本身。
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
  // 列 = 当前类型下的全部分组；域是否匹配放到单元格上判断，避免“没有服务时分组列消失”。
  const serviceColumns=visibleGroups;
  const groupsFor=row=>groups.filter(group=>group.kind===kind
    &&(group.domain_id===null||group.domain_id===row.domain_id));

  const toggleServiceGroup=async(service,group)=>{
    const current=service.group_ids||[];
    const next=current.includes(group.id)
      ? current.filter(id=>id!==group.id)
      : [...current,group.id];
    setSavingId(service.id);setError('');
    try{
      await api(`v1/registry/services/${service.id}`,{method:'PATCH',body:{group_ids:next}});
      notice?.(`已更新「${service.name}」的分组`);await load();
    }catch(e){setError(e.message||'保存分组失败');}
    finally{setSavingId('');}
  };

  const changeAgentGroup=async(row,value)=>{
    setSavingId(row.id);setError('');
    try{
      if(value)await api(`v1/groups/${value}/members/${row.id}`,{method:'PUT'});
      else if(row.group_id)await api(`v1/groups/${row.group_id}/members/${row.id}`,{method:'DELETE'});
      notice?.(`已更新「${agentName(row)}」的所属组`);await load();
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
    <p className="admin-hint">服务：每一行是一个服务，每一列是一个组，勾选即表示属于该组（可多选）。
      Agent 目前只能属于一个组。组开关在「角色权限」里授予使用权限。</p>
    {error&&<div className="error-banner page-level" role="alert"><span>{error}</span></div>}
    <nav className="admin-tabs">{['service','agent'].map(value=><button key={value}
      className={kind===value?'active':''} onClick={()=>setKind(value)}>{kindText[value]}</button>)}</nav>
    <div className="admin-grid">
      <div className="admin-card">
        {kind==='service'
          ? <>
              <h3>服务 <span>{services.length}</span></h3>
              <div className="matrix-scroll">
                <table className="matrix-table">
                  <thead>
                    <tr className="matrix-sections">
                      <th className="matrix-sticky" rowSpan={2}>服务</th>
                      <th colSpan={Math.max(1,serviceColumns.length)}>服务组</th>
                    </tr>
                    <tr className="matrix-columns">
                      {serviceColumns.map(group=><th key={group.id} title={group.name}>{group.name}</th>)}
                      {!serviceColumns.length&&<th className="muted">暂无分组</th>}
                    </tr>
                  </thead>
                  <tbody>
                    {services.map(service=>{
                      const groupIds=service.group_ids||[];
                      return <tr key={service.id}>
                        <th className="matrix-sticky matrix-role">
                          <span>{service.name}</span>
                          <small>{showDomains?`${domainName(service.domain_id)} · `:''}{service.transport} · {service.status}</small>
                        </th>
                        {serviceColumns.map(group=>{
                          const compatible=group.domain_id===null||group.domain_id===service.domain_id;
                          return <td key={group.id} className={'matrix-cell'+(groupIds.includes(group.id)?' on':'')}>
                            <button type="button" role="checkbox" aria-checked={groupIds.includes(group.id)}
                              aria-label={`${service.name} · ${group.name}`}
                              className="matrix-check" disabled={!compatible||savingId===service.id}
                              title={compatible?group.name:'该分组属于其他域，不能挂到这个服务'}
                              onClick={()=>toggleServiceGroup(service,group)}>
                              {groupIds.includes(group.id)?<Check size={13}/>:null}
                            </button>
                          </td>;
                        })}
                        {!serviceColumns.length&&<td className="muted">先创建服务组</td>}
                      </tr>;
                    })}
                    {!services.length&&<tr><td colSpan={Math.max(2,serviceColumns.length+1)} className="muted">暂无已注册服务</td></tr>}
                  </tbody>
                </table>
              </div>
            </>
          : <>
              <h3>Agent <span>{agents.length}</span></h3>
              <table className="admin-table">
                <thead><tr><th>名称</th><th>所属组</th>{showDomains&&<th>域</th>}<th>状态</th></tr></thead>
                <tbody>
                  {agents.map(agent=><tr key={agent.id}>
                    <td>{agentName(agent)}</td>
                    <td>
                      <select value={agent.group_id||''} disabled={savingId===agent.id}
                        onChange={event=>changeAgentGroup(agent,event.target.value)}
                        aria-label={`${agentName(agent)} 的所属组`}>
                        <option value="">未分组</option>
                        {groupsFor(agent).map(group=><option key={group.id} value={group.id}>
                          {group.name}{group.domain_id===null?'（跨域）':''}
                        </option>)}
                      </select>
                    </td>
                    {showDomains&&<td>{domainName(agent.domain_id)}</td>}
                    <td>{agent.status==='ready'?'就绪':agent.status}</td>
                  </tr>)}
                  {!agents.length&&<tr><td colSpan={showDomains?4:3} className="muted">暂无 Agent 资源</td></tr>}
                </tbody>
              </table>
            </>}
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
    {pendingDelete&&<ConfirmDialog title={`删除${kindText[kind]}「${pendingDelete.name}」`}
      body={<p>组内资源会回到未分组；靠该组获得的角色权限将立即失效。此操作不可撤销。</p>}
      confirmLabel="删除" danger onCancel={()=>setPendingDelete(null)} onConfirm={removeGroup}/>}
  </section>;
}
