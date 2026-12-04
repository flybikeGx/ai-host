"""MU-14 executable characterization, not a production policy decision.

OSS 代理 + client_code 链路下，平台侧 pending 登录写入 SQLite，跨 manager 重启仍可
恢复（进程级单例修复）；mock 侧的授权目录仍是进程内内存——worker A 授权的 client_code
对 worker B 不可见。只有演示凭据存在；真实 token 不会离开平台进程。
"""
import os, socket, subprocess, sys, time, re, tempfile, shutil
import httpx
import signal
from pathlib import Path

def _cancel(signum, frame):
    raise KeyboardInterrupt
signal.signal(signal.SIGTERM, _cancel)

def start():
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0)); port = sock.getsockname()[1]
    child = subprocess.Popen([sys.executable, '-m', 'uvicorn', 'agent_base.sso.mock_oss:create_app',
                              '--factory', '--port', str(port), '--log-level', 'critical'],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    url = f'http://127.0.0.1:{port}'
    try:
        for _ in range(100):
            assert child.poll() is None
            try:
                if httpx.get(url + '/health', timeout=.2).status_code == 200:
                    return child, url
            except httpx.RequestError:
                pass
            time.sleep(.1)
        raise TimeoutError('mock readiness')
    except BaseException:
        stop(child); raise

def stop(child):
    child.terminate()
    try:
        child.wait(timeout=5)
    except subprocess.TimeoutExpired:
        child.kill(); child.wait()

def manager(url, store):
    from agent_base.sso.browser_login import OssProxyLoginManager
    return OssProxyLoginManager(
        authorize_url=f'{url}/ssoproxysvr/oauth2/authorize', client_id='com.huawei.devmind.codebot.apibot',
        scope='1000', scope_resource='devuc',
        callback_url=f'{url}/codeAgentPro/oauth/callback',
        get_token_url=f'{url}/codeAgentPro/oauth/getToken',
        get_user_detail_url=f'{url}/codeAgentPro/auth/internal/getUserDetail',
        store=store)

def authorize(url, authorize_url):
    with httpx.Client(follow_redirects=False, timeout=5) as client:
        page = client.get(authorize_url)
        login_id = re.search(r'name="login_id" value="([^"]+)"', page.text).group(1)
        submitted = client.post(url + '/ssoproxysvr/oauth2/authorize',
                                data={'login_id': login_id, 'account': 'w000001',
                                      'password': 'demo-pass-1'})
        assert submitted.status_code == 302

tmp = tempfile.mkdtemp()
children = []
try:
    a, url_a = start(); children.append(a)

    # 平台持久化：pending 登录跨 manager 重启仍可见（进程级单例修复）。
    from agent_base.sso.browser_login import SqliteLoginStore
    started = manager(url_a, SqliteLoginStore(Path(tmp))).start()
    fresh = manager(url_a, SqliteLoginStore(Path(tmp)))
    assert fresh.status(started['client_code'])['status'] == 'pending'
    authorize(url_a, started['authorize_url'])
    identity = fresh.exchange(started['client_code'])
    assert identity['w3account'] == 'w000001' and identity['department'] == '平台部'

    # mock 的授权目录是进程内内存：worker A 授权的 client_code 对 worker B 不可见。
    b, url_b = start(); children.append(b)
    assert httpx.post(url_a + '/codeAgentPro/oauth/getToken', json={'clientCode': started['client_code'], 'redirectUrl': started['callback_url']}).json()['access_token']
    assert httpx.post(url_b + '/codeAgentPro/oauth/getToken', json={'clientCode': started['client_code'], 'redirectUrl': started['callback_url']}).json()['access_token'] is None

    print('MU-14 characterization PASS: platform pending login persists across restart; mock authorization is process-local')
finally:
    for child in children:
        stop(child)
    shutil.rmtree(tmp, ignore_errors=True)
