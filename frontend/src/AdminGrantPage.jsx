import React,{useEffect,useState} from 'react';
import {Lock,RefreshCw,ShieldCheck,Trash2} from 'lucide-react';
import {api} from '../../first_party/_shared/frontend/api.js';

const ADMIN_PERMISSIONS=new Set(['system.manage','domain.manage','user.manage','role.manage','quota.manage']);

function account(user){
  const id=user.huawei_w3account||user.username;
  return `${user.display_name||id}（${id}）`;
}

/**
 * 管理员赋权：单独页面，仅平台管理员可见。
 * 只处理含任一 *.manage 的管理员级角色；业务角色在「成员授权」中分配。
 */
export default function AdminGrantPage({notice}){
  const [users,setUsers]=useState([]);
  const [roles,setRoles]=useState([]);
  const [selected,setSelected]=useState('');
  const [roleId,setRoleId]=useState('');
  const [grants,setGrants]=useState(null);
  const [error,setError]=useState('');
  const [busy,setBusy]=useState(false);

  const load=async()=>{
    setError('');
    try{
      const [userPage,roleList]=await Promise.all([api('v1/users'),api('v1/roles')]);
      setUsers(userPage.items||userPage);
      setRoles(roleList.filter(role=>role.permissions.some(name=>ADMIN_PERMISSIONS.has(name))));
    }catch(e){setError(e.message||'加载失败');}
  };
  useEffect(()=>{load();},[]);

  const loadGrants=async userId=>{
    if(!userId){setGrants(null);return;}
    try{setGrants(await api(`v1/users/${userId}/grants`));}
    catch(e){setError(e.message||'读取授权失败');}
  };
  useEffect(()=>{loadGrants(selected);},[selected]);

  const grant=async()=>{
    if(!selected||!roleId)return;
    setBusy(true);setError('');
    try{
      await api('v1/grants/roles',{method:'POST',body:{user_id:selected,role_id:roleId}});
      notice?.('管理员角色已授予');setRoleId('');await loadGrants(selected);
    }catch(e){setError(e.message||'授予失败');}
    finally{setBusy(false);}
  };

  const revoke=async grantId=>{
    setBusy(true);setError('');
    try{
      await api(`v1/grants/roles/${grantId}`,{method:'DELETE'});
      notice?.('管理员角色已撤销');await loadGrants(selected);
    }catch(e){setError(e.message||'撤销失败');}
    finally{setBusy(false);}
  };

  const adminRoleNames=new Set(roles.map(role=>role.name));
  const current=grants?.roles?.filter(grant=>adminRoleNames.has(grant.role_name))||[];
  const user=users.find(item=>item.id===selected);

  return <section className="admin-panel">
    <h2><ShieldCheck size={16}/>管理员赋权</h2>
    <p className="admin-hint">这里只处理管理员级角色（含系统/域/用户/角色/配额管理）。只有平台管理员能看到本页；
      业务角色请到「成员授权」分配。管理员拥有全部权限，且只有平台管理员可以授予或撤销管理员角色。</p>
    {error&&<div className="error-banner page-level" role="alert"><span>{error}</span></div>}
    <div className="admin-grid">
      <div className="admin-card">
        <h3>当前管理员 <span>{current.length}</span></h3>
        {!selected&&<p className="muted">先在右侧选择用户。</p>}
        {selected&&<>
          <p className="admin-hint">{account(user||{})} 的管理员角色</p>
          <ul className="admin-member-list">
            {current.map(grant=><li key={grant.id}>
              <span><code>{grant.role_name}</code><small>域：{grant.domain_id?'指定域':'全局'}</small></span>
              <button onClick={()=>revoke(grant.id)} disabled={busy} title="撤销管理员角色"><Trash2 size={12}/></button>
            </li>)}
            {!current.length&&<li className="muted">暂无管理员角色</li>}
          </ul>
          {grants?.protected&&<p className="admin-protected"><Lock size={12}/>平台管理员的授权受保护，不可在这里修改。</p>}
        </>}
        <button className="admin-btn" onClick={()=>{load();loadGrants(selected);}}><RefreshCw size={13}/>刷新</button>
      </div>
      <div className="admin-card admin-actions">
        <h3>授予管理员角色</h3>
        <label>用户
          <select value={selected} onChange={e=>setSelected(e.target.value)}>
            <option value="">选择用户</option>
            {users.map(item=><option key={item.id} value={item.id}>{account(item)}</option>)}
          </select>
        </label>
        <label>管理员角色
          <select value={roleId} onChange={e=>setRoleId(e.target.value)}>
            <option value="">选择角色</option>
            {roles.map(role=><option key={role.id} value={role.id}>{role.name}</option>)}
          </select>
        </label>
        <button className="admin-btn" onClick={grant} disabled={!selected||!roleId||busy}>
          <ShieldCheck size={13}/>授予
        </button>
        <p className="admin-hint">授予后该用户立即获得对应管理能力；撤销同理。管理员级角色不能再转授。</p>
      </div>
    </div>
  </section>;
}
