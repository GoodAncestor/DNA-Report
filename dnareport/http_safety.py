"""Keep secret-bearing responses private and bound ingress before form parsing."""
from starlette.datastructures import Headers, MutableHeaders
from starlette.exceptions import HTTPException
from starlette.responses import JSONResponse

PRIVATE = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer",
           "X-Robots-Tag": "noindex, nofollow"}
_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Content-Security-Policy": "frame-ancestors 'none'; base-uri 'none'; object-src 'none'",
}
_PRIVATE_PATHS = ("/result", "/claim", "/mcp", "/api", "/metrics", "/upload",
                  "/analyze", "/enqueue", "/explore")


class HttpSafety:
    def __init__(self, app, *, multipart_body_limit, json_body_limit=128 * 1024):
        self.app = app
        self.multipart_body_limit = multipart_body_limit
        self.json_body_limit = json_body_limit

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        path = scope["path"]
        private = any(path == prefix or path.startswith(prefix + "/") for prefix in _PRIVATE_PATHS)
        limit = self.multipart_body_limit if path == "/analyze" else self.json_body_limit
        received = 0
        started = False

        async def headers_send(message):
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
                headers = MutableHeaders(scope=message)
                for name, value in {**_HEADERS, **(PRIVATE if private else {})}.items():
                    headers[name] = value
            await send(message)

        async def bounded_receive():
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > limit:
                    # Preserve a typed HTTP error through Starlette's request parser.
                    raise HTTPException(413, "Request body exceeds the upload limit.")
            return message

        raw = Headers(scope=scope).get("content-length")
        if raw is not None:
            try:
                size = int(raw)
            except ValueError:
                return await JSONResponse({"detail": "Invalid Content-Length."}, status_code=400)(scope, receive, headers_send)
            if size > limit:
                return await JSONResponse({"detail": "Request body exceeds the upload limit."}, status_code=413)(scope, receive, headers_send)
        try:
            return await self.app(scope, bounded_receive, headers_send)
        except HTTPException as exc:
            if started:
                raise
            return await JSONResponse({"detail": exc.detail}, status_code=exc.status_code)(scope, receive, headers_send)
