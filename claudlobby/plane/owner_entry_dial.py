"""Open the private owner's HTTPS connection through a dedicated tailscaled LocalAPI."""

import anyio
import httpcore
import httpx

_LOCAL = httpcore.URL("http://local-tailscaled.sock/localapi/v0/dial")


class _ConnectorBackend(httpcore.AsyncNetworkBackend):
    def __init__(self, path, target):
        self.path = path
        self.target = target

    async def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        if (host, port) != self.target:
            raise httpcore.ConnectError("unexpected connector destination")
        stream = None
        try:
            with anyio.fail_after(timeout):
                stream = await httpcore.AnyIOBackend().connect_unix_socket(self.path, timeout)
                local = httpcore.AsyncHTTP11Connection(_LOCAL.origin, stream)
                response = await local.handle_async_request(httpcore.Request("POST", _LOCAL, headers=[
                    (b"Host", b"local-tailscaled.sock"), (b"Connection", b"upgrade"),
                    (b"Upgrade", b"ts-dial"), (b"Dial-Network", b"tcp"),
                    (b"Dial-Host", host.encode("ascii")), (b"Dial-Port", str(port).encode("ascii")),
                    (b"Content-Length", b"0"),
                ]))
                headers = {name.lower(): value.lower() for name, value in response.headers}
                if (response.status != 101 or headers.get(b"upgrade") != b"ts-dial"
                        or headers.get(b"connection") != b"upgrade"):
                    # A 200 Dial-Self response means the destination is outside this daemon's routes.
                    raise httpcore.ConnectError("connector daemon did not accept the tailnet dial")
                return response.extensions["network_stream"]
        except BaseException as exc:
            if stream is not None:
                with anyio.CancelScope(shield=True):
                    await stream.aclose()
            if isinstance(exc, TimeoutError):
                raise httpcore.ConnectTimeout("connector daemon dial timed out") from None
            raise


class ConnectorTransport(httpx.AsyncHTTPTransport):
    def __init__(self, socket_path, private_origin):
        target = httpx.URL(private_origin)
        # HTTPX 0.28's transport delegates request, response, exception and close
        # handling to this pool. Only the TCP dial differs from its standard path.
        self._pool = httpcore.AsyncConnectionPool(
            ssl_context=httpx.create_ssl_context(verify=True, trust_env=False),
            max_connections=12, max_keepalive_connections=0,
            network_backend=_ConnectorBackend(socket_path, (target.raw_host.decode("ascii"), target.port or 443)),
        )
