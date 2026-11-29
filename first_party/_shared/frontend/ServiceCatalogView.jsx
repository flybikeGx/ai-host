import React,{useCallback,useEffect,useMemo,useState} from 'react';
import {BookOpen,CheckCircle2,CircleAlert,LoaderCircle,RefreshCw,Search,Server,Wrench,X} from 'lucide-react';
import {api} from './api.js';
import './service-catalog.css';

const typeText={knowledge:'知识库',mcp:'MCP'};
const sourceText={package:'第一方包',registry:'治理注册',deployment:'托管部署'};
const statusText={active:'已注册',healthy:'健康',up:'健康',down:'未运行',disabled:'已停用',unhealthy:'异常',unknown:'未知',removed:'已删除'};
const whyText={admin:'管理员可见',group:'角色组授权',direct:'个人直授',global:'全局权限',authenticated:'登录可见'};

function classes(...values){return values.filter(Boolean).join(' ');}

function statusClass(status){
  return status==='healthy'||status==='up'||status==='active'?'ok':
    status==='down'||status==='unhealthy'?'bad':status==='disabled'?'muted':'';
}

function ServiceCard({item,checkState,checking,canCall,onCheck,onCall}){
  const tools=item.tools||[];
  const result=checkState||null;
  return <article className="sc-card">
    <header className="sc-card-head">
      <div className="sc-card-title">
        <span className={classes('sc-type',item.type)}>{typeText[item.type]||item.type}</span>
        <h3>{item.title}</h3>
      </div>
      <span className={classes('sc-status',statusClass(item.status))}>{statusText[item.status]||item.status}</span>
    </header>
    {item.description&&<p className="sc-description">{item.description}</p>}
    <div className="sc-meta">
      <span className="sc-source">{sourceText[item.source]||item.source}</span>
      {item.domain_name&&<span className="sc-domain">{item.domain_name}</span>}
      {(item.group_names||[]).map(name=><span className="sc-chip" key={name}>{name}</span>)}
    </div>
    {tools.length>0&&<div className="sc-tools" aria-label="可用工具">
      <Wrench size={12}/>{tools.slice(0,5).map(name=><code key={name}>{name}</code>)}
      {tools.length>5&&<span className="sc-more">+{tools.length-5}</span>}
    </div>}
    <footer className="sc-card-footer">
      <span className="sc-why">{whyText[item.visibility_reason]||item.visibility_reason}</span>
      <div className="sc-actions">
        {item.source==='registry'&&<button className="sc-action" disabled={checking} onClick={()=>onCheck(item)}>
          {checking?<LoaderCircle size={12} className="spin"/>:null}{checking?'检查中':'健康检查'}
        </button>}
        {item.source==='registry'&&canCall&&tools.length>0&&<button className="sc-action primary" onClick={()=>onCall(item)}>试调用</button>}
        {item.href&&<a className="sc-open" href={item.href}>打开<ChevronRightIcon/></a>}
        {!item.href&&item.source!=='registry'&&<span className="sc-readonly">只读</span>}
      </div>
    </footer>
    {result&&<div className={classes('sc-check',result.healthy?'ok':'bad')} role="status">
      {result.healthy?<CheckCircle2 size={12}/>:<CircleAlert size={12}/>}
      <span>{result.healthy?'健康':'异常'}{typeof result.latency_ms==='number'?` · ${Math.round(result.latency_ms)}ms`:''}</span>
      {result.error&&<code>{result.error}</code>}
      {Array.isArray(result.tools)&&result.tools.length>0&&<em>{result.tools.length} 个工具</em>}
    </div>}
  </article>;
}

function ChevronRightIcon(){
  return <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" aria-hidden="true"><path d="m9 18 6-6-6-6"/></svg>;
}

function CallDialog({dialog,onClose,onChange,onSubmit}){
  const {item,tool,args,result,error,busy}=dialog;
  return <div className="sc-modal-overlay" role="presentation" onClick={event=>{if(event.target===event.currentTarget)onClose()}}>
    <section className="sc-modal" role="dialog" aria-modal="true" aria-label={`试调用 ${item.title}`}>
      <header className="sc-modal-head">
        <div><span className="sc-eyebrow">TOOL CALL</span><h3>试调用 · {item.title}</h3><p>通过中央网关调用；权限、分组与审计仍由服务端判定。</p></div>
        <button className="sc-modal-close" aria-label="关闭试调用" onClick={onClose}><X size={16}/></button>
      </header>
      <label className="sc-field">工具
        <select value={tool} onChange={event=>onChange({tool:event.target.value})} aria-label="试调用工具">
          {(item.tools||[]).map(name=><option key={name} value={name}>{name}</option>)}
        </select>
      </label>
      <label className="sc-field">参数 JSON
        <textarea value={args} onChange={event=>onChange({args:event.target.value})} rows={5} spellCheck={false} aria-label="试调用参数"/>
      </label>
      {error&&<div className="sc-error" role="alert">{error}</div>}
      {result&&<pre className="sc-result" aria-label="试调用结果">{JSON.stringify(result,null,2)}</pre>}
      <footer className="sc-modal-actions">
        <button className="sc-action" onClick={onClose}>关闭</button>
        <button className="sc-action primary" disabled={busy} onClick={onSubmit}>{busy?<LoaderCircle size={13} className="spin"/>:'调用'}</button>
      </footer>
    </section>
  </div>;
}

export default function ServiceCatalogView({token,identity,defaultType='all',compact=false,description='',excludeSources=[]}){
  const [data,setData]=useState(null);
  const [error,setError]=useState('');
  const [busy,setBusy]=useState(false);
  const [type,setType]=useState(defaultType);
  const [query,setQuery]=useState('');
  const [group,setGroup]=useState('');
  const [checking,setChecking]=useState('');
  const [checks,setChecks]=useState({});
  const [dialog,setDialog]=useState(null);

  const excluded=excludeSources.join(',');
  const load=useCallback(async()=>{
    setBusy(true);setError('');
    try{
      const query=excluded?'?exclude_sources='+encodeURIComponent(excluded):'';
      setData(await api('v1/services/visible'+query,{token}));
    }catch(e){
      // 功能开关关闭时后端不注册路由：页面安静地隐藏，不阻塞原页面。
      if(e.status===404)setData({enabled:false,services:[],counts:{total:0,knowledge:0,mcp:0}});
      else setError(e.message||'读取服务失败');
    }finally{setBusy(false);}
  },[token,excluded]);
  useEffect(()=>{load();},[load]);

  const services=data?.services||[];
  const groups=useMemo(()=>{
    const seen=new Map();
    for(const item of services)for(const name of item.group_names||[])if(!seen.has(name))seen.set(name,name);
    return [...seen.keys()].sort();
  },[services]);
  const filtered=useMemo(()=>services.filter(item=>{
    if(type!=='all'&&item.type!==type)return false;
    if(group&&!(item.group_names||[]).includes(group))return false;
    const keyword=query.trim().toLowerCase();
    if(!keyword)return true;
    return [item.title,item.description,...(item.tools||[]),...(item.group_names||[])]
      .filter(Boolean).some(value=>String(value).toLowerCase().includes(keyword));
  }),[services,type,group,query]);

  const canCall=!!identity&&(!!identity.platformAdmin||!!identity.can?.('tool.execute'));
  const check=async item=>{
    setChecking(item.id);
    try{
      const result=await api(`v1/registry/services/${item.id}/check`,{token,method:'POST',body:{}});
      setChecks(current=>({...current,[item.id]:result}));
    }catch(e){
      setChecks(current=>({...current,[item.id]:{healthy:false,error:e.message||'健康检查失败'}}));
    }finally{setChecking('');}
  };
  const openCall=item=>setDialog({item,tool:(item.tools||[])[0]||'',args:'{}',result:null,error:'',busy:false});
  const submitCall=async()=>{
    let argumentsValue;
    try{argumentsValue=JSON.parse(dialog.args||'{}');}catch{setDialog(current=>({...current,error:'参数必须是合法 JSON'}));return;}
    if(!argumentsValue||Array.isArray(argumentsValue)||typeof argumentsValue!=='object'){
      setDialog(current=>({...current,error:'参数必须是 JSON 对象'}));return;
    }
    setDialog(current=>({...current,busy:true,error:'',result:null}));
    try{
      const result=await api('v1/gateway/call',{token,method:'POST',body:{
        service_id:dialog.item.id,tool:dialog.tool,arguments:argumentsValue}});
      setDialog(current=>({...current,busy:false,result}));
    }catch(e){
      setDialog(current=>({...current,busy:false,error:e.message||'调用失败'}));
    }
  };

  if(data&&data.enabled===false)return null;
  if(!data)return <div className="sc-loading"><LoaderCircle size={20} className="spin"/>{error||'正在读取服务…'}</div>;

  const counts=data.counts||{};
  return <section className={classes('sc-view',compact&&'compact')}>
    <div className="sc-heading">
      <div>
        <span className="sc-eyebrow">VISIBLE SERVICES</span>
        <h2>服务</h2>
        <p>{description||'按当前账号权限过滤：知识库与 MCP 服务都在这里，只显示你有权访问的项。'}</p>
      </div>
      <button className="sc-refresh" onClick={load} disabled={busy} aria-label="刷新服务">
        <RefreshCw size={14} className={busy?'spin':''}/>刷新
      </button>
    </div>
    <div className="sc-stats">
      <span><strong>{counts.total??services.length}</strong> 个可见服务</span>
      <span className="sc-stat-knowledge"><BookOpen size={13}/>{counts.knowledge??0} 个知识库</span>
      <span className="sc-stat-mcp"><Server size={13}/>{counts.mcp??0} 个 MCP</span>
    </div>
    <div className="sc-toolbar">
      <div className="sc-tabs" role="tablist" aria-label="服务类型">
        {[['all','全部'],['knowledge','知识库'],['mcp','MCP']].map(([key,label])=>
          <button key={key} role="tab" aria-selected={type===key} className={type===key?'active':''} onClick={()=>setType(key)}>{label}</button>)}
      </div>
      <label className="sc-search"><Search size={14}/><input aria-label="搜索服务" placeholder="搜索服务、工具、分组…" value={query} onChange={event=>setQuery(event.target.value)}/></label>
      {groups.length>0&&<select aria-label="按分组筛选" value={group} onChange={event=>setGroup(event.target.value)}>
        <option value="">全部分组</option>{groups.map(name=><option key={name} value={name}>{name}</option>)}
      </select>}
    </div>
    {error&&<div className="sc-error" role="alert">{error}</div>}
    {filtered.length?<div className="sc-grid">{filtered.map(item=><ServiceCard key={item.type+':'+item.id} item={item}
      checkState={checks[item.id]} checking={checking===item.id} canCall={canCall}
      onCheck={check} onCall={openCall}/>)}</div>:
      <div className="sc-empty"><Server size={24}/><h3>当前筛选下没有可见服务</h3><p>换一个类型/分组，或联系管理员授予服务组权限。</p></div>}
    {dialog&&<CallDialog dialog={dialog} onClose={()=>setDialog(null)}
      onChange={patch=>setDialog(current=>({...current,...patch}))} onSubmit={submitCall}/>}
  </section>;
}
