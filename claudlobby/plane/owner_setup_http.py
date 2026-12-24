"""Finite first-team HTTP door; identity AND local setup approval, never read authority."""
import asyncio
import re
from starlette.responses import JSONResponse
from ..command_result import CommandFailure
from .owner_access import AccessDenied, AccessUnavailable, VerifiedReader
from .owner_connected_actions_http import ConnectedActionsHTTP
from .owner_connected_http import _token
from .owner_workspace_http import _header, _json, _DEADLINE, InvalidRequest
from .owner_setup import SetupEngine, _uuid
from .owner_source import source_host_uid
from .starter_team import BOT

PREFIX="/api/owner/connected/setup/"
OPERATIONS=frozenset({"context","state","team","requests","projects","instructions","preview","launch","receipt","signin-begin","signin-status","signin-code","signin-cancel"})
#: Admitted by a connected session alone: the parts read and the two starter-team reads need no setup approval
#: and change nothing. They describe the signed-in owner's own computer, sent over the direct road to that
#: owner's session, which the connected reads already trust with far more (tasks, conversations). So a
#: read-only connection may send them too: the workspace page's Bots step reads the two starter-team parts.
SESSION_ONLY=frozenset({"state","team","requests","projects","instructions"})
#: Exempt from the generation check: they read no approval.
NO_GENERATION=frozenset({"context","state","team","requests","projects","instructions"})
#: The sign-in calls: a team approval's or a link approval's. On a computer that holds no link approval
#: they admit the team approval first, as every other call does, so their answers are today's; on one
#: that does, the approval is read once the payload names its generation (SetupEngine.signin_approval).
SIGNIN=frozenset({"signin-begin","signin-status","signin-code","signin-cancel"})

class SetupHTTP(ConnectedActionsHTTP):
    def __init__(self, access, *, config, authority, verify_principal, live=None):
        # Reuse maintained admission deadlines/owned workers, not action engines.
        from .owner_workspace_http import WorkspaceBootstrapHTTP
        WorkspaceBootstrapHTTP.__init__(self,access,config=config,authority=authority,verify_principal=verify_principal)
        self.engine=SetupEngine(access,live=live)

    # Preview runs core's updater: three stage processes and a systemctl check per unit, on a computer that may
    # have two cores, so it gets twice Launch's wait. The browser waits slightly longer (95 s) so it never gives up first.
    def response_seconds(self,scope): return {"launch":45,"preview":90}.get(scope.get("setup_operation"),15)

    async def _perform_action(self,scope,receive,operation,progress):
        if scope["method"]=="OPTIONS":
            requested=[field.strip().lower() for field in (_header(scope,b"access-control-request-headers") or "").split(",")]
            if (_header(scope,b"authorization") is not None or _header(scope,b"access-control-request-method")!="POST"
                    or len(requested)!=3 or set(requested)!={"authorization","content-type","x-claudlobby-owner"}): raise AccessDenied("setup_denied")
            principal=await self._principal(scope,_DEADLINE.get())
            await self._blocking(source_host_uid,self.access.root)
            binding=await self._blocking(self.workspace.active_binding,principal)
            if binding.issuer!=self.config.issuer or binding.operational_origin!=self.config.operational_origin: raise AccessDenied("setup_denied")
            return None,204
        token=_token(scope)
        if _header(scope,b"x-claudlobby-owner")!="1" or (_header(scope,b"content-type") or "").split(";",1)[0].lower()!="application/json": raise AccessDenied("setup_denied")
        principal=await self._principal(scope,_DEADLINE.get())
        await self._blocking(source_host_uid,self.access.root)
        reader=VerifiedReader(principal,token)
        linked=operation in SIGNIN and await self._blocking(self.engine.signin_link_held)
        grant=None if operation in SESSION_ONLY or linked else await self._blocking(self.engine.store.authorize,reader)
        if grant is None: await self._blocking(self.engine.store.session,reader)
        binding=await self._blocking(self.workspace.active_binding,principal)
        if binding.issuer!=self.config.issuer or binding.operational_origin!=self.config.operational_origin: raise AccessDenied("setup_denied")
        payload=await asyncio.wait_for(_json(receive,32768),5)
        expected={"signin-begin":{"generation","attempt_id"},"signin-status":{"generation","attempt_id"},
            "signin-code":{"generation","attempt_id","code"},"signin-cancel":{"generation","attempt_id"},"context":set(),"state":set(),"team":set(),"requests":set(),"projects":set(),"instructions":{"bot"},"preview":{"generation","goal"},"launch":{"generation","request_id","config_fingerprint","source_revision"},"receipt":{"generation","request_id","config_fingerprint","source_revision"}}[operation]
        if set(payload)!=expected: raise InvalidRequest
        if operation not in NO_GENERATION and (not _uuid(payload["generation"]) or grant is not None and payload["generation"]!=grant.generation): raise InvalidRequest
        if operation=="instructions" and (not isinstance(payload["bot"],str) or not BOT.fullmatch(payload["bot"])): raise InvalidRequest
        if operation=="preview" and (not isinstance(payload["goal"],str) or len(payload["goal"])>2000): raise InvalidRequest
        if operation in {"launch","receipt"}:
            if (not isinstance(payload["config_fingerprint"],str) or not re.fullmatch(r"[0-9a-f]{64}",payload["config_fingerprint"])
                    or not isinstance(payload["source_revision"],str) or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}",payload["source_revision"])
                    or not _uuid(payload["request_id"])): raise InvalidRequest
        if operation.startswith("signin-"):
            if not _uuid(payload["attempt_id"]): raise InvalidRequest
            if operation=="signin-code" and (not isinstance(payload["code"],str) or not 1<=len(payload["code"])<=2305): raise InvalidRequest
        if linked: grant=await self._blocking(self.engine.signin_approval,reader,payload["generation"])
        fn=getattr(self.engine,operation.replace("-","_"))
        progress[0]=True  # No refusal after engine entry implies no earlier effect.
        try:
            result=await self._blocking(fn,reader,**payload)
        except CommandFailure:
            # Canonical refusal may retain a original update operation. Inspect original
            # operation; no generic exception claims rollback or safe resend.
            raise AccessUnavailable() from None
        current=await self._principal(scope,_DEADLINE.get())
        await self._blocking(source_host_uid,self.access.root)
        if current!=principal: raise AccessDenied("setup_denied")
        if grant is None: await self._blocking(self.engine.store.session,VerifiedReader(current,token))
        else: await self._blocking(self.engine.signin.store_for(grant).authorize,VerifiedReader(current,token),expected=grant)
        return result,200

    async def __call__(self,scope,receive,send):
        # The inherited owned-worker carrier has fixed action route constants.
        # Re-map only our finite operation into that carrier, without any engine
        # substitution from request data. Context/prepare/send/receipt are local.
        operation=scope["path"][len(PREFIX):]
        if operation not in OPERATIONS:
            await JSONResponse({"state":"denied"},404,headers={"Cache-Control":"private, no-store"})(scope,receive,send);return
        mapped={"signin-begin":"prepare","signin-status":"receipt","signin-code":"prepare","signin-cancel":"receipt","context":"context","state":"context","team":"context","requests":"context","projects":"context","instructions":"context","preview":"prepare","launch":"send","receipt":"receipt"}[operation]
        # Concurrent requests must never modify an instance callback. Dispatch
        # translation belongs in the protected method using immutable path.
        translated={**scope,"path":"/api/owner/connected/actions/"+mapped,"setup_operation":operation}
        await super().__call__(translated,receive,send)

    async def _response(self,scope,receive,operation,progress):
        return await super()._response(scope,receive,scope["setup_operation"],progress)

    async def shutdown(self):
        # Stop HTTP admission first, then cancel/drain this exact private CLI
        # attempt before owner exit or the original Launch source handoff.
        self._stopping=True
        await super().shutdown()
        await asyncio.to_thread(self.engine.signin.shutdown)
