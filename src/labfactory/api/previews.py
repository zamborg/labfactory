"""Loopback reverse proxy for a Lab's registered previews.

Preview pages come from the Factory's address but must not act as the Factory UI,
so every response is sandboxed into an opaque origin, like static Modules are.
"""
import asyncio
from html import escape
from urllib.parse import quote, urlsplit

import httpx
import websockets
from fastapi.responses import HTMLResponse, JSONResponse, Response, StreamingResponse
from starlette.middleware.cors import CORSMiddleware
from starlette.websockets import WebSocketDisconnect


HOST = "127.0.0.1"
SANDBOX = (
    "sandbox allow-scripts allow-forms allow-modals allow-downloads allow-popups "
    "allow-popups-to-escape-sandbox; frame-ancestors 'self'"
)
HOP_BY_HOP = {
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te", "trailer",
    "transfer-encoding", "upgrade",
}
# Factory credentials stay here; Host and Origin are replaced with the app's own.
REQUEST_DROP = HOP_BY_HOP | {"authorization", "cookie", "host", "origin", "referer"}
RESPONSE_DROP = HOP_BY_HOP | {
    "set-cookie", "content-security-policy", "content-security-policy-report-only", "x-frame-options",
    "cross-origin-opener-policy", "cross-origin-embedder-policy", "cross-origin-resource-policy",
}


class FactoryCORS(CORSMiddleware):
    """The API's CORS policy, except for previews, which answer for themselves."""

    async def __call__(self, scope, receive, send):
        parts = scope.get("path", "").split("/")
        if parts[1:3] == ["v1", "labs"] and parts[4:5] == ["previews"] and len(parts) > 6:
            await self.app(scope, receive, send)
        else:
            await super().__call__(scope, receive, send)


async def is_live(port):
    try:
        async with asyncio.timeout(0.5):
            _, writer = await asyncio.open_connection(HOST, port)
    except (OSError, TimeoutError):
        return False
    writer.close()
    return True


def _cors(request):
    """Let the sandboxed page, whose origin is `null`, call its own app."""
    if request.headers.get("origin") != "null":
        return {}
    return {
        "Access-Control-Allow-Origin": "null", "Access-Control-Allow-Credentials": "true",
        "Vary": "Origin",
    }


def _upstream_path(row, prefix, path, query):
    path = (prefix if row["keep_prefix"] else "/") + quote(path, safe="/:@!$&'()*+,;=~-._")
    return path + (f"?{query}" if query else "")


def _forward_headers(connection, row, prefix):
    headers = [(key, value) for key, value in connection.headers.items() if key not in REQUEST_DROP]
    headers += [
        ("host", f"{HOST}:{row['port']}"), ("x-forwarded-prefix", prefix.rstrip("/")),
        ("x-forwarded-proto", connection.url.scheme), ("x-forwarded-host", connection.headers.get("host", "")),
    ]
    if "origin" in connection.headers:
        headers.append(("origin", f"http://{HOST}:{row['port']}"))
    return headers


def _location(value, row, prefix):
    parts = urlsplit(value)
    if parts.netloc:
        if parts.hostname not in {HOST, "localhost"} or parts.port != row["port"]:
            return value
    elif not value.startswith("/"):
        return value
    if row["keep_prefix"] and parts.path.startswith(prefix.rstrip("/")):
        path = parts.path
    else:
        path = prefix + parts.path.lstrip("/")
    return path + (f"?{parts.query}" if parts.query else "") + (f"#{parts.fragment}" if parts.fragment else "")


def _offline(request, row):
    headers = {"Cache-Control": "no-store", "Content-Security-Policy": SANDBOX, **_cors(request)}
    message = f"Preview {row['name']} is offline: nothing is answering on {HOST}:{row['port']}"
    if "text/html" not in request.headers.get("accept", ""):
        return JSONResponse({"detail": message}, status_code=502, headers=headers)
    return HTMLResponse(
        "<!doctype html><meta charset=utf-8><title>Preview offline</title>"
        "<body style='font:15px system-ui;display:grid;place-content:center;min-height:90vh;color:#606779'>"
        f"<p>{escape(message)}.</p>",
        status_code=502, headers=headers,
    )


async def forward(request, row, prefix, path):
    cors = _cors(request)
    if request.method == "OPTIONS" and cors and "access-control-request-method" in request.headers:
        return Response(status_code=204, headers={
            **cors, "Access-Control-Allow-Methods": request.headers["access-control-request-method"],
            "Access-Control-Allow-Headers": request.headers.get("access-control-request-headers", ""),
        })
    has_body = "content-length" in request.headers or "transfer-encoding" in request.headers
    client = httpx.AsyncClient(trust_env=False, timeout=httpx.Timeout(None, connect=2))
    try:
        upstream = await client.send(client.build_request(
            request.method, f"http://{HOST}:{row['port']}" + _upstream_path(row, prefix, path, request.url.query),
            headers=_forward_headers(request, row, prefix), content=request.stream() if has_body else None,
        ), stream=True)
    except httpx.TransportError:
        await client.aclose()
        return _offline(request, row)
    except BaseException:
        await client.aclose()
        raise

    async def body():
        try:
            async for chunk in upstream.aiter_raw():
                yield chunk
        finally:
            await upstream.aclose()
            await client.aclose()

    response = StreamingResponse(body(), status_code=upstream.status_code)
    for key, value in upstream.headers.multi_items():
        if key == "location":
            value = _location(value, row, prefix)
        if key not in RESPONSE_DROP and not (cors and key.startswith("access-control-")):
            response.headers.append(key, value)
    response.headers["Content-Security-Policy"] = SANDBOX
    for key, value in cors.items():
        response.headers[key] = value
    return response


async def forward_socket(socket, row, prefix, path):
    url = f"ws://{HOST}:{row['port']}" + _upstream_path(row, prefix, path, socket.url.query)
    skip = REQUEST_DROP | {"accept-encoding", "user-agent"}
    try:
        upstream = await websockets.connect(
            url, origin=f"http://{HOST}:{row['port']}", subprotocols=socket.scope.get("subprotocols") or None,
            additional_headers=[
                (key, value) for key, value in _forward_headers(socket, row, prefix)
                if key not in skip and not key.startswith("sec-websocket-")
            ],
            proxy=None, max_size=None, open_timeout=5,
        )
    except (OSError, TimeoutError, websockets.WebSocketException):
        await socket.close(1013)
        return

    async def to_app():
        while True:
            message = await socket.receive()
            if message["type"] == "websocket.disconnect":
                return
            text = message.get("text")
            await upstream.send(text if text is not None else message["bytes"])

    async def to_browser():
        async for message in upstream:
            await (socket.send_text if isinstance(message, str) else socket.send_bytes)(message)

    async with upstream:
        await socket.accept(subprotocol=upstream.subprotocol)
        pumps = [asyncio.create_task(to_app()), asyncio.create_task(to_browser())]
        try:
            await asyncio.wait(pumps, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for pump in pumps:
                pump.cancel()
            results = await asyncio.gather(*pumps, return_exceptions=True)
        for error in results:
            if isinstance(error, Exception) and not isinstance(
                error, (WebSocketDisconnect, websockets.ConnectionClosed, RuntimeError)
            ):
                raise error
        if socket.client_state.name == "CONNECTED" and socket.application_state.name == "CONNECTED":
            code = upstream.close_code or 1000
            await socket.close(code if code not in {1005, 1006, 1015} else 1000)
