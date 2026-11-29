import React,{useEffect,useMemo,useState} from 'react';
import {Check,LoaderCircle,Plus,RefreshCw,Server,Trash2} from 'lucide-react';
import {api} from '../../first_party/_shared/frontend/api.js';
import ConfirmDialog from './ConfirmDialog';

const kindText={service:'服务组',deployment:'托管部署',agent:'Agent 组'};

function agentName(agent){
  return agent.manifest?.package?.name||agent.repo_id||agent.id;
}

/**
 * 服务与分组（P2/P7）：
 * - 服务：二维勾选表，行=服务、列=组（一个服务可属多组）。
 * - Agent：单组，保持行内下拉。
 * 侧栏管理分组本身。
 */
function ServiceGroupRow({service,columns,saving,subtitle,onRequestSave}){
  const [draft,setDraft]=useState(null);
  const signature=(service.group_ids||[]).join(',');
  useEffect(()=>{setDraft(new Set(service.group_ids||[]));},[service.id,signature]);
  if(!draft)return null;

  const current=new Set(service.group_ids||[]);
  const dirty=draft.size!==current.size||[...draft].some(id=>!current.has(id));
  const toggle=group=>setDraft(value=>{
    if(!service.allow_all_domains&&group.domain_id!==null&&group.domain_id!==service.domain_id)return value;
    const next=new Set(value);
    next.has(group.id)?next.delete(group.id):next.add(group.id);
    return next;
  });
  const requestSave=()=>{
    if(!dirty)return;
    const added=[...draft].filter(id=>!current.has(id)).map(id=>columns.find(g=>g.id===id)?.name||id);
    const removed=[...current].filter(id=>!draft.has(id)).map(id=>columns.find(g=>g.id===id)?.name||id);
    onRequestSave(service,{added,removed,draft});
  };

  return <tr className={dirty?'dirty':''}>
    <th className="matrix-sticky matrix-role">
      <span>{service.name}</span>
      <small>{subtitle}</small>
      <div className="matrix-role-actions">
        {dirty&&<button className="admin-link" onClick={requestSave} disabled={saving}>保存</button>}
        {dirty&&<button className="admin-link" onClick={()=>setDraft(new Set(service.group_ids||[]))}>撤销</button>}
      </div>
    </th>
    {columns.map(group=>{
      const compatible=!!service.allow_all_domains||group.domain_id===null||group.domain_id===service.domain_id;
      const checked=draft.has(group.id);
      return <td key={group.id} className={'matrix-cell'+(checked?' on':'')}>
        <button type="button" role="checkbox" aria-checked={checked}
          aria-label={`${service.name} · ${group.name}`}
          className="matrix-check" disabled={!compatible||saving}
          title={compatible?group.name:'该分组属于其他域，不能挂到这个服务'}
          onClick={()=>toggle(group)}>
          {checked?<Check size={13}/>:null}
        </button>
      </td>;
    })}
  </tr>;
}

export default function ServiceGroupPage({identity,notice}){
  const [kind,setKind]=useState('service');
  const [services,setServices]=useState([]);
  const [deployments,setDeployments]=useState([]);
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
  const [pending,setPending]=useState(null);
  const [pendingAgent,setPendingAgent]=useState(null);
  const [saveBusy,setSaveBusy]=useState(false);
  const platformAdmin=!!identity?.platformAdmin;
  const showDomains=domains.length>1;

  const load=async()=>{
    setError('');
    try{
      const [serviceList,agentList,groupList,domainList,servicePage]=await Promise.all([
        api('v1/registry/services'),api('v1/agents'),api('v1/groups'),api('v1/domains'),
        api('services').catch(()=>({services:[]})),
      ]);
      setServices(serviceList);
      setDeployments((servicePage.services||[]).map(item=>({
        id:'deployment:'+item.deployment_id,
        deployment_id:item.deployment_id,
        name:item.title||item.service_id||item.deployment_id,
        group_ids:item.group_ids||[],
        domain_id:null,
        allow_all_domains:true,
        transport:item.endpoint_kind||item.mode||'managed',
        status:item.observed_state||item.desired_state||'unknown',
      })));
      setAgents(agentList.filter(agent=>agent.status==='ready'));
      setGroups(groupList);
      setDomains(domainList);
    }catch(e){setError(e.message||'加载失败');}
    finally{setBusy(false);}
  };
  useEffect(()=>{load();},[]);

  const domainName=id=>id?domains.find(domain=>domain.id===id)?.name||id:'跨域';
  const groupKind=kind==='agent'?'agent':'service';
  const visibleGroups=useMemo(()=>groups.filter(group=>group.kind===groupKind),[groups,groupKind]);
  // 列 = 当前类型下的全部分组；域是否匹配放到单元格上判断，避免“没有服务时分组列消失”。
  const serviceColumns=visibleGroups;
  const groupsFor=row=>groups.filter(group=>group.kind===groupKind
    &&(group.domain_id===null||group.domain_id===row.domain_id));

  const saveGroups=async()=>{
    if(!pending)return;
    setSaveBusy(true);setError('');
    try{
      if(pending.kind==='deployment'){
        await api(`v1/deployments/${pending.service.deployment_id}/groups`,{method:'PUT',
          body:{group_ids:[...pending.draft]}});
      }else{
        await api(`v1/registry/services/${pending.service.id}`,{method:'PATCH',
          body:{group_ids:[...pending.draft]}});
      }
      notice?.(`已更新「${pending.service.name}」的分组`);
      setPending(null);await load();
    }catch(e){setError(e.message||'保存分组失败');setPending(null);}
    finally{setSaveBusy(false);}
  };

  const requestAgentChange=(row,value)=>{
    if((row.group_id||'')===value)return;
    setPendingAgent({agent:row,value});
  };

  const saveAgentGroup=async()=>{
    if(!pendingAgent)return;
    const {agent,value}=pendingAgent;
    setSavingId(agent.id);setError('');
    try{
      if(value)await api(`v1/groups/${value}/members/${agent.id}`,{method:'PUT'});
      else if(agent.group_id)await api(`v1/groups/${agent.group_id}/members/${agent.id}`,{method:'DELETE'});
      notice?.(`已更新「${agentName(agent)}」的所属组`);setPendingAgent(null);await load();
    }catch(e){setError(e.message||'改组失败');setPendingAgent(null);}
    finally{setSavingId('');}
  };

  const createGroup=async()=>{
    if(!name.trim())return;
    try{
      await api('v1/groups',{method:'POST',body:{kind:groupKind,name:name.trim(),
        ...(showDomains&&!cross?{domain_id:groupDomain||domains[0]?.id}:{domain_id:domains[0]?.id})}});
      setName('');setCross(false);
      notice?.(`${kindText[groupKind]}「${name.trim()}」已创建`);load();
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
    <p className="admin-hint">注册服务 / 托管部署：每一行是一个服务，每一列是一个服务组；勾选只是草稿，点该行「保存」并确认后才生效。
      未分组的托管部署默认仅管理员可见。Agent 目前只能属于一个组。组开关在「权限治理」里授予使用权限。</p>
    {error&&<div className="error-banner page-level" role="alert"><span>{error}</span></div>}
    <nav className="admin-tabs">{(['service','deployment','agent']).map(value=><button key={value}
      className={kind===value?'active':''} onClick={()=>setKind(value)}>{kindText[value]}</button>)}</nav>
    <div className="admin-grid">
      <div className="admin-card">
        {kind!=='agent'
          ? <>
              <h3>{kind==='deployment'?'托管部署':'服务'} <span>{kind==='deployment'?deployments.length:services.length}</span></h3>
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
                    {(kind==='deployment'?deployments:services).map(service=><ServiceGroupRow key={service.id} service={service}
                      columns={serviceColumns} saving={savingId===service.id}
                      subtitle={`${showDomains&&kind!=='deployment'?domainName(service.domain_id)+' · ':''}${service.transport} · ${service.status}`}
                      onRequestSave={(target,diff)=>setPending({service:target,kind,...diff})}/>)}
                    {!((kind==='deployment')?deployments:services).length&&<tr><td colSpan={Math.max(2,serviceColumns.length+1)} className="muted">{kind==='deployment'?'暂无托管部署':'暂无已注册服务'}</td></tr>}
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
                        onChange={event=>requestAgentChange(agent,event.target.value)}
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
        <h3>{kindText[groupKind]} <span>{visibleGroups.length}</span></h3>
        <ul className="admin-member-list">
          {visibleGroups.map(group=><li key={group.id}>
            <span><strong>{group.name}</strong>
              <small>{showDomains?`${group.domain_id?domainName(group.domain_id):'跨域'} · `:''}{group.member_count||0} 个成员</small>
            </span>
            <button onClick={()=>setPendingDelete(group)} title="删除分组"><Trash2 size={12}/></button>
          </li>)}
          {!visibleGroups.length&&<li className="muted">暂无分组</li>}
        </ul>
        <h3>新建{kindText[groupKind]}</h3>
        <label>名称<input value={name} onChange={event=>setName(event.target.value)} placeholder={`${kindText[groupKind]}名称`}/></label>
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
    {pending&&<ConfirmDialog title={`保存「${pending.service.name}」的分组`}
      body={<>
        {pending.added.length?<p><strong>新增分组 {pending.added.length} 个：</strong>{pending.added.join('、')}</p>:null}
        {pending.removed.length?<p className="admin-danger-text"><strong>移出分组 {pending.removed.length} 个：</strong>{pending.removed.join('、')}（靠这些组获得的权限会立即失效）</p>:null}
        <p className="admin-hint">确认后才写入；取消不会改动任何分组。</p>
      </>}
      confirmLabel="确认保存" busy={saveBusy} onCancel={()=>setPending(null)} onConfirm={saveGroups}/>}
    {pendingAgent&&<ConfirmDialog title={`调整「${agentName(pendingAgent.agent)}」的所属组`}
      body={<p>从「{pendingAgent.agent.group_id?groups.find(g=>g.id===pendingAgent.agent.group_id)?.name||'未知组':'未分组'}」
        改为「{pendingAgent.value?groups.find(g=>g.id===pendingAgent.value)?.name||'未知组':'未分组'}」。</p>}
      confirmLabel="确认调整" onCancel={()=>setPendingAgent(null)} onConfirm={saveAgentGroup}/>}
    {pendingDelete&&<ConfirmDialog title={`删除${kindText[groupKind]}「${pendingDelete.name}」`}
      body={<p>组内资源会回到未分组；靠该组获得的角色权限将立即失效。此操作不可撤销。</p>}
      confirmLabel="删除" danger onCancel={()=>setPendingDelete(null)} onConfirm={removeGroup}/>}
  </section>;
}
