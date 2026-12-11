import React, {useCallback, useEffect, useRef, useState} from 'react';
import {createRoot} from 'react-dom/client';
import Markdown from 'react-markdown';
import remarkGfm from 'remark-gfm';
import {ArrowDown, ArrowUp, Archive, BookOpen, Bot, Cpu, Sparkles, Check, ChevronDown, ChevronRight, Circle, Clock3, Copy, Eye, FolderOpen, Gauge, KeyRound, LoaderCircle, LogOut, Menu, MessageSquare, MoreHorizontal, PanelLeftClose, Pencil, Plus, RefreshCw, Send, Server, ShieldCheck, SlidersHorizontal, Square, Terminal, User, X, Lock, PowerOff} from 'lucide-react';
import './style.css';
import './cron.css';
import './shell.css';
import CronPage from './CronPage';
import DashboardPage from './DashboardPage';
import ServicesPage from './ServicesPage';
import AdminPage from './AdminPage';
import AuthShell from './AuthShell';
import FeedbackButton from './FeedbackButton';
import ModelSettings from './ModelSettings';
import {PermissionNotice, QuestionCard, TodoPanel, TodoSummary, interactCalls, isInteractTool, latestTodos} from './ChatTools';
import {api,copyText,domainHeaders,newClientKey} from '../../first_party/_shared/frontend/api.js';
import {modules, routes as packageRoutes, icons, fallbackIcon} from './packages.js';

// Package routes are declared in mcp.yaml; the server 404s disabled ones, so
// the SPA only needs to map a path to a registered module id.
const routeView=()=>{const path=location.pathname.replace(/\/+$/,'')||'/';if(path==='/chat')return 'chat';if(path==='/cron')return 'cron';if(path==='/services')return 'services';if(path==='/admin')return 'admin';if(path==='/'||path==='/dashboard')return 'dashboard';if(packageRoutes[path])return packageRoutes[path];return path.replace(/^\/+/,'')};
const busy = status => ['queued','running'].includes(status);
const statusText = {queued:'排队中',running:'正在回复',succeeded:'已完成',failed:'执行失败',cancelled:'已停止',timed_out:'已超时',interrupted:'已中断',idle:'就绪'};
const initials = name => name==='Admin Agent'?'A':(name||'Agent').slice(0,1).toUpperCase();
const time = value => new Date(value*1000).toLocaleTimeString('zh-CN',{hour:'2-digit',minute:'2-digit'});
const phaseText = phase => ({turn_start:'准备回复',step_start:'正在处理',step_end:'继续处理',turn_end:'正在收尾'}[phase]||'正在处理');
const pendingMessage = id => {try{const value=JSON.parse(sessionStorage.getItem('agent-pending:'+id)||'null');return value&&typeof value.text==='string'&&typeof value.key==='string'?{id,text:value.text,key:value.key}:null;}catch{return null;}};
const visitorId=()=>{try{let id=localStorage.getItem('agent-base-visitor');if(!id){id=newClientKey();localStorage.setItem('agent-base-visitor',id);}return id;}catch{return '';}};

function applyEvent(current,event){
  if(!current||event.conversation_id!==current.conversation.id||event.seq<=current.cursor)return current;
  let turns=current.turns;
  const data=event.data;
  if(event.type==='turn.queued'&&!turns.some(t=>t.id===event.turn_id))turns=[...turns,data];
  turns=turns.map(t=>{
    if(t.id!==event.turn_id)return t;
    if(event.type==='text.delta')return {...t,assistant_text:t.assistant_text+data.text};
    if(event.type==='turn.started')return {...t,status:'running'};
    if(event.type==='turn.stopping')return {...t,stopping:true};
    if(event.type==='turn.finished')return {...t,...data,stopping:false};
    return t;
  });
  return {...current,turns,cursor:event.seq,events:[...current.events,event],conversation:event.type==='session.opened'?{...current.conversation,native_id:data.session_id}:current.conversation};
}

function ToolTrace({events,turn}){
  const calls=new Map();
  for(const event of events){if(event.type==='tool.call'&&!isInteractTool(event.data.tool))calls.set(event.data.call_id,{...event.data});if(event.type==='tool.result'&&calls.has(event.data.call_id))Object.assign(calls.get(event.data.call_id),event.data);}
  if(!calls.size)return null;
  const entries=[...calls.values()];
  const running=entries.some(c=>!c.status)&&busy(turn.status);
  return <details className="tool-group"><summary><span className="trace-icon">{running?<LoaderCircle className="spin" size={14}/>:<Terminal size={14}/>}</span><span>{running?'正在使用工具':`${entries.length} 次工具调用`}</span><ChevronDown className="disclosure" size={14}/></summary><div className="tool-list">{entries.map((call,i)=>{
    const failed=call.status&&call.status!=='completed';
    const label=call.status?(failed?'失败':'完成'):(busy(turn.status)?'执行中':'未完成');
    return <details className="tool" key={call.call_id||i}><summary><span className={'tool-dot '+(failed?'failed':call.status?'done':'')} /><code>{call.tool.replace(/^mcp__repo_[a-f0-9]+__/,'').replace(/^mcp__admin__/,'admin · ')}</code><span className={'tool-label '+(failed?'failed':'')}>{label}</span><ChevronRight size={13}/></summary><div className="tool-body"><span>参数</span><pre>{call.input||'{}'}</pre>{call.result!==undefined&&<><span>返回</span><pre>{call.result}</pre></>}</div></details>})}</div></details>;
}

function App({session,onLogout,identity,notice,clearNotice,token,connect,autoConnect}){
  // §11: every button is gated by the selected domain's permissions from /me.
  // The server re-checks each request; nothing is inferred locally.
  const can=identity.can,canManage=identity.canManage,platformAdmin=identity.platformAdmin,domains=identity.domains||[],domainId=identity.domainId;
  const canAdmin=platformAdmin||can('user.manage')||can('role.manage')||can('service.manage')||can('audit.read');
  const [targets,setTargets]=useState([]),[defaults,setDefaults]=useState({model:'',effort:'high'}),[chats,setChats]=useState([]);
  const [selected,setSelected]=useState(()=>location.pathname==='/chat'?location.hash.slice(1)||null:null),[targetId,setTargetId]=useState(null);
  const [view,setView]=useState(routeView),[agentFilter,setAgentFilter]=useState('all'),[connectionRevision,setConnectionRevision]=useState(0);
  const [packageNav,setPackageNav]=useState([]),[staticNav,setStaticNav]=useState([]);
  const [snapshot,setSnapshot]=useState(null),[loading,setLoading]=useState(false),[sending,setSending]=useState(false),[error,setError]=useState('');
  const [showToken,setShowToken]=useState(false),[tokenDraft,setTokenDraft]=useState(''),[showModels,setShowModels]=useState(false);
  const [showSettings,setShowSettings]=useState(false),[mobileNav,setMobileNav]=useState(false),[archived,setArchived]=useState(false),[search,setSearch]=useState('');
  const [agentsCollapsed,setAgentsCollapsed]=useState(()=>localStorage.getItem('ab.agentsCollapsed')==='1');
  const toggleAgents=()=>setAgentsCollapsed(old=>{const next=!old;localStorage.setItem('ab.agentsCollapsed',next?'1':'0');return next;});
  const [draft,setDraft]=useState(''),[model,setModel]=useState(''),[effort,setEffort]=useState('high'),[connected,setConnected]=useState(false),[copied,setCopied]=useState(null),[manualCopy,setManualCopy]=useState(null),[editing,setEditing]=useState(false),[titleDraft,setTitleDraft]=useState('');
  const [nearBottom,setNearBottom]=useState(true),[permissionNotice,setPermissionNotice]=useState(null);
  const [scopeAll,setScopeAll]=useState(false),[cooldownUntil,setCooldownUntil]=useState(0),[clock,setClock]=useState(()=>Date.now());
  const agentList=useRef(null);
  const viewport=useRef(null),textarea=useRef(null),cursor=useRef(0),activeId=useRef(selected),autoScroll=useRef(true),pending=useRef(null),latestToken=useRef(token),identityRef=useRef(identity),sessionRef=useRef(session);
  latestToken.current=token;activeId.current=selected;identityRef.current=identity;sessionRef.current=session;
  const visited=useRef(false);
  useEffect(()=>{if(!token||visited.current)return;visited.current=true;try{if(sessionStorage.getItem('agent-base-visit'))return;sessionStorage.setItem('agent-base-visit','1');api('activity/visit',{token,method:'POST',body:{path:location.pathname,visitor_id:visitorId()}}).catch(()=>{});}catch{}},[token]);
  const canAgentRead=can('agent.read'),canAgentRun=can('agent.run'),canRead=can('task.read'),canCancel=can('agent.cancel'),canFile=can('file.read');
  const serviceAccess=(identity.domains||[]).some(domain=>(domain.permissions||[]).includes('service.read'));
  const canServices=canManage||(!!identity.unifiedServices&&serviceAccess);
  const packageAllowed=item=>!(item.requires||[]).length||item.requires.every(permission=>can(permission));
  const visiblePackageNav=packageNav.filter(packageAllowed),visibleStaticNav=staticNav.filter(packageAllowed);
  const readOnlyView=scopeAll;  // §5.3: scope=all is a read-only bypass
  // The builtin Default Agent is the members' chat entry: the server accepts
  // agent.read for its conversations, so the composer follows the target.
  const target=targets.find(t=>t.id===(snapshot?.conversation.target||targetId))||{id:targetId,name:targetId==='admin'?'Admin Agent':targetId==='default'?'Default Agent':'Agent',kind:targetId==='admin'?'admin':targetId==='default'?'default':'repo',skills:[],mcp:[]};
  const defaultChat=(snapshot?.conversation.target||targetId)==='default';
  const canWrite=(can('task.write')||(defaultChat&&canAgentRead))&&!readOnlyView&&target.can_chat!==false;
  const canStop=canCancel||(defaultChat&&canAgentRead);
  const canStartChats=canAgentRun||targets.some(t=>t.kind==='default'||t.can_chat);
  const usesPersonalModel=!!defaults.user_endpoint&&!readOnlyView;
  const coolingDown=cooldownUntil>clock;
  const turns=snapshot?.turns||[],activeTurn=turns.find(t=>busy(t.status));
  const isArchived=!!snapshot?.conversation.archived;
  const title=snapshot?.conversation.title||(targetId?'新的对话':'选择 Agent');
  const scopeQuery=readOnlyView?'&scope=all':'';
  useEffect(()=>{if(cooldownUntil<=Date.now())return;const timer=setInterval(()=>setClock(Date.now()),500);const stop=setTimeout(()=>{clearInterval(timer);setClock(Date.now())},Math.max(0,cooldownUntil-Date.now())+50);return()=>{clearInterval(timer);clearTimeout(stop)}},[cooldownUntil]);
  const startCooldown=ms=>{setCooldownUntil(Date.now()+ms);setClock(Date.now());};

  // Enabled package manifests are the only source of sidebar entries and page modules.
  useEffect(()=>{api('mcp/packages').then(data=>{setPackageNav(data.navigation||[]);setStaticNav(data.static_navigation||[]);}).catch(()=>{});},[]);
  const reload=useCallback(async()=>{
    const catalogRequest=canAgentRead?api('chat/targets',{token}):Promise.resolve({targets:[],defaults:{model:'',effort:'high'}});
    const listRequest=canRead?api('conversations?archived='+archived+scopeQuery,{token}):Promise.resolve([]);
    const [catalog,list]=await Promise.all([catalogRequest,listRequest]);
    setTargets((catalog.targets||[]).filter(item=>platformAdmin||item.kind!=='admin'));
    setDefaults(catalog.defaults);setChats(list);setModel(old=>old||catalog.defaults.model);
  },[token,archived,canAgentRead,canRead,platformAdmin,readOnlyView,domainId]);
  // §6.4: each status gets its frozen frontend action. A 401 is owned by the
  // shell (clear local session, return to login, no retry); the others are
  // shown in place, and permission/domain rejections re-read /me so a stale
  // build of the UI cannot keep offering an entry the server denies.
  const reportError=useCallback(e=>{
    if(!e||e.name==='AbortError')return;
    const code=e.code||'',message=e.message||'';
    if(e.status!==403)setPermissionNotice(null);
    if(e.status===401){
      // A local workspace without accounts keeps its manual token entry; with
      // accounts present the shell owns the redirect to login.
      if(!sessionRef.current?.authenticated&&!sessionRef.current?.login_required)setShowToken(true);
      setError('登录已过期，请重新登录。');
      return;
    }
    if(e.status===403){
      if(code==='domain_forbidden'||code==='domain_required'){setError(message||'当前域不可用');return;}
      // A permission rejection gets its own notice so it never reads as a page fault.
      setPermissionNotice({title:'无权限：不能执行此操作',reason:message||'当前角色没有执行此操作的权限。',permission:(message.match(/缺少权限：([\w.]+)/)||[])[1]});
      identityRef.current.refresh?.();
      return;
    }
    if(e.status===404){
      if(code==='agent_not_found'||code==='artifact_not_found'){setError(message||'目标不可用');reload().catch(()=>{});return;}
      setChats(list=>list.filter(chat=>chat.id!==activeId.current));
      setSelected(null);setSnapshot(null);setTargetId(null);
      if(location.pathname==='/chat'&&location.hash)history.replaceState(null,'','/chat');
      setError((message||'对话不存在')+'，已从列表移除');
      return;
    }
    if(e.status===409){setError((message||'当前轮次正在进行中')+'；请等待本轮结束后再发送');return;}
    if(e.status===429){startCooldown(5000);setError('已达到个人上限：'+(message||'请稍后重试'));return;}
    if(e.status===422){setError('请求格式不正确');return;}
    if(e.status===400){setError(message||'请求参数不正确');return;}
    setError(message||'连接失败，请重试');
  },[reload]);
  useEffect(()=>{reload().catch(reportError);const timer=setInterval(()=>reload().catch(reportError),15000);return()=>clearInterval(timer)},[reload,reportError]);
  useEffect(()=>{const change=()=>{setView(routeView());if(location.pathname==='/chat')setSelected(location.hash.slice(1)||null);};addEventListener('hashchange',change);addEventListener('popstate',change);return()=>{removeEventListener('hashchange',change);removeEventListener('popstate',change)}},[]);

  useEffect(()=>{
    const control=new AbortController();let cancelled=false;cursor.current=0;setSnapshot(null);setLoading(!!selected);setConnected(false);autoScroll.current=true;
    if(!selected){pending.current=null;setDraft(sessionStorage.getItem('agent-draft:new:'+targetId)||'');return()=>control.abort();}
    const retry=pendingMessage(selected);pending.current=retry;
    const savedDraft=sessionStorage.getItem('agent-draft:'+selected);setDraft(savedDraft??retry?.text??'');
    const sleep=ms=>new Promise(resolve=>{const timer=setTimeout(resolve,ms);control.signal.addEventListener('abort',()=>{clearTimeout(timer);resolve()},{once:true});});
    async function follow(){
      try{
        const initial=await api('conversations/'+selected+(readOnlyView?'?scope=all':''),{token,signal:control.signal});
        if(cancelled)return;
        cursor.current=initial.cursor;setSnapshot(initial);setTargetId(initial.conversation.target);setModel(initial.conversation.spec.runtime.model);setEffort(initial.conversation.spec.runtime.effort||'high');setLoading(false);
      }catch(e){if(!cancelled){setLoading(false);reportError(e)}return;}
      let backoff=1000;
      while(!cancelled){
        try{
          const response=await fetch(`/api/conversations/${selected}/events?after=${cursor.current}${readOnlyView?'&scope=all':''}`,{headers:domainHeaders(token?{Authorization:'Bearer '+token}:{}),signal:control.signal});
          if(!response.ok){
            let payload;try{payload=await response.json()}catch{payload=undefined}
            const failure=new Error(payload?.detail||(response.status===401?'登录已过期':'事件连接失败'));
            failure.status=response.status;failure.code=payload?.code||'';throw failure;
          }
          setConnected(true);backoff=1000;
          const reader=response.body.getReader(),decoder=new TextDecoder();let buffer='';
          while(!cancelled){const {value,done}=await reader.read();if(done)break;buffer+=decoder.decode(value,{stream:true});let boundary;
            while((boundary=buffer.indexOf('\n\n'))>=0){const frame=buffer.slice(0,boundary);buffer=buffer.slice(boundary+2);const line=frame.split('\n').find(l=>l.startsWith('data: '));if(!line)continue;
              const event=JSON.parse(line.slice(6));if(event.seq<=cursor.current)continue;cursor.current=event.seq;
              setSnapshot(current=>applyEvent(current,event));
              if(event.type==='turn.finished'){
                reload().catch(reportError);
                if(canFile)api('conversations/'+selected+'/files'+(readOnlyView?'?scope=all':''),{token,signal:control.signal}).then(files=>setSnapshot(s=>s?.conversation.id===selected?{...s,files}:s)).catch(()=>{});
              }
            }
          }
        }catch(e){
          if(cancelled)return;
          // §6.4: auth/permission/ownership/quota failures are terminal for
          // this stream; only transport failures reconnect with backoff.
          if([401,403,404,429].includes(e.status)){reportError(e);return;}
        }
        if(cancelled)return;setConnected(false);await sleep(backoff);backoff=Math.min(backoff*2,10000);
      }
    }
    follow();return()=>{cancelled=true;control.abort();};
  },[selected,token,reportError,readOnlyView,canFile,domainId]);

  useEffect(()=>{const element=textarea.current;if(element){element.style.height='auto';element.style.height=Math.min(element.scrollHeight,190)+'px';}},[draft]);
  useEffect(()=>{if(autoScroll.current&&viewport.current)viewport.current.scrollTop=viewport.current.scrollHeight;},[snapshot,loading]);
  const choose=(id,target)=>{if(!canRead)return;if(!dispatchEvent(new Event('app:navigate',{cancelable:true})))return;if(target)setTargetId(target);setView('chat');setSelected(id);setError('');setPermissionNotice(null);setMobileNav(false);setShowSettings(false);history.replaceState(null,'','/chat'+(id?'#'+id:''));};
  const navigate=(page,route)=>{if(!dispatchEvent(new Event('app:navigate',{cancelable:true})))return;setView(page);setMobileNav(false);const dest=route||(page==='chat'?'/chat'+(selected?'#'+selected:''):'/'+page);history.pushState(null,'',dest);};
  const explainLocked=agent=>{if(agent.available===false){setPermissionNotice({kind:'unavailable',title:`${agent.name} 已停用`,reason:'该 Agent 的资源服务已停用，暂时不能发起对话。请联系管理员在管理页面启动资源。'});return true;}if(agent.can_chat===false||(agent.can_chat===undefined&&!canAgentRun&&agent.kind!=='default')){setPermissionNotice({title:`无法与 ${agent.name} 对话`,reason:agent.access_reason||'你可以看到这个 Agent，但没有发起对话的权限。',permission:agent.missing_permission||'agent.run'});return true;}return false;};
  const startChat=agent=>{if(explainLocked(agent)){setView('chat');setMobileNav(false);return;}setPermissionNotice(null);choose(null,agent.id);setSnapshot(null);setDraft(sessionStorage.getItem('agent-draft:new:'+agent.id)||'');setModel(defaults.model);setEffort(defaults.effort||'high');setError('');setTimeout(()=>textarea.current?.focus(),0);};
  const openAgents=()=>{setAgentsCollapsed(false);if(!canAgentRun)return;if(innerWidth<=720)setMobileNav(true);else agentList.current?.querySelector('button')?.focus();};
  useEffect(()=>{const shortcut=e=>{if((e.metaKey||e.ctrlKey)&&e.key.toLowerCase()==='k'){e.preventDefault();openAgents();}};addEventListener('keydown',shortcut);return()=>removeEventListener('keydown',shortcut);},[]);
  // §7.1/§7.2: the selector only sets the request header. The old domain's
  // conversations are dropped locally and re-read under the new selector.
  const switchDomain=id=>{if(id===domainId)return;identity.setDomain(id);setSelected(null);setSnapshot(null);setTargetId(null);setAgentFilter('all');setShowSettings(false);setError('');history.replaceState(null,'','/chat');};
  const toggleScopeAll=()=>{if(!platformAdmin)return;setScopeAll(!scopeAll);setSelected(null);setSnapshot(null);setTargetId(null);setShowSettings(false);setError('');history.replaceState(null,'','/chat');};
  const editDraft=value=>{if(!canWrite)return;setDraft(value);sessionStorage.setItem('agent-draft:'+(selected||'new:'+targetId),value);};
  const send=async(value=draft)=>{
    if(!canWrite||coolingDown||!targetId||!value.trim()||sending||activeTurn||isArchived)return false;setError('');setSending(true);autoScroll.current=true;
    let id=selected;
    try{
      if(!id){const chat=await api('conversations',{token,method:'POST',body:{target:targetId,model:model||defaults.model,effort}});id=chat.id;choose(id,chat.target);}
      const previous=pending.current?.id===id?pending.current:pendingMessage(id);
      const key=previous&&previous.text===value?previous.key:newClientKey();pending.current={id,text:value,key};
      sessionStorage.setItem('agent-pending:'+id,JSON.stringify(pending.current));
      const turn=await api(`conversations/${id}/messages`,{token,method:'POST',body:{text:value,client_key:key}});
      setSnapshot(current=>current&&current.conversation.id===id&&!current.turns.some(t=>t.id===turn.id)?{...current,turns:[...current.turns,turn]}:current);
      setDraft('');sessionStorage.removeItem('agent-draft:'+id);sessionStorage.removeItem('agent-draft:new:'+targetId);sessionStorage.removeItem('agent-pending:'+id);pending.current=null;reload().catch(reportError);return true;
    }catch(e){
      // §6.4: 409 keeps the draft so the same message can be retried after the
      // active turn ends; every other failure keeps it too (nothing is cleared
      // until the send succeeds).
      reportError(e);return false;
    }finally{setSending(false);}
  };
  const stop=async()=>{if(!canStop||readOnlyView)return;try{await api(`conversations/${selected}/stop`,{token,method:'POST',body:{}})}catch(e){reportError(e)}};
  const rename=async()=>{if(!canWrite)return;setEditing(false);if(!titleDraft.trim()||titleDraft===title)return;try{const c=await api('conversations/'+selected,{token,method:'PATCH',body:{title:titleDraft}});setSnapshot(s=>({...s,conversation:c}));await reload()}catch(e){reportError(e)}};
  const archive=async()=>{if(!canWrite)return;try{await api('conversations/'+selected,{token,method:'PATCH',body:{archived:!isArchived}});choose(null);setTargetId(null);setSnapshot(null);await reload()}catch(e){reportError(e)}};
  const copy=async(text,id)=>{if(await copyText(text)){setCopied(id);setTimeout(()=>setCopied(null),1800)}else{setCopied(null);setManualCopy({id,text})}};
  // The hybrid local-bootstrap token is validated by AuthShell re-reading /me
  // with it and stays in memory (§11): nothing is written to browser storage.
  const submitToken=async event=>{
    event.preventDefault();setError('');
    try{await connect(tokenDraft);setShowToken(false);}
    catch(e){setError(e.status===401?'Token 无效或已过期':e.message||'连接失败，请重试');}
  };
  useEffect(()=>{if(autoConnect)setShowToken(true);},[autoConnect]);
  const download=async path=>{
    if(!canFile||!selected)return;
    try{
      const response=await fetch(`/api/conversations/${selected}/download?path=${encodeURIComponent(path)}${readOnlyView?'&scope=all':''}`,{headers:domainHeaders(token?{Authorization:'Bearer '+token}:{})});
      if(!response.ok){let payload;try{payload=await response.json()}catch{payload=undefined}const failure=new Error(payload?.detail||'文件不可用，请检查会话产物');failure.status=response.status;failure.code=payload?.code||'';throw failure;}
      const url=URL.createObjectURL(await response.blob());const anchor=document.createElement('a');anchor.href=url;anchor.download=path.split('/').pop();anchor.click();setTimeout(()=>URL.revokeObjectURL(url),1000);
    }catch(e){reportError(e)}
  };
  const starters=target.kind==='default'?['你能帮我做什么？','在知识库里查一下我们团队的相关资料。','看看文件中转站里有哪些文件。']:target.kind==='admin'?['现在安装了哪些 Agent？它们能做什么？','检查所有已安装 Agent 的 MCP 服务状态。','我想安装一个新的 Git 仓库，从哪里开始？']:['介绍你的职责、技能和可用工具。','使用你的 skill 和 MCP，运行一次示例任务。','你生成的报告会保存在哪里？'];
  const agentName=id=>targets.find(t=>t.id===id)?.name||chats.find(c=>c.target===id)?.spec?.agent_name||'Agent';
  const historyTargets=[...new Set([...targets.map(t=>t.id),...chats.map(c=>c.target)])];
  const filtered=chats.filter(c=>(agentFilter==='all'||c.target===agentFilter)&&(!search||(c.title+' '+agentName(c.target)).toLowerCase().includes(search.toLowerCase())));

  const pageNav=<nav className="page-nav" aria-label="页面导航">{canManage&&<button className={view==='dashboard'?'active':''} onClick={()=>navigate('dashboard')}><Gauge size={15}/>仪表盘</button>}{canServices&&<button className={view==='services'?'active':''} onClick={()=>navigate('services')}><Server size={15}/>共享服务</button>}{visiblePackageNav.map(item=>{const Icon=icons[item.icon]||fallbackIcon;return <button key={item.id} className={view===item.id?'active':''} onClick={()=>navigate(item.id,item.route)}><Icon size={15}/>{item.label}</button>})}{visibleStaticNav.map(item=>{const Icon=icons[item.icon]||fallbackIcon;return <a key={item.id} className="page-nav-link" href={item.route}><Icon size={15}/>{item.label}</a>})}{canAgentRead&&<button className={view==='chat'?'active':''} onClick={()=>navigate('chat')}><MessageSquare size={15}/>对话</button>}{canManage&&<button className={view==='cron'?'active':''} onClick={()=>navigate('cron')}><Clock3 size={15}/>定时任务</button>}{canAdmin&&<button className={view==='admin'?'active':''} onClick={()=>navigate('admin')}><ShieldCheck size={15}/>权限治理</button>}</nav>;
  const accountBar=<div className="titlebar-account">{session?.authenticated?<div className="session-account"><User size={14}/><span>{session.user.display_name||session.user.username}</span><button aria-label="退出登录" title="退出登录" onClick={onLogout}><LogOut size={14}/></button></div>:<div className="session-account"><User size={14}/><a href={'/login?next='+encodeURIComponent(location.pathname+location.hash)}>账号登录</a></div>}{!session?.login_required&&<button onClick={()=>setShowToken(true)}><KeyRound size={15}/><span>本机引导</span><span className="local-badge">LOCAL</span></button>}{session?.authenticated&&canStartChats&&<button onClick={()=>setShowModels(true)}><Cpu size={15}/><span>模型设置</span>{defaults.user_endpoint&&<span className="local-badge">个人</span>}</button>}<FeedbackButton token={token}/></div>;
  return <div className="app-shell has-titlebar">
    <header className="app-titlebar">
      <div className="brand titlebar-brand"><button className="brand-home" aria-label="返回主页" onClick={()=>navigate(canManage?'dashboard':canAgentRead?'chat':canServices?'services':'knowledge')}><div className="brand-mark"><span/></div><div>Agent Base<small>YOUR LOCAL AGENT WORKSPACE</small></div></button></div>
      {pageNav}
      {accountBar}
    </header>
    <div className="app-body">
    {mobileNav&&<div className="nav-overlay" onClick={()=>setMobileNav(false)}/>}
    {(view==='chat'||mobileNav)&&<aside className={'sidebar '+(view==='chat'?'chat-sidebar ':'')+(agentsCollapsed?'agents-collapsed ':'')+(mobileNav?'mobile-open':'')}>
      <div className="chat-sidebar-head mobile-only"><button className="icon-button mobile-only" aria-label="关闭侧栏" onClick={()=>setMobileNav(false)}><X size={18}/></button></div>
      {view==='chat'&&<>
      {canStartChats&&<><div className="section-label"><button className="agents-toggle" aria-label={agentsCollapsed?'展开 Agent 列表':'收起 Agent 列表'} aria-expanded={!agentsCollapsed} onClick={toggleAgents}>{agentsCollapsed?<ChevronRight size={12}/>:<ChevronDown size={12}/>}</button>AGENTS <span>{targets.length}</span><button aria-label="刷新 Agent 列表" onClick={()=>reload().catch(reportError)}><RefreshCw size={12}/></button></div>
      <p className="agent-create-hint">选择 Agent，发起新对话</p>
      <nav ref={agentList} className="agent-list" aria-label="Agent 列表">{targets.map(agent=>{const unavailable=agent.available===false,locked=!unavailable&&(agent.can_chat===false||(agent.can_chat===undefined&&!canAgentRun&&agent.kind!=='default'));const hint=unavailable?'服务已停用，暂不能发起对话':locked?(agent.access_reason||'没有发起对话的权限'):`与 ${agent.name} 新建对话`;return <button key={agent.id} aria-label={unavailable||locked?`${agent.name}：${hint}`:hint} title={hint} className={'agent-item '+(targetId===agent.id&&view==='chat'?'selected ':'')+(unavailable?'unavailable':locked?'locked':'')} onClick={()=>startChat(agent)}><span className={'agent-avatar '+(agent.kind==='admin'?'admin':'')}>{agent.kind==='admin'?<ShieldCheck size={17}/>:agent.kind==='default'?<Sparkles size={17}/>:<Bot size={17}/>}{(locked||unavailable)&&<span className="agent-lock">{unavailable?<PowerOff size={9}/>:<Lock size={9}/>}</span>}</span><span className="agent-item-text">{agent.name}<small>{unavailable?'服务已停用':locked?'仅可查看 · 无对话权限':agent.kind==='admin'?'管理与调度':agent.kind==='default'?'知识库 · 文件中转站':'仓库 Agent'}</small></span>{unavailable?<span className="agent-badge">已停用</span>:locked?<span className="agent-badge">无权限</span>:<Plus className="agent-create-plus" size={14}/>}</button>})}</nav></>}
      {canRead&&<><div className="history-heading"><span className="section-label">{archived?'已归档':'最近对话'}</span><span className="history-heading-actions">{platformAdmin&&<button className={'icon-button '+(scopeAll?'active':'')} aria-label={scopeAll?'退出全部对话（只读）':'查看全部对话（只读）'} title="平台管理员只读查看全部对话" aria-pressed={scopeAll} onClick={toggleScopeAll}><Eye size={14}/></button>}<button className={'icon-button '+(archived?'active':'')} aria-label={archived?'查看最近对话':'查看归档对话'} onClick={()=>setArchived(!archived)}><Archive size={14}/></button></span></div>
      <input className="search" aria-label="搜索对话" placeholder="搜索对话…" value={search} onChange={e=>setSearch(e.target.value)}/>
      <select className="history-filter" aria-label="按 Agent 筛选对话" value={agentFilter} onChange={e=>setAgentFilter(e.target.value)}><option value="all">所有 Agent</option>{historyTargets.map(id=><option key={id} value={id}>{agentName(id)}</option>)}</select>
      <nav className="history-list" aria-label="对话历史">{filtered.map(chat=><button key={chat.id} className={'history-item '+(selected===chat.id?'selected':'')} onClick={()=>choose(chat.id,chat.target)}><MessageSquare size={14}/><span>{chat.title}<small>{agentName(chat.target)}</small></span>{busy(chat.status)&&<span className="presence busy"/>}</button>)}{!filtered.length&&<p className="empty-history">{search?'没有找到相关对话':'你的对话会保存在这里'}</p>}</nav></>}
      </>}
      <div className="drawer-only">{pageNav}{accountBar}</div>
    </aside>}
    {modules[view]?React.createElement(modules[view],{token,identity,onOpenNav:()=>setMobileNav(true)}):view==='services'?<ServicesPage token={token} identity={identity} onError={reportError} onOpenNav={()=>setMobileNav(true)}/>:view==='dashboard'?<DashboardPage token={token} onError={reportError} onOpenNav={()=>setMobileNav(true)} onOpenChat={id=>choose(id)} onOpenSchedules={()=>navigate('cron')}/>:view==='cron'?<CronPage token={token} onError={reportError} onOpenNav={()=>setMobileNav(true)}/>:view==='admin'?<AdminPage identity={identity} onOpenNav={()=>setMobileNav(true)}/>:<main className="main-panel">
      {notice&&<div className="notice-banner" role="status"><span>{notice}</span><button className="icon-button" aria-label="关闭提示" onClick={clearNotice}><X size={13}/></button></div>}
      <PermissionNotice notice={permissionNotice} onClose={()=>setPermissionNotice(null)}/>
      {error&&<div className="error-banner page-level" role="alert"><span>{error}</span><button className="icon-button" aria-label="关闭提示" onClick={()=>setError('')}><X size={14}/></button></div>}
      <header className="topbar"><button className="icon-button mobile-only" aria-label="打开侧栏" onClick={()=>setMobileNav(true)}><Menu size={20}/></button><div className="conversation-heading"><div className="breadcrumb">{target.name}<ChevronRight size={12}/><span>对话</span></div><div className="title-row">{editing?<input className="title-input" value={titleDraft} autoFocus onChange={e=>setTitleDraft(e.target.value)} onBlur={rename} onKeyDown={e=>{if(e.key==='Enter')e.currentTarget.blur();if(e.key==='Escape')setEditing(false)}}/>:<h1>{title}</h1>}{selected&&canWrite&&!editing&&<button className="icon-button" aria-label="重命名对话" onClick={()=>{setTitleDraft(title);setEditing(true)}}><Pencil size={13}/></button>}</div></div><div className="topbar-actions">{domains.length>1&&<label className="domain-picker"><span>域</span><select aria-label="切换域" value={domainId} onChange={e=>switchDomain(e.target.value)}>{domains.map(domain=><option key={domain.id} value={domain.id}>{domain.name||domain.code}</option>)}</select></label>}{scopeAll&&<span className="readonly-badge">全部对话（只读）</span>}{selected&&<span className={'connection '+(connected?'connected':'')}><span/>{connected?'已连接':'正在重连'}</span>}<button className={'icon-button '+(showSettings?'active':'')} aria-label="对话信息" onClick={()=>setShowSettings(!showSettings)}><SlidersHorizontal size={17}/></button>{selected&&canWrite&&<button className="icon-button" aria-label={isArchived?'恢复对话':'归档对话'} onClick={archive} disabled={!!activeTurn}><Archive size={17}/></button>}</div></header>
      {showSettings&&<section className="info-panel"><div><strong>当前 Agent</strong><span>{target.name}</span></div><div><strong>命名空间</strong><code>{target.namespace||target.id||'admin'}</code></div><div><strong>Skills</strong><span>{target.skills?.join(' · ')||'无额外技能'}</span></div><div><strong>MCP</strong><span>{target.mcp?.join(' · ')||'无额外服务'}</span></div>{snapshot?.conversation.native_id&&<div><strong>CLI Session</strong><code>{snapshot.conversation.native_id}</code></div>}{canFile&&!!snapshot?.files?.length&&<div className="artifact-files"><strong>会话产物</strong>{snapshot.files.map(file=><button key={file.path} onClick={()=>download(file.path)}><ArrowDown size={12}/>{file.path}<small>{file.size} B</small></button>)}</div>}<p>每个对话保留独立上下文；仓库 Agent 复用已安装的技能和常驻 MCP。对话结束不会停止服务。</p></section>}
      <div className="transcript" ref={viewport} onScroll={e=>{const node=e.currentTarget;const close=node.scrollHeight-node.scrollTop-node.clientHeight<120;autoScroll.current=close;setNearBottom(close)}}>
        {loading?<div className="loading-state"><LoaderCircle size={22} className="spin"/>正在加载对话</div>:!targetId&&!selected?<section className="welcome agent-picker"><div className="welcome-avatar"><Bot size={29}/></div><span className="eyebrow">YOUR AGENTS, ONE WORKSPACE</span><h2>{canStartChats?'选择一个 Agent，开始新对话':'暂无可发起的新对话'}</h2><p>{canStartChats?'从左侧 AGENTS 列表发起对话，或从最近对话中继续。':'当前角色可以查看已有对话，但没有发起新对话的权限。'}<br/>每个对话保留独立的上下文。</p>{canStartChats?<button className="cron-secondary" onClick={openAgents}>打开 Agent 列表</button>:null}</section>:!turns.length?<section className="welcome"><div className={'welcome-avatar '+(target.kind==='admin'?'admin':'')}>{target.kind==='admin'?<ShieldCheck size={29}/>:<Bot size={29}/>}</div><span className="eyebrow">MEET YOUR AGENT</span><h2>和 {target.name} 开始对话</h2><p>{target.kind==='admin'?'告诉它你想安装、运行或管理哪个仓库。':target.kind==='default'?'向它提问，它会查询团队知识库，并通过文件中转站读取或交付文件。':'讨论任务、调用技能，或让它使用自己的 MCP 完成工作。'}<br/>对话会持续保存，随时回来继续。</p>{canWrite&&<div className="starter-list">{starters.map((text,index)=><button key={text} onClick={()=>editDraft(text)}><span>{String(index+1).padStart(2,'0')}</span>{text}<ChevronRight size={15}/></button>)}</div>}<div className="welcome-foot"><span className="presence"/>运行于你的本地 Agent 基座</div></section>:<div className="message-list">{turns.map(turn=>{
          const events=snapshot.events.filter(e=>e.turn_id===turn.id);const progress=[...events].reverse().find(e=>e.type==='progress');
          return <React.Fragment key={turn.id}><article className="message user-message"><div className="message-avatar user"><User size={16}/></div><div className="message-content"><div className="message-meta">你<span>{time(turn.created)}</span></div><div className="user-bubble">{turn.user_text}</div></div></article><article className="message assistant-message"><div className={'message-avatar '+(target.kind==='admin'?'admin':'')}><Bot size={17}/></div><div className="message-content"><div className="message-meta">{target.name}<span>{statusText[turn.status]}</span></div><ToolTrace events={events} turn={turn}/>{interactCalls(events).map(call=>call.name==='ask_user'?<QuestionCard key={call.call_id||call.seq} call={call} answered={turns[turns.length-1].id!==turn.id} active={turns[turns.length-1].id===turn.id&&!busy(turn.status)&&canWrite&&!isArchived&&!coolingDown} onSubmit={send}/>:call.name==='todo_write'&&call.args?.todos?<TodoSummary key={call.call_id||call.seq} call={call}/>:null)}{turn.assistant_text?<div className={'markdown '+(busy(turn.status)?'streaming':'')}><Markdown remarkPlugins={[remarkGfm]} skipHtml components={{img:props=><span>{props.alt||'图片'}</span>,a:props=>{const artifact=props.href?.replace(/^\.\//,'').startsWith('artifacts/');if(artifact&&!canFile)return <span>{props.children}</span>;return <a {...props} target="_blank" rel="noopener noreferrer" onClick={e=>{const path=props.href?.replace(/^\.\//,'');if(path?.startsWith('artifacts/')){e.preventDefault();download(path);}}}/>;}}}>{turn.assistant_text}</Markdown></div>:busy(turn.status)?<div className="thinking-indicator"><span/><span/><span/><small>{turn.stopping?'正在停止':turn.status==='queued'?'等待执行位置':phaseText(progress?.data.phase)}</small></div>:null}{turn.error&&<div className="turn-error"><Circle size={13}/><div>{turn.error}<small>已保留本轮内容。确认情况后，可继续发送新消息。</small></div></div>}{!busy(turn.status)&&turn.assistant_text&&<button className="copy-message" aria-label="复制回复" onClick={()=>copy(turn.assistant_text,turn.id)}>{copied===turn.id?<Check size={13}/>:<Copy size={13}/>}<span>{copied===turn.id?'已复制':'复制'}</span></button>}</div></article></React.Fragment>})}</div>}
      </div>
      {!nearBottom&&turns.length>0&&<button className="jump-bottom" aria-label="回到底部" onClick={()=>{autoScroll.current=true;viewport.current.scrollTo({top:viewport.current.scrollHeight,behavior:'smooth'})}}><ArrowDown size={16}/></button>}
      {(targetId||selected)&&<section className="composer-area">
        {readOnlyView&&<div className="archived-note" role="status">只读：平台管理员正在查看全部对话，写操作不可用。</div>}
        {!readOnlyView&&isArchived&&<div className="archived-note">此对话已归档。点击右上角归档按钮可恢复。</div>}
        {snapshot&&latestTodos(snapshot.events)&&<TodoPanel call={latestTodos(snapshot.events)} running={!!activeTurn}/>}
        {!readOnlyView&&!isArchived&&target.available===false&&<PermissionNotice notice={{kind:'unavailable',title:`${target.name} 已停用`,reason:'该 Agent 的资源服务已停用，暂时不能发送消息。请联系管理员在管理页面启动资源。'}}/>}
        {!readOnlyView&&!isArchived&&target.available!==false&&!canWrite&&<PermissionNotice notice={{title:'你没有向此 Agent 发送消息的权限',reason:target.access_reason||'当前角色缺少发送消息所需的权限，只能查看对话内容。',permission:target.missing_permission||'task.write'}}/>}
        {coolingDown&&<div className="archived-note" role="status">已达到个人上限，{Math.max(1,Math.ceil((cooldownUntil-clock)/1000))} 秒后可重试。</div>}
        <div className={'composer '+(!canWrite&&!readOnlyView?'locked':'')}><textarea ref={textarea} aria-label="消息" readOnly={!canWrite} placeholder={canWrite?`给 ${target.name} 发送消息…`:readOnlyView?'只读查看':'无发送权限'} rows={2} value={draft} disabled={isArchived||target.available===false} onChange={e=>editDraft(e.target.value)} onKeyDown={e=>{if(!canWrite)return;if(e.key==='Enter'&&!e.shiftKey&&!e.nativeEvent.isComposing){e.preventDefault();send();}}}/><div className="composer-toolbar"><div className="model-controls">{usesPersonalModel&&<span className="endpoint-badge" title="下一轮使用你的个人模型端点">个人端点</span>}<Bot size={14}/><input aria-label="模型" title={usesPersonalModel?'在模型设置中更改':selected?'创建对话时选择的平台模型':'模型 ID'} value={usesPersonalModel?defaults.model:(selected?snapshot?.conversation.spec.runtime.model??'':model)} placeholder="模型 ID" disabled={!!selected||!canWrite||usesPersonalModel} onChange={e=>setModel(e.target.value)}/><span className="toolbar-divider"/><select aria-label="推理强度" value={effort} disabled={!!selected||!canWrite||usesPersonalModel} onChange={e=>setEffort(e.target.value)}>{['low','medium','high','max'].map(value=><option key={value} value={value}>{({low:'低',medium:'中',high:'高',max:'最高'})[value]}强度</option>)}</select></div>{canWrite&&(activeTurn?(canStop?<button className="stop-button" aria-label="停止回复" onClick={stop} disabled={activeTurn.stopping}><Square size={12} fill="currentColor"/>{activeTurn.stopping?'停止中':'停止'}</button>:null):<button className="send-button" aria-label="发送消息" onClick={()=>send()} disabled={sending||coolingDown||!draft.trim()||isArchived||target.available===false}>{sending?<LoaderCircle size={17} className="spin"/>:<ArrowUp size={18}/>}</button>)}</div></div>
        <div className="composer-caption"><span><kbd>Enter</kbd> 发送 · <kbd>Shift Enter</kbd> 换行</span><span>{!canWrite?(readOnlyView?'只读模式':'无发送权限'):activeTurn?'切换对话或刷新页面不会中断回复':'请核对 Agent 的输出与执行结果'}</span></div>
      </section>}
    </main>}
    </div>
    {showModels&&<ModelSettings token={token} onClose={()=>setShowModels(false)} onSaved={()=>{setModel('');reload().catch(reportError)}}/>}
    {manualCopy&&<div className="modal-overlay"><section className="connection-modal manual-copy-modal" role="dialog" aria-modal="true" aria-labelledby="manual-copy-title"><div className="modal-header"><Copy size={22}/><button className="icon-button" aria-label="关闭手动复制" onClick={()=>setManualCopy(null)}><X size={18}/></button></div><h2 id="manual-copy-title">手动复制</h2><p>浏览器未允许自动复制。文本已选中，请按 Ctrl+C（macOS 为 ⌘C）复制。</p><textarea aria-label="待复制文本" readOnly value={manualCopy.text} autoFocus onFocus={e=>e.currentTarget.select()}/><button className="primary-button" onClick={()=>setManualCopy(null)}>完成</button></section></div>}
    {showToken&&<div className="modal-overlay"><form className="connection-modal" onSubmit={submitToken}><div className="modal-header"><KeyRound size={22}/><button className="icon-button" type="button" aria-label="关闭连接设置" onClick={()=>setShowToken(false)}><X size={18}/></button></div><h2>连接本地服务</h2><p>如果服务配置了管理 Token，在这里填写。Token 仅保留在当前页面内存中。</p><label>管理 Token<input type="password" autoComplete="off" placeholder="未配置时留空" value={tokenDraft} onChange={e=>setTokenDraft(e.target.value)} autoFocus/></label><button className="primary-button" type="submit">连接</button></form></div>}
  </div>;
}

createRoot(document.getElementById('root')).render(<AuthShell>{props=><App {...props}/>}</AuthShell>);
