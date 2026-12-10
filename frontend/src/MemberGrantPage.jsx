import React,{useEffect,useState} from 'react';
import {ChevronLeft,ChevronRight,RefreshCw,UserPlus} from 'lucide-react';
import {api} from '../../first_party/_shared/frontend/api.js';

const PAGE_SIZE=20;

function identityOf(user){
  const id=user.huawei_w3account||user.username;
  return {name:user.display_name||id,id};
}

function sameSet(left,right){
  const a=[...left].sort(),b=[...right].sort();
  return a.length===b.length&&a.every((value,index)=>value===b[index]);
}

/**
 * 成员授权（P3）：分页列表 + 抽屉编辑。
 * 用户 ↔ 角色、用户 ↔ 域成员都是整集合幂等写入；提交时带 expected 做乐观锁。
 */
export default function MemberGrantPage({identity,notice}){
  const [users,setUsers]=useState([]);
  const [total,setTotal]=useState(0);
  const [roles,setRoles]=useState([]);
  const [domains,setDomains]=useState([]);
  const [page,setPage]=useState(0);
  const [query,setQuery]=useState('');
  const [applied,setApplied]=useState('');
  const [roleFilter,setRoleFilter]=useState('');
  const [domainFilter,setDomainFilter]=useState('');
  const [error,setError]=useState('');
  const [busy,setBusy]=useState(true);
  const [drawer,setDrawer]=useState(null);
  const [draftRoles,setDraftRoles]=useState(new Set());
  const [draftDomains,setDraftDomains]=useState(new Set());
  const [saving,setSaving]=useState(false);
  const [creating,setCreating]=useState(false);
  const [newUser,setNewUser]=useState({username:'',password:''});
  const platformAdmin=!!identity?.platformAdmin;
  const showDomains=domains.length>1;
  const canCreate=platformAdmin||!!identity?.can?.('user.manage');

  const load=async()=>{
    setBusy(true);setError('');
    try{
      const params=new URLSearchParams({limit:String(PAGE_SIZE),offset:String(page*PAGE_SIZE)});
      if(applied.trim())params.set('q',applied.trim());
      if(roleFilter)params.set('role_id',roleFilter);
      if(showDomains&&domainFilter)params.set('domain_id',domainFilter);
      const [userPage,roleList,domainList]=await Promise.all([
        api('v1/users?'+params.toString()),api('v1/roles'),api('v1/domains'),
      ]);
      setUsers(userPage.items||userPage);
      setTotal(userPage.total??(userPage.length||0));
      setRoles(roleList);setDomains(domainList);
    }catch(e){setError(e.message||'加载失败');}
    finally{setBusy(false);}
  };
  useEffect(()=>{load();},[page,applied,roleFilter,domainFilter]);

  const openDrawer=user=>{
    setDrawer(user);
    // 只编辑手工角色；基线 viewer（system）与映射角色（idp）由系统维护，只读展示。
    setDraftRoles(new Set(user.roles.filter(role=>role.source==='manual').map(role=>role.role_id)));
    setDraftDomains(new Set(user.domain_ids||[]));
  };

  const toggle=(setter,value)=>setter(current=>{
    const next=new Set(current);
    next.has(value)?next.delete(value):next.add(value);
    return next;
  });

  const save=async()=>{
    if(!drawer)return;
    setSaving(true);setError('');
    try{
      const expectedRoles=drawer.roles.filter(role=>role.source==='manual').map(role=>role.role_id);
      if(!sameSet(expectedRoles,[...draftRoles])){
        await api(`v1/users/${drawer.id}/roles`,{method:'PUT',
          body:{role_ids:[...draftRoles],expected:expectedRoles}});
      }
      if(showDomains){
        const expectedDomains=drawer.domain_ids||[];
        if(!sameSet(expectedDomains,[...draftDomains])){
          await api(`v1/users/${drawer.id}/domains`,{method:'PUT',
            body:{domain_ids:[...draftDomains],expected:expectedDomains}});
        }
      }
      notice?.('成员授权已更新');
      setDrawer(null);await load();
    }catch(e){
      setError(e.status===409?'该用户的授权已被他人修改，已刷新，请重试':e.message||'保存失败');
      setDrawer(null);await load();
    }finally{setSaving(false);}
  };

  const refreshDept=async()=>{
    if(!drawer)return;
    setSaving(true);setError('');
    try{
      const result=await api(`v1/users/${drawer.id}/refresh-department`,{method:'POST'});
      const mapped=result.mapped_roles.map(roleId=>{
        const role=roles.find(item=>item.id===roleId);
        return {role_id:roleId,name:role?.name||roleId,source:'idp',source_ref:result.department};
      });
      setDrawer({...drawer,department:result.department,
        roles:[...drawer.roles.filter(role=>role.source!=='idp'),...mapped]});
      notice?.(`部门已刷新：${result.department||'（未查到）'}`);
      await load();
    }catch(e){setError(e.message||'刷新部门失败');}
    finally{setSaving(false);}
  };

  const refreshAllDepts=async()=>{
    setBusy(true);setError('');
    try{
      const result=await api('v1/users/refresh-departments',{method:'POST'});
      notice?.(`已刷新 ${result.updated} 个成员的部门`);
      await load();
    }catch(e){setError(e.message||'刷新全部部门失败');}
    finally{setBusy(false);}
  };

  const createUser=async()=>{
    if(!newUser.username.trim()||!newUser.password)return;
    setCreating(true);setError('');
    try{
      await api('v1/users',{method:'POST',body:{username:newUser.username.trim(),password:newUser.password}});
      notice?.(`用户「${newUser.username.trim()}」已创建`);
      setNewUser({username:'',password:''});await load();
    }catch(e){setError(e.message||'创建失败');}
    finally{setCreating(false);}
  };

  const selectedRoles=roles.filter(role=>draftRoles.has(role.id));
  const effective=new Set();
  for(const role of selectedRoles)for(const permission of role.permissions)effective.add(permission);
  const groupSwitches=selectedRoles.reduce((sum,role)=>sum+(role.group_ids?.length||0),0);
  const protectedTarget=!!drawer?.protected;
  const mappedRoles=(drawer?.roles||[]).filter(role=>role.source==='idp');
  const baselineRoles=(drawer?.roles||[]).filter(role=>role.source==='system');
  const mappedRoleIds=new Set(mappedRoles.map(role=>role.role_id));
  const baselineRoleIds=new Set(baselineRoles.map(role=>role.role_id));
  const manualCatalogRoles=roles.filter(role=>!mappedRoleIds.has(role.id)&&!baselineRoleIds.has(role.id));
  const pages=Math.max(1,Math.ceil(total/PAGE_SIZE));

  return <section className="admin-panel">
    <h2><UserPlus size={16}/>成员授权</h2>
    <p className="admin-hint">一个用户可持有多个角色，权限取并集。业务角色在这里分配，
      管理员级角色请到「管理员赋权」。</p>
    {error&&<div className="error-banner page-level" role="alert"><span>{error}</span></div>}
    <div className="admin-card">
      <form className="member-toolbar" onSubmit={event=>{event.preventDefault();setPage(0);setApplied(query);}}>
        <input value={query} onChange={event=>setQuery(event.target.value)}
          placeholder="搜索姓名 / 工号" aria-label="搜索姓名或工号"/>
        <select value={roleFilter} onChange={event=>{setPage(0);setRoleFilter(event.target.value);}} aria-label="按角色筛选">
          <option value="">全部角色</option>
          {roles.map(role=><option key={role.id} value={role.id}>{role.name}</option>)}
        </select>
        {showDomains&&<select value={domainFilter} onChange={event=>{setPage(0);setDomainFilter(event.target.value);}} aria-label="按域筛选">
          <option value="">全部域</option>
          {domains.map(domain=><option key={domain.id} value={domain.id}>{domain.name}</option>)}
        </select>}
        <button className="admin-btn" type="submit">搜索</button>
        <button className="admin-btn" type="button" onClick={load}><RefreshCw size={13}/>刷新</button>
        {platformAdmin&&<button className="admin-btn" type="button" onClick={refreshAllDepts} disabled={busy}
          title="重新查询所有 OSS 成员的部门并刷新映射权限">
          <RefreshCw size={13}/>刷新全部部门</button>}
      </form>
      <table className="admin-table member-table">
        <thead><tr><th>用户</th><th>部门</th><th>角色</th><th>状态</th></tr></thead>
        <tbody>
          {users.map(user=>{
            const account=identityOf(user);
            return <tr key={user.id} className="clickable" onClick={()=>openDrawer(user)}>
              <td className="member-account"><strong>{account.name}</strong><small>{account.id}</small></td>
              <td>{user.department||<span className="muted">—</span>}</td>
              <td>
                {user.roles.slice(0,3).map(role=><span key={role.role_id} className="role-chip">{role.name}</span>)}
                {user.roles.length>3&&<span className="role-chip more">+{user.roles.length-3}</span>}
                {!user.roles.length&&<span className="muted">—</span>}
              </td>
              <td>{user.status}</td>
            </tr>;
          })}
          {!users.length&&!busy&&<tr><td colSpan={4} className="muted">没有匹配的用户</td></tr>}
        </tbody>
      </table>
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
    {canCreate&&<div className="admin-card">
      <h3>新建用户</h3>
      <div className="member-create">
        <input value={newUser.username} onChange={event=>setNewUser({...newUser,username:event.target.value})}
          placeholder="账号（工号）" aria-label="新用户账号"/>
        <input type="password" value={newUser.password} onChange={event=>setNewUser({...newUser,password:event.target.value})}
          placeholder="初始密码" aria-label="新用户初始密码"/>
        <button className="admin-btn" onClick={createUser} disabled={creating||!newUser.username.trim()||!newUser.password}>
          <UserPlus size={13}/>创建
        </button>
      </div>
    </div>}
    {drawer&&<div className="modal-overlay" role="presentation">
      <section className="admin-confirm member-drawer" role="dialog" aria-modal="true"
        aria-label={`编辑 ${identityOf(drawer).name} 的授权`}>
        <header className="member-drawer-head">
          <div>
            <h3>{identityOf(drawer).name}</h3>
            <small>{identityOf(drawer).id} · {drawer.status}{drawer.department?` · ${drawer.department}`:''}</small>
          </div>
          <button className="admin-link" onClick={()=>setDrawer(null)}>关闭</button>
        </header>
        <div className="member-drawer-body">
          <section>
            <h4>部门</h4>
            <div className="member-dept-row">
              <span>{drawer.department||<span className="muted">未记录部门</span>}</span>
              <button className="admin-btn" onClick={refreshDept} disabled={saving}>
                <RefreshCw size={13}/>刷新部门</button>
            </div>
            <p className="admin-hint">刷新部门会重新查询该成员的 AD 目录，并按最新部门同步其「映射角色」。</p>
          </section>
          <section>
            <h4>映射角色 <span>{mappedRoles.length}</span></h4>
            <div className="role-chip-list">
              {mappedRoles.map(role=><span key={role.role_id} className="role-chip mapped">
                {role.name}{role.source_ref?` · ${role.source_ref}`:''}</span>)}
              {baselineRoles.map(role=><span key={role.role_id} className="role-chip">
                {role.name}（默认兜底）</span>)}
              {!mappedRoles.length&&!baselineRoles.length&&<span className="muted">无</span>}
            </div>
            <p className="admin-hint">映射角色按部门自动授予、默认 viewer 兜底始终保留，都不能在这里手工增删；点「刷新部门」同步映射。</p>
          </section>
          {showDomains&&<section>
            <h4>域成员 <span>{draftDomains.size}</span></h4>
            <div className="member-options">
              {domains.map(domain=><label key={domain.id} className="member-option">
                <input type="checkbox" checked={draftDomains.has(domain.id)}
                  onChange={()=>toggle(setDraftDomains,domain.id)}/>
                {domain.name}
              </label>)}
            </div>
            <p className="admin-hint">没有成员关系就无法进入该域；授予域内角色时记得同时勾选对应域。</p>
          </section>}
          <section>
            <h4>角色 <span>{draftRoles.size}</span></h4>
            {protectedTarget&&<p className="admin-protected">平台管理员的角色受保护，不能在这里修改。</p>}
            <div className="member-options">
              {manualCatalogRoles.map(role=><label key={role.id} className="member-option">
                <input type="checkbox" checked={draftRoles.has(role.id)} disabled={protectedTarget}
                  onChange={()=>toggle(setDraftRoles,role.id)}/>
                <span>{role.name}
                  <small>{role.permissions.length} 项权限{role.group_ids?.length?` · ${role.group_ids.length} 个组`:''}
                    {role.is_builtin?' · 内置':''}</small>
                </span>
              </label>)}
            </div>
          </section>
          <section>
            <h4>有效权限预览</h4>
            <p className="admin-hint">{effective.size} 项全局/平台权限，{groupSwitches} 个组开关。
              多角色取并集，没有 deny。</p>
            <div className="role-chip-list">{[...effective].sort().map(permission=>
              <span key={permission} className="role-chip">{permission}</span>)}</div>
          </section>
        </div>
        <div className="admin-btn-row">
          <button className="admin-btn" onClick={()=>setDrawer(null)}>取消</button>
          <button className="admin-btn primary" onClick={save} disabled={saving}>{saving?'保存中…':'保存'}</button>
        </div>
      </section>
    </div>}
  </section>;
}
