"""Human administration routes and one-use local browser connection."""
import os
import secrets
import difflib

from fastapi import Body,Depends,HTTPException,Request
from fastapi.responses import JSONResponse

from .knowledge import Knowledge,KnowledgeError
from .service import KnowledgeService


from first_party._shared.python.auth import admin_secret


def register(app,config):
    store=Knowledge(config);secret=admin_secret(store)
    app.state.knowledge=store

    @app.exception_handler(KnowledgeError)
    async def invalid(request,error):return JSONResponse({'detail':str(error)},status_code=error.status)

    @app.exception_handler(KeyError)
    async def missing(request,error):
        if request.url.path.startswith('/api/knowledge/'):
            return JSONResponse({'detail':'缺少必要字段，请检查提交内容'},status_code=400)
        return JSONResponse({'detail':'内部状态不完整'},status_code=500)

    def administrator(request:Request):
        if secrets.compare_digest(request.headers.get('authorization',''),'Bearer '+secret):return True
        browser=getattr(app.state,'browser_auth',None)
        if browser and (browser.required() or request.cookies.get('agent_base_session')):
            browser.require_workspace(request)
            return True
        try:store.grant(request.cookies.get('kb_admin',''),'admin');return True
        except KnowledgeError:raise KnowledgeError('请使用 agent-base open 建立本机管理连接，或在连接设置中填写已配置的管理 Token',401)

    def reader(request:Request):
        """Read-only knowledge is available to every signed-in member.

        Write access still goes through ``administrator``; this only keeps the
        documented "只读浏览" state usable without granting workspace admin.
        """
        browser=getattr(app.state,'browser_auth',None)
        if os.environ.get('AGENT_BASE_WEB_TOKEN'):
            administrator(request);return
        if browser and (browser.required() or request.cookies.get('agent_base_session')):
            if browser.identity(request) is None:
                raise KnowledgeError('登录已过期，请重新登录',401)
            return

    def person(request:Request):
        """scope.Person for a signed-in account; None on local / token paths."""
        browser=getattr(app.state,'browser_auth',None)
        if not browser or not browser.required():return None
        claims=browser.identity(request)
        if claims is None:raise KnowledgeError('登录已过期，请重新登录',401)
        from .scope import Person
        return Person(config,claims['sub'])

    def is_admin(request:Request):
        try:administrator(request);return True
        except (KnowledgeError,HTTPException):return False

    def domain_of(project=None,document=None,submission=None):
        if document is not None:project=store.document(document)['namespace_id']
        if submission is not None:project=store.submission(submission)['namespace_id']
        return store.namespace(project)['domain_id']

    def require(request:Request,permission:str,locate):
        """Workspace administrators keep full access; others need the
        permission in the domain that owns the project. ``locate`` runs only
        after authentication so unknown callers cannot probe for objects."""
        from .scope import check_person,sync
        if permission!='read' and is_admin(request):return
        current=person(request)
        if current is None:
            if permission=='read':reader(request);return
            administrator(request);return
        if permission=='read':reader(request)
        sync(config,store)
        if not check_person(config,store,current,permission,locate()) and permission!='read':
            # Shadow mode keeps the legacy rule for writes: administrators only.
            administrator(request)

    @app.post('/api/knowledge/connect')
    def connect(request:Request,body:dict=Body(...)):
        store.grant(body.get('ticket',''),'bootstrap',consume=True)
        token=store.issue('admin',{'actor':'local-admin'},43200)
        result=JSONResponse({'connected':True})
        result.set_cookie('kb_admin',token,max_age=43200,httponly=True,secure=request.url.scheme=='https',samesite='strict',path='/api/knowledge')
        return result

    @app.get('/api/knowledge/status')
    def status(request:Request):
        try:administrator(request);writable=True
        except (KnowledgeError,HTTPException):writable=False
        return {'can_write':writable,'stats':store.stats(),'service':{k:v for k,v in KnowledgeService(config).status().items() if k!='endpoint'}}

    reads=[Depends(reader)];writes=[Depends(administrator)]

    @app.get('/api/knowledge/namespaces',dependencies=reads)
    def namespaces(request:Request):
        from .scope import mode,sync
        sync(config,store)
        rows=store.namespaces();current=person(request)
        if current is None:return rows
        shown=[{**row,**current.rights(row['domain_id'])} for row in rows]
        return [row for row in shown if row['can_read']] if mode(config)=='enforce' else shown

    @app.post('/api/knowledge/namespaces')
    def create_namespace(request:Request,body:dict=Body(...)):
        from agent_base import namespaces as ns
        body=dict(body);domain=body.pop('domain_id',None) or ns.default_domain_id(ns.control_store(config))
        require(request,'knowledge.admin',lambda:domain)
        return store.save_namespace(body,domain_id=domain)

    @app.put('/api/knowledge/namespaces/{namespace_id}')
    def update_namespace(namespace_id:str,request:Request,body:dict=Body(...)):
        require(request,'knowledge.admin',lambda:domain_of(namespace_id))
        return store.save_namespace(body,namespace_id)

    @app.get('/api/knowledge/bindings',dependencies=writes)
    def bindings():return store.bindings()

    @app.put('/api/knowledge/bindings/{actor}',dependencies=writes)
    def binding(actor:str,body:dict=Body(...)):
        if actor not in {'admin','default'}:
            from agent_base.repositories import Repositories
            if not any('repo:'+i['repo_id']==actor for i in Repositories(config).list()):raise KnowledgeError('只能绑定已安装 repo')
        return store.bind(actor,body)

    @app.get('/api/knowledge/documents')
    def documents(request:Request,namespace:str,query:str='',offset:int=0,archived:bool=False):
        require(request,'read',lambda:domain_of(namespace))
        return store.list_documents(namespace,query,offset,archived=archived)

    @app.post('/api/knowledge/documents')
    def create_document(request:Request,body:dict=Body(...)):
        require(request,'knowledge.write',lambda:domain_of(body['namespace']))
        return store.publish(body['namespace'],body['candidate'])

    @app.get('/api/knowledge/documents/{document_id}')
    def document(document_id:str,request:Request,version_id:str|None=None):
        require(request,'read',lambda:domain_of(document=document_id))
        return store.document(document_id,version_id)

    @app.put('/api/knowledge/documents/{document_id}')
    def update_document(document_id:str,request:Request,body:dict=Body(...)):
        require(request,'knowledge.write',lambda:domain_of(document=document_id))
        doc=store.document(document_id)
        return store.publish(doc['namespace_id'],body['candidate'],document_id,body.get('expected_version_id'))

    @app.post('/api/knowledge/documents/{document_id}/archive')
    def archive(document_id:str,request:Request,body:dict=Body(...)):
        require(request,'knowledge.write',lambda:domain_of(document=document_id))
        return store.archive(document_id,body.get('expected_version_id'))

    @app.get('/api/knowledge/documents/{document_id}/versions')
    def history(document_id:str,request:Request):
        require(request,'read',lambda:domain_of(document=document_id))
        return store.history(document_id)

    @app.get('/api/knowledge/submissions')
    def submissions(request:Request,namespace:str,status:str='pending',offset:int=0):
        require(request,'knowledge.admin',lambda:domain_of(namespace))
        return store.submissions(namespace,status,offset=offset)

    @app.get('/api/knowledge/submissions/{submission_id}')
    def submission(submission_id:str,request:Request):
        require(request,'knowledge.admin',lambda:domain_of(submission=submission_id))
        result=store.submission(submission_id)
        if result['document_id']:
            result['base']=store.document(result['document_id'],result['base_version_id']) if result['base_version_id'] else None
            result['current']=store.document(result['document_id'])
        before=result.get('base',{}).get('candidate',{}).get('body_markdown','') if result.get('base') else ''
        result['diff']=''.join(difflib.unified_diff(before.splitlines(keepends=True),result['candidate']['body_markdown'].splitlines(keepends=True),fromfile='base',tofile='candidate'))
        return result

    @app.post('/api/knowledge/submissions/{submission_id}/review')
    def review(submission_id:str,request:Request,body:dict=Body(...)):
        require(request,'knowledge.admin',lambda:domain_of(submission=submission_id))
        return store.review(submission_id,body['action'],body['expected_hash'],body.get('expected_version_id'),body.get('note',''),body.get('amended'))
