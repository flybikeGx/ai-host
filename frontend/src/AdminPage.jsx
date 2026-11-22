import React,{useCallback,useEffect,useState} from 'react';
import {BookOpen,ChevronRight,LoaderCircle,Menu,Plus,RefreshCw,Server,ShieldCheck,Trash2,Users,X} from 'lucide-react';
import {api} from './api';
import './admin.css';

const kindLabel={agent:'Agent 群组',service:'Gateway / 服务群组'};

function useAdminData(){
  const [data,setData]=useState({users:[],roles:[],domains:[],groups:[],audit:[],agents:[],services:[]});
  const [busy,setBusy]=useState(true),[error,setError]=useState(''),[revision,setRevision]=useState(0);
  const reload=useCallback(async()=>{
    setError('');
    try{
      const [users,roles,domains,groups,audit,agents,services]=await Promise.all([
        api('v1/users').catch(()=>[]),
        api('v1/roles').catch(()=>[]),
        api('v1/domains').catch(()=>[]),
        api('v1/groups').catch(()=>[]),
        api('v1/audit').catch(()=>[]),
        api('v1/agents').catch(()=>[]),
        api('v1/registry/services').catch(()=>[]),
      ]);
      setData({users,roles,domains,groups,audit,agents,services});
    }catch(e){setError(e.message||'加载失败');}
    finally{setBusy(false);}
  },[revision]);
  useEffect(()=>{reload();},[reload]);
  return {data,busy,error,refresh:()=>setRevision(r=>r+1)};
}

function UsersPanel({data,notice}){
  const [username,setUsername]=useState(''),[password,setPassword]=useState('');
  const [roleUserId,setRoleUserId]=useState(''),[roleId,setRoleId]=useState(''),[roleDomain,setRoleDomain]=useState(''),[roleGroup,setRoleGroup]=useState('');
  const createUser=async()=>{await api('v1/users',{method:'POST',body:{username,password}});setUsername('');setPassword('');notice('用户已创建');};
  const grant=async()=>{await api('v1/grants/roles',{method:'POST',body:{user_id:roleUserId,role_id:roleId,domain_id:roleDomain||null,group_id:roleGroup||null}});notice('角色已授予');};
  return <section className="admin-panel">
    <h2><Users size={16}/>用户与角色</h2>
    <div className="admin-grid">
      <div className="admin-card">
        <h3>用户 <span>{data.users.length}</span></h3>
        <table className="admin-table"><thead><tr><th>账号</th><th>类型</th><th>状态</th><th>归属域</th></tr></thead><tbody>
          {data.users.map(u=><tr key={u.id}><td>{u.username}</td><td>{u.user_type}</td><td>{u.status}</td>
            <td>{u.home_domain_id?data.domains.find(d=>d.id===u.home_domain_id)?.name||u.home_domain_id:'—'}</td></tr>)}
        </tbody></table>
      </div>
      <div className="admin-card admin-actions">
        <h3>创建用户</h3>
        <label>账号<input value={username} onChange={e=>setUsername(e.target.value)}/></label>
        <label>初始密码<input type="password" value={password} onChange={e=>setPassword(e.target.value)}/></label>
        <button className="admin-btn" onClick={createUser} disabled={!username||!password}><Plus size={13}/>创建</button>

        <h3>授予角色（可按群组收窄）</h3>
        <label>用户<select value={roleUserId} onChange={e=>setRoleUserId(e.target.value)}><option value="">选择用户</option>{data.users.map(u=><option key={u.id} value={u.id}>{u.username}</option>)}</select></label>
        <label>角色<select value={roleId} onChange={e=>setRoleId(e.target.value)}><option value="">选择角色</option>{data.roles.map(r=><option key={r.id} value={r.id}>{r.name}</option>)}</select></label>
        <label>域（空=全局）<select value={roleDomain} onChange={e=>setRoleDomain(e.target.value)}><option value="">全局</option>{data.domains.map(d=><option key={d.id} value={d.id}>{d.name}</option>)}</select></label>
        <label>群组（收窄白名单，可选）<select value={roleGroup} onChange={e=>setRoleGroup(e.target.value)}><option value="">不按组</option>{data.groups.map(g=><option key={g.id} value={g.id}>{g.name}（{kindLabel[g.kind]}）</option>)}</select></label>
        <button className="admin-btn" onClick={grant} disabled={!roleUserId||!roleId}><ShieldCheck size={13}/>授予</button>
        <p className="admin-hint">收窄规则：给用户授予某类资源的群组后，可见对象 = 授予群组并集；未授组则回落到域内全集。</p>
      </div>
    </div>
  </section>;
}

function GroupsPanel({data,canWrite,notice}){
  const [kind,setKind]=useState('agent'),[name,setName]=useState(''),[desc,setDesc]=useState(''),[cross,setCross]=useState(false);
  const [active,setActive]=useState(null),[members,setMembers]=useState([]),[addId,setAddId]=useState('');
  const groups=data.groups.filter(g=>g.kind===kind);
  const loadMembers=async g=>{setActive(g);setMembers(await api(`v1/groups/${g.id}/members`));};
  const create=async()=>{await api('v1/groups',{method:'POST',body:{kind,name,description:desc,domain_id:cross?null:undefined}});setName('');setDesc('');notice('群组已创建');};
  const remove=async g=>{await api(`v1/groups/${g.id}`,{method:'DELETE'});setActive(null);notice('群组已删除');};
  const addMember=async()=>{await api(`v1/groups/${active.id}/members/${addId}`,{method:'PUT'});setMembers(await api(`v1/groups/${active.id}/members`));setAddId('');notice('成员已加入');};
  const removeMember=async id=>{await api(`v1/groups/${active.id}/members/${id}`,{method:'DELETE'});setMembers(await api(`v1/groups/${active.id}/members`));notice('成员已移出');};
  const candidates=kind==='agent'?data.agents.filter(a=>a.status==='ready'):data.services;
  const memberIds=new Set(members.members?.map(m=>m.id)||[]);
  return <section className="admin-panel">
    <h2><Server size={16}/>资源群组</h2>
    <div className="admin-tabs">{['agent','service'].map(k=><button key={k} className={kind===k?'active':''} onClick={()=>{setKind(k);setActive(null);setMembers([])}}>{kindLabel[k]}</button>)}</div>
    <div className="admin-grid">
      <div className="admin-card">
        <h3>{kindLabel[kind]} <span>{groups.length}</span></h3>
        <table className="admin-table"><thead><tr><th>名称</th><th>域</th><th>说明</th><th></th></tr></thead><tbody>
          {groups.map(g=><tr key={g.id} className={active?.id===g.id?'selected':''}><td>{g.name}</td>
            <td>{g.domain_id?data.domains.find(d=>d.id===g.domain_id)?.name||g.domain_id:'跨域'}</td>
            <td>{g.description}</td><td><button className="admin-link" onClick={()=>loadMembers(g)}>成员</button>{canWrite&&<button className="admin-link danger" onClick={()=>remove(g)}><Trash2 size={12}/></button>}</td></tr>)}
        </tbody></table>
      </div>
      <div className="admin-card admin-actions">
        {canWrite&&<>
          <h3>新建群组</h3>
          <label>名称<input value={name} onChange={e=>setName(e.target.value)}/></label>
          <label>说明<input value={desc} onChange={e=>setDesc(e.target.value)}/></label>
          <label className="admin-check"><input type="checkbox" checked={cross} onChange={e=>setCross(e.target.checked)}/>跨域群组（仅平台管理员可建）</label>
          <button className="admin-btn" onClick={create} disabled={!name}><Plus size={13}/>创建</button>
        </>}
        {active&&<>
          <h3>成员 · {active.name}</h3>
          <ul className="admin-member-list">{members.members?.map(m=><li key={m.id}><span>{m.name}<small>{m.domain_id?data.domains.find(d=>d.id===m.domain_id)?.name||m.domain_id:''}</small></span>{canWrite&&<button onClick={()=>removeMember(m.id)}><X size={12}/></button>}</li>)}{!members.members?.length&&<li className="muted">暂无成员</li>}</ul>
          {canWrite&&<>
            <label>加入成员<select value={addId} onChange={e=>setAddId(e.target.value)}><option value="">选择{kind==='agent'?'Agent':'服务'}</option>{candidates.filter(c=>!memberIds.has(c.id)).map(c=><option key={c.id} value={c.id}>{kind==='agent'?c.manifest?.package?.name||c.repo_id:c.name}</option>)}</select></label>
            <button className="admin-btn" onClick={addMember} disabled={!addId}><Plus size={13}/>加入</button>
          </>}
        </>}
      </div>
    </div>
  </section>;
}

function AuditPanel({data}){
  return <section className="admin-panel"><h2><BookOpen size={16}/>审计日志</h2><div className="admin-card">
    <table className="admin-table"><thead><tr><th>时间</th><th>动作</th><th>域</th><th>操作者</th><th>详情</th></tr></thead><tbody>
      {data.audit.map(a=><tr key={a.id}><td>{new Date(a.at*1000).toLocaleString('zh-CN')}</td><td><code>{a.action}</code></td><td>{a.domain_id||'—'}</td><td>{a.user_id||'—'}</td><td className="mono">{JSON.stringify(a.detail)}</td></tr>)}
    </tbody></table>
  </div></section>;
}

export default function AdminPage({identity,onOpenNav}){
  const {data,busy,error,refresh}=useAdminData();
  const [notice,setNotice]=useState(''),[tab,setTab]=useState('users');
  const can=identity?.can||(()=>false),platformAdmin=!!identity?.platformAdmin;
  const canUsers=platformAdmin||can('user.manage')||can('role.manage');
  const canGroups=platformAdmin||can('service.manage')||can('service.read');
  const canAudit=platformAdmin||can('audit.read');
  const canWrite=platformAdmin||can('service.manage');
  const isAdmin=canUsers||canGroups||canAudit;
  useEffect(()=>{if(!isAdmin)return;if(!canUsers&&tab==='users')setTab(canGroups?'groups':'audit');},[isAdmin,canUsers,canGroups,tab]);
  const flag=msg=>{setNotice(msg);setTimeout(()=>setNotice(''),3000);refresh();};
  if(busy)return <main className="main-panel admin-page"><div className="loading-state"><LoaderCircle size={22} className="spin"/>正在加载管理面…</div></main>;
  if(!isAdmin)return <main className="main-panel admin-page"><div className="loading-state"><ShieldCheck size={22}/><h3>没有管理权限</h3><p>仅平台管理员 / 域管理员 / 审计员可访问此页面。</p></div></main>;
  const tabs=[...(canUsers?[['users','用户与角色']]:[]),...(canGroups?[['groups','资源群组']]:[]),...(canAudit?[['audit','审计']]:[])];
  return <main className="main-panel admin-page">
    <header className="topbar"><button className="icon-button mobile-only" aria-label="打开侧栏" onClick={onOpenNav}><Menu size={20}/></button><div className="conversation-heading"><div className="breadcrumb">Admin<ChevronRight size={12}/><span>权限治理</span></div><h1>管理员权限治理面</h1></div><button className="icon-button" aria-label="刷新" onClick={refresh}><RefreshCw size={17}/></button></header>
    {notice&&<div className="notice-banner" role="status"><span>{notice}</span></div>}
    {error&&<div className="error-banner page-level" role="alert"><span>{error}</span></div>}
    <nav className="admin-tabs main">{tabs.map(([key,label])=><button key={key} className={tab===key?'active':''} onClick={()=>setTab(key)}>{label}</button>)}</nav>
    {tab==='users'&&<UsersPanel data={data} notice={flag}/>}
    {tab==='groups'&&<GroupsPanel data={data} canWrite={canWrite} notice={flag}/>}
    {tab==='audit'&&<AuditPanel data={data}/>}
  </main>;
}
