(function () {
  let capability = '';
  const statusNode = document.getElementById('status');
  const notesNode = document.getElementById('notes');
  const form = document.getElementById('note-form');
  const input = document.getElementById('note-input');

  async function callPlatform(path, options) {
    const response = await fetch(path, {
      ...(options || {}),
      headers: {
        'Content-Type': 'application/json',
        'X-MCP-Capability': capability,
        ...((options && options.headers) || {}),
      },
    });
    const data = await response.json();
    if (!response.ok) throw new Error(data.detail || '请求失败');
    return data;
  }

  async function refresh() {
    const info = await callPlatform('/api/mcp/ui/echo-panel/status', {method: 'GET'});
    statusNode.textContent = `已通过能力票据连接（包 ${info.package.id} v${info.package.version}，状态 ${info.service.state}）`;
    const list = await callPlatform('/api/mcp/ui/echo-panel/tool', {
      method: 'POST',
      body: JSON.stringify({tool: 'panel_note_list', arguments: {limit: 20}}),
    });
    const items = (list.result && list.result.items) || [];
    notesNode.replaceChildren();
    if (!items.length) {
      const empty = document.createElement('li');
      empty.textContent = '暂无便签';
      notesNode.appendChild(empty);
      return;
    }
    for (const item of items) {
      const li = document.createElement('li');
      li.textContent = `#${item.id} · ${item.text}`;
      notesNode.appendChild(li);
    }
  }

  form.addEventListener('submit', async function (event) {
    event.preventDefault();
    const text = input.value.trim();
    if (!text || !capability) return;
    await callPlatform('/api/mcp/ui/echo-panel/tool', {
      method: 'POST',
      body: JSON.stringify({tool: 'panel_note_add', arguments: {text}}),
    });
    input.value = '';
    await refresh();
  });

  window.addEventListener('message', function (event) {
    if (event.data && event.data.type === 'mcp-ui/init' && event.data.capability) {
      capability = event.data.capability;
      window.parent.postMessage({type: 'mcp-ui/ready', packageId: 'echo-panel'}, '*');
      refresh().catch(function (error) {
        statusNode.textContent = '连接失败：' + error.message;
      });
    }
  });

  window.parent.postMessage({type: 'mcp-ui/hello', packageId: 'echo-panel'}, '*');
})();
