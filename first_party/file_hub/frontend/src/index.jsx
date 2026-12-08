import React,{useCallback,useEffect,useMemo,useRef,useState} from 'react';
import {AlertTriangle,Bot,Check,ChevronRight,Copy,Download,FileText,FileUp,Folder,FolderOpen,FolderPlus,FolderUp,HardDrive,LoaderCircle,Menu,Pause,Pencil,Play,RefreshCw,Search,Settings2,Trash2,Upload,X} from 'lucide-react';
import {domainHeaders} from '../../../_shared/frontend/api.js';
import './files.css';

// The page talks to the human File Hub API only (`/api/files/*`). It never
// changes the contract: upload sessions use POST + HEAD(Upload-Offset) + PUT +
// commit, the list stays offset/limit based, and 409/416 responses are trusted
// as the authoritative resume position.
const PAGE_SIZE=50;
const CHUNK=8*1024*1024;            // one PUT per chunk keeps memory bounded
const HASH_LIMIT=256*1024*1024;     // local SHA-256 above this would throttle the upload
const PREVIEW_LIMIT=1024*1024;
const GIB=1024**3;
const MIB=1024**2;
const STORE_KEY='agent-base-file-uploads';
const PREVIEW_IMAGES=['image/png','image/jpeg','image/gif','image/webp','image/avif'];

const bytes=value=>{
  if(value===null||value===undefined||Number.isNaN(value))return '—';
  const units=['B','KiB','MiB','GiB','TiB'];let n=value,u=0;
  while(n>=1024&&u<units.length-1){n/=1024;u++;}
  return `${n.toFixed(u>1?1:0)} ${units[u]}`;
};
const stamp=value=>value?new Date(value*1000).toLocaleString('zh-CN',{month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit',hour12:false}):'—';
const speedText=value=>value>0?bytes(value)+'/s':'—';
const etaText=value=>value===null||value===undefined?'—':value>=60?`${Math.floor(value/60)} 分 ${Math.round(value%60)} 秒`:`${Math.max(1,Math.round(value))} 秒`;
const previewable=mime=>PREVIEW_IMAGES.includes(mime)||mime==='application/pdf'||(mime.startsWith('text/')&&!mime.startsWith('text/html'));
const kindOf=mime=>PREVIEW_IMAGES.includes(mime)?'image':mime==='application/pdf'?'pdf':mime.startsWith('text/')?'text':'file';
const parentOf=path=>path.includes('/')?path.slice(0,path.lastIndexOf('/')):'';
const iconFor=mime=>kindOf(mime)==='text'?<FileText size={17}/>:kindOf(mime)==='image'?<FileText size={17}/>:<FolderOpen size={17}/>;

// Client-side path validation mirrors the documented rules so obvious mistakes
// are caught before a request; the server remains authoritative.
function pathProblem(value){
  if(typeof value!=='string'||!value.trim())return '路径不能为空';
  if(value.length>512)return '路径不能超过 512 个字符';
  if(value.startsWith('/'))return '路径必须是相对路径，不能以 / 开头';
  if(value.includes('\\'))return '路径不能包含反斜杠';
  if(/[\u0000-\u001f]/.test(value))return '路径不能包含控制字符';
  const parts=value.split('/');
  for(const part of parts){
    if(part===''||part==='.'||part==='..')return '路径不能包含空片段、. 或 ..';
    if(part.length>128)return '单个路径片段不能超过 128 个字符';
  }
  return '';
}

// A streaming SHA-256 over File.slice() reads: the browser never materialises
// the whole file, so verification also works for a 100 MiB upload on a phone.
const SHA_K=[0x428a2f98,0x71374491,0xb5c0fbcf,0xe9b5dba5,0x3956c25b,0x59f111f1,0x923f82a4,0xab1c5ed5,0xd807aa98,0x12835b01,0x243185be,0x550c7dc3,0x72be5d74,0x80deb1fe,0x9bdc06a7,0xc19bf174,0xe49b69c1,0xefbe4786,0x0fc19dc6,0x240ca1cc,0x2de92c6f,0x4a7484aa,0x5cb0a9dc,0x76f988da,0x983e5152,0xa831c66d,0xb00327c8,0xbf597fc7,0xc6e00bf3,0xd5a79147,0x06ca6351,0x14292967,0x27b70a85,0x2e1b2138,0x4d2c6dfc,0x53380d13,0x650a7354,0x766a0abb,0x81c2c92e,0x92722c85,0xa2bfe8a1,0xa81a664b,0xc24b8b70,0xc76c51a3,0xd192e819,0xd6990624,0xf40e3585,0x106aa070,0x19a4c116,0x1e376c08,0x2748774c,0x34b0bcb5,0x391c0cb3,0x4ed8aa4a,0x5b9cca4f,0x682e6ff3,0x748f82ee,0x78a5636f,0x84c87814,0x8cc70208,0x90befffa,0xa4506ceb,0xbef9a3f7,0xc67178f2];
function createSha256(){
  let state=[0x6a09e667,0xbb67ae85,0x3c6ef372,0xa54ff53a,0x510e527f,0x9b05688c,0x1f83d9ab,0x5be0cd19];
  const buffer=new Uint8Array(64);let buffered=0,total=0;
  const rotr=(x,n)=>(x>>>n)|(x<<(32-n));
  function block(input,offset){
    const words=new Uint32Array(64);
    for(let i=0;i<16;i++)words[i]=(input[offset+i*4]<<24)|(input[offset+i*4+1]<<16)|(input[offset+i*4+2]<<8)|input[offset+i*4+3];
    for(let i=16;i<64;i++){
      const a=rotr(words[i-15],7)^rotr(words[i-15],18)^(words[i-15]>>>3);
      const b=rotr(words[i-2],17)^rotr(words[i-2],19)^(words[i-2]>>>10);
      words[i]=(words[i-16]+a+words[i-7]+b)|0;
    }
    let [a,b,c,d,e,f,g,h]=state;
    for(let i=0;i<64;i++){
      const s1=rotr(e,6)^rotr(e,11)^rotr(e,25);
      const choose=(e&f)^(~e&g);
      const t1=(h+s1+choose+SHA_K[i]+words[i])|0;
      const s0=rotr(a,2)^rotr(a,13)^rotr(a,22);
      const majority=(a&b)^(a&c)^(b&c);
      const t2=(s0+majority)|0;
      h=g;g=f;f=e;e=(d+t1)|0;d=c;c=b;b=a;a=(t1+t2)|0;
    }
    state=[(state[0]+a)|0,(state[1]+b)|0,(state[2]+c)|0,(state[3]+d)|0,(state[4]+e)|0,(state[5]+f)|0,(state[6]+g)|0,(state[7]+h)|0];
  }
  return {
    update(input){
      total+=input.length;let offset=0;
      if(buffered){
        const take=Math.min(64-buffered,input.length);
        buffer.set(input.subarray(0,take),buffered);buffered+=take;offset=take;
        if(buffered===64){block(buffer,0);buffered=0;}
      }
      while(offset+64<=input.length){block(input,offset);offset+=64;}
      if(offset<input.length){buffer.set(input.subarray(offset),0);buffered=input.length-offset;}
    },
    digest(){
      const pad=new Uint8Array(buffered<56?64:128);
      pad.set(buffer.subarray(0,buffered));pad[buffered]=0x80;
      const view=new DataView(pad.buffer);
      const bits=total*8;
      view.setUint32(pad.length-8,Math.floor(bits/0x100000000));
      view.setUint32(pad.length-4,bits>>>0);
      for(let offset=0;offset<pad.length;offset+=64)block(pad,offset);
      return state.map(value=>(value>>>0).toString(16).padStart(8,'0')).join('');
    },
  };
}

async function sha256File(file,onProgress,signal){
  const hasher=createSha256();
  for(let offset=0;offset<file.size;offset+=CHUNK){
    if(signal?.aborted)throw Object.assign(new Error('aborted'),{name:'AbortError'});
    const slice=file.slice(offset,Math.min(offset+CHUNK,file.size));
    hasher.update(new Uint8Array(await slice.arrayBuffer()));
    onProgress(Math.min(offset+CHUNK,file.size));
    await new Promise(resolve=>setTimeout(resolve,0));
  }
  return hasher.digest();
}

const readStored=()=>{
  try{
    const value=JSON.parse(localStorage.getItem(STORE_KEY)||'[]');
    return Array.isArray(value)?value.filter(item=>item&&item.uploadId&&item.space&&item.path):[];
  }catch{return [];}
};
const writeStored=list=>{
  try{localStorage.setItem(STORE_KEY,JSON.stringify(list.slice(-20)));}catch{}
};
const rememberUpload=record=>{
  const list=readStored().filter(item=>item.uploadId!==record.uploadId);
  list.push(record);writeStored(list);
};
const forgetUpload=uploadId=>writeStored(readStored().filter(item=>item.uploadId!==uploadId));

async function payloadOf(response){
  try{return await response.json();}catch{return undefined;}
}
function failure(response,payload){
  const message=payload?.error||payload?.detail||`请求失败（${response.status}）`;
  const error=new Error(typeof message==='string'?message:JSON.stringify(message));
  error.status=response.status;error.code=payload?.code||'';error.data=payload||{};
  if(response.status===401)dispatchEvent(new CustomEvent('app:auth-required',{detail:{status:401,code:error.code}}));
  return error;
}
function describe(error){
  if(!error)return '';
  if(error.status===401)return '需要管理连接：本机工作区配置了管理 Token 时，请先在侧栏「本机引导」连接。';
  if(error.status===403)return '无权限：'+(error.message||'当前账号不能执行该操作。');
  if(error.status===413){
    const data=error.data||{};
    if(data.quota_bytes!==undefined)return `域配额不足：已用 ${bytes(data.used_bytes)} / 配额 ${bytes(data.quota_bytes)}${data.requested_bytes!==undefined?`，本次需要 ${bytes(data.requested_bytes)}`:''}。`;
    if(data.max_file_bytes!==undefined)return `文件超过单文件上限 ${bytes(data.max_file_bytes)}。`;
    return error.message||'文件超过服务端限制。';
  }
  if(error.status===416)return '请求的字节范围不可用，请重新下载。';
  if(error.status===404)return error.code==='namespace_not_found'?'该域不存在或你不可见。':error.code==='folder_not_found'?'文件夹不存在，可能已被移动或删除。':'文件或上传会话不存在，可能已被删除或过期。';
  if(error.status===409&&error.data?.conflicts)return `目标位置已有 ${error.data.conflicts} 个同名文件${error.data.sample?`（如 ${error.data.sample.slice(0,3).join('、')}）`:''}；勾选覆盖后重试，或换一个目标路径。`;
  if(error.status===507)return '服务器磁盘剩余空间不足，请清理后重试。';
  return error.message||'操作失败，请重试。';
}

function QuotaBar({space}){
  if(!space)return null;
  const used=space.used_bytes||0,reserved=space.reserved_bytes||0,quota=space.quota_bytes||0;
  const percent=quota?Math.min(100,Math.round(((used+reserved)/quota)*1000)/10):0;
  return <div className="fh-quota" role="status" aria-label="域用量">
    <div className="fh-quota-head"><span><HardDrive size={13}/>{space.name} · 已用 <strong>{bytes(used)}</strong>{quota?` / ${bytes(quota)}`:' · 不限配额'}{reserved>0?` · 预订 ${bytes(reserved)}`:''}</span><span className="fh-quota-files">{space.file_count||0} 个文件</span></div>
    <div className={'fh-bar'+(quota&&percent>=90?' hot':'')} role="progressbar" aria-valuemin={0} aria-valuemax={100} aria-valuenow={quota?percent:0} aria-label="域配额使用比例"><i style={{width:(quota?percent:0)+'%'}}/></div>
    <small>{quota?`剩余 ${bytes(Math.max(0,quota-used-reserved))}（${percent}%）`:'配额不限；单文件上限见右侧限制'}</small>
  </div>;
}

function TaskRow({task,onPause,onResume,onRetry,onCancel}){
  const done=task.status==='done',failed=task.status==='error';
  const percent=task.total?Math.min(100,Math.round((task.received/task.total)*1000)/10):0;
  const hashing=task.status==='hashing';
  const state=hashing?`校验中 ${task.total?Math.round((task.hashProgress||0)/task.total*100):0}%`:task.status==='paused'?'已暂停':task.status==='queued'?'排队中':task.status==='committing'?'提交中':task.status==='uploading'?`上传中 ${percent}%`:done?'已完成':failed?'失败':'已取消';
  return <div className={'fh-task '+(failed?'failed':done?'done':'')} role="listitem">
    <span className="fh-task-icon">{done?<Check size={15}/>:failed?<AlertTriangle size={15}/>:<FileUp size={15}/>}</span>
    <div className="fh-task-body">
      <div className="fh-task-line"><strong>{task.path}</strong><small>{bytes(task.received)} / {bytes(task.total)}</small></div>
      <div className={'fh-bar'+(failed?' hot':'')}><i style={{width:(hashing?(task.total?Math.round((task.hashProgress||0)/task.total*100):0):percent)+'%'}}/></div>
      <div className="fh-task-meta">
        <span>{state}{task.status==='uploading'?` · ${speedText(task.speed)} · 剩余 ${etaText(task.eta)}`:''}</span>
        {task.overwrite&&<span className="fh-warn">同名文件将被覆盖</span>}
        {task.sha256&&done&&<span className="fh-ok">SHA-256 已校验</span>}
        {failed&&<span className="fh-warn" role="alert">{task.error}</span>}
      </div>
    </div>
    <div className="fh-task-actions">
      {task.status==='uploading'&&<button type="button" aria-label={'暂停上传 '+task.path} onClick={()=>onPause(task.key)}><Pause size={13}/></button>}
      {task.status==='paused'&&<button type="button" aria-label={'继续上传 '+task.path} onClick={()=>onResume(task.key)}><Play size={13}/>继续</button>}
      {failed&&<button type="button" aria-label={'重试上传 '+task.path} onClick={()=>onRetry(task.key)}><Play size={13}/>重试</button>}
      {(task.status==='paused'||failed)&&<button type="button" aria-label={'取消上传 '+task.path} onClick={()=>onCancel(task.key)}>取消</button>}
    </div>
  </div>;
}

function DownloadRow({task,onPause,onResume,onCancel}){
  const percent=task.total?Math.min(100,Math.round((task.received/task.total)*1000)/10):0;
  return <div className="fh-task download" role="listitem">
    <span className="fh-task-icon"><Download size={15}/></span>
    <div className="fh-task-body">
      <div className="fh-task-line"><strong>{task.file.path}</strong><small>{bytes(task.received)} / {bytes(task.total)}</small></div>
      <div className="fh-bar"><i style={{width:percent+'%'}}/></div>
      <div className="fh-task-meta"><span>{task.status==='paused'?(task.error||'已暂停，可继续（按 Range 续传）'):task.status==='done'?'已保存到本地':task.error?task.error:`下载中 ${percent}%`}</span></div>
    </div>
    <div className="fh-task-actions">
      {task.status==='downloading'&&<button type="button" aria-label={'暂停下载 '+task.file.path} onClick={()=>onPause(task.file.id)}><Pause size={13}/></button>}
      {task.status==='paused'&&<><button type="button" aria-label={'继续下载 '+task.file.path} onClick={()=>onResume(task.file.id)}><Play size={13}/>继续</button><button type="button" aria-label={'取消下载 '+task.file.path} onClick={()=>onCancel(task.file.id)}>取消</button></>}
      {task.status==='done'&&<button type="button" aria-label={'关闭下载记录 '+task.file.path} onClick={()=>onCancel(task.file.id)}>关闭</button>}
    </div>
  </div>;
}

function Dialog({label,children,onClose}){
  useEffect(()=>{
    const key=event=>{if(event.key==='Escape'){event.stopPropagation();onClose();}};
    addEventListener('keydown',key);
    return()=>removeEventListener('keydown',key);
  },[onClose]);
  return <div className="modal-overlay"><section className="fh-dialog" role="dialog" aria-modal="true" aria-label={label}>{children}</section></div>;
}

function QuotaDialog({value,onClose,onSubmit,busy,error}){
  const [quota,setQuota]=useState(value.quota_bytes?String(Math.round(value.quota_bytes/GIB*100)/100):'');
  const [localError,setLocalError]=useState('');
  const submit=event=>{
    event.preventDefault();
    const text=quota.trim();
    if(text===''){setLocalError('');onSubmit({quota_bytes:0});return;}
    const gib=Number(text);
    if(!Number.isFinite(gib)||gib<0){setLocalError('配额必须是非负数字（GiB）');return;}
    setLocalError('');onSubmit({quota_bytes:Math.round(gib*GIB)});
  };
  return <Dialog label="编辑域配额" onClose={onClose}><form onSubmit={submit} className="fh-form">
    <div className="fh-dialog-head"><h2>「{value.name}」的文件配额</h2><button type="button" className="icon-button" aria-label="关闭配额表单" onClick={onClose}><X size={17}/></button></div>
    <label>配额（GiB，留空表示不限）<input aria-label="域配额" inputMode="decimal" value={quota} onChange={e=>setQuota(e.target.value)} placeholder="100" autoFocus/></label>
    {(localError||error)&&<div className="error-banner" role="alert">{localError||error}</div>}
    <button className="fh-primary" type="submit" disabled={busy}>{busy?<LoaderCircle size={14} className="spin"/>:'保存配额'}</button>
  </form></Dialog>;
}

function PathDialog({title,label,hint,initial,submitText,onClose,onSubmit,busy,error}){
  const [path,setPath]=useState(initial||'');
  return <Dialog label={title} onClose={onClose}><form className="fh-form" onSubmit={e=>{e.preventDefault();onSubmit(path.trim().replace(/^\/+|\/+$/g,''));}}>
    <div className="fh-dialog-head"><h2>{title}</h2><button type="button" className="icon-button" aria-label={'关闭'+title} onClick={onClose}><X size={17}/></button></div>
    <label>{label}<input aria-label={label} required maxLength={512} value={path} onChange={e=>setPath(e.target.value)} autoFocus/>{hint&&<small>{hint}</small>}</label>
    {error&&<div className="error-banner" role="alert">{error}</div>}
    <button className="fh-primary" type="submit" disabled={busy||!path.trim()}>{busy?<LoaderCircle size={14} className="spin"/>:submitText}</button>
  </form></Dialog>;
}

function CopyDialog({item,domains,current,folder,onClose,onSubmit,busy,error}){
  const targets=domains.filter(row=>row.can_write);
  const [target,setTarget]=useState(targets.some(row=>row.code!==current)?targets.find(row=>row.code!==current).code:(targets[0]?.code||''));
  const [path,setPath]=useState(item.kind==='folder'?item.path:(folder||''));
  const [overwrite,setOverwrite]=useState(false);
  return <Dialog label="复制到" onClose={onClose}><form className="fh-form" onSubmit={e=>{e.preventDefault();onSubmit({target,path:path.trim().replace(/^\/+|\/+$/g,''),overwrite});}}>
    <div className="fh-dialog-head"><h2>复制{item.kind==='folder'?'文件夹':'文件'}</h2><button type="button" className="icon-button" aria-label="关闭复制表单" onClick={onClose}><X size={17}/></button></div>
    <p>来源：<code>{item.path}{item.kind==='folder'?'/':''}</code>。复制不传输字节：两边共享同一份内容，任一方修改时才各自分开；复制的大小计入目标域配额。</p>
    <label>目标域<select aria-label="目标域" value={target} onChange={e=>setTarget(e.target.value)}>{targets.map(row=><option key={row.code} value={row.code}>{row.name}（{row.code}）</option>)}</select>{!targets.length&&<small>你没有任何域的写权限。</small>}</label>
    <label>{item.kind==='folder'?'目标文件夹':'目标文件夹（文件名保持不变）'}<input aria-label="目标路径" maxLength={512} value={path} onChange={e=>setPath(e.target.value)} placeholder="留空为根目录"/></label>
    <label className="fh-check"><input type="checkbox" aria-label="覆盖同名文件" checked={overwrite} onChange={e=>setOverwrite(e.target.checked)}/>目标已有同名文件时覆盖（否则整个复制失败，不做部分复制）</label>
    {error&&<div className="error-banner" role="alert">{error}</div>}
    <button className="fh-primary" type="submit" disabled={busy||!target}>{busy?<LoaderCircle size={14} className="spin"/>:'复制'}</button>
  </form></Dialog>;
}

function ConfirmDialog({title,body,confirm,onClose,onConfirm,busy}){
  return <Dialog label={title} onClose={onClose}><div className="fh-form">
    <div className="fh-dialog-head"><h2>{title}</h2><button type="button" className="icon-button" aria-label="关闭确认" onClick={onClose}><X size={17}/></button></div>
    <p>{body}</p>
    <div className="fh-dialog-actions"><button type="button" className="fh-ghost" onClick={onClose} autoFocus>取消</button><button type="button" className="fh-danger" disabled={busy} onClick={onConfirm}>{busy?<LoaderCircle size={14} className="spin"/>:confirm}</button></div>
  </div></Dialog>;
}

const AGENT_KIND={repo:'仓库 Agent',default:'Default Agent',admin:'Admin Agent'};
function AgentPanel({domain,domains,mode,canAssign,onAssign,busy}){
  if(!domain)return null;
  const agents=domain.agents||[];
  return <section className="fh-card fh-agents" aria-label="可访问此域的 Agent">
    <div className="fh-card-head"><h3><Bot size={16}/>可访问「{domain.name}」的 Agent</h3><span>Agent 只能访问自己所在域的文件；把仓库 Agent 移到其他域，下一次运行起生效（同时影响知识库与信息台）。</span></div>
    {mode!=='enforce'&&<div className="fh-shadow" role="note"><AlertTriangle size={14}/><span>当前为影子模式：越域访问只记入审计、不拦截，所有 Agent 实际上仍能访问所有域。在 <code>agent-base.toml</code> 加入 <code>[namespaces] enforce = ["file-hub"]</code> 并重启后才真正隔离。</span></div>}
    <div className="fh-agent-list" role="list">{agents.map(agent=><div className="fh-agent" role="listitem" key={agent.kind+agent.id}>
      <span className="fh-agent-kind">{AGENT_KIND[agent.kind]||agent.kind}</span>
      <div className="fh-agent-main"><strong title={agent.origin||agent.name}>{agent.name}</strong><small>{agent.note||(agent.origin?agent.origin:'')}{agent.kind==='repo'&&!agent.enabled?' · 已停用':''}</small></div>
      <span className="fh-agent-rights">{(agent.rights||[]).includes('manage')?'所有域 · 管理':(agent.rights||[]).includes('write')?'读写':'只读'}</span>
      {agent.kind==='repo'&&canAssign&&domains.length>1&&<label className="fh-agent-move">移到<select aria-label={'把 '+agent.name+' 移到其他域'} value={domain.code} disabled={busy} onChange={e=>onAssign(agent,e.target.value)}>{domains.map(row=><option key={row.code} value={row.code}>{row.name}</option>)}</select></label>}
    </div>)}{!agents.some(agent=>agent.kind==='repo')&&<p className="fh-hint">还没有仓库 Agent 属于这个域。</p>}</div>
  </section>;
}

export default function FilesPage({token,onOpenNav}){
  const params=new URLSearchParams(location.search);
  const [status,setStatus]=useState(null),[fatal,setFatal]=useState('');
  const [domain,setDomain]=useState(()=>params.get('domain')||params.get('space')||'');
  const [folder,setFolder]=useState(()=>(params.get('folder')||'').replace(/^\/+|\/+$/g,''));
  const [items,setItems]=useState([]),[folders,setFolders]=useState([]),[total,setTotal]=useState(0),[nextOffset,setNextOffset]=useState(null),[offset,setOffset]=useState(0);
  const [search,setSearch]=useState(''),[query,setQuery]=useState(''),[sort,setSort]=useState('name'),[order,setOrder]=useState('asc');
  const [loading,setLoading]=useState(true),[error,setError]=useState(''),[notice,setNotice]=useState('');
  const [tasks,setTasks]=useState([]),[downloads,setDownloads]=useState([]),[pending,setPending]=useState([]);
  const [drag,setDrag]=useState(false);
  const [quotaForm,setQuotaForm]=useState(null),[pathForm,setPathForm]=useState(null),[copyForm,setCopyForm]=useState(null),[confirm,setConfirm]=useState(null);
  const [preview,setPreview]=useState(null);
  const [dialogError,setDialogError]=useState(''),[busy,setBusy]=useState(false);
  const [canResume,setCanResume]=useState(false);

  const tasksRef=useRef(new Map()),downloadsRef=useRef(new Map());
  const pumping=useRef(false),runTaskRef=useRef(null),abortRef=useRef(null);
  const fileInput=useRef(null),folderInput=useRef(null),resumeInput=useRef(null),resumeKey=useRef(null),downloadAbort=useRef(new Map()),tokenRef=useRef(token);
  tokenRef.current=token;

  const auth=useCallback(extra=>domainHeaders({...(tokenRef.current?{Authorization:'Bearer '+tokenRef.current}:{}),...extra}),[]);
  // The File Hub error payload is {error, code, status, ...details}; `api()`
  // only reads FastAPI's `detail`, so this page keeps the full body so 413
  // quota details and 403 reasons can be shown verbatim.
  const request=useCallback(async(path,options={})=>{
    const {method='GET',body,signal,headers={},root='/api/files'}=options;
    const response=await fetch(root+(path.startsWith('?')||!path?'':'/')+path,{method,signal,credentials:'same-origin',cache:'no-store',
      headers:{...(body!==undefined?{'Content-Type':'application/json'}:{}),...auth(),...headers},
      body:body===undefined?undefined:JSON.stringify(body)});
    if(!response.ok)throw failure(response,await payloadOf(response));
    if(response.status===204)return null;
    return response.json();
  },[auth]);

  const syncDownloads=()=>setDownloads([...downloadsRef.current.values()]);
  const syncPending=()=>setPending(readStored());
  const updateTask=useCallback((key,patch)=>{
    const task=tasksRef.current.get(key);if(!task)return;
    Object.assign(task,patch);setTasks([...tasksRef.current.values()]);
  },[]);

  const loadStatus=useCallback(async()=>{
    const value=await request('status');
    setStatus(value);
    const list=value.domains||[];
    setDomain(current=>list.some(item=>item.code===current)?current:(list.find(item=>item.default)||list[0])?.code||'');
    return value;
  },[request]);

  const loadFiles=useCallback(async()=>{
    if(!domain)return;
    setLoading(true);setError('');
    try{
      const value=await request('?domain='+encodeURIComponent(domain)+'&folder='+encodeURIComponent(folder)+'&query='+encodeURIComponent(query)+'&offset='+offset+'&limit='+PAGE_SIZE);
      setItems(value.items||[]);setFolders(value.folders||[]);setTotal(value.total||0);setNextOffset(value.next_offset===undefined?null:value.next_offset);
    }catch(failure){
      setItems([]);setFolders([]);setTotal(0);setNextOffset(null);
      if(failure?.code==='folder_not_found'&&folder){setFolder(parentOf(folder));return;}
      setError(describe(failure));
    }
    finally{setLoading(false);}
  },[domain,folder,query,offset,request]);

  useEffect(()=>{
    // A transient status failure (busy server, restart) is retried before the
    // page reports the service as unavailable.
    let alive=true;
    const attempt=tries=>loadStatus().then(()=>alive&&setFatal('')).catch(failure=>{
      if(!alive)return;
      if(tries>0&&!(failure?.status>=400&&failure?.status<500))setTimeout(()=>alive&&attempt(tries-1),1000);
      else setFatal(describe(failure));
    });
    attempt(2);
    setCanResume(typeof window.showSaveFilePicker==='function');setPending(readStored());
    return ()=>{alive=false;};
  },[loadStatus]);
  useEffect(()=>{loadFiles();},[loadFiles]);
  useEffect(()=>{if(domain)history.replaceState(null,'','/files?domain='+encodeURIComponent(domain)+(folder?'&folder='+encodeURIComponent(folder):''));},[domain,folder]);
  useEffect(()=>{const timer=setTimeout(()=>{setQuery(search.trim());setOffset(0);},320);return()=>clearTimeout(timer);},[search]);
  useEffect(()=>{const before=e=>{const active=[...tasksRef.current.values()].some(task=>['uploading','hashing','queued'].includes(task.status));if(!active)return;e.preventDefault();e.returnValue='';};addEventListener('beforeunload',before);return()=>removeEventListener('beforeunload',before);},[]);
  useEffect(()=>()=>{for(const controller of downloadAbort.current.values())controller.abort();},[]);

  const domains=status?.domains||[];
  const currentDomain=domains.find(item=>item.code===domain)||null;
  const canWrite=!!currentDomain?.can_write,canDelete=!!currentDomain?.can_delete,canManage=!!currentDomain?.can_manage_quota;
  const maxFile=status?.limits?.max_file_bytes||10*GIB;
  const openFolder=path=>{setFolder(path);setOffset(0);setSearch('');setQuery('');};
  const switchDomain=code=>{setDomain(code);setFolder('');setOffset(0);};
  const crumbs=folder?folder.split('/').map((name,index,list)=>({name,path:list.slice(0,index+1).join('/')})):[];

  const visible=useMemo(()=>{
    const list=[...items],direction=order==='asc'?1:-1;
    const value=sort==='size'?file=>file.size:sort==='updated'?file=>file.updated:file=>file.path.toLowerCase();
    return list.sort((a,b)=>{const x=value(a),y=value(b);return x<y?-direction:x>y?direction:0;});
  },[items,sort,order]);
  const refresh=()=>Promise.all([loadFiles(),loadStatus().catch(()=>{})]);

  // ---- upload engine -------------------------------------------------------
  const headOffset=async uploadId=>{
    const response=await fetch('/api/files/uploads/'+uploadId,{method:'HEAD',credentials:'same-origin',cache:'no-store',headers:auth()});
    if(!response.ok)throw failure(response,await payloadOf(response));
    const value=Number(response.headers.get('Upload-Offset'));
    return Number.isFinite(value)?value:0;
  };

  const runTask=async key=>{
    const task=tasksRef.current.get(key);
    if(!task||task.status!=='queued')return;
    const controller=new AbortController();
    abortRef.current=controller;
    let received=task.received||0;
    try{
      let checksum=task.sha256||'';
      if(!checksum&&task.total<=HASH_LIMIT){
        updateTask(key,{status:'hashing',hashProgress:0});
        checksum=await sha256File(task.file,value=>updateTask(key,{hashProgress:value}),controller.signal);
        updateTask(key,{sha256:checksum});
      }
      if(!task.uploadId){
        const created=await request('uploads',{method:'POST',body:{domain:task.domain,path:task.path,size:task.total,mime:task.file.type||'application/octet-stream',...(checksum?{sha256:checksum}:{}),idempotency_key:task.key}});
        task.uploadId=created.upload_id||created.id;
        rememberUpload({uploadId:task.uploadId,space:task.domain,path:task.path,name:task.name,size:task.total,lastModified:task.file.lastModified||0,sha256:checksum});
        syncPending();
        updateTask(key,{uploadId:task.uploadId});
      }
      updateTask(key,{status:'uploading'});
      received=await headOffset(task.uploadId);
      updateTask(key,{received});
      let base=received,baseAt=Date.now(),mismatches=0;
      while(received<task.total){
        const current=tasksRef.current.get(key);
        if(!current||current.status!=='uploading')return;
        const end=Math.min(received+CHUNK,task.total);
        const response=await fetch('/api/files/uploads/'+task.uploadId,{method:'PUT',credentials:'same-origin',cache:'no-store',signal:controller.signal,
          headers:auth({'Upload-Offset':String(received),'Content-Type':'application/octet-stream'}),body:task.file.slice(received,end)});
        if(!response.ok){
          const payload=await payloadOf(response);
          if(response.status===409&&payload?.code==='upload_offset_mismatch'){
            // The server's ``received`` is authoritative: never resend bytes it
            // already stored, and stop if the offset cannot converge.
            mismatches+=1;
            if(mismatches>5)throw failure(response,payload);
            received=typeof payload.received==='number'?payload.received:await headOffset(task.uploadId);
            base=received;baseAt=Date.now();updateTask(key,{received});continue;
          }
          throw failure(response,payload);
        }
        const value=await response.json();
        mismatches=0;
        received=typeof value.received==='number'?value.received:end;
        const now=Date.now(),elapsed=(now-baseAt)/1000;
        if(elapsed>=0.3&&received>base){
          const speed=(received-base)/elapsed;
          base=received;baseAt=now;
          updateTask(key,{received,speed,eta:speed>0?Math.round((task.total-received)/speed):null});
        }else updateTask(key,{received});
      }
      updateTask(key,{status:'committing'});
      const file=await request('uploads/'+task.uploadId+'/commit',{method:'POST'});
      if(checksum&&file.sha256&&file.sha256!==checksum)throw Object.assign(new Error('服务端返回的 SHA-256 与本地校验不一致'),{status:409,code:'checksum_mismatch'});
      updateTask(key,{status:'done',received:task.total,speed:0,eta:0,sha256:file.sha256||checksum});
      forgetUpload(task.uploadId);syncPending();
      setNotice(`「${task.path}」已上传${file.revision>1?`（覆盖为 v${file.revision}）`:''}`);
      await refresh();
      setTimeout(()=>{tasksRef.current.delete(key);setTasks([...tasksRef.current.values()]);},5000);
    }catch(failure){
      if(failure?.name==='AbortError'){
        const current=tasksRef.current.get(key);
        if(current&&current.status==='uploading')updateTask(key,{status:'paused',speed:0});
        return;
      }
      updateTask(key,{status:'error',error:describe(failure)});
      if(failure?.status===404&&task.uploadId){forgetUpload(task.uploadId);syncPending();}
      if([401,403].includes(failure?.status))loadStatus().catch(()=>{});
      loadFiles();
    }finally{
      if(abortRef.current===controller)abortRef.current=null;
    }
  };
  runTaskRef.current=runTask;

  const pump=useCallback(async()=>{
    if(pumping.current)return;
    pumping.current=true;
    try{
      while(true){
        const next=[...tasksRef.current.values()].find(task=>task.status==='queued');
        if(!next)break;
        await runTaskRef.current(next.key);
      }
    }finally{pumping.current=false;}
  },[]);

  const addFiles=files=>{
    if(!canWrite||!domain)return;
    const existing=new Set(items.map(item=>item.path));
    let rejected='';
    for(const file of files||[]){
      if(file.size>maxFile){rejected=`「${file.name}」超过单文件上限 ${bytes(maxFile)}，已跳过。`;continue;}
      const key=(globalThis.crypto?.randomUUID?.()||('u-'+Date.now()+'-'+Math.random().toString(36).slice(2)));
      const relative=(file.webkitRelativePath||file.name).replace(/^\/+/,'');
      const path=folder?folder+'/'+relative:relative;
      tasksRef.current.set(key,{key,file,name:file.name,path,domain,total:file.size,received:0,status:'queued',sha256:'',hashProgress:0,error:'',overwrite:existing.has(path),speed:0,eta:null});
    }
    setTasks([...tasksRef.current.values()]);
    setError(rejected);
    pump();
  };

  const pauseUpload=key=>{updateTask(key,{status:'paused',speed:0});abortRef.current?.abort();};
  const resumeUpload=key=>{updateTask(key,{status:'queued',error:''});pump();};
  // A failed chunk keeps its durable session, so retry resumes from the
  // server offset instead of restarting the whole file.
  const retryUpload=key=>{updateTask(key,{status:'queued',error:'',speed:0,received:0});pump();};
  const cancelUpload=async key=>{
    const task=tasksRef.current.get(key);
    updateTask(key,{status:'canceled',speed:0});
    abortRef.current?.abort();
    if(task?.uploadId){forgetUpload(task.uploadId);syncPending();try{await request('uploads/'+task.uploadId,{method:'DELETE'});}catch{}}
    tasksRef.current.delete(key);setTasks([...tasksRef.current.values()]);
  };

  const resumeRequested=()=>{
    if(!pending.length)return;
    resumeKey.current=pending[pending.length-1].uploadId;
    resumeInput.current.value='';
    resumeInput.current.click();
  };
  const resumeChosen=event=>{
    const file=event.target.files?.[0];event.target.value='';
    if(!file)return;
    const record=readStored().find(item=>item.uploadId===resumeKey.current);
    resumeKey.current=null;
    if(!record)return;
    if(file.name!==record.name||file.size!==record.size){
      setError(`选择的文件与待恢复记录不一致：需要「${record.name}」（${bytes(record.size)}）。`);
      return;
    }
    loadStatus().then(()=>setDomain(record.space)).catch(()=>{});
    const key=(globalThis.crypto?.randomUUID?.()||('r-'+Date.now()));
    tasksRef.current.set(key,{key,file,name:record.name,path:record.path,domain:record.space,total:record.size,received:0,status:'queued',sha256:record.sha256||'',hashProgress:0,error:'',overwrite:false,speed:0,eta:null,uploadId:record.uploadId});
    setTasks([...tasksRef.current.values()]);setNotice(`继续上次未完成的上传：${record.path}`);pump();
  };

  // ---- download engine -----------------------------------------------------
  const beginPull=async(task,handle,controller)=>{
    const writable=task.writable||await handle.createWritable();
    task.writable=writable;
    const start=task.offset||0;
    try{
      const response=await fetch('/api/files/'+task.file.id+'/download',{credentials:'same-origin',cache:'no-store',signal:controller.signal,
        headers:auth(start?{Range:'bytes='+start+'-'}:{})});
      if(!response.ok)throw failure(response,await payloadOf(response));
      if(start&&response.status!==206)throw new Error('服务端未按断点范围返回，已停止本次下载。');
      const range=response.headers.get('content-range')||'';
      const match=/bytes\s+(\d+)-(\d+)\/(\d+)/i.exec(range);
      const total=match?Number(match[3]):task.file.size;
      task.total=total;
      let received=start;
      const reader=response.body.getReader();
      while(true){
        const {value,done}=await reader.read();
        if(done)break;
        if(controller.signal.aborted)throw Object.assign(new Error('aborted'),{name:'AbortError'});
        await writable.write(value);
        received+=value.byteLength;task.offset=received;task.received=received;
        syncDownloads();
      }
      if(received<total){
        task.status='paused';task.error='连接中断，可继续下载（按 Range 从已保存字节续传）';syncDownloads();return;
      }
      await writable.close();task.status='done';task.error='';task.writable=null;syncDownloads();
      setNotice(`「${task.file.path}」已下载完成`);
    }catch(failure){
      if(failure?.name==='AbortError'){task.status='paused';task.error='';syncDownloads();return;}
      task.status='error';task.error=describe(failure);syncDownloads();
    }
  };
  const downloadFile=async file=>{
    if(!('showSaveFilePicker' in window)){
      const anchor=document.createElement('a');anchor.href='/api/files/'+file.id+'/download';anchor.download=file.name||'download';document.body.appendChild(anchor);anchor.click();anchor.remove();
      setNotice('当前浏览器不支持网页内断点下载，已交给浏览器直接下载（服务端支持 Range 续传）。');return;
    }
    let handle;
    try{handle=await window.showSaveFilePicker({suggestedName:file.name||'download'});}
    catch(failure){if(failure?.name!=='AbortError')setError('无法创建本地文件：'+(failure.message||'未知错误'));return;}
    const task={file,total:file.size,received:0,offset:0,status:'downloading',writable:null,fileHandle:handle,error:''};
    downloadsRef.current.set(file.id,task);syncDownloads();
    const controller=new AbortController();downloadAbort.current.set(file.id,controller);
    beginPull(task,handle,controller);
  };
  const pauseDownload=id=>{downloadAbort.current.get(id)?.abort();const task=downloadsRef.current.get(id);if(task&&task.status==='downloading'){task.status='paused';syncDownloads();}};
  const resumeDownload=id=>{
    const task=downloadsRef.current.get(id);
    if(!task)return;
    if(!task.writable||!task.fileHandle){task.status='error';task.error='暂停后无法继续：请重新开始下载。';syncDownloads();return;}
    const controller=new AbortController();downloadAbort.current.set(id,controller);
    task.status='downloading';task.error='';syncDownloads();
    beginPull(task,task.fileHandle,controller);
  };
  const cancelDownload=id=>{downloadAbort.current.get(id)?.abort();downloadAbort.current.delete(id);const task=downloadsRef.current.get(id);if(task?.writable){task.writable.abort().catch(()=>{});}downloadsRef.current.delete(id);syncDownloads();};

  // ---- file and folder actions ---------------------------------------------
  const openPreview=async file=>{
    if(!previewable(file.mime))return;
    const kind=kindOf(file.mime);
    setPreview({file,kind,loading:kind==='text',text:'',error:'',truncated:false});
    if(kind!=='text')return;
    try{
      const response=await fetch('/api/files/'+file.id+'/download?inline=1',{credentials:'same-origin',cache:'no-store',headers:auth({'Range':'bytes=0-'+(PREVIEW_LIMIT-1)})});
      if(!response.ok)throw failure(response,await payloadOf(response));
      const text=await response.text();
      setPreview({file,kind,loading:false,text,error:'',truncated:file.size>PREVIEW_LIMIT});
    }catch(failure){setPreview({file,kind,loading:false,text:'',error:describe(failure),truncated:false});}
  };

  const act=async(work,done)=>{
    setBusy(true);setDialogError('');
    try{const value=await work();setPathForm(null);setCopyForm(null);setConfirm(null);setQuotaForm(null);if(done)setNotice(done(value));await refresh();}
    catch(failure){setDialogError(describe(failure));}
    finally{setBusy(false);}
  };
  const submitPath=path=>{
    const problem=pathProblem(path);
    if(problem){setDialogError(problem);return;}
    const form=pathForm;
    if(form.mode==='mkdir')return act(()=>request('folders',{method:'POST',body:{domain,path}}),()=>`已新建文件夹「${path}」`);
    if(form.mode==='move-file')return act(()=>request(form.item.id,{method:'PATCH',body:{path}}),()=>'文件已移动');
    return act(()=>request('folders/move',{method:'POST',body:{domain,from:form.item.path,to:path}}),value=>`文件夹已移动到「${path}」（${value.files} 个文件）`);
  };
  const submitCopy=({target,path,overwrite})=>{
    const item=copyForm;
    if(path){const problem=pathProblem(path);if(problem){setDialogError(problem);return;}}
    const body=item.kind==='folder'?{from_domain:domain,folder:item.path,to_domain:target,to_path:path,overwrite}:{file_id:item.id,to_domain:target,to_path:path?path+'/':'',overwrite};
    return act(()=>request('copy',{method:'POST',body}),value=>`已复制 ${value.files} 个文件到「${target}」${path?'/'+path:''}（共享内容，未传输字节）`);
  };
  const removeItem=item=>item.kind==='folder'
    ?act(()=>request('folders?domain='+encodeURIComponent(domain)+'&path='+encodeURIComponent(item.path),{method:'DELETE'}),value=>`已删除文件夹「${item.path}」（${value.files} 个文件）`)
    :act(()=>request(item.id,{method:'DELETE'}),()=>`已删除「${item.path}」`);
  const submitQuota=value=>act(()=>request('spaces/'+quotaForm.space_id,{method:'PUT',body:value}),()=>'配额已保存');
  const assignAgent=async(agent,code)=>{
    if(code===domain)return;
    setBusy(true);setError('');
    try{
      await request('repos/'+encodeURIComponent(agent.id)+'/domain',{root:'/api',method:'PUT',body:{domain:code}});
      setNotice(`「${agent.name}」已移到域「${code}」，下一次运行起生效`);await loadStatus();
    }catch(failure){setError(describe(failure));}
    finally{setBusy(false);}
  };

  const limits=`单文件上限 ${bytes(maxFile)}${status?.limits?.inline_put_bytes?` · 单次直传 ${bytes(status.limits.inline_put_bytes)}`:''}`;
  const hasActive=[...tasksRef.current.values()].some(task=>['uploading','hashing','queued','committing'].includes(task.status));
  const quotaSource=currentDomain?{...currentDomain,name:currentDomain.name}:null;

  if(fatal)return <main className="main-panel fh-panel">
    <header className="topbar"><button className="icon-button mobile-only" aria-label="打开侧栏" onClick={onOpenNav}><Menu size={20}/></button><div className="conversation-heading"><div className="breadcrumb">项目空间<ChevronRight size={12}/><span>文件</span></div><div className="title-row"><h1>文件中转站</h1></div></div></header>
    <div className="fh-scroll"><div className="fh-empty" role="alert"><AlertTriangle size={30}/><h3>文件服务暂不可用</h3><p>{fatal}</p><button className="fh-primary" onClick={()=>loadStatus().then(()=>setFatal('')).catch(failure=>setFatal(describe(failure)))}><RefreshCw size={14}/>重试</button></div>
      {pending.length>0&&<div className="fh-resume" role="group" aria-label="待恢复的上传">
        <div><strong>有 {pending.length} 个未完成的上传</strong><small>上传会话仍保存在服务端，未丢失；服务恢复后点「重试」，再重新选择同一文件即可从断点继续。</small></div>
      </div>}
    </div>
  </main>;

  return <main className="main-panel fh-panel">
    <header className="topbar">
      <button className="icon-button mobile-only" aria-label="打开侧栏" onClick={onOpenNav}><Menu size={20}/></button>
      <div className="conversation-heading"><div className="breadcrumb">项目空间<ChevronRight size={12}/><span>文件</span></div><div className="title-row"><h1>文件中转站</h1></div></div>
      <div className="topbar-actions"><span className="fh-limits">{limits}</span><button className="icon-button" aria-label="刷新文件列表" disabled={loading} onClick={refresh}><RefreshCw size={16}/></button></div>
    </header>
    <div className="fh-scroll">
      <div className="fh-intro">
        <div><span className="eyebrow">FILE HUB</span><h2>按域存放，用文件夹组织。</h2><p>每个域一块文件区，只有该域的成员和 Agent 能访问；有权限时可把文件复制到其他域（共享内容，不重复上传）。</p></div>
        <div className="fh-space-select">
          <label>当前域<select aria-label="切换域" value={domain} onChange={e=>switchDomain(e.target.value)} disabled={!status}>{domains.map(item=><option key={item.code} value={item.code}>{item.name}{item.state!=='active'?'（只读）':''}</option>)}</select></label>
          {canManage&&currentDomain&&<button className="icon-button" aria-label="编辑域配额" title="域配额" onClick={()=>{setDialogError('');setQuotaForm(quotaSource);}}><Settings2 size={16}/></button>}
        </div>
      </div>

      <QuotaBar space={currentDomain}/>

      {!canWrite&&<div className="fh-connect" role="status"><strong>当前为只读浏览</strong><p>上传、移动和删除需要该域的写权限：本机工作区请在侧栏「本机引导」连接，或使用在该域具备 <code>file.write</code> 权限的账号登录。</p></div>}
      {error&&<div className="error-banner" role="alert"><span>{error}</span><button className="icon-button" aria-label="关闭文件错误" onClick={()=>setError('')}><X size={14}/></button></div>}
      {notice&&<div className="fh-notice" role="status"><Check size={14}/><span>{notice}</span><button className="icon-button" aria-label="关闭操作提示" onClick={()=>setNotice('')}><X size={13}/></button></div>}

      <section className="fh-card" aria-label="上传">
        <div className="fh-card-head"><h3><FileUp size={16}/>上传</h3><span>{canWrite?'拖拽文件到此处，或选择文件/文件夹；多个文件按顺序逐个上传。':'只读模式：没有 file.write 权限。'}</span></div>
        <div className={'fh-drop'+(drag?' over':'')}
          onDragOver={event=>{if(!canWrite)return;event.preventDefault();setDrag(true);}}
          onDragLeave={()=>setDrag(false)}
          onDrop={event=>{event.preventDefault();setDrag(false);if(!canWrite)return;addFiles([...(event.dataTransfer?.files||[])]);}}>
          <Upload size={22}/>
          <div><strong>{domain?`上传到「${currentDomain?.name||domain}」/${folder}`:'选择域后上传'}</strong><small>单文件 ≤ {bytes(maxFile)}；分片 {bytes(CHUNK)} 串行发送，不把整个文件读入内存。上传文件夹会保留其目录结构。</small></div>
          <button type="button" className="fh-ghost" disabled={!canWrite||!domain} onClick={()=>{folderInput.current.value='';folderInput.current.click();}}><FolderUp size={13}/>选择文件夹</button>
          <button type="button" className="fh-primary" disabled={!canWrite||!domain} onClick={()=>{fileInput.current.value='';fileInput.current.click();}}>选择文件</button>
          <input ref={fileInput} type="file" multiple aria-label="选择要上传的文件" className="fh-hidden-input" onChange={event=>{addFiles([...(event.target.files||[])]);event.target.value='';}}/>
          <input ref={folderInput} type="file" webkitdirectory="" directory="" multiple aria-label="选择要上传的文件夹" className="fh-hidden-input" onChange={event=>{addFiles([...(event.target.files||[])]);event.target.value='';}}/>
        </div>
        {pending.length>0&&<div className="fh-resume" role="group" aria-label="待恢复的上传">
          <div><strong>有 {pending.length} 个未完成的上传</strong><small>刷新或断网不会丢失上传会话；重新选择同一文件即可从服务端已收字节继续。</small></div>
          <div className="fh-resume-actions"><button type="button" className="fh-primary" onClick={resumeRequested} disabled={!canWrite}>继续上传</button><button type="button" className="fh-ghost" onClick={()=>{pending.forEach(item=>forgetUpload(item.uploadId));syncPending();}}>放弃</button></div>
          <input ref={resumeInput} type="file" aria-label="选择要恢复的文件" className="fh-hidden-input" onChange={resumeChosen}/>
        </div>}
        {(tasks.length>0||downloads.length>0)&&<div className="fh-tasks" role="list" aria-label="传输任务">
          {tasks.map(task=><TaskRow key={task.key} task={task} onPause={pauseUpload} onResume={resumeUpload} onRetry={retryUpload} onCancel={cancelUpload}/>)}
          {downloads.map(task=><DownloadRow key={'d'+task.file.id} task={task} onPause={pauseDownload} onResume={resumeDownload} onCancel={cancelDownload}/>)}
        </div>}
      </section>

      <section className="fh-card" aria-label="文件列表">
        <div className="fh-list-head">
          <nav className="fh-crumbs" aria-label="当前位置">
            <button type="button" onClick={()=>openFolder('')} className={folder?'':'current'}><HardDrive size={14}/>{currentDomain?.name||domain||'—'}</button>
            {crumbs.map(crumb=><React.Fragment key={crumb.path}><ChevronRight size={12}/><button type="button" className={crumb.path===folder?'current':''} onClick={()=>openFolder(crumb.path)}>{crumb.name}</button></React.Fragment>)}
            <span className="fh-count">{query?`${total} 个匹配`:`${folders.length} 个文件夹 · ${total} 个文件`}</span>
          </nav>
          <div className="fh-toolbar">
            <label className="fh-search"><Search size={14}/><input aria-label="搜索文件" placeholder="在此文件夹下搜索…" value={search} onChange={event=>setSearch(event.target.value)}/></label>
            <label className="fh-sort">排序<select aria-label="排序方式" value={sort} onChange={event=>setSort(event.target.value)}><option value="name">名称</option><option value="size">大小</option><option value="updated">更新时间</option></select><select aria-label="排序方向" value={order} onChange={event=>setOrder(event.target.value)}><option value="asc">升序</option><option value="desc">降序</option></select></label>
            {canWrite&&<button type="button" className="fh-ghost" aria-label="新建文件夹" onClick={()=>{setDialogError('');setPathForm({mode:'mkdir',initial:folder?folder+'/':''});}}><FolderPlus size={13}/>新建文件夹</button>}
          </div>
        </div>
        <p className="fh-hint">{query?'搜索结果包含所有子文件夹中的文件。':'排序作用于当前页的文件（服务端按路径分页）；文件夹始终排在前面。'}{canResume?'':' 当前浏览器不支持网页内断点下载，下载将交给浏览器直接处理（服务端仍支持 Range）。'}</p>
        {loading?<div className="fh-loading" role="status"><LoaderCircle size={20} className="spin"/>正在读取文件…</div>
          :!visible.length&&!folders.length?<div className="fh-empty">{query?<><Search size={28}/><h3>没有匹配的文件</h3><p>换一个关键词，或清空搜索查看全部文件。</p></>:<><FolderOpen size={28}/><h3>{folder?'这个文件夹是空的':'这个域还没有文件'}</h3><p>{canWrite?'拖拽文件到上方区域，或点击「选择文件」开始上传。':'有写权限的成员上传后，文件会显示在这里。'}</p></>}</div>
          :<div className="fh-list" role="list">
            {!query&&folders.map(item=><div className="fh-file fh-folder" role="listitem" key={'f:'+item.path}>
              <span className="fh-file-icon"><Folder size={17}/></span>
              <button type="button" className="fh-file-main fh-folder-open" aria-label={'打开文件夹 '+item.path} onClick={()=>openFolder(item.path)}><strong title={item.path}>{item.name}/</strong><small>文件夹</small></button>
              <div className="fh-file-actions">
                <button type="button" aria-label={'复制文件夹 '+item.path} title="复制到其他位置或域" onClick={()=>{setDialogError('');setCopyForm({...item,kind:'folder'});}}><Copy size={13}/>复制</button>
                {canWrite&&<button type="button" aria-label={'移动文件夹 '+item.path} title="移动或重命名" onClick={()=>{setDialogError('');setPathForm({mode:'move-folder',item,initial:item.path});}}><Pencil size={13}/>移动</button>}
                {canDelete&&<button type="button" aria-label={'删除文件夹 '+item.path} title="删除" onClick={()=>{setDialogError('');setConfirm({...item,kind:'folder'});}}><Trash2 size={13}/>删除</button>}
              </div>
            </div>)}
            {visible.map(file=><div className="fh-file" role="listitem" key={file.id}>
              <span className="fh-file-icon">{iconFor(file.mime)}</span>
              <div className="fh-file-main">
                <strong title={file.path}>{query||!folder?file.path:file.name}</strong>
                <small>{bytes(file.size)} · {file.mime||'application/octet-stream'} · v{file.revision} · {stamp(file.updated)}{file.uploader?` · ${file.uploader}`:''}</small>
              </div>
              <div className="fh-file-actions">
                {previewable(file.mime)&&<button type="button" aria-label={'预览 '+file.path} title="预览" onClick={()=>openPreview(file)}>预览</button>}
                <button type="button" aria-label={'下载 '+file.path} title="下载" onClick={()=>downloadFile(file)}><Download size={13}/>下载</button>
                <button type="button" aria-label={'复制 '+file.path} title="复制到其他位置或域" onClick={()=>{setDialogError('');setCopyForm({...file,kind:'file'});}}><Copy size={13}/>复制</button>
                {canWrite&&<button type="button" aria-label={'移动 '+file.path} title="移动或重命名" onClick={()=>{setDialogError('');setPathForm({mode:'move-file',item:file,initial:file.path});}}><Pencil size={13}/>移动</button>}
                {canDelete&&<button type="button" aria-label={'删除 '+file.path} title="删除" onClick={()=>{setDialogError('');setConfirm({...file,kind:'file'});}}><Trash2 size={13}/>删除</button>}
              </div>
            </div>)}
          </div>}
        <div className="fh-pagination">
          <span>{total?`文件第 ${offset+1}–${offset+items.length} 个，共 ${total} 个`:'共 0 个文件'}</span>
          <div><button type="button" disabled={!offset} onClick={()=>setOffset(Math.max(0,offset-PAGE_SIZE))}>上一页</button><button type="button" disabled={nextOffset===null} onClick={()=>setOffset(nextOffset||0)}>下一页</button></div>
        </div>
      </section>

      <AgentPanel domain={currentDomain} domains={domains} mode={status?.namespace_mode} canAssign={!!status?.can_assign_agents} onAssign={assignAgent} busy={busy}/>
      {hasActive&&<p className="fh-foot-note">上传过程中请不要关闭页面；中断后可在「待恢复的上传」继续。</p>}
    </div>

    {quotaForm&&<QuotaDialog value={quotaForm} busy={busy} error={dialogError} onClose={()=>setQuotaForm(null)} onSubmit={submitQuota}/>}
    {pathForm&&<PathDialog title={pathForm.mode==='mkdir'?'新建文件夹':pathForm.mode==='move-file'?'移动 / 重命名文件':'移动 / 重命名文件夹'} label={pathForm.mode==='mkdir'?'文件夹路径':'新路径'}
      hint={pathForm.mode==='mkdir'?'相对当前域根目录，可一次建多级，如 reports/2026':pathForm.mode==='move-folder'?'整个文件夹（含子文件夹）一起移动，只改元数据，不复制内容。':'相对路径，使用 / 分隔；同目录修改最后一段即为重命名。'}
      initial={pathForm.initial} submitText={pathForm.mode==='mkdir'?'新建':'保存'} busy={busy} error={dialogError} onClose={()=>setPathForm(null)} onSubmit={submitPath}/>}
    {copyForm&&<CopyDialog item={copyForm} domains={domains} current={domain} folder={folder} busy={busy} error={dialogError} onClose={()=>setCopyForm(null)} onSubmit={submitCopy}/>}
    {confirm&&<ConfirmDialog title={confirm.kind==='folder'?'删除文件夹':'删除文件'} confirm="删除" busy={busy} body={confirm.kind==='folder'?<>确定删除文件夹「{confirm.path}」及其中的全部文件和子文件夹？此操作不可撤销。</>:<>确定删除「{confirm.path}」？文件内容会从该域中移除，此操作不可撤销。</>} onClose={()=>setConfirm(null)} onConfirm={()=>removeItem(confirm)}/>}
    {preview&&<Dialog label={'预览 '+preview.file.path} onClose={()=>setPreview(null)}><div className="fh-form fh-preview">
      <div className="fh-dialog-head"><h2 title={preview.file.path}>{preview.file.path}</h2><button type="button" className="icon-button" aria-label="关闭预览" onClick={()=>setPreview(null)}><X size={17}/></button></div>
      <p>{bytes(preview.file.size)} · {preview.file.mime} · v{preview.file.revision}</p>
      {preview.loading?<div className="fh-loading"><LoaderCircle size={18} className="spin"/>正在读取内容…</div>
        :preview.error?<div className="error-banner" role="alert">{preview.error}</div>
        :preview.kind==='image'?<img className="fh-preview-image" alt={preview.file.name} src={'/api/files/'+preview.file.id+'/download?inline=1'} onError={()=>setPreview(current=>current?{...current,error:'图片预览需要浏览器会话，请下载后查看。'}:current)}/>
        :preview.kind==='pdf'?<iframe className="fh-preview-frame" title="PDF 预览" src={'/api/files/'+preview.file.id+'/download?inline=1'}/>
        :<><pre className="fh-preview-text" aria-label="文本预览">{preview.text||'（空文件）'}</pre>{preview.truncated&&<small>仅预览前 {bytes(PREVIEW_LIMIT)}；完整内容请下载。</small>}</>}
      <div className="fh-dialog-actions"><button type="button" className="fh-ghost" onClick={()=>setPreview(null)}>关闭</button><button type="button" className="fh-primary" onClick={()=>downloadFile(preview.file)}><Download size={13}/>下载原文件</button></div>
    </div></Dialog>}
  </main>;
}
