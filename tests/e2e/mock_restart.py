"""MU-14 executable characterization, not a production policy decision.

An access_token minted on worker A (via the OIDC authorization-code + PKCE flow)
is rejected on worker B and after restarting A. Only synthetic credentials exist;
tokens never leave process memory.
"""
import os, socket, subprocess, sys, time, re, urllib.parse
import httpx
import signal
def _cancel(signum, frame):
    raise KeyboardInterrupt
signal.signal(signal.SIGTERM, _cancel)

CALLBACK = 'http://127.0.0.1:8765/api/auth/oss/browser/callback'

def start():
    with socket.socket() as sock:
        sock.bind(('127.0.0.1',0)); port=sock.getsockname()[1]
    child=subprocess.Popen([sys.executable,'-m','uvicorn','agent_base.sso.mock_oss:create_app','--factory','--port',str(port),'--log-level','critical'],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
    url=f'http://127.0.0.1:{port}'
    try:
        for _ in range(100):
            assert child.poll() is None
            try:
                if httpx.get(url+'/health',timeout=.2).status_code==200: return child,url
            except httpx.RequestError: pass
            time.sleep(.1)
        raise TimeoutError('mock readiness')
    except BaseException: stop(child); raise

def stop(child):
    child.terminate()
    try: child.wait(timeout=5)
    except subprocess.TimeoutExpired: child.kill(); child.wait()

def access_token(url):
    """完整 OIDC 授权码 + PKCE 流程，返回该 worker 签发的 access_token。"""
    from agent_base.sso.oidc import pkce_verifier, pkce_challenge
    verifier = pkce_verifier()
    params = {'client_id':'agent-base','redirect_uri':CALLBACK,'response_type':'code',
              'scope':'openid profile','state':'state-abcdefgh','nonce':'nonce-xyz',
              'code_challenge':pkce_challenge(verifier),'code_challenge_method':'S256'}
    with httpx.Client(follow_redirects=False, timeout=5) as client:
        page = client.get(url+'/auth/authorize', params=params)
        login_id = re.search(r'name="login_id" value="([^"]+)"', page.text).group(1)
        submitted = client.post(url+'/auth/authorize',
                                data={'login_id':login_id,'account':'w000001','password':'demo-pass-1'})
        query = urllib.parse.parse_qs(urllib.parse.urlparse(submitted.headers['location']).query)
        tokens = client.post(url+'/auth/token',
                             data={'client_id':'agent-base','grant_type':'authorization_code',
                                   'code':query['code'][0],'redirect_uri':CALLBACK,
                                   'code_verifier':verifier})
        assert tokens.status_code == 200, tokens.text
        return tokens.json()['access_token']

children=[]
try:
    a,url_a=start(); children.append(a)
    b,url_b=start(); children.append(b)
    token=access_token(url_a)
    headers={'Authorization':'Bearer '+token}
    assert httpx.get(url_a+'/auth/userinfo',headers=headers).status_code==200
    assert httpx.get(url_b+'/auth/userinfo',headers=headers).status_code==401
    stop(a); children.remove(a)
    restarted,url=start(); children.append(restarted)
    assert httpx.get(url+'/auth/userinfo',headers=headers).status_code==401
    print('MU-14 characterization PASS: other worker=401, restart=401; policy unresolved')
finally:
    for child in children: stop(child)
