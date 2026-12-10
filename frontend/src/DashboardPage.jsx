import React,{useCallback,useEffect,useState} from 'react';
import {Activity,ArrowUpRight,MessageSquareText,Bot,CheckCircle2,ChevronRight,Clock3,Cpu,Database,Eye,HardDrive,Info,LoaderCircle,Menu,Pause,Play,RefreshCw,Server,TrendingUp,TriangleAlert,Users,Zap} from 'lucide-react';
import {api} from '../../first_party/_shared/frontend/api.js';
import './dashboard.css';

const statusText={healthy:'健康',unhealthy:'健康异常',down:'未运行',disabled:'已停用',checking:'待检查',installing:'安装中',failed:'失败',ready:'可用',unavailable:'不可用',unknown:'未知',starting:'启动中',delayed:'循环延迟',stopped:'已停止',error:'循环错误',timed_out:'超时',interrupted:'已中断',succeeded:'已完成'};
const bytes=value=>{if(value===null||value===undefined)return '—';const units=['B','KiB','MiB','GiB','TiB'];let n=value,u=0;while(n>=1024&&u<units.length-1){n/=1024;u++;}return `${n.toFixed(u>1?1:0)} ${units[u]}`;};
const percent=value=>value===null||value===undefined?'采样中':`${value.toFixed(1)}%`;
const stamp=value=>value?new Date(value*1000).toLocaleString('zh-CN',{month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit',second:'2-digit',hour12:false}):'—';
const uptime=value=>value>=86400?`${Math.floor(value/86400)} 天 ${Math.floor(value%86400/3600)} 小时`:value>=3600?`${Math.floor(value/3600)} 小时 ${Math.floor(value%3600/60)} 分`: `${Math.floor(value/60)} 分钟`;

function Trend({history,mode}){
  const values=history.slice(-120),keys=mode==='cpu'?['host_cpu_percent','managed_cpu_percent']:['memory_percent'];
  const width=760,height=160,left=38,top=12,bottom=137;
  const paths=key=>{let paths=[],current='';values.forEach((row,i)=>{const value=row[key];if(value===null||value===undefined){if(current)paths.push(current);current='';return;}const x=left+(width-left-12)*i/Math.max(1,values.length-1),y=bottom-Math.min(100,Math.max(0,value))/100*(bottom-top);current+=(current?' L ':'M ')+x.toFixed(1)+' '+y.toFixed(1);});if(current)paths.push(current);return paths;};
  return <div className="dash-chart"><svg viewBox={`0 0 ${width} ${height}`} role="img" aria-label={mode==='cpu'?'整机和基座 CPU 历史趋势':'整机内存使用率历史趋势'}>{[0,25,50,75,100].map(value=>{const y=bottom-value/100*(bottom-top);return <g key={value}><line x1={left} y1={y} x2={width-12} y2={y} stroke="#e8edf5" strokeDasharray="3 5"/><text x={left-8} y={y+3} textAnchor="end">{value}%</text></g>})}{keys.flatMap((key,index)=>paths(key).map((d,i)=><path key={key+i} d={d} fill="none" stroke={index?'#76aa9a':'#7289cf'} strokeWidth="2" strokeLinejoin="round" strokeLinecap="round"/>))}{values.length>0&&<><text x={left} y={height-3}>{stamp(values[0].at)}</text><text x={width-12} y={height-3} textAnchor="end">{stamp(values.at(-1).at)}</text></>}</svg>{values.length<2&&<span className="dash-chart-warming">正在积累采样点…</span>}</div>;
}

function ResourceCell({resources}){
  if(!resources)return <span className="dash-muted">—</span>;
  return <div className="dash-resource-cell"><strong>{resources.rss_bytes!==null&&!resources.rss_complete?'≈ ':''}{bytes(resources.rss_bytes)}</strong><small>{resources.cpu_percent===null?'CPU 采样中':`${resources.cpu_complete?'':'≈ '}${percent(resources.cpu_percent)} CPU`} · {resources.process_count} 进程</small></div>;
}

function WorkspaceSize({workspace}) {
  const size=workspace?.size;
  if(!size)return <span className="dash-muted">待扫描</span>;
  const label={pending:'待扫描',missing:'目录已清理或尚未创建',outside:'外部目录未扫描',unavailable:'无法读取'}[size.state];
  if(label)return <span className="dash-muted">{label}</span>;
  return <div className="dash-resource-cell" data-testid="workspace-size"><strong>{size.complete?'':'≥ '}{bytes(size.logical_bytes)}</strong><small>{size.files} 文件 · {size.complete?'逻辑大小':'部分扫描'}{size.allocated_bytes!==null?` · 分配约 ${bytes(size.allocated_bytes)}`:''}</small></div>;
}

const count=value=>value===null||value===undefined?'—':Number(value).toLocaleString('zh-CN');
const tokens=value=>{if(value===null||value===undefined)return '—';const n=Number(value);if(n>=1e9)return (n/1e9).toFixed(1)+'B';if(n>=1e6)return (n/1e6).toFixed(1)+'M';if(n>=1e3)return (n/1e3).toFixed(1)+'K';return String(n);};

function ActivityChart({trend}){
  const width=760,height=150,left=40,top=12,bottom=128;
  const maxTurns=Math.max(1,...trend.map(d=>d.turns||0)),maxUsers=Math.max(1,...trend.map(d=>d.active_users||0));
  const x=i=>left+(width-left-12)*(trend.length>1?i/(trend.length-1):0);
  const yT=v=>bottom-Math.min(1,v/maxTurns)*(bottom-top);
  const yU=v=>bottom-Math.min(1,v/maxUsers)*(bottom-top);
  const turnsPath=trend.map((d,i)=>(i?' L ':'M ')+x(i).toFixed(1)+' '+yT(d.turns||0).toFixed(1)).join('');
  const usersPath=trend.map((d,i)=>(i?' L ':'M ')+x(i).toFixed(1)+' '+yU(d.active_users||0).toFixed(1)).join('');
  const dayLabel=t=>new Date(t*1000).toLocaleDateString('zh-CN',{month:'2-digit',day:'2-digit'});
  return <div className="dash-chart"><svg viewBox={`0 0 ${width} ${height}`} role="img" aria-label="活跃度趋势"><line x1={left} y1={bottom} x2={width-12} y2={bottom} stroke="#e8edf5"/><line x1={left} y1={top} x2={left} y2={bottom} stroke="#e8edf5"/>{trend.length>0&&<path d={turnsPath} fill="none" stroke="#7289cf" strokeWidth="2.5" strokeLinejoin="round" strokeLinecap="round"/>}{trend.length>0&&<path d={usersPath} fill="none" stroke="#76aa9a" strokeWidth="2.5" strokeLinejoin="round" strokeLinecap="round"/>}{trend.length>0&&<><text x={left} y={height-3}>{dayLabel(trend[0].ts)}</text><text x={width-12} y={height-3} textAnchor="end">{dayLabel(trend.at(-1).ts)}</text></>}</svg>{trend.length<2&&<span className="dash-chart-warming">正在积累活动数据…</span>}</div>;
}

function ActivitySection({token,onError}){
  const [days,setDays]=useState(30),[data,setData]=useState(null),[error,setError]=useState('');
  const load=useCallback(async d=>{try{setData(await api('activity?days='+d,{token}));setError('');}catch(e){if(e.status===401)onError(e);else setError(e.message);}},[token,onError]);
  useEffect(()=>{load(days);},[load,days]);
  const s=data?.summary;
  return <section className="dash-card dash-activity" aria-label="项目活跃度">
    <div className="dash-card-heading"><div><h3><TrendingUp size={15}/>项目活跃度</h3><p>近 {days} 天使用情况 · 只读统计，不触发任务或模型调用</p></div><div className="dash-tabs">{['7','30','90'].map(d=><button key={d} className={days===Number(d)?'active':''} onClick={()=>setDays(Number(d))}>{d} 天</button>)}</div></div>
    {error?<div className="dash-empty" role="alert">活跃度加载失败：{error}</div>:!data?<div className="dash-empty"><LoaderCircle className="spin" size={18}/>正在加载</div>:<>
      <div className="dash-stats dash-activity-stats">
        <article><span className="dash-stat-label"><Eye size={15}/>访问次数</span><strong data-testid="activity-visits">{count(s.visits)}</strong><small>近 {days} 天 · 去重访客 {count(s.visitors)} 位</small></article>
        <article><span className="dash-stat-label"><Users size={15}/>活跃用户</span><strong data-testid="activity-users">{count(s.active_users)}</strong><small>近 {days} 天发起对话的去重用户</small></article>
        <article><span className="dash-stat-label"><MessageSquareText size={15}/>对话 / 消息</span><strong>{count(s.conversations)} <em>对话</em></strong><small>{count(s.turns)} 条消息 · 累计 {count(s.conversations_total)} 对话</small></article>
        <article><span className="dash-stat-label"><Zap size={15}/>Token 消耗</span><strong data-testid="activity-tokens">{tokens(s.tokens)}</strong><small>输入 {tokens(s.input_tokens)} · 输出 {tokens(s.output_tokens)}</small></article>
      </div>
      <div className="dash-activity-grid">
        <div className="dash-activity-chart"><div className="dash-chart-legend"><span><i/>消息数</span><span><i className="managed"/>活跃用户</span></div><ActivityChart trend={data.trend}/></div>
        <ul className="dash-activity-more">
          <li><span>后台任务</span><strong>{count(s.runs)}</strong><small>累计 {count(s.runs_total)} · 成功 {count(s.runs_succeeded)}</small></li>
          <li><span>用户反馈</span><strong>{count(s.feedback)}</strong><small>累计 {count(s.feedback_total)} 条</small></li>
          <li><span>注册用户</span><strong>{count(s.users_total)}</strong><small>近 {days} 天新增 {count(s.users_new)}</small></li>
          <li><span>已装 Agent / 定时任务</span><strong>{count(s.installed_agents)} / {count(s.schedules)}</strong><small>已安装仓库 Agent 与启用的定时计划</small></li>
        </ul>
      </div>
    </>}
  </section>;
}

function FeedbackWidget({token,onError}){
  const [feedback,setFeedback]=useState(null),[error,setError]=useState(''),[loading,setLoading]=useState(false);
  // Feedback changes rarely, so it is loaded on its own and not with the 3-second snapshot.
  const load=useCallback(async()=>{setLoading(true);try{setFeedback(await api('feedback?limit=50',{token}));setError('');}catch(e){if(e.status===401)onError(e);else setError(e.message);}finally{setLoading(false);}},[token,onError]);
  useEffect(()=>{load();},[load]);
  return <section className="dash-card dash-feedback" aria-label="用户反馈"><div className="dash-card-heading"><div><h3><MessageSquareText size={15}/>用户反馈</h3><p>{feedback?`共 ${feedback.total} 条，显示最近 ${feedback.items.length} 条`:'来自左下角「一键反馈」'}</p></div><button className="icon-button" aria-label="刷新用户反馈" disabled={loading} onClick={load}><RefreshCw size={14} className={loading?'spin':''}/></button></div>
    {error?<div className="dash-empty" role="alert">反馈加载失败：{error}</div>:!feedback?<div className="dash-empty"><LoaderCircle className="spin" size={18}/>正在加载</div>:!feedback.items.length?<div className="dash-empty">还没有用户提交反馈。</div>:
    <ul className="dash-feedback-list">{feedback.items.map(item=><li key={item.id}><div className="dash-feedback-meta"><strong>{item.username||'未记录提交人'}</strong><time>{stamp(item.created)}</time></div><p>{item.text}</p></li>)}</ul>}
  </section>;
}

export default function DashboardPage({token,onError,onOpenNav,onOpenChat,onOpenSchedules}){
  const [data,setData]=useState(null),[error,setError]=useState(''),[auto,setAuto]=useState(true),[refreshing,setRefreshing]=useState(false),[mode,setMode]=useState('cpu'),[report,setReport]=useState(null);
  const load=useCallback(async signal=>{setRefreshing(true);try{const value=await api('dashboard',{token,signal});setData(value);setError('');}catch(e){if(e.name!=='AbortError'){if(e.status===401)onError(e);else setError(e.message);}}finally{if(!signal?.aborted)setRefreshing(false)}},[token,onError]);
  useEffect(()=>{const controller=new AbortController();let pending=false;const update=async()=>{if(pending)return;pending=true;try{await load(controller.signal)}finally{pending=false}};update();const timer=auto?setInterval(update,3000):null;return()=>{if(timer)clearInterval(timer);controller.abort();}},[load,auto]);
  const openReport=async id=>{try{setReport(await api(`runs/${id}/report`,{token}));}catch(e){if(e.status===401)onError(e);else setError(e.message)}};
  const counts=data?.counts,host=data?.host,managed=data?.managed;
  const stale=data?.stale||data?.sampling_error||!!error;
  const failed24=data?.last_24h?['failed','timed_out','interrupted'].reduce((n,key)=>n+(data.last_24h[key]||0),0):0;
  return <main className="main-panel dash-panel">
    <header className="topbar"><button className="icon-button mobile-only" aria-label="打开侧栏" onClick={onOpenNav}><Menu size={20}/></button><div className="conversation-heading"><div className="breadcrumb">运行中心<ChevronRight size={12}/><span>本机状态</span></div><div className="title-row"><h1>仪表盘</h1></div></div><div className="dash-header-actions"><button className="dash-auto" aria-label={auto?'暂停自动刷新':'恢复自动刷新'} onClick={()=>setAuto(!auto)}>{auto?<Pause size={12}/>:<Play size={12}/>}<span>{auto?'自动刷新':'已暂停'}</span></button><button className="icon-button" aria-label="刷新仪表盘" disabled={refreshing} onClick={()=>load()}><RefreshCw size={15} className={refreshing?'spin':''}/></button></div></header>
    <div className="dash-scroll">
      <div className="dash-intro"><div><span className="eyebrow">AGENT BASE · OPERATIONS</span><h2>运行状态，一目了然。</h2><p>查看 Agent 实例、共享 MCP 和本机资源，不触发任务或模型调用。</p></div><span className={'dash-live '+(stale?'warning':'')}><span className="presence"/>{!auto?'已暂停刷新':stale?'采样延迟':data?.available?'实时采样':'正在连接'}</span></div>
      <ActivitySection token={token} onError={onError}/>
      {error&&<div className="error-banner" role="alert">{error}<button className="icon-button" aria-label="关闭错误" onClick={()=>setError('')}>×</button></div>}
      {!data?.available?<div className="dash-loading"><LoaderCircle className="spin" size={24}/><h3>{data?.sampling_error?'暂时无法完成采样':'正在采样本机状态'}</h3><p>首次 CPU 数值需要两个采样点。权限不足时会保留未知状态。</p></div>:<>
      {stale&&<div className="dash-stale" role="status">{data.sampling_error?'最近一次采样失败，暂时显示上次快照。':'正在显示较早的采样。'}上次采样：{stamp(data.sampled_at)}</div>}
      <section className="dash-stats" aria-label="运行概览">
        <article><span className="dash-stat-label"><Bot size={15}/>活动 dsh 实例</span><strong data-testid="running-instances">{counts.running_instances}</strong><small>{counts.active_runs} 个任务执行中 · {counts.active_turns} 轮对话生成中{counts.unknown_instances>0?` · ${counts.unknown_instances} 个进程未知`:''}</small></article>
        <article><span className="dash-stat-label"><Server size={15}/>MCP 连接健康</span><strong><span data-testid="healthy-mcp">{counts.healthy_mcp}</span><em>/ {counts.declared_mcp}</em></strong><small>{counts.healthy_gateways} 个健康网关 · 同安装实例共享</small></article>
        <article><span className="dash-stat-label"><Cpu size={15}/>本机 CPU</span><strong>{percent(host.cpu_percent)}</strong><small>{host.logical_cores} 个逻辑核心 · 基座 {managed.cpu_percent!==null&&!managed.cpu_complete?'≈ ':''}{percent(managed.cpu_percent)}</small></article>
        <article><span className="dash-stat-label"><Database size={15}/>本机内存</span><strong>{percent(host.memory.percent)}</strong><small>{bytes(host.memory.used_bytes)} / {bytes(host.memory.total_bytes)} · 基座 RSS {managed.rss_bytes!==null&&!managed.rss_complete?'≈ ':''}{bytes(managed.rss_bytes)}</small></article>
      </section>
      <div className="dash-primary-grid"><section className="dash-card dash-trends"><div className="dash-card-heading"><div><h3><Activity size={15}/>资源趋势</h3><p>最近 {data.history.length} 个采样点 · 约 3 秒一次</p></div><div className="dash-tabs"><button className={mode==='cpu'?'active':''} onClick={()=>setMode('cpu')}>CPU</button><button className={mode==='memory'?'active':''} onClick={()=>setMode('memory')}>内存</button></div></div><div className="dash-chart-legend"><span><i/>{mode==='cpu'?'整机 CPU':'整机内存'}</span>{mode==='cpu'&&<span><i className="managed"/>基座受管进程 CPU</span>}</div><Trend history={data.history} mode={mode}/><details className="dash-definitions"><summary><Info size={12}/>指标口径</summary><p>活动实例只计经 PID 与出生时间核对的 dsh 调用，空闲对话、安装/验证进程及常驻 MCP 不算实例。实例资源包含该 dsh 及临时子进程，不包含共享 MCP 或监督器。CPU 为整机容量口径（100% 表示所有逻辑核心满载）。基座资源包含 Web、监督器、CLI、MCP 网关及可读取的子进程。RSS 是驻留内存，共享页相加可能重复，不代表独占物理内存。工作区统计含复制模板、Git、输入及产物，不跟随外部 skill 符号链接；约 30 秒更新，部分扫描显示下限。磁盘分配受共享块、稀疏文件等影响，仅供估算。首次 CPU 和读取失败的值显示为未知，不填成零。</p><p>“本机”是服务所在系统可见的资源；容器内的可见范围依部署配置决定。健康检查不验证远程模型在线或业务结论正确。</p></details></section>
      <section className="dash-card dash-queue"><div className="dash-card-heading"><h3><Clock3 size={15}/>队列与调度</h3><span className={'dash-status '+(['healthy','starting'].includes(data.scheduler.state)?'healthy':'muted')}>{statusText[data.scheduler.state]||data.scheduler.state}</span></div><div className="dash-capacity"><strong>{counts.occupied_slots}<span>/ {counts.max_concurrent}</span></strong><span>仓库执行槽位</span></div><div className="dash-progress"><i style={{width:Math.min(100,counts.occupied_slots/counts.max_concurrent*100)+'%'}}/></div><div className="dash-queue-pairs"><span>待执行任务<strong>{counts.queued_runs}</strong></span><span>待回复消息<strong>{counts.queued_turns}</strong></span><span>24h 完成任务<strong>{data.last_24h.succeeded||0}</strong></span><span>24h 异常任务<strong className={failed24?'danger':''}>{failed24}</strong></span></div><p className="dash-caption">Admin 对话不占仓库槽位。当前 Web 内置调度器最近成功循环：{stamp(data.scheduler.last_tick_at)}</p></section></div>
      {data.alerts.length>0&&<section className="dash-alerts" aria-label="运行提示">{data.alerts.map(alert=><div key={alert.kind}><TriangleAlert size={14}/>{alert.text}</div>)}</section>}
      <section className="dash-card" aria-label="运行中的 dsh 实例"><div className="dash-card-heading"><div><h3><Bot size={15}/>运行中的 dsh 实例</h3><p>{counts.running_instances} 个活动实例 · {counts.installed_agents} 个已安装 Repo Agent · 空闲对话不占实例</p></div><span className="dash-table-note">仅 dsh 及临时子进程，不含常驻 MCP</span></div>{!data.instances.length?<div className="dash-empty">暂无运行中的 dsh 实例。已安装的模板和常驻 MCP 单独统计。</div>:<div className="dash-table-wrap"><table className="dash-table dash-instance-table"><thead><tr><th>Agent / 实例</th><th>来源 / PID</th><th>CPU / RSS 内存</th><th>实例工作区磁盘</th></tr></thead><tbody>{data.instances.map(instance=><tr key={instance.kind+instance.id}><td><strong>{instance.agent_name}</strong><small>{instance.id.slice(0,12)} · {instance.state==='alive'?'运行中':'进程未知'}</small></td><td>{instance.kind==='run'?'后台任务':instance.kind==='admin_cli'?'Admin CLI':'网页对话'}<small>dsh · PID {instance.pid}</small></td><td><ResourceCell resources={instance.resources}/></td><td><WorkspaceSize workspace={instance.workspace}/>{instance.workspace&&<small className="dash-workspace-label">{instance.workspace.label}</small>}</td></tr>)}</tbody></table></div>}</section>
      <section className="dash-card" aria-label="逐个 MCP 服务"><div className="dash-card-heading"><div><h3><Server size={15}/>MCP 服务</h3><p>逐个统计已声明的 MCP 进程。同名 MCP 在不同安装中是独立服务；本地工具和 skill 不计作 MCP。</p></div><span className="dash-table-note">网关开销另列，不均摊到 MCP</span></div>{!data.mcp.length?<div className="dash-empty">还没有声明上游 MCP 服务。</div>:<div className="dash-table-wrap"><table className="dash-table dash-mcp-table"><thead><tr><th>MCP / 所属安装</th><th>连接状态</th><th>部署 / PID</th><th>CPU / RSS 内存</th></tr></thead><tbody>{data.mcp.map(mcp=><tr key={mcp.id}><td><strong>{mcp.server_id}</strong><small>{mcp.agent_name} · {mcp.installation_id.slice(0,8)}</small></td><td><span className={'dash-status '+mcp.state}>{statusText[mcp.state]||mcp.state}</span></td><td>{mcp.transport==='stdio'?'本机 stdio':'远程 HTTP'}<small>{mcp.pid?`PID ${mcp.pid} · ${mcp.process_state==='alive'?'存活':'状态未知'}`:mcp.metrics_state==='remote'?'远端资源不在本机采集':'进程尚未准确归属'}</small></td><td>{mcp.metrics_state==='remote'?<span className="dash-muted">远端 CPU / 内存不可测</span>:mcp.metrics_state==='unattributed'?<span className="dash-muted">未知（不使用网关合计替代）</span>:<ResourceCell resources={mcp.resources}/>}</td></tr>)}</tbody></table></div>}
      <details className="dash-gateways"><summary>基座网关开销 · {data.gateways.length} 个网关（与 MCP 服务分开）</summary><p className="dash-caption">常驻网关负责 MCP 连接、skill 与工具路由；网关及尚未归属的子进程归此处。查看页面不会重启服务，健康检查约每 10–12 秒更新。</p><div className="dash-mcp-list">{data.gateways.map(gateway=><article className="dash-mcp" key={gateway.installation_id}><div className="dash-mcp-head"><span className={'dash-status-dot '+gateway.state}/><div><h4>{gateway.name}<small>{gateway.commit}</small></h4><span>{gateway.namespace}</span></div><span className={'dash-status '+gateway.state}>{statusText[gateway.state]||gateway.state}</span></div><div className="dash-mcp-body"><span className="dash-muted">声明 {gateway.mcp_count} 个 MCP</span><ResourceCell resources={gateway.resources}/></div><div className="dash-mcp-foot"><span>网关 PID {gateway.pid||'—'} · {gateway.process_state==='alive'?'存活':'未运行或未知'}</span><span>{gateway.latency_ms===null?'—':gateway.latency_ms+' ms'} · {stamp(gateway.checked_at)}</span></div>{gateway.restart_attempts>0&&<div className="dash-recovery">恢复尝试 {gateway.restart_attempts} / 3</div>}</article>)}</div></details></section>
      <section className="dash-card" aria-label="工作区磁盘占用"><div className="dash-card-heading"><div><h3><HardDrive size={15}/>工作区磁盘占用</h3><p>{data.workspace_stats.count} 个已登记工作区 · {data.workspace_stats.active_count} 个正在推理 · {data.workspace_stats.complete?'':'已测至少 '}{bytes(data.workspace_stats.logical_bytes)} 逻辑大小</p></div><span className="dash-table-note">约 30 秒采样，最多展示 100 个目录</span></div><p className="dash-caption">对话结束或失败保留的目录仍占磁盘；模板安装、共享环境、运行日志与 session 文件不计入工作区大小。{data.workspace_stats.inventory_limited?'当前清单只覆盖最近登记的部分目录。':''}</p><details className="dash-workspaces"><summary>查看运行中及保留的工作区</summary>{!data.workspaces.length?<div className="dash-empty">没有已创建的工作区。</div>:<div className="dash-table-wrap"><table className="dash-table"><thead><tr><th>工作区 / 归属</th><th>状态</th><th>磁盘大小</th><th>采样时间</th></tr></thead><tbody>{data.workspaces.map(workspace=><tr key={workspace.id}><td><strong>{workspace.agent_name}</strong><small className="dash-workspace-label">{workspace.label}</small></td><td>{workspace.active?'正在推理':'保留目录'}<small>{statusText[workspace.status]||workspace.status}</small></td><td><WorkspaceSize workspace={workspace}/></td><td>{stamp(workspace.size.checked_at)}</td></tr>)}</tbody></table></div>}</details></section>
      <section className="dash-card"><div className="dash-card-heading"><h3><Server size={15}/>核心共享服务</h3><span className="dash-table-note">集中式服务只统计一次，不按 repo 重复累计</span></div>{(data.core_services||[]).map(service=><div className="dash-mcp-body" key={service.id}><div><strong className="dash-muted">{service.name} · {statusText[service.state]||service.state}</strong><p className="dash-caption">PID {service.pid||'—'} · {service.stats.documents||0} 篇知识 · {service.stats.pending||0} 份待审投稿</p></div><ResourceCell resources={service.resources}/></div>)}</section>
      <div className="dash-secondary-grid"><section className="dash-card"><div className="dash-card-heading"><h3><TriangleAlert size={15}/>最近异常</h3><span className="dash-table-note">任务与对话</span></div>{!data.recent_failures.length?<div className="dash-empty"><CheckCircle2 size={20}/>暂无失败、超时或中断记录</div>:<div className="dash-failures">{data.recent_failures.map(item=><article key={item.kind+item.id}><div><strong>{item.agent_name}</strong><small>{stamp(item.at)} · {item.id.slice(0,8)}</small></div><span className="dash-failure-status">{statusText[item.status]||item.status}</span><button className="dash-inline-button" onClick={()=>item.kind==='conversation'?onOpenChat(item.conversation_id):openReport(item.id)}>{item.kind==='conversation'?'打开对话':'查看报告'}<ArrowUpRight size={12}/></button></article>)}</div>}</section>
      <section className="dash-card"><div className="dash-card-heading"><h3><HardDrive size={15}/>存储与后续计划</h3><button className="dash-inline-button" onClick={onOpenSchedules}>定时页面<ArrowUpRight size={12}/></button></div><div className="dash-disk-line"><strong>{bytes(host.disk.free_bytes)}<small>可用 / {bytes(host.disk.total_bytes)}</small></strong><span>{percent(host.disk.percent)} 已用</span></div><div className={'dash-progress '+(host.disk.percent>=90?'warning':'')}><i style={{width:host.disk.percent+'%'}}/></div><p className="dash-caption">状态目录所在磁盘 · 数据库及 WAL {bytes(data.database_bytes)}</p><div className="dash-next-plans">{data.next_plans.length?data.next_plans.map(plan=><div key={plan.id}><span>{plan.title}</span><time>{stamp(plan.next_due)}</time></div>):<p>没有待触发的定时计划。</p>}</div></section></div>
      <FeedbackWidget token={token} onError={onError}/>
      <footer className="dash-footer"><span>{host.platform} · 服务已运行 {uptime(data.uptime_seconds)} · {managed.process_count} 个受管进程{managed.unreadable>0?` · ${managed.unreadable} 项无法读取`:''}</span><span>采样 {data.duration_ms} ms · {stamp(data.sampled_at)}</span></footer>
      </>}
    </div>
    {report&&<div className="modal-overlay"><section className="cron-history-modal" role="dialog" aria-modal="true" aria-label="任务执行报告"><div className="cron-section-heading"><h3>任务执行报告</h3><button className="icon-button" aria-label="关闭执行报告" onClick={()=>setReport(null)}>×</button></div><div className="cron-report"><dl><dt>状态</dt><dd>{statusText[report.status]||report.status}</dd><dt>验证</dt><dd>{report.verification}</dd><dt>结果</dt><dd>{report.agent_report?.summary||report.error||'未获得最终回复'}</dd></dl><details><summary>完整 JSON</summary><pre>{JSON.stringify(report,null,2)}</pre></details></div></section></div>}
  </main>;
}
