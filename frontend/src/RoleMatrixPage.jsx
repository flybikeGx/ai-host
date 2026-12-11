import React,{useEffect,useMemo,useState} from 'react';
import {Check,Lock,Plus,RefreshCw,ShieldCheck,Trash2,X} from 'lucide-react';
import {api} from '../../first_party/_shared/frontend/api.js';
import ConfirmDialog from './ConfirmDialog';

const PLATFORM_PERMISSIONS=new Set(['system.manage','domain.manage','user.manage','role.manage','quota.manage','audit.read']);
const GROUP_PERMISSIONS=new Set(['service.read','service.write','service.manage','tool.execute','agent.read','agent.run','agent.cancel']);
const ADMIN_PERMISSIONS=new Set(['system.manage','domain.manage','user.manage','role.manage','quota.manage']);

const labels={
  'system.manage':'系统','domain.manage':'域管理','user.manage':'用户','role.manage':'角色','quota.manage':'配额','audit.read':'审计',
  'task.read':'任务读','task.write':'任务写','task.run':'任务执行',
  'resource.read':'资源读','resource.write':'资源写','resource.connect':'资源连接',
  'file.read':'文件读','file.write':'文件写','file.delete':'文件删',
  'knowledge.write':'知识写入','knowledge.admin':'知识审批',
};

function sameSet(values,current){
  const list=[...current].sort();
  return values.length===list.length&&values.slice().sort().every((value,index)=>value===list[index]);
}

function hasAdminPermission(permissions){
  return permissions.some(permission=>ADMIN_PERMISSIONS.has(permission));
}

function RoleRow({role,columns,onRequestSave}){
  const [draft,setDraft]=useState(null);

  useEffect(()=>{
    setDraft({permissions:new Set(role.permissions),group_ids:new Set(role.group_ids)});
  },[role.id,role.permissions.join(','),role.group_ids.join(',')]);

  const dirty=draft&&(draft.permissions.size!==role.permissions.length||draft.group_ids.size!==role.group_ids.length
    ||!sameSet([...draft.permissions],role.permissions)||!sameSet([...draft.group_ids],role.group_ids));

  const toggle=column=>{
    if(role.is_builtin)return;
    setDraft(current=>{
      if(!current)return current;
      const permissions=new Set(current.permissions),group_ids=new Set(current.group_ids);
      if(column.type==='perm'){
        permissions.has(column.key)?permissions.delete(column.key):permissions.add(column.key);
      }else{
        group_ids.has(column.key)?group_ids.delete(column.key):group_ids.add(column.key);
      }
      return {permissions,group_ids};
    });
  };

  const requestSave=()=>{
    if(!draft||!dirty)return;
    const added=[],removed=[];
    for(const column of columns){
      const was=column.type==='perm'?role.permissions.includes(column.key):role.group_ids.includes(column.key);
      const now=column.type==='perm'?draft.permissions.has(column.key):draft.group_ids.has(column.key);
      if(now&&!was)added.push(column);
      if(was&&!now)removed.push(column);
    }
    onRequestSave(role,{added,removed,draft});
  };

  if(!draft)return null;
  return <tr className={dirty?'dirty':''}>
    <th className="matrix-sticky matrix-role">
      <span>{role.name}{role.is_builtin&&<Lock size={11} aria-label="内置角色只读"/>}</span>
      <small>{role.description||'—'}</small>
      <div className="matrix-role-actions">
        {dirty&&<button className="admin-link" onClick={requestSave}>保存</button>}
        {dirty&&<button className="admin-link" onClick={()=>setDraft({permissions:new Set(role.permissions),group_ids:new Set(role.group_ids)})}>撤销</button>}
      </div>
    </th>
    {columns.map(column=>{
      const checked=column.type==='perm'?draft.permissions.has(column.key):draft.group_ids.has(column.key);
      return <td key={column.type+':'+column.key} className={'matrix-cell'+(checked?' on':'')}>
        <button type="button" role="checkbox" aria-checked={checked} aria-label={`${role.name} · ${column.label}`}
          disabled={role.is_builtin} onClick={()=>toggle(column)} className="matrix-check">
          {checked?<Check size={13}/>:null}
        </button>
      </td>;
    })}
  </tr>;
}

export default function RoleMatrixPage({identity,notice,scope='admin'}){
  const [roles,setRoles]=useState([]);
  const [groups,setGroups]=useState([]);
  const [permissions,setPermissions]=useState([]);
  const [error,setError]=useState('');
  const [busy,setBusy]=useState(true);
  const [name,setName]=useState('');
  const [deleting,setDeleting]=useState(null);
  const [deleteBusy,setDeleteBusy]=useState(false);
  const [pending,setPending]=useState(null);
  const [saveBusy,setSaveBusy]=useState(false);
  const platformAdmin=!!identity?.platformAdmin;
  const canWrite=platformAdmin||!!identity?.can?.('role.manage');

  const load=async()=>{
    setError('');
    try{
      const [roleList,groupList,permList]=await Promise.all([
        api('v1/roles'),api('v1/groups'),api('v1/permissions'),
      ]);
      setRoles(roleList);setGroups(groupList);setPermissions(permList);
    }catch(e){setError(e.message||'加载失败');}
    finally{setBusy(false);}
  };
  useEffect(()=>{load();},[]);

  const columns=useMemo(()=>{
    const platform=permissions.filter(p=>PLATFORM_PERMISSIONS.has(p.name)).map(p=>({type:'perm',key:p.name,label:labels[p.name]||p.name,section:'平台管理'}));
    const isPkg=p=>p.package_id||(p.source||'').startsWith('package:');
    const business=permissions.filter(p=>!PLATFORM_PERMISSIONS.has(p.name)&&!GROUP_PERMISSIONS.has(p.name)&&!isPkg(p))
      .map(p=>({type:'perm',key:p.name,label:labels[p.name]||p.name,section:'任务/资源/文件'}));
    const pkg=permissions.filter(isPkg)
      .map(p=>({type:'perm',key:p.name,label:(p.label||labels[p.name]||p.name)+(p.installed===false?'（已卸载）':''),section:p.package_title||((p.source||'').replace('package:','')||p.name.split('.')[0]),title:p.name+(p.description?'：'+p.description:'')}))
      .sort((a,b)=>a.section===b.section?a.key.localeCompare(b.key):a.section.localeCompare(b.section));
    if(scope==='admin')return [...platform,...business,...pkg];
    const service=groups.filter(g=>g.kind==='service').map(g=>({type:'group',key:g.id,label:g.name,section:'服务组'}));
    const agent=groups.filter(g=>g.kind==='agent').map(g=>({type:'group',key:g.id,label:g.name,section:'Agent 组'}));
    return [...service,...agent];
  },[permissions,groups,scope]);

  const sections=useMemo(()=>{
    const result=[];
    for(const column of columns){
      const last=result[result.length-1];
      if(last&&last.label===column.section)last.count+=1;
      else result.push({label:column.section,count:1});
    }
    return result;
  },[columns]);

  const createRole=async()=>{
    if(!name.trim())return;
    try{
      await api('v1/roles',{method:'POST',body:{name:name.trim()}});
      setName('');notice?.(`角色「${name.trim()}」已创建`);load();
    }catch(e){setError(e.message);}
  };

  const saveRole=async()=>{
    if(!pending)return;
    setSaveBusy(true);
    try{
      await api(`v1/roles/${pending.role.id}`,{method:'PATCH',body:{
        permissions:[...pending.draft.permissions],
        group_ids:[...pending.draft.group_ids],
        expected:{permissions:pending.role.permissions,group_ids:pending.role.group_ids},
      }});
      notice?.(`角色「${pending.role.name}」已更新`);
      setPending(null);load();
    }catch(e){
      setPending(null);
      setError(e.status===409?'角色已被他人修改，已为你刷新，请重新编辑':e.message);
      load();
    }finally{setSaveBusy(false);}
  };

  const removeRole=async()=>{
    if(!deleting)return;
    setDeleteBusy(true);
    try{
      await api(`v1/roles/${deleting.id}`,{method:'DELETE'});
      notice?.(`角色「${deleting.name}」已删除`);setDeleting(null);load();
    }catch(e){setError(e.message);setDeleting(null);}
    finally{setDeleteBusy(false);}
  };

  if(busy)return <section className="admin-panel"><div className="loading-state"><LoaderIcon/>正在加载角色矩阵…</div></section>;

  return <section className="admin-panel">
    <h2><ShieldCheck size={16}/>{scope==='admin'?'权限':'服务权限'}矩阵</h2>
    <p className="admin-hint">{scope==='admin'
      ? '平台管理与任务/资源/文件权限：系统、域、用户、角色、配额、审计 + 任务/资源/文件。每一行是一个角色，勾选即授予。'
      : '服务权限：服务组 / Agent 组开关。组开关只给使用权限（服务读+执行 / Agent 读+运行）。'}</p>
    {error&&<div className="error-banner page-level" role="alert"><span>{error}</span><button className="admin-link" onClick={()=>setError('')}><X size={12}/></button></div>}
    <div className="admin-card">
      <div className="matrix-toolbar">
        {scope==='admin'&&canWrite&&<>
          <input value={name} onChange={e=>setName(e.target.value)} placeholder="新角色名称" aria-label="新角色名称"/>
          <button className="admin-btn" onClick={createRole} disabled={!name.trim()}><Plus size={13}/>新建角色</button>
        </>}
        <button className="admin-btn" onClick={load}><RefreshCw size={13}/>刷新</button>
        {deleting&&<span className="admin-hint">删除角色？</span>}
      </div>
      <div className="matrix-scroll">
        <table className="matrix-table">
          <thead>
            <tr className="matrix-sections">
              <th className="matrix-sticky" rowSpan={2}>角色</th>
              {sections.map(section=><th key={section.label} colSpan={section.count}>{section.label}</th>)}
            </tr>
            <tr className="matrix-columns">
              {columns.map(column=><th key={column.type+':'+column.key} title={column.title||column.key}>{column.label}</th>)}
            </tr>
          </thead>
          <tbody>
            {roles.map(role=><RoleRow key={role.id} role={role} columns={columns}
              onRequestSave={(target,diff)=>setPending({role:target,...diff})}/>)}
          </tbody>
        </table>
      </div>
    </div>
    {scope==='admin'&&<div className="admin-card">
      <h3>删除自定义角色</h3>
      <p className="admin-hint">内置角色不可删除；仍被用户或 SSO 映射引用的角色会被拒绝。</p>
      <div className="matrix-role-list">
        {roles.filter(role=>!role.is_builtin).map(role=><button key={role.id} className="admin-link danger"
          onClick={()=>setDeleting(role)}><Trash2 size={12}/>{role.name}</button>)}
        {!roles.some(role=>!role.is_builtin)&&<span className="muted">暂无自定义角色</span>}
      </div>
    </div>}
    {pending&&<ConfirmDialog title={`保存角色「${pending.role.name}」`}
      body={<>
        {pending.added.length?<p><strong>新增 {pending.added.length} 项：</strong>{pending.added.map(c=>c.label).join('、')}</p>:null}
        {pending.removed.length?<p className="admin-danger-text"><strong>移除 {pending.removed.length} 项：</strong>{pending.removed.map(c=>c.label).join('、')}（持有该角色的用户将立即失去对应能力）</p>:null}
        {!pending.added.length&&!pending.removed.length?<p>没有变化。</p>:null}
      </>}
      confirmLabel="保存" busy={saveBusy} onCancel={()=>setPending(null)} onConfirm={saveRole}/>}
    {deleting&&<ConfirmDialog title={`删除角色「${deleting.name}」`}
      body={<p>删除后不可恢复。若仍有用户持有该角色，服务端会拒绝。</p>}
      confirmLabel="删除" danger busy={deleteBusy} onCancel={()=>setDeleting(null)} onConfirm={removeRole}/>}
  </section>;
}

function LoaderIcon(){
  return <RefreshCw size={18} className="spin"/>;
}
