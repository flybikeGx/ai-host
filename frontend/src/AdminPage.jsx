import React,{useCallback,useEffect,useState} from 'react';
import {BookOpen,ChevronRight,LoaderCircle,Menu,Plus,RefreshCw,Server,ShieldCheck,Trash2} from 'lucide-react';
import {api} from '../../first_party/_shared/frontend/api.js';
import RoleMatrixPage from './RoleMatrixPage';
import ServiceGroupPage from './ServiceGroupPage';
import MemberGrantPage from './MemberGrantPage';
import DirectGrantPage from './DirectGrantPage';
import AdminGrantPage from './AdminGrantPage';
import './admin.css';


function useAdminData(){
  const [data,setData]=useState({roles:[],domains:[],groups:[],audit:[],agents:[],services:[]});
  const [busy,setBusy]=useState(true),[error,setError]=useState(''),[revision,setRevision]=useState(0);
  const reload=useCallback(async()=>{
    setError('');
    try{
      const [roles,domains,groups,audit,agents,services]=await Promise.all([
        api('v1/roles').catch(()=>[]),
        api('v1/domains').catch(()=>[]),
        api('v1/groups').catch(()=>[]),
        api('v1/audit').catch(()=>[]),
        api('v1/agents').catch(()=>[]),
        api('v1/registry/services').catch(()=>[]),
      ]);
      setData({roles,domains,groups,audit,agents,services});
    }catch(e){setError(e.message||'加载失败');}
    finally{setBusy(false);}
  },[revision]);
  useEffect(()=>{reload();},[reload]);
  return {data,busy,error,refresh:()=>setRevision(r=>r+1)};
}

function ServicesPanel({data,canWrite,canEdit,notice}){
  const [selected,setSelected]=useState(null);
  const [name,setName]=useState(''),[domain,setDomain]=useState(''),[group,setGroup]=useState('');
  const [transport,setTransport]=useState('remote'),[endpoint,setEndpoint]=useState('');
  const [cred,setCred]=useState(''),[desc,setDesc]=useState('');
  const [editGroup,setEditGroup]=useState('');
  const [checkResult,setCheckResult]=useState(null),[serverJson,setServerJson]=useState(null);
  const showDomains=data.domains.length>1;
  const domainName=id=>id?data.domains.find(d=>d.id===id)?.name||id:'—';
  const groupName=id=>id?data.groups.find(g=>g.id===id)?.name||id:'—';
  const serviceGroups=data.groups.filter(g=>g.kind==='service');
  const create=async()=>{const targetDomain=showDomains?domain:(data.domains[0]?.id||'');await api('v1/registry/services',{method:'POST',body:{name,domain_id:targetDomain,group_id:group||null,transport,endpoint,credential_ref:cred||null,description:desc}});setName('');setEndpoint('');setCred('');setDesc('');notice('服务已注册');};
  const remove=async s=>{await api(`v1/registry/services/${s.id}`,{method:'DELETE'});setSelected(null);notice('服务已删除');};
  const check=async s=>{const r=await api(`v1/registry/services/${s.id}/check`,{method:'POST',body:{}});setCheckResult(r);notice(r.ok?'健康检查通过':'健康检查失败');};
  const showJson=async s=>{setServerJson(await api(`v1/registry/services/${s.id}/server-json`));};
  const assignGroup=async()=>{await api(`v1/registry/services/${selected.id}`,{method:'PATCH',body:{group_id:editGroup||null}});setEditGroup('');notice('群组已更新');};
  return <section className="admin-panel">
    <h2><Server size={16}/>服务 / Gateway</h2>
    <div className="admin-grid">
      <div className="admin-card">
        <h3>已注册服务 <span>{data.services.length}</span></h3>
        <table className="admin-table"><thead><tr><th>名称</th>{showDomains&&<th>权限域</th>}<th>群组</th><th>传输</th><th>状态</th><th></th></tr></thead><tbody>
          {data.services.map(s=><tr key={s.id} className={selected?.id===s.id?'selected':''} onClick={()=>setSelected(s)}>
            <td>{s.name}</td>{showDomains&&<td>{domainName(s.domain_id)}</td>}<td>{groupName(s.group_id)}</td><td>{s.transport}</td><td>{s.status}</td>
            <td>{canWrite&&<button className="admin-link danger" onClick={e=>{e.stopPropagation();remove(s)}}><Trash2 size={12}/></button>}</td></tr>)}
          {!data.services.length&&<tr><td colSpan={showDomains?6:5} className="muted">暂无已注册服务</td></tr>}
        </tbody></table>
        {selected&&<div className="admin-actions">
          <h3>详情 · {selected.name}</h3>
          <p className="admin-hint">{selected.endpoint||'（无 endpoint）'}{selected.description?` · ${selected.description}`:''}</p>
          {canEdit&&<label>改群组<select value={editGroup} onChange={e=>setEditGroup(e.target.value)}><option value="">未分组</option>{serviceGroups.map(g=><option key={g.id} value={g.id}>{g.name}{showDomains?`（${g.domain_id?'本域':'跨域'}）`:''}</option>)}</select></label>}
          {canEdit&&<button className="admin-btn" onClick={assignGroup}>保存群组</button>}
          <button className="admin-btn" onClick={()=>check(selected)}>健康检查</button>
          <button className="admin-btn" onClick={()=>showJson(selected)}>server.json</button>
          {checkResult&&<pre className="mono">{JSON.stringify(checkResult,null,2)}</pre>}
          {serverJson&&<pre className="mono">{JSON.stringify(serverJson,null,2)}</pre>}
        </div>}
      </div>
      <div className="admin-card admin-actions">
        {canEdit&&<>
          <h3>注册服务（加入 gateway）</h3>
          <label>名称<input value={name} onChange={e=>setName(e.target.value)}/></label>
          {showDomains&&<label>权限域（分域）<select value={domain} onChange={e=>setDomain(e.target.value)}><option value="">选择权限域</option>{data.domains.map(d=><option key={d.id} value={d.id}>{d.name}</option>)}</select></label>}
          <label>群组（可选，跨域组可共享）<select value={group} onChange={e=>setGroup(e.target.value)}><option value="">未分组</option>{serviceGroups.map(g=><option key={g.id} value={g.id}>{g.name}{showDomains?`（${g.domain_id?'本域':'跨域'}）`:''}</option>)}</select></label>
          <label>传输<select value={transport} onChange={e=>setTransport(e.target.value)}><option value="remote">remote（HTTP）</option><option value="embedded">embedded（子进程）</option></select></label>
          <label>endpoint<input value={endpoint} onChange={e=>setEndpoint(e.target.value)} placeholder={transport==='remote'?'https://host/mcp':'{"command":"..."}'}/></label>
          <label>凭据环境变量名（可选）<input value={cred} onChange={e=>setCred(e.target.value)}/></label>
          <label>说明<input value={desc} onChange={e=>setDesc(e.target.value)}/></label>
          <button className="admin-btn" onClick={create} disabled={!name||(!domain&&showDomains)||!endpoint||!data.domains.length}><Plus size={13}/>注册</button>
        </>}
        <p className="admin-hint">授权请用「角色权限」「成员授权」「直授例外」；分组请用「服务与分组」。</p>
      </div>
    </div>
  </section>;
}

function AuditPanel({data}){
  return <section className="admin-panel"><h2><BookOpen size={16}/>审计日志</h2><div className="admin-card">
    <table className="admin-table"><thead><tr><th>时间</th><th>动作</th>{data.domains.length>1&&<th>域</th>}<th>操作者</th><th>详情</th></tr></thead><tbody>
      {data.audit.map(a=><tr key={a.id}><td>{new Date(a.at*1000).toLocaleString('zh-CN')}</td><td><code>{a.action}</code></td>{data.domains.length>1&&<td>{a.domain_id||'—'}</td>}<td>{a.user_id||'—'}</td><td className="mono">{JSON.stringify(a.detail)}</td></tr>)}
    </tbody></table>
  </div></section>;
}

export default function AdminPage({identity,onOpenNav}){
  const {data,busy,error,refresh}=useAdminData();
  const [notice,setNotice]=useState(''),[tab,setTab]=useState('users');
  const can=identity?.can||(()=>false),platformAdmin=!!identity?.platformAdmin;
  const canUsers=platformAdmin||can('user.manage')||can('role.manage');
  const canGroups=platformAdmin||can('service.manage')||can('service.read');
  const canServices=platformAdmin||can('service.manage')||can('service.write')||can('service.read');
  const canAudit=platformAdmin||can('audit.read');
  const canRoles=platformAdmin||can('role.manage');
  const canWrite=platformAdmin||can('service.manage');
  const canServicesWrite=platformAdmin||can('service.manage')||can('service.write');
  const isAdmin=canUsers||canGroups||canServices||canAudit;
  useEffect(()=>{if(!isAdmin)return;if(!canUsers&&tab==='users')setTab(canGroups?'groups':(canServices?'services':'audit'));},[isAdmin,canUsers,canGroups,canServices,tab]);
  const flag=msg=>{setNotice(msg);setTimeout(()=>setNotice(''),3000);refresh();};
  if(busy)return <main className="main-panel admin-page"><div className="loading-state"><LoaderCircle size={22} className="spin"/>正在加载管理面…</div></main>;
  if(!isAdmin)return <main className="main-panel admin-page"><div className="loading-state"><ShieldCheck size={22}/><h3>没有管理权限</h3><p>仅平台管理员 / 域管理员 / 审计员可访问此页面。</p></div></main>;
  const tabs=[...(canUsers?[['users','成员授权']]:[]),...(canRoles?[['roles','角色权限']]:[]),...(canRoles?[['direct','直授例外']]:[]),...(canGroups?[['groups','服务与分组']]:[]),...(canServices?[['services','服务 / Gateway']]:[]),...(platformAdmin?[['admingrant','管理员赋权']]:[]),...(canAudit?[['audit','审计']]:[])];
  return <main className="main-panel admin-page">
    <header className="topbar"><button className="icon-button mobile-only" aria-label="打开侧栏" onClick={onOpenNav}><Menu size={20}/></button><div className="conversation-heading"><div className="breadcrumb">Admin<ChevronRight size={12}/><span>权限治理</span></div><h1>管理员权限治理面</h1></div><button className="icon-button" aria-label="刷新" onClick={refresh}><RefreshCw size={17}/></button></header>
    {notice&&<div className="notice-banner" role="status"><span>{notice}</span></div>}
    {error&&<div className="error-banner page-level" role="alert"><span>{error}</span></div>}
    <nav className="admin-tabs main">{tabs.map(([key,label])=><button key={key} className={tab===key?'active':''} onClick={()=>setTab(key)}>{label}</button>)}</nav>
    {tab==='users'&&<MemberGrantPage identity={identity} notice={flag}/>}
    {tab==='roles'&&<RoleMatrixPage identity={identity} notice={flag}/>}
    {tab==='direct'&&<DirectGrantPage notice={flag}/>}
    {tab==='admingrant'&&<AdminGrantPage notice={flag}/>}
    {tab==='groups'&&<ServiceGroupPage identity={identity} notice={flag}/>}
    {tab==='services'&&<ServicesPanel data={data} canWrite={canWrite} canEdit={canServicesWrite} notice={flag}/>}
    {tab==='audit'&&<AuditPanel data={data}/>}
  </main>;
}
