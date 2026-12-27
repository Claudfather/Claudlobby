"""Real finite ASGI/crypto doors; synthetic identity/release and no native launch."""
import json
import os
from types import SimpleNamespace
from uuid import uuid4
import pytest
from fastapi.testclient import TestClient

from claudlobby.plane.owner_browser import create_owner_browser_app
from claudlobby.plane.owner_workspace_http import WorkspaceBootstrapConfig
from tests.connected_session import approve_signin
from tests.test_plane_owner_workspace import OWNER, ISSUER, ORIGIN, USER, WORKSPACE
from tests.test_plane_workspace_assertion import profile
from tests.test_plane_owner_setup import setup_authority, binding, synthetic_signin
from tests.test_setup_commands import team_setup
from tests.test_plane_owner_connected_http import login, assertion, headers
from tests.test_plane_two_fleets import _Sampler

HOST='https://host.example.test'
PREFIX='/api/owner/connected/setup/'

@pytest.fixture(params=["repository", "local"] )
def setup_http(setup_authority,profile,monkeypatch,request,tmp_path):
    store,access,grant,reader,clock,effects=setup_authority
    if request.param == "local":
        monkeypatch.setenv("HOME", str(tmp_path))
        project=tmp_path/"project"; project.mkdir()
        grant=store.candidate(OWNER,template="local-project",fleet="shop",repository=None,
            project_directory=str(project),install_directory=grant.install_directory)
    principal=[OWNER]
    async def verify(scope):return principal[0]
    app=create_owner_browser_app(access.root,verify_principal=verify,expected_origin=HOST,
        sampler=_Sampler({}),workspace_bootstrap=WorkspaceBootstrapConfig(ISSUER,ORIGIN))
    app.access._clock=lambda:clock[0]
    async def keys(_):return json.dumps({'keys':[profile[1]]}).encode()
    app.workspace_bootstrap.keys.get=keys
    return app,access,principal,clock,profile,grant


def session(client,fixture):
    from tests.test_plane_owner_connected_http import post
    c=post(client,'challenge').json()
    result=post(client,'issue',{'nonce':c['nonce'],'assertion':assertion(fixture[:5],c,sub=USER,workspace_id=WORKSPACE)})
    assert result.status_code==200,result.text
    return result.json()


def post(client,operation,token,body=None,extra=None):
    return client.post(PREFIX+operation,content=json.dumps(body or {}),headers={**headers(token),
        'Content-Type':'application/json','X-Claudlobby-Owner':'1',**(extra or {})})


def test_setup_only_real_session_no_read_or_action_handle_and_no_http_grant_repair(setup_http):
    app,access,_,_,_,grant=setup_http
    with TestClient(app,base_url=HOST) as client:
        s=session(client,setup_http)
        assert s['state']=='setup_only' and 'read_profile' not in s
        assert s['setup_profile']['profile']=='first-team-setup-v2'
        before=access.path.read_bytes()
        assert post(client,'context',s['token']).status_code==503
        assert access.path.read_bytes()==before
        assert client.get('/api/owner/connected/read/overview',headers=headers(s['token'])).status_code in (403,503)
        assert client.post('/api/owner/connected/actions/context',json={'room':'shop'},headers={**headers(s['token']),'X-Claudlobby-Owner':'1'}).status_code==503
        app.connected_setup.engine.store.allow(grant)
        context=post(client,'context',s['token'])
        assert context.status_code==200 and context.json()['request'] is None
        assert context.json()['version'] == (3 if grant.template == 'local-project' else 2)
        assert context.json()['template'] == grant.template
        assert 'set-cookie' not in context.headers and 'access-control-allow-credentials' not in context.headers


def test_a_lent_session_opens_no_part_of_setup_even_under_an_approval(setup_http):
    from claudlobby.plane.owner_setup_http import OPERATIONS
    from claudlobby.plane.session_assertion import LENT_PURPOSE
    from tests.test_plane_owner_connected_http import post as connected
    app,access,_,_,_,grant=setup_http
    app.connected_setup.engine.store.allow(grant)
    with TestClient(app,base_url=HOST) as client:
        c=connected(client,'challenge',{'session':'lent'}).json()
        lent=connected(client,'issue',{'nonce':c['nonce'],'assertion':assertion(setup_http[:5],c,sub=USER,
            workspace_id=WORKSPACE,purpose=LENT_PURPOSE,endpoint_origin=HOST)}).json()
        assert lent['session']=='lent'
        full=session(client,setup_http)['token']
        assert post(client,'context',full).status_code==200 and post(client,'state',full).status_code==200
        ids={'generation':grant.generation,'attempt_id':str(uuid4())}
        launch={'generation':grant.generation,'request_id':str(uuid4()),'config_fingerprint':'0'*64,'source_revision':'0'*40}
        bodies={'preview':{'generation':grant.generation,'goal':'Improve checkout tests'},'launch':launch,'receipt':launch,
            'instructions':{'bot':'lead'},'signin-begin':ids,'signin-status':ids,'signin-cancel':ids,'signin-code':{**ids,'code':'x'}}
        assert {op:post(client,op,lent['token'],bodies.get(op)).status_code for op in OPERATIONS}==dict.fromkeys(OPERATIONS,403)
        assert not (access.root/'local').exists()


def test_http_plan_exact_launch_pure_original_receipt_and_partial_source_transition(setup_http,monkeypatch):
    from claudlobby import git_update
    from claudlobby.plane.db import db_file
    app,access,_,_,_,grant=setup_http
    app.connected_setup.engine.store.allow(grant)
    calls=[]
    def apply(installation,*,expected_request_id):
        calls.append(expected_request_id)
        assert app.connected_setup.engine.store.local()==grant
        db_file(access.root).write_bytes(b"unbound partially-created recorder")
        return {"update":git_update.read_update(installation),"dispatch":"submitted"}
    monkeypatch.setattr(git_update,"apply_or_continue",apply)
    with TestClient(app,base_url=HOST) as client:
        s=session(client,setup_http); token=s['token']
        preview=post(client,'preview',token,{'generation':grant.generation,'goal':'Improve checkout tests'})
        assert preview.status_code==200,preview.text
        plan=preview.json(); request=binding(plan)
        result=post(client,'launch',token,request)
        assert result.status_code==200 and result.json()['state']=='quiesce',result.text
        assert calls==[request['request_id']]
        status=client.get('/api/owner/connected/status',headers=headers(token))
        assert status.status_code==200 and status.json()['state']=='setup_only' and 'read_profile' not in status.json()
        assert post(client,'receipt',token,request).json()==result.json()
        assert post(client,'launch',token,request).json()==result.json() and len(calls)==1
        assert post(client,'receipt',token,{**request,'request_id':str(uuid4())}).status_code==403
        assert post(client,'preview',token,{'generation':grant.generation,'goal':'Another goal'}).status_code==403
        assert client.get('/api/owner/connected/read/overview',headers=headers(token)).status_code in (403,503)


@pytest.mark.parametrize('extra',[{'Origin':HOST},{'Cookie':'owner=fake'},{'Host':'wrong.example'},{'X-Claudlobby-Owner':'0'}])
def test_setup_exact_boundary_denies_without_declaration(setup_http,extra):
    app,access,_,_,_,grant=setup_http
    app.connected_setup.engine.store.allow(grant)
    with TestClient(app,base_url=HOST) as client:
        s=session(client,setup_http)
        result=post(client,'preview',s['token'],{'generation':grant.generation,'goal':'Improve checkout tests'},extra)
        assert result.status_code==403
        assert not (access.root/'local').exists()


def test_strict_unknown_duplicate_json_and_preflight_no_effect_claim(setup_http):
    app,access,_,_,_,grant=setup_http
    app.connected_setup.engine.store.allow(grant)
    with TestClient(app,base_url=HOST) as client:
        s=session(client,setup_http)
        assert post(client,'preview',s['token'],{'generation':grant.generation,'goal':'Improve tests','install_directory':'/browser-chosen'}).status_code==403
        for override in ({'project_directory':'/browser-chosen'}, {'account_directory':'/browser-profile'},
                         {'managed_owner':{'origin':'https://browser.example.test'}},
                         {'template':'local-project'}, {'repository':'other/repo'}):
            assert post(client,'preview',s['token'],{'generation':grant.generation,'goal':'Improve tests',**override}).status_code==403
        assert client.post(PREFIX+'preview',content='{"goal":"a","goal":"b"}',headers={**headers(s['token']),'Content-Type':'application/json','X-Claudlobby-Owner':'1'}).status_code==403
        preflight=client.options(PREFIX+'launch',headers={'Origin':ORIGIN,'Access-Control-Request-Method':'POST','Access-Control-Request-Headers':'Authorization,Content-Type,X-Claudlobby-Owner'})
        assert preflight.status_code==204 and not preflight.content
        assert not (access.root/'local').exists()


@pytest.mark.parametrize('goal',[None,42,True,[],{},'x'*2001])
def test_invalid_preview_goal_refuses_before_engine_entry(setup_http,monkeypatch,goal):
    app,access,_,_,_,grant=setup_http
    app.connected_setup.engine.store.allow(grant)
    def forbidden(*_,**__):pytest.fail('preview engine entered')
    monkeypatch.setattr(app.connected_setup.engine,'preview',forbidden)
    with TestClient(app,base_url=HOST) as client:
        s=session(client,setup_http)
        result=post(client,'preview',s['token'],{'generation':grant.generation,'goal':goal})
        assert result.status_code==403
        assert not (access.root/'local').exists()


def test_source_classification_and_foreign_recorder_never_recover(setup_http,monkeypatch):
    from claudlobby.plane.owner_source import SourceDenied,SourceUnavailable
    from claudlobby.plane.owner_access import AccessUnavailable
    app,*_=setup_http
    error=SourceDenied('foreign')
    def denied():raise error
    monkeypatch.setattr(app.connected_reads,'_setup_source',denied)
    with pytest.raises(SourceDenied) as raised:app.connected_reads._session_source(OWNER)
    assert raised.value is error
    error=SourceUnavailable('unavailable')
    with pytest.raises(SourceUnavailable) as raised:app.connected_reads._session_source(OWNER)
    assert raised.value is error  # No optional tables must not mask recorder error.
    error=AccessUnavailable()
    with pytest.raises(AccessUnavailable) as raised:app.connected_reads._session_source(OWNER)
    assert raised.value is error


def test_provider_signin_routes_require_local_scope_and_never_accept_paths(setup_http):
    app,access,_,_,_,grant=setup_http
    app.connected_setup.engine.store.allow(grant)
    with TestClient(app,base_url=HOST) as client:
        token=session(client,setup_http)['token']
        args={'generation':grant.generation,'attempt_id':str(uuid4())}
        for operation in ['signin-begin','signin-status','signin-code','signin-cancel']:
            body={**args,**({'code':'private-code#private-state'} if operation=='signin-code' else {})}
            response=post(client,operation,token,body)
            assert response.status_code==403
            assert 'private-code' not in response.text
            assert post(client,operation,token,{**body,'binary':'/browser-choice'}).status_code==403


@pytest.mark.parametrize('failure,status', [('generic',503),('foreign',403),('transient',503)])
def test_ready_never_labels_unadmitted_source_setup_only(setup_http,monkeypatch,failure,status):
    from claudlobby.plane.owner_access import AccessUnavailable
    from claudlobby.plane.owner_source import SourceDenied,SourceUnavailable
    app,*_=setup_http
    with TestClient(app,base_url=HOST) as client:
        s=session(client,setup_http)
        exception={'generic':AccessUnavailable(),'foreign':SourceDenied('foreign'),'transient':SourceUnavailable('transient')}[failure]
        def refused():raise exception
        monkeypatch.setattr(app.connected_reads,'_source',refused)
        # Initial and closing session admission succeed; the recorder check in
        # _ready is the actual fault point. Its fallback must prove setup-only,
        # not label a late source error as a successful setup profile.
        calls=[]
        def setup_source():
            calls.append(True)
            if len(calls)<=2:return app.access.current_grant().host_uid
            raise exception
        monkeypatch.setattr(app.connected_reads,'_setup_source',setup_source)
        response=client.get('/api/owner/connected/status',headers=headers(s['token']))
        assert response.status_code==status and response.json()['state']!='setup_only'


@pytest.mark.parametrize("changes",[{"release_id":"r-"+"a"*64},{"source_revision":None},
    {"config_fingerprint":"p-"+"b"*64},{"source_revision":"a"*39}])
def test_v2_launch_rejects_mixed_or_missing_provenance_before_engine(setup_http,monkeypatch,changes):
    app,access,_,_,_,grant=setup_http
    app.connected_setup.engine.store.allow(grant)
    with TestClient(app,base_url=HOST) as client:
        token=session(client,setup_http)["token"]
        preview=post(client,"preview",token,{"generation":grant.generation,"goal":"Improve checkout tests"})
        assert preview.status_code==200,preview.text
        request=binding(preview.json())
        monkeypatch.setattr(app.connected_setup.engine,"launch",lambda *_a,**_k:pytest.fail("entered launch"))
        result=post(client,"launch",token,{**request,**changes})
        assert result.status_code==403


@pytest.mark.parametrize('finish',['shutdown','success'])
def test_provider_signin_real_http_and_shutdown_drain(synthetic_signin,profile,finish):
    import time
    engine,grant,_,_,token,env=synthetic_signin
    access=engine.store.access
    async def verify(scope):return OWNER
    app=create_owner_browser_app(access.root,verify_principal=verify,expected_origin=HOST,
        sampler=_Sampler({}),workspace_bootstrap=WorkspaceBootstrapConfig(ISSUER,ORIGIN))
    app.access._clock=access._clock
    async def keys(_):return json.dumps({'keys':[profile[1]]}).encode()
    app.workspace_bootstrap.keys.get=keys
    fixture=app,access,[OWNER],[1800000000.0],profile,grant
    with TestClient(app,base_url=HOST) as client:
        bearer=session(client,fixture)['token']
        assert post(client,'context',bearer).json()['provider_signin'] is True
        args={'generation':grant.generation,'attempt_id':str(uuid4())}
        begin=post(client,'signin-begin',bearer,args)
        assert begin.status_code==200,begin.text
        assert post(client,'signin-begin',bearer,{**args,'attempt_id':str(uuid4())}).status_code==403
        deadline=time.monotonic()+8
        while time.monotonic()<deadline:
            status=post(client,'signin-status',bearer,args)
            if status.json().get('state')=='waiting':break
            time.sleep(.025)
        assert status.json()['state']=='waiting',status.text
        worker=app.connected_setup.engine.signin._thread
        for code in ['sensitive#wrong','accepted\n#'+'b'*32,'a'*2306]:
            rejected=post(client,'signin-code',bearer,{**args,'code':code})
            assert rejected.status_code==403 and 'sensitive' not in rejected.text
        assert token not in status.text
        if finish=='success':
            assert post(client,'signin-code',bearer,{**args,'code':'accepted#'+'b'*32}).status_code==200
            deadline=time.monotonic()+8
            while time.monotonic()<deadline:
                status=post(client,'signin-status',bearer,args)
                if status.json().get('state')=='connected':break
                time.sleep(.025)
            assert status.json()['state']=='connected',status.text
            assert token not in status.text
    assert not worker.is_alive()
    if finish=='shutdown':assert env.read_text()=='export ROUTE=private\n'
    else:assert env.read_text().count('CLAUDE_CODE_OAUTH_TOKEN=')==1


def test_preview_gets_time_for_its_stage_processes_and_launch_keeps_its_own(setup_http):
    app,*_=setup_http
    seconds=lambda operation:app.connected_setup.response_seconds({"setup_operation":operation})
    assert seconds("preview")==90 and seconds("launch")==45
    assert {seconds(op) for op in ("context","receipt","signin-begin","signin-status","signin-code","signin-cancel")}=={15}


def test_context_answers_during_preparation_and_still_refuses_a_foreign_record(setup_http,setup_authority):
    from uuid import uuid4
    app,access,_,_,_,grant=setup_http
    engine=app.connected_setup.engine
    engine.store.allow(grant)
    scope={"directory":grant.install_directory,"manifests":[str(access.root/"local"/grant.fleet/"fleet.yaml")]}
    record={"target":grant.source_revision,"config_fingerprint":None,"finalized":False,"phase":"prepare",
            "request_id":str(uuid4()),"initialization_scope":scope}
    with TestClient(app,base_url=HOST) as client:
        s=session(client,setup_http);token=s['token']
        from claudlobby.plane.owner_access import VerifiedReader
        engine.store.begin_preview(VerifiedReader(OWNER,token),grant,"Improve checkout tests")
        setup_authority[-1].retained["record"]=record
        with engine.store.preview_lease():
            context=post(client,'context',token)
            assert context.status_code==200,context.text
            assert context.json()['preview_state']=='preparing' and context.json()['request'] is None
            setup_authority[-1].retained["record"]={**record,"target":"c"*40}
            assert post(client,'context',token).status_code==403


def test_state_answers_a_session_with_no_approval_and_changes_nothing(setup_http):
    app,access,_,_,_,_=setup_http
    with TestClient(app,base_url=HOST) as client:
        s=session(client,setup_http)
        assert post(client,'context',s['token']).status_code==503  # the read that needs an approval
        before=access.path.read_bytes()
        answer=post(client,'state',s['token'])
        assert answer.status_code==200,answer.text
        assert _today(answer)==_wire({"version":1,"computer":"not_started","provider":{"state":"not_linked"},"team":{"state":"none"},
            "teams":0,"bots":[],"helper":{"state":"asleep"}})
        assert 'set-cookie' not in answer.headers and access.path.read_bytes()==before
        assert not (access.root/'local').exists() and not (access.root/'state/setup-preview.lock').exists()


@pytest.mark.parametrize('computer',['fresh','starting','started','linked','launched'])
def test_state_answers_for_each_kind_of_computer(setup_http,monkeypatch,computer):
    from claudlobby import active_config
    from claudlobby.plane import owner_source
    app,access,_,_,_,_=setup_http
    token='sk-ant-oat01-'+'x'*80
    if computer in ('started','linked'):monkeypatch.setattr(owner_source,'start_state',lambda root,installation:'started')
    if computer=='starting':monkeypatch.setattr(owner_source,'start_state',lambda root,installation:'starting')  # an unfinished start
    if computer=='launched':
        monkeypatch.setattr(owner_source,'start_state',lambda root,installation:'other')
        monkeypatch.setattr(active_config,'read_current_config',lambda root,*,installation,revision=None:{"fleets":["shop"]})
    env=access.root/'.env'
    env.write_text("export ROUTE=private\n"+(f"export CLAUDE_CODE_OAUTH_TOKEN='{token}'\n" if computer=='linked' else ''))
    env.chmod(0o600)
    with TestClient(app,base_url=HOST) as client:
        answer=post(client,'state',session(client,setup_http)['token'])
    assert answer.status_code==200,answer.text
    assert token not in answer.text and 'ROUTE' not in answer.text
    linked=computer=='linked'
    assert _today(answer)==_wire({"version":1,"computer":"not_started" if computer in ('fresh','starting') else "started",
        "provider":{"state":"linked" if linked else "not_linked"},"team":{"state":"none"},
        "teams":1 if computer=='launched' else 0,"bots":[],"helper":{"state":"later" if linked else "asleep"}})


SCOPE={"directory":"/home/example/app","manifests":["/home/example/app/local/shop/fleet.yaml"]}
@pytest.mark.parametrize('record,team',[
    (None,'none'),
    ({"phase":"quiesce","initialization_scope":SCOPE,"job_dispatch":None},'none'),  # a Preview nothing launched
    ({"phase":"git","initialization_scope":SCOPE,"job_dispatch":{"unit":"x"}},'launch_unfinished'),  # in progress
    ({"phase":"done","initialization_scope":SCOPE,"job_dispatch":{"unit":"x"},"health_errors":{"shop/lead":"down"}},'launch_unfinished'),
    ({"phase":"done","initialization_scope":SCOPE,"job_dispatch":{"unit":"x"},"health_errors":{}},'none'),
    ({"phase":"git","initialization_scope":None,"job_dispatch":{"unit":"x"}},'none'),  # an ordinary update
    ('unreadable','launch_unfinished')])
def test_state_says_when_a_dispatched_launch_has_not_finished(setup_http,monkeypatch,record,team):
    from claudlobby import git_update
    from claudlobby.plane import owner_source
    app,*_=setup_http
    monkeypatch.setattr(owner_source,'start_state',lambda root,installation:'started')
    def read(installation):
        if record=='unreadable': raise git_update.UpdateError('current update record cannot be read')
        return record
    monkeypatch.setattr(git_update,'read_update',read)
    with TestClient(app,base_url=HOST) as client:
        answer=post(client,'state',session(client,setup_http)['token'])
    assert answer.status_code==200,answer.text
    unread=record=='unreadable'  # said as such, never as "nothing started" and "no change"
    assert answer.json()['team']=={"state":team,"start":{"state":"unknown" if unread else "none"},"choices":1,"requests_waiting":0,
        "projects_change":{"state":"unknown","request_id":None} if unread else None} and answer.json()['computer']=='started'
    assert 'home' not in answer.text and 'shop' not in answer.text


TOKEN_LINE="export CLAUDE_CODE_OAUTH_TOKEN='sk-ant-oat01-"+"x"*80+"'\n"
@pytest.mark.parametrize('case,text,mode,linked',[
    ('saved',TOKEN_LINE,0o600,True),
    ('empty bare',"CLAUDE_CODE_OAUTH_TOKEN=\n",0o600,False),
    ('empty single quotes',"export CLAUDE_CODE_OAUTH_TOKEN=''\n",0o600,False),
    ('empty double quotes','CLAUDE_CODE_OAUTH_TOKEN=""\n',0o600,False),
    ('a malformed earlier line',"export ROUTE=two words\n"+TOKEN_LINE,0o600,False),
    ('a mode other than 0600',TOKEN_LINE,0o640,False),
    ('a file over 64 KiB',"# "+"x"*65536+"\n"+TOKEN_LINE,0o600,False),
    ('an API key',"export ANTHROPIC_API_KEY='sk-ant-api03-"+"y"*80+"'\n",0o600,False),
    ('no environment file',None,None,False)])
def test_state_linked_only_for_a_saved_sign_in_line_with_a_value(setup_http,monkeypatch,case,text,mode,linked):
    from claudlobby.plane import owner_source, provider_signin
    app,access,_,_,_,_=setup_http
    monkeypatch.setattr(owner_source,'start_state',lambda root,installation:'started')
    env=access.root/'.env'
    if text is None: env.unlink(missing_ok=True)
    else: env.write_text(text); env.chmod(mode)
    # Claude's own login files are not the sign-in line: a computer with only those reads as not linked.
    (access.root/'.claude').mkdir(exist_ok=True); (access.root/'.claude'/'.credentials.json').write_text('{"claudeAiOauth":{}}')
    before=None if text is None else env.read_bytes()
    with TestClient(app,base_url=HOST) as client:
        answer=post(client,'state',session(client,setup_http)['token'])
    assert answer.status_code==200,(case,answer.text)
    cannot_tell=case in ('a malformed earlier line','a mode other than 0600','a file over 64 KiB')
    assert _today_provider(answer)=={"state":"linked" if linked else "unknown" if cannot_tell else "not_linked"},case
    assert answer.json()['helper']=={"state":"later" if linked else "asleep"},case
    assert 'sk-ant' not in answer.text and (text is None or env.read_bytes()==before)
    # The sign-in check itself is unchanged: any saved line, even an empty one, still refuses a new attempt.
    if case in ('saved','empty bare','empty single quotes','empty double quotes','a malformed earlier line'):
        with pytest.raises(provider_signin.SigninRefused) as refused: provider_signin.environment_ready(access.root)
        assert refused.value.code==("environment_format" if case=='a malformed earlier line' else "credential_already_present")
    if case=='an API key': provider_signin.environment_ready(access.root)


@pytest.mark.parametrize('wrong',['origin','binding','computer'])
def test_state_refuses_a_wrong_origin_binding_or_computer(setup_http,monkeypatch,wrong):
    from claudlobby.plane import owner_setup
    app,access,_,_,_,_=setup_http
    with TestClient(app,base_url=HOST) as client:
        token=session(client,setup_http)['token']
        if wrong=='binding':
            real=app.connected_setup.workspace.active_binding
            monkeypatch.setattr(app.connected_setup.workspace,'active_binding',
                lambda principal:SimpleNamespace(issuer=real(principal).issuer,operational_origin='https://other.example.test'))
        if wrong=='computer': monkeypatch.setattr(owner_setup,'source_host_uid',lambda root:'host_'+'f'*32)
        answer=post(client,'state',token,extra={'Origin':HOST} if wrong=='origin' else None)
    assert answer.status_code==403,answer.text
    assert 'linked' not in answer.text and 'teams' not in answer.text


def test_state_refuses_a_computer_with_no_installation(setup_http,monkeypatch):
    from claudlobby.standalone import resources
    app,*_=setup_http
    with TestClient(app,base_url=HOST) as client:
        token=session(client,setup_http)['token']
        package=resources.get_resources()
        monkeypatch.setattr(resources,'get_resources',lambda:SimpleNamespace(installation=None,source_revision=package.source_revision))
        answer=post(client,'state',token)
    assert answer.status_code==403,answer.text
    assert 'linked' not in answer.text and 'teams' not in answer.text


def test_state_needs_a_live_session_and_takes_no_input(setup_http):
    app,*_=setup_http
    with TestClient(app,base_url=HOST) as client:
        assert post(client,'state',None).status_code==403
        assert post(client,'state','A'*43).status_code==403
        s=session(client,setup_http)
        assert post(client,'state',s['token'],{'generation':'x'}).status_code==403
        assert post(client,'state',s['token'],extra={'X-Claudlobby-Owner':'0'}).status_code==403
        assert post(client,'state',s['token']).status_code==200
        from tests.test_plane_owner_connected_http import post as connected
        assert connected(client,'logout',token=s['token']).status_code==200
        assert post(client,'state',s['token']).status_code==403
    assert app.connected_setup.response_seconds({"setup_operation":"state"})==15


def test_status_answers_ready_once_a_launch_binds_the_recorder(setup_http,monkeypatch):
    # The browser's working form (document 03) follows this answer: after a healthy Launch the same session reads
    # ready with a read profile, because the Launch's commit binds the new recorder (update_operation's first-fleet step).
    from claudlobby import git_update
    from tests.plane_setup import initialize_plane
    from claudlobby.plane.owner_source import complete_first_fleet_source, inspect_source
    app,access,_,_,_,grant=setup_http
    app.connected_setup.engine.store.allow(grant)
    def apply(installation,*,expected_request_id):
        initialize_plane(access.root)
        complete_first_fleet_source(access.root)
        return {"update":git_update.read_update(installation),"dispatch":"submitted"}
    monkeypatch.setattr(git_update,"apply_or_continue",apply)
    with TestClient(app,base_url=HOST) as client:
        s=session(client,setup_http); token=s['token']
        assert client.get('/api/owner/connected/status',headers=headers(token)).json()['state']=='setup_only'
        plan=post(client,'preview',token,{'generation':grant.generation,'goal':'Improve checkout tests'}).json()
        assert post(client,'launch',token,binding(plan)).status_code==200
        status=client.get('/api/owner/connected/status',headers=headers(token))
        assert status.status_code==200,status.text
        answer=status.json()
        assert answer['state']=='ready' and 'setup_profile' not in answer
        assert answer['read_profile']['profile']=='direct-owner-read-v1'
        assert answer['read_profile']['host_uid']==inspect_source(access.root)==s['setup_profile']['host_uid']


# The parts read's marker, and the link approval at the door. Every other key of the parts read is
# today's, byte for byte; the four sign-in calls take a link approval's generation on a started computer.
from tests.test_plane_owner_setup import link_signin, _link_row, _attempts  # noqa: E402,F401


def _wire(value):
    """How the door writes an answer (Starlette's JSONResponse)."""
    return json.dumps(value,ensure_ascii=False,allow_nan=False,indent=None,separators=(",",":")).encode()


def _today(answer):
    """The parts read's bytes without the keys added since (the link marker, the installed revision and the
    team start): exactly today's answer. Each must be there."""
    body=answer.json()
    link=body['provider']['link']
    assert link in ('available','not_here')
    assert isinstance(body['revision'],str) and body['team']['start']=={"state":"none"}
    # A stand-in configuration's team has no records here, so its requests cannot be read; no team is a true 0.
    assert body['team']['requests_waiting']==(None if body['teams'] else 0)
    assert body['team']['projects_change'] is None
    content=answer.content
    for marker in (b',"link":'+_wire(link),b'"revision":'+_wire(body['revision'])+b',',b',"start":'+_wire(body['team']['start']),
                   b',"requests_waiting":'+_wire(body['team']['requests_waiting']),b',"projects_change":null',b',"choices":1'):
        assert content.count(marker)==1
        content=content.replace(marker,b'')
    return content.replace(b',"can_replace":true',b'')  # there only while a saved sign-in can be replaced


def _today_provider(answer):
    return {key:value for key,value in answer.json()['provider'].items() if key not in ('link','can_replace')}


@pytest.mark.parametrize('computer,marker',[('fresh','not_here'),('starting','not_here'),('started','available'),
    ('started mac','not_here'),('linked','available'),('team approval','not_here'),('launched','not_here'),
    ('team tables unreadable','not_here')])
def test_link_marker_values(setup_http,monkeypatch,computer,marker):
    from claudlobby import active_config
    from claudlobby.plane import owner_setup, owner_source
    app,access,_,_,_,grant=setup_http
    monkeypatch.setattr(owner_setup,'_linux',lambda:computer!='started mac')
    state={'fresh':'fresh','starting':'starting','launched':'other'}.get(computer,'started')
    monkeypatch.setattr(owner_source,'start_state',lambda root,installation:state)
    if computer=='launched':
        monkeypatch.setattr(active_config,'read_current_config',lambda root,*,installation,revision=None:{"fleets":["shop"]})
    if computer=='team approval': app.connected_setup.engine.store.allow(grant)  # today's guide, nine cards
    if computer=='team tables unreadable':
        with access._connection(write=True) as conn: conn.execute('CREATE TABLE setup_metadata(singleton INTEGER)')
    env=access.root/'.env'
    env.write_text("export ROUTE=private\n"+("export CLAUDE_CODE_OAUTH_TOKEN='sk-ant-oat01-"+"x"*80+"'\n" if computer=='linked' else ''))
    env.chmod(0o600)
    with TestClient(app,base_url=HOST) as client:
        token=session(client,setup_http)['token']
        answers=[post(client,'state',token) for _ in range(2)]
    assert all(answer.status_code==200 for answer in answers),answers[0].text
    assert [answer.json()['provider']['link'] for answer in answers]==[marker,marker], 'the same for a computer, read after read'
    assert answers[0].json()['provider']['state']==('linked' if computer=='linked' else 'not_linked')


@pytest.mark.parametrize('case,team',[('approved','approved'),('approved, another team set up','approved'),
    ('no approval','none'),('withdrawn','none'),('approval no longer valid','none'),('its team set up','none'),
    ('configuration unreadable','none'),('launch unfinished','launch_unfinished'),('team tables unreadable','none')])
def test_team_state_approved_says_the_guide_holds_an_approval_nothing_runs_from(setup_http,monkeypatch,case,team):
    """60-08: an approved computer whose approval set nothing up reads ``team.state`` ``approved`` (its ``link`` is
    ``not_here``), so a view goes on with the setup guide. A count of 0 alone never says so, and an approval
    that is not valid now never says so."""
    from claudlobby import active_config, git_update
    from claudlobby.config_plan import PlanError
    from claudlobby.plane import owner_setup, owner_source
    app,access,_,_,_,grant=setup_http
    monkeypatch.setattr(owner_setup,'_linux',lambda:True)
    monkeypatch.setattr(owner_source,'start_state',lambda root,installation:'started')
    fleets={'another team set up':{'other':{}},'its team set up':{grant.fleet:{}}}
    def config(root,*,installation,revision=None):
        if case=='configuration unreadable': raise PlanError('effective configuration is missing or invalid')
        return {"fleets":next((value for key,value in fleets.items() if key in case),{})}
    monkeypatch.setattr(active_config,'read_current_config',config)
    if case=='launch unfinished':
        monkeypatch.setattr(git_update,'read_update',lambda installation:{"phase":"git","initialization_scope":SCOPE,
                                                                          "job_dispatch":{"unit":"x"}})
    store=app.connected_setup.engine.store
    if case not in ('no approval','team tables unreadable'): store.allow(grant)
    if case=='withdrawn': store.revoke(grant)
    if case=='approval no longer valid':  # expired, not yet valid or bound to a changed setup: not ``allowed``
        from dataclasses import replace
        retained=type(store)._retained_state
        monkeypatch.setattr(type(store),'_retained_state',lambda self,conn:replace(retained(self,conn),state='expired'))
    if case=='team tables unreadable':
        with access._connection(write=True) as conn: conn.execute('CREATE TABLE setup_metadata(singleton INTEGER)')
    with TestClient(app,base_url=HOST) as client:
        answer=post(client,'state',session(client,setup_http)['token'])
    assert answer.status_code==200,answer.text
    listed=len(next((value for key,value in fleets.items() if key in case),{}))
    assert answer.json()['team']=={"state":team,"start":{"state":"none"},  # no team start here
        "choices":1,"requests_waiting":None if listed else 0,"projects_change":None}  # a listed team has no records here: not read
    assert answer.json()['provider']['link']==('available' if case=='no approval' else 'not_here')
    assert answer.json()['teams']==listed


def test_link_marker_does_not_depend_on_an_approval(link_signin,profile,monkeypatch):
    from claudlobby.plane import owner_setup
    monkeypatch.setattr(owner_setup,'_linux',lambda:True)
    app,fixture=_link_app(link_signin,profile)
    with TestClient(app,base_url=HOST) as client:
        token=session(client,fixture)['token']
        with_approval=post(client,'state',token)
        with link_signin.access._connection(write=True) as conn: conn.execute('DROP TABLE setup_link')
        without=post(client,'state',token)
    shown=with_approval.json(); signin=shown['provider'].pop('signin')
    assert signin['phase']=='approved' and shown==without.json() and shown['provider']['link']=='available'


def _link_app(link,profile,package=None):
    """The lasting service's door on link_signin's computer, and the tuple session() reads."""
    async def verify(scope):return OWNER
    app=create_owner_browser_app(link.access.root,verify_principal=verify,expected_origin=HOST,
        sampler=_Sampler({}),workspace_bootstrap=WorkspaceBootstrapConfig(ISSUER,ORIGIN),package=package)
    app.access._clock=link.access._clock
    async def keys(_):return json.dumps({'keys':[profile[1]]}).encode()
    app.workspace_bootstrap.keys.get=keys
    return app,(app,link.access,[OWNER],link.clock,profile,link.approval)


def _poll(client,bearer,args,state):
    import time
    deadline=time.monotonic()+8
    while time.monotonic()<deadline:
        status=post(client,'signin-status',bearer,args)
        if status.json().get('state')==state: return status
        time.sleep(.025)
    pytest.fail(status.text)


def test_link_http_begin_answers_200_and_worker_waits(link_signin,profile):
    from claudlobby.plane.provider_signin import signin_running
    app,fixture=_link_app(link_signin,profile)
    with TestClient(app,base_url=HOST) as client:
        bearer=session(client,fixture)['token']
        args={'generation':link_signin.approval.generation,'attempt_id':str(uuid4())}
        begin=post(client,'signin-begin',bearer,args)
        assert begin.status_code==200,begin.text
        assert begin.json()['generation']==args['generation'] and begin.json()['state'] in ('starting','waiting')
        waiting=_poll(client,bearer,args,'waiting')
        assert waiting.json()['url'].startswith('https://claude.com/cai/oauth/authorize?')
        assert signin_running(link_signin.access.root) is True, 'its worker holds the sign-in lease while it waits'
        assert post(client,'signin-begin',bearer,{**args,'attempt_id':str(uuid4())}).status_code==403
        assert post(client,'signin-code',bearer,{**args,'code':'sensitive#wrong'}).status_code==403
        worker=app.connected_setup.engine.signin._thread
        cancelled=post(client,'signin-cancel',bearer,args)
        assert cancelled.status_code==200 and cancelled.json()['state']=='cancelled',cancelled.text
        assert not worker.is_alive() and signin_running(link_signin.access.root) is False, 'released after its last write'
    assert link_signin.env.read_text()=='export ROUTE=private\n'


def test_http_door_signin_without_team_tables(link_signin,profile,monkeypatch):
    from claudlobby.plane.owner_setup import OwnerSetup
    from claudlobby.plane.provider_signin import LinkStore
    def schema(conn): pytest.fail('a team table was read on the link road')
    reached=[]; authorize=LinkStore.authorize
    def observed(self,reader,**kwargs):
        reached.append(kwargs.get('expected') is not None); return authorize(self,reader,**kwargs)
    monkeypatch.setattr(LinkStore,'authorize',observed)
    app,fixture=_link_app(link_signin,profile)
    with TestClient(app,base_url=HOST) as client:
        bearer=session(client,fixture)['token']
        monkeypatch.setattr(OwnerSetup,'_schema',staticmethod(schema))
        args={'generation':link_signin.approval.generation,'attempt_id':str(uuid4())}
        assert post(client,'signin-begin',bearer,args).status_code==200
        for operation,extra,status in (('signin-status',{},200),('signin-code',{'code':'accepted#wrong'},403),('signin-cancel',{},200)):
            reached.clear()
            assert post(client,operation,bearer,{**args,**extra}).status_code==status,operation
            assert reached, operation  # admitted by the link store
            assert status!=200 or reached[-1] is True, operation  # and closed by it, against the same approval
        with link_signin.access._connection(write=True) as conn:
            conn.execute('CREATE TABLE setup_metadata(singleton INTEGER PRIMARY KEY CHECK(singleton=1),version INTEGER NOT NULL)')
        assert post(client,'signin-status',bearer,args).status_code==503, 'only some team tables: unavailable'


def test_link_generation_refused_by_every_other_operation(link_signin,profile):
    app,fixture=_link_app(link_signin,profile)
    generation=link_signin.approval.generation
    request={'generation':generation,'request_id':str(uuid4()),'config_fingerprint':'c'*64,'source_revision':link_signin.approval.source_revision}
    with TestClient(app,base_url=HOST) as client:
        bearer=session(client,fixture)['token']
        before=link_signin.access.path.read_bytes()
        for operation,body in (('context',{}),('preview',{'generation':generation,'goal':'Improve checkout tests'}),
                               ('launch',request),('receipt',request)):
            assert post(client,operation,bearer,body).status_code in (403,503),operation
        assert link_signin.access.path.read_bytes()==before and not link_signin.args.dispatches


H_STEPS=['H3','H6','H7','H8','H9']


@pytest.mark.parametrize('row',['H1','H2','H3','H4','H5','H6','H7','H8','H9','H10'])
def test_link_refusal_order_door(link_signin,profile,monkeypatch,row):
    from claudlobby.plane import owner_setup_http
    from claudlobby.plane.owner_access import AccessDenied
    from claudlobby.plane.provider_signin import LinkStore
    app,fixture=_link_app(link_signin,profile)
    engine=app.connected_setup.engine; log=[]
    def wrap(name,owner,attribute,replacement=None):
        original=getattr(owner,attribute)
        def step(*args,**kwargs):
            if name not in log: log.append(name)
            return (replacement or original)(*args,**kwargs)
        monkeypatch.setattr(owner,attribute,step)
    generation=link_signin.approval.generation
    args={'generation':generation,'attempt_id':str(uuid4())}
    with TestClient(app,base_url=HOST) as client:
        bearer=session(client,fixture)['token']
        if row=='H7':
            # A team approval that names this generation is today's team call, with today's refusals.
            engine.store.allow(link_signin.team); args['generation']=link_signin.team.generation
        if row=='H6':
            with link_signin.access._connection(write=True) as conn:
                conn.execute('CREATE TABLE setup_grant(singleton INTEGER PRIMARY KEY)')
        if row=='H2':
            monkeypatch.setattr(owner_setup_http,'source_host_uid',lambda root:(_ for _ in ()).throw(AccessDenied('setup_denied')))
        if row=='H4':
            real=app.connected_setup.workspace.active_binding
            monkeypatch.setattr(app.connected_setup.workspace,'active_binding',
                lambda principal:SimpleNamespace(issuer=real(principal).issuer,operational_origin='https://other.example.test'))
        if row=='H8': args['generation']=str(uuid4())
        rows_before=_attempts(link_signin.access)
        wrap('H3',engine.store,'session')
        wrap('H6',engine,'signin_approval')
        wrap('H7',engine.store,'authorize')
        wrap('H8',engine.signin.link,'authorize')
        def replaced(reader,generation,attempt_id):  # the engine call answers, then a new yes replaces the approval
            approve_signin(LinkStore(link_signin.access), link_signin.scope)
            return {'state':'answered'}
        wrap('H9',engine,'signin_status',replaced if row=='H10' else None)
        token={'H3':'A'*43}.get(row,bearer)
        body={**args,'attempt_id':'not-an-attempt'} if row=='H5' else args
        answer=post(client,'signin-status',token,body,{'X-Claudlobby-Owner':'0'} if row=='H1' else None)
    status={'H6':503,'H7':403}.get(row,403)
    assert answer.status_code==status,(row,answer.text)
    assert answer.json()=={'state':'unavailable' if status==503 else 'denied'}
    expected={'H1':[],'H2':[],'H3':['H3'],'H4':['H3'],'H5':['H3'],'H6':['H3','H6'],'H7':['H3','H6','H7','H9'],
              'H8':['H3','H6','H8'],'H9':['H3','H6','H8','H9'],'H10':['H3','H6','H8','H9']}[row]
    assert log==expected,(row,log)
    if row!='H10': assert _attempts(link_signin.access)==rows_before, 'a refusal writes nothing'


@pytest.mark.parametrize('computer',['no team tables','team tables unreadable'])
@pytest.mark.parametrize('body',['valid','malformed'])
def test_signin_door_without_link_approval_answers_as_today(link_signin,profile,monkeypatch,computer,body):
    # A computer that holds no link approval: the four sign-in calls are today's team calls, in today's
    # order (the team approval first, then the payload), so they answer exactly as before.
    app,fixture=_link_app(link_signin,profile)
    engine=app.connected_setup.engine; log=[]
    with link_signin.access._connection(write=True) as conn:
        conn.execute('DROP TABLE setup_link')
        if computer=='team tables unreadable': conn.execute('CREATE TABLE setup_metadata(singleton INTEGER)')
    def wrap(name,owner,attribute):
        original=getattr(owner,attribute)
        def step(*args,**kwargs): log.append(name); return original(*args,**kwargs)
        monkeypatch.setattr(owner,attribute,step)
    args={'generation':link_signin.approval.generation,'attempt_id':str(uuid4()) if body=='valid' else 'not-an-attempt'}
    with TestClient(app,base_url=HOST) as client:
        bearer=session(client,fixture)['token']
        wrap('team',engine.store,'authorize'); wrap('session',engine.store,'session'); wrap('link',engine,'signin_approval')
        answers=[post(client,operation,bearer,{**args,**extra}) for operation,extra in
                 (('signin-begin',{}),('signin-status',{}),('signin-code',{'code':'accepted#'+'b'*32}),('signin-cancel',{}))]
    assert [(answer.status_code,answer.json()) for answer in answers]==[(503,{'state':'unavailable'})]*4
    assert log==['team']*4, 'the team approval is read first, as today, and nothing after it'
    assert _attempts(link_signin.access)==[]


def _starter(answer):
    assert answer.status_code==200,answer.text
    return answer.json()['team']


@pytest.fixture
def full_package(monkeypatch):
    """The setup fixture's package names only its installation and seeds; the starter team reads the library too."""
    from dataclasses import replace
    from claudlobby.standalone import resources
    from tests.package_fixtures import source_package
    thin=resources.get_resources()
    full=replace(source_package(),installation=thin.installation,source_revision=thin.source_revision)
    monkeypatch.setattr(resources,'get_resources',lambda *args,**kwargs:full)
    return full


@pytest.mark.parametrize('case,shown',[('fresh',True),('approved',True),('started, no team',True),
    ('configuration absent after a read error',True),('its team set up',False),('configuration unreadable',False),
    ('launch in progress',False),('launch failed',False),('launch done',True),('preview only',True),
    ('update record unreadable',False),('launch reserved',False),('preview prepared',False),('team tables unreadable',False)])
def test_team_read_shows_the_starter_team_only_while_nothing_is_set_up(setup_http,full_package,monkeypatch,tmp_path,case,shown):
    """The starter team read answers ``team: null`` whenever anything is configured, launching or launched, so the
    workspace never says "Nothing is running yet" beside a team that runs or is starting."""
    from claudlobby import active_config, git_update
    from claudlobby.config_plan import PlanError
    from claudlobby.plane import owner_source
    app,access,_,clock,_,grant=setup_http
    monkeypatch.setenv("HOME",str(tmp_path))
    if case=='started, no team':
        monkeypatch.setattr(owner_source,'start_state',lambda root,installation:'started')
        monkeypatch.setattr(active_config,'read_current_config',lambda root,*,installation,revision=None:{"fleets":{}})
    if case=='its team set up':
        monkeypatch.setattr(active_config,'read_current_config',lambda root,*,installation,revision=None:{"fleets":{grant.fleet:{}}})
    if case in ('configuration unreadable','configuration absent after a read error'):
        def unreadable(root,*,installation,revision=None): raise PlanError('effective configuration is missing or invalid')
        monkeypatch.setattr(active_config,'read_current_config',unreadable)
    records={'launch in progress':{"phase":"git","initialization_scope":SCOPE,"job_dispatch":{"unit":"x"}},
        'launch failed':{"phase":"done","initialization_scope":SCOPE,"job_dispatch":{"unit":"x"},"health_errors":{"shop/lead":"down"}},
        'launch done':{"phase":"done","initialization_scope":SCOPE,"job_dispatch":{"unit":"x"},"health_errors":{}},
        'preview only':{"phase":"quiesce","initialization_scope":SCOPE,"job_dispatch":None}}
    if case in records: monkeypatch.setattr(git_update,'read_update',lambda installation:records[case])
    if case=='update record unreadable':
        def broken(installation): raise git_update.UpdateError('current update record cannot be read')
        monkeypatch.setattr(git_update,'read_update',broken)
    store=app.connected_setup.engine.store
    if case in ('approved','launch reserved','preview prepared'): store.allow(grant)
    if case=='launch reserved':
        from dataclasses import replace
        retained=type(store)._retained_state
        monkeypatch.setattr(type(store),'_retained_state',lambda self,conn:replace(retained(self,conn),launch_id=str(uuid4())))
    if case=='preview prepared':
        request={"generation":grant.generation,"request_id":str(uuid4()),"config_fingerprint":"a"*64,"source_revision":"b"*40}
        with access._connection(write=True) as conn:
            conn.execute("INSERT INTO setup_previews VALUES(?,?,?,?,?)",(grant.generation,grant.generation,clock[0],
                clock[0]+600,json.dumps({"goal":"Ship it","request":request})))
    if case=='team tables unreadable':
        with access._connection(write=True) as conn: conn.execute('CREATE TABLE setup_metadata(singleton INTEGER)')
    with TestClient(app,base_url=HOST) as client:
        token=session(client,setup_http)['token']
        if case=='configuration unreadable': (access.root/'state/config.json').write_text('{')
        team=_starter(post(client,'team',token))
        instructions=post(client,'instructions',token,{'bot':'lead'})
    if not shown:
        assert team is None and instructions.status_code==403 and 'text' not in instructions.text
        return
    assert [member['id'] for member in team['members']]==['lead','engineer','reviewer'] and team['state']=='not_started'
    assert instructions.status_code==200,instructions.text
    assert instructions.json()['revision']==team['revision'] and instructions.json()['bot']=='lead'
    assert next(line for line in instructions.json()['text'].splitlines() if line.startswith('# ')).startswith('# lead —')


def test_team_reads_answer_a_setup_only_session_and_write_nothing(setup_http,full_package,monkeypatch,tmp_path):
    app,access,*_=setup_http
    monkeypatch.setenv("HOME",str(tmp_path/'home')); (tmp_path/'home').mkdir()
    listing=lambda: sorted((str(path),path.lstat().st_size) for path in (tmp_path/'home').rglob('*'))
    with TestClient(app,base_url=HOST) as client:
        s=session(client,setup_http)
        assert s['state']=='setup_only'
        assert post(client,'context',s['token']).status_code==503  # no approval: the reads below need none
        before=listing()
        team=_starter(post(client,'team',s['token']))
        texts=[post(client,'instructions',s['token'],{'bot':bot}) for bot in ('lead','engineer','reviewer')]
    assert all(text.status_code==200 for text in texts) and team['members'][0]['title']=='Lead'
    assert listing()==before and not (access.root/'local').exists()
    assert not (tmp_path/'home'/'claudfather-projects').exists()
    assert 'set-cookie' not in texts[0].headers


def test_team_reads_take_exact_input_and_a_live_session(setup_http,full_package):
    app,*_=setup_http
    with TestClient(app,base_url=HOST) as client:
        assert post(client,'team',None).status_code==403 and post(client,'instructions',None,{'bot':'lead'}).status_code==403
        assert post(client,'team','A'*43).status_code==403
        s=session(client,setup_http)
        token=s['token']
        assert post(client,'team',token,{'generation':str(uuid4())}).status_code==403
        assert post(client,'team',token,extra={'X-Claudlobby-Owner':'0'}).status_code==403
        for body in ({},{'bot':'Lead'},{'bot':'lead','generation':str(uuid4())},{'bot':'../lead'},{'bot':1},
                     {'bot':'a'*41},{'bot':'boss'}):
            assert post(client,'instructions',token,body).status_code==403,body
        assert post(client,'teams',token).status_code==404
        assert post(client,'team',token).status_code==200
        assert post(client,'instructions',token,{'bot':'reviewer'}).status_code==200
        from tests.test_plane_owner_connected_http import post as connected
        assert connected(client,'logout',token=token).status_code==200
        assert post(client,'team',token).status_code==403
    for operation in ('team','instructions'):
        assert app.connected_setup.response_seconds({"setup_operation":operation})==15


def test_state_counts_the_requests_waiting_up_to_99(setup_http,monkeypatch):
    from claudlobby.plane import team_answer
    app,*_=setup_http
    with TestClient(app,base_url=HOST) as client:
        token=session(client,setup_http)['token']
        three=[("2026-12-12T00:00:00Z",{})]*3
        for rows,unread,counted in (([],[],0),(three,[],3),(three*50,[],99),(three,["shop"],None),([],None,None)):
            monkeypatch.setattr(team_answer,'_waiting_rows',lambda access,package,rows=rows,unread=unread:(rows,False,unread))
            answer=post(client,'state',token)
            assert answer.status_code==200 and answer.json()['team']['requests_waiting']==counted and answer.json()['version']==1


@pytest.mark.parametrize('how',['damaged','a link to nowhere',
    pytest.param('no permission',marks=pytest.mark.skipif(os.geteuid()==0,reason='root reads a mode-000 file'))])
def test_a_configuration_that_cannot_be_read_is_never_a_computer_with_no_team(setup_http,how):
    """With no configuration there is no team: 0. With one that cannot be read nobody can say: ``teams`` is null
    beside ``not_started``, which a view reads as "can't tell" and never as "set this computer up"."""
    app,access,*_=setup_http
    config=access.root/'state/config.json'
    with TestClient(app,base_url=HOST) as client:
        token=session(client,setup_http)['token']
        nothing=post(client,'state',token).json()
        assert not config.exists() and (nothing['computer'],nothing['teams'],nothing['team']['requests_waiting'])==('not_started',0,0)
        assert post(client,'requests',token).json()=={"version":1,"requests":[],"more":False,"unread":[]}
        if how=='a link to nowhere': config.symlink_to(access.root/'state/gone.json')
        else:
            config.write_text('{'); config.chmod(0o600 if how=='damaged' else 0)
        answer=post(client,'state',token)
        assert answer.status_code==200,answer.text
        said=answer.json()
        assert (said['computer'],said['teams'],said['team']['requests_waiting'])==('not_started',None,None)
        assert {**said,'teams':0,'team':{**said['team'],'requests_waiting':0}}==nothing, "and nothing else changes"
        assert post(client,'requests',token).json()=={"version":1,"requests":[],"more":False,"unread":None}
        assert 'state/' not in answer.text and str(access.root) not in answer.text


def test_requests_read_is_a_session_only_read_with_exact_keys(setup_http,monkeypatch):
    from claudlobby.plane import team_answer
    app,access,*_=setup_http
    row={"permission_id":"perm_"+"0"*32,"fleet":"shop","kind":"deploy","asked_by":"lead","task_title":"Ship it",
         "asked_at":"2026-12-12T00:00:00Z","answerable":True}
    monkeypatch.setattr(team_answer,'_waiting_rows',lambda access,package:([(row["asked_at"],row)],False,["other"]))
    with TestClient(app,base_url=HOST) as client:
        assert post(client,'requests',None).status_code==403 and post(client,'requests','A'*43).status_code==403
        s=session(client,setup_http)
        token=s['token']
        before=access.path.read_bytes()
        # no setup approval is held here: the read needs the session alone, and writes nothing
        answer=post(client,'requests',token)
        assert answer.status_code==200,answer.text
        assert answer.json()=={"version":1,"requests":[row],"more":False,"unread":["other"]}
        assert 'set-cookie' not in answer.headers and access.path.read_bytes()==before
        for body in ({'generation':str(uuid4())},{'fleet':'shop'},{'permission_id':row['permission_id']}):
            assert post(client,'requests',token,body).status_code==403,body
        assert post(client,'requests',token,extra={'X-Claudlobby-Owner':'0'}).status_code==403
        from tests.test_plane_owner_connected_http import post as connected
        assert connected(client,'logout',token=token).status_code==200
        assert post(client,'requests',token).status_code==403
    assert app.connected_setup.response_seconds({"setup_operation":"requests"})==15


def test_requests_travel_the_ssh_route():
    from claudlobby.commands.owner_api_stdio import operation_request
    assert operation_request("setup-requests", {}, "A" * 43, None)[:4] == ("POST", "/api/owner/connected/setup/requests", b"", b"{}")
    for value, token in [({"fleet": "shop"}, "A" * 43), ({"permission_id": "x"}, "A" * 43), ({}, None)]:
        with pytest.raises(ValueError):
            operation_request("setup-requests", value, token, None)


def test_team_reads_travel_the_ssh_route():
    from claudlobby.commands.owner_api_stdio import operation_request
    assert operation_request("setup-team", {}, "A" * 43, None)[:4] == ("POST", "/api/owner/connected/setup/team", b"", b"{}")
    method, path, _, body, _ = operation_request("setup-instructions", {"bot": "lead"}, "A" * 43, None)
    assert (method, path, json.loads(body)) == ("POST", "/api/owner/connected/setup/instructions", {"bot": "lead"})
    for operation, value, token in [("setup-team", {"bot": "lead"}, "A" * 43), ("setup-instructions", {}, "A" * 43),
                                    ("setup-instructions", {"bot": "Lead"}, "A" * 43), ("setup-team", {}, None)]:
        with pytest.raises(ValueError):
            operation_request(operation, value, token, None)


def _no_closing(monkeypatch):
    """The setup fixture's installation has no data root to look for the note of a change that is being closed."""
    from claudlobby.plane import mission_read
    monkeypatch.setattr(mission_read,'ends_by_itself',lambda *_:False)


def _computer(tmp_path,monkeypatch,access):
    from tests.test_projects_read import Computer
    _no_closing(monkeypatch)
    (tmp_path/'home').mkdir(exist_ok=True)
    monkeypatch.setenv("HOME",str(tmp_path/'home'))
    return Computer(access.root,tmp_path,monkeypatch,(tmp_path/'home').resolve())


def test_projects_read_needs_the_session_alone_and_answers_exact_keys(setup_http,full_package,monkeypatch,tmp_path):
    from tests.test_projects_read import PROJECT_KEYS,TEAM_KEYS,local_entry,shared
    app,access,*_=setup_http
    computer=_computer(tmp_path,monkeypatch,access)
    shop=shared(computer.home,'shop')
    computer.team('web-app',[local_entry(shop,'shop'),{'name':'site','origin':{'github':'example-org/site'}}])
    with TestClient(app,base_url=HOST) as client:
        assert post(client,'projects',None).status_code==403 and post(client,'projects','A'*43).status_code==403
        s=session(client,setup_http)
        token=s['token']
        before=access.path.read_bytes()
        # no setup approval is held here: the read needs the session alone, and writes nothing
        answer=post(client,'projects',token)
        assert answer.status_code==200,answer.text
        body=answer.json()
        assert set(body)=={'version','teams','local','more','unread'} and body['version']==1 and body['more'] is False
        assert body['unread']==[]
        (team,)=body['teams']
        assert set(team)==TEAM_KEYS and all(set(project)==PROJECT_KEYS for project in team['projects'])
        assert [project['name'] for project in team['projects']]==['shop','site'] and body['local'][0]['teams']==['web-app']
        assert 'set-cookie' not in answer.headers and access.path.read_bytes()==before
        for extra in ({'generation':str(uuid4())},{'fleet':'web-app'}):
            assert post(client,'projects',token,extra).status_code==403,extra
        assert post(client,'projects',token,extra={'X-Claudlobby-Owner':'0'}).status_code==403
        from tests.test_plane_owner_connected_http import post as connected
        assert connected(client,'logout',token=token).status_code==200
        assert post(client,'projects',token).status_code==403
    assert app.connected_setup.response_seconds({"setup_operation":"projects"})==15


def test_projects_read_caps_and_budget_reach_the_wire(setup_http,full_package,monkeypatch,tmp_path):
    from claudlobby.plane import projects_read
    from tests.test_projects_read import clone,local_entry,shared
    app,access,*_=setup_http
    computer=_computer(tmp_path,monkeypatch,access)
    shop=shared(computer.home,'shop')
    names=[f'p{index:02d}' for index in range(21)]
    computer.team('web-app',[local_entry(shop,'shop')]+[local_entry(computer.home/'claudfather-projects'/f'{name}.git',name) for name in names[:20]])
    clone(shop,computer.bot('web-app','lead')/'projects/shop')
    with TestClient(app,base_url=HOST) as client:
        token=session(client,setup_http)['token']
        team=post(client,'projects',token).json()['teams'][0]
        assert len(team['projects'])==20 and team['projects'][-1]['name']=='p19' and team['projects'][0]['copies']['lead']=='missing'
        assert team['more'] is True, "the 21st project is not listed, and the team says so"
        monkeypatch.setattr(projects_read,'BUDGET_SECONDS',0.0)
        late=post(client,'projects',token).json()
        assert late['more'] is True and late['local']==[] and late['teams'][0]['projects'][0]['copies']['lead']=='missing'


def test_state_carries_the_projects_change_beside_the_requests_waiting(setup_http,full_package,monkeypatch):
    from claudlobby import git_update
    _no_closing(monkeypatch)
    app,*_=setup_http
    request=str(uuid4())
    with TestClient(app,base_url=HOST) as client:
        token=session(client,setup_http)['token']
        assert post(client,'state',token).json()['team']['projects_change'] is None
        for record,expected in (({"request_id":request,"phase":"quiesce","mission_edit":{"kind":"projects","fleet":"web-app"}},{"state":"changing","request_id":request}),
                                ({"request_id":request,"phase":"quiesce","mission_edit":{"fleet":"web-app"}},None),
                                ({"request_id":request,"phase":"done","mission_edit":{"kind":"projects","fleet":"web-app"}},{"state":"done","request_id":request})):
            monkeypatch.setattr(git_update,'read_update',lambda installation,record=record:record)
            assert post(client,'state',token).json()['team']['projects_change']==expected


def test_projects_travel_the_ssh_route():
    from claudlobby.commands.owner_api_stdio import operation_request
    assert operation_request("setup-projects", {}, "A" * 43, None)[:4] == ("POST", "/api/owner/connected/setup/projects", b"", b"{}")
    for value, token in [({"fleet": "shop"}, "A" * 43), ({"generation": "x"}, "A" * 43), ({}, None)]:
        with pytest.raises(ValueError):
            operation_request("setup-projects", value, token, None)


def test_the_setup_operation_lists_agree():
    """The SSH route knows every operation the HTTP door serves. The browser side lists the same operations and inputs."""
    from claudlobby.commands.owner_api_stdio import _FIELDS
    from claudlobby.plane import owner_setup_http
    for operation in owner_setup_http.OPERATIONS:
        assert "setup-"+operation in _FIELDS,operation
    assert owner_setup_http.SESSION_ONLY<=owner_setup_http.OPERATIONS and owner_setup_http.NO_GENERATION<=owner_setup_http.OPERATIONS
    assert "projects" in owner_setup_http.SESSION_ONLY and "projects" in owner_setup_http.NO_GENERATION
