import React, {useState} from 'react';
import {Download} from 'lucide-react';
import {domainHeaders} from '../../first_party/_shared/frontend/api.js';
import './model-bridge.css';

const COMMAND = [
  'python3 local_model_bridge.py \\',
  '  --listen 192.168.1.20 --port 8443 \\',
  '  --allow-server 192.168.1.10 \\',
  '  --local-api http://127.0.0.1:11434/v1 \\',
  '  --tls-cert ./fullchain.pem --tls-key ./privkey.pem'
].join('\n');

export default function ModelBridgeGuide({token}) {
  const [busy, setBusy] = useState(false), [error, setError] = useState('');
  const download = async () => {
    setBusy(true); setError('');
    try {
      const res = await fetch('/api/me/model-settings/bridge-script', {credentials: 'same-origin',
        headers: {...domainHeaders(), ...(token ? {Authorization: 'Bearer ' + token} : {})}});
      if (!res.ok) throw new Error();
      const url = URL.createObjectURL(await res.blob());
      const a = document.createElement('a');
      a.href = url; a.download = 'local_model_bridge.py';
      document.body.appendChild(a); a.click(); a.remove();
      setTimeout(() => URL.revokeObjectURL(url), 1000);
    } catch { setError('下载失败，请重试。'); } finally { setBusy(false); }
  };
  return <details className="model-bridge-guide">
    <summary>在个人电脑上运行模型？查看转发教程</summary>
    <ol>
      <li>在个人电脑上启动 OpenAI 兼容的模型服务，只监听回环地址，例如 <code>http://127.0.0.1:11434/v1</code>。</li>
      <li>下载转发脚本（Python 3.10+，仅用标准库）：<button type="button" className="model-bridge-download" onClick={download} disabled={busy}><Download size={13}/>下载 local_model_bridge.py</button></li>
      <li>生成访问令牌：<pre>{`python3 -c 'import secrets; print(secrets.token_urlsafe(32))'`}</pre></li>
      <li>启动转发（替换为实际 IP、端口和证书）：<pre>{COMMAND}</pre></li>
      <li>启动时按提示输入访问令牌（无人值守可设置 <code>AGENT_BASE_BRIDGE_TOKEN</code>）；本机模型自身需要密钥时另设 <code>LOCAL_MODEL_API_KEY</code>。<code>--allow-server</code> 填服务器连接到你电脑时的来源 IP；处于 NAT 后的电脑需先接入可互访的内网或 VPN。</li>
      <li>在下方填写 <code>https://你的主机:8443/v1</code>、协议和访问令牌，点击「获取模型」检查连通性，选择模型后保存。</li>
    </ol>
    {error && <p className="model-bridge-error" role="alert">{error}</p>}
  </details>;
}