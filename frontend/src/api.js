let clientKeySequence=0;

export function newClientKey(cryptoApi=globalThis.crypto){
  if(typeof cryptoApi?.randomUUID==='function'){
    try{return cryptoApi.randomUUID();}catch{}
  }
  if(typeof cryptoApi?.getRandomValues==='function'){
    try{
      const bytes=new Uint8Array(16);cryptoApi.getRandomValues(bytes);
      return 'msg-'+Array.from(bytes,value=>value.toString(16).padStart(2,'0')).join('');
    }catch{}
  }
  clientKeySequence+=1;
  const random=()=>Math.random().toString(36).slice(2);
  return ['msg',Date.now().toString(36),clientKeySequence.toString(36),random(),random()].join('-');
}

export async function copyText(text){
  try{
    if(typeof navigator.clipboard?.writeText==='function'){await navigator.clipboard.writeText(text);return true;}
  }catch{}
  let area;
  try{
    area=document.createElement('textarea');area.value=text;area.readOnly=true;
    Object.assign(area.style,{position:'fixed',top:'0',left:'0',opacity:'0',pointerEvents:'none'});
    document.body.appendChild(area);area.select();area.setSelectionRange(0,text.length);
    return typeof document.execCommand==='function'&&document.execCommand('copy')===true;
  }catch{return false;}finally{area?.remove();}
}

export async function api(path,{token='',method='GET',body,signal}={}) {
  const response=await fetch('/api/'+path,{method,signal,credentials:'same-origin',cache:'no-store',headers:{'Content-Type':'application/json',...(token?{Authorization:'Bearer '+token}:{})},body:body===undefined?undefined:JSON.stringify(body)});
  if(!response.ok){let detail;try{detail=(await response.json()).detail}catch{detail='服务暂时不可用'}const error=new Error(typeof detail==='string'?detail:JSON.stringify(detail));error.status=response.status;if([401,403].includes(response.status)&&!path.startsWith('auth/'))dispatchEvent(new CustomEvent('app:auth-required',{detail:{status:response.status}}));throw error;}
  return response.json();
}
