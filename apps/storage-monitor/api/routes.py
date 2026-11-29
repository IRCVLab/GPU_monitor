"""Versioned dashboard routes and the release asset allowlist."""
from dataclasses import asdict, dataclass, field
import json
from pathlib import Path
import posixpath
import re
import logging
import os
from typing import BinaryIO
from urllib.parse import parse_qs

from api import auth
from api.errors import RequestError
from collector.ids import SERVER_ID_RE, VOLUME_ID_RE, SHA256_RE
from collector.view import activity_body, server_bytes, encode
from collector.errors import RescanDisabled, StoreUnavailable, UnknownServer

VIEWER_DIR = Path(__file__).resolve().parents[1] / "viewer"


# The release validator runs independently of the installed app. test_static
# compares both inventories so a release cannot omit or expose a viewer asset.
ASSETS = (
    "index.html",
    "api.js",
    "columns.js",
    "echarts.min.js",
    "effects.js",
    "format.js",
    "main.js",
    "removal.js",
    "router.js",
    "state.js",
    "store.js",
    "styles.css",
    "users-chart.js",
    "views/files.js",
    "views/header.js",
    "views/network.js",
    "views/notices.js",
    "views/overview.js",
    "views/scan-status.js",
    "views/selection-bar.js",
    "views/server.js",
    "views/theme.js",
    "views/treemap.js",
    "views/users.js",
)
STATIC = {"/" + name: VIEWER_DIR / name for name in ASSETS}
STATIC["/"] = STATIC["/index.html"]
CONTENT_TYPES = {".js": "text/javascript", ".html": "text/html", ".css": "text/css"}


def static(handler, path):
    asset = STATIC.get(path)
    if asset is None:
        raise RequestError("NOT_FOUND")
    if handler.command not in ("GET", "HEAD"):
        raise RequestError("METHOD_NOT_ALLOWED", headers={"Allow": "GET, HEAD"})
    return Response([asset.read_bytes()], content_type=CONTENT_TYPES[asset.suffix])


@dataclass
class Response:
    chunks: list[bytes]
    status: int = 200
    headers: dict = field(default_factory=dict)
    content_type: str = "application/json"
    stream: BinaryIO | None = None


def json_response(obj, status=200, headers=None):
    return Response([json.dumps(obj, sort_keys=True, separators=(",", ":")).encode()], status, headers or {})


def hidden_servers(handler):
    """Owner-only servers, unless this is the owner's session: to everyone else they do not exist."""
    if handler._is_owner():
        return frozenset()
    source = handler.server.runtime.fleet
    return frozenset(s.id for s in (source.servers if source else ()) if s.visibility == "owner")


def reveal(handler, sid):
    if sid in hidden_servers(handler):
        raise UnknownServer("server id is not in enabled inventory")


def owner(handler, query):
    """GET ?key=<key> opens the owner session; GET ?logout=1 or DELETE ends it. A wrong key is the
    404 of a path that does not exist."""
    if handler.command == "DELETE" or query == "logout=1":
        cookie = {"Set-Cookie": auth.owner_cookie_header("", 0)}
        return Response([], 204, cookie) if handler.command == "DELETE" else Response([], 303, dict(cookie, Location="/"))
    try:
        params = parse_qs(query, strict_parsing=True, max_num_fields=1)
    except ValueError:
        raise RequestError("NOT_FOUND") from None
    keys = params.get("key", [])
    if set(params) != {"key"} or len(keys) != 1 or not auth.owner_key_matches(keys[0], auth.OWNER_KEY):
        raise RequestError("NOT_FOUND")
    cookie = auth.owner_cookie_header(auth.make_owner_cookie(auth.OWNER_KEY), auth.OWNER_TTL_SECONDS)
    return Response([], 303, {"Set-Cookie": cookie, "Location": "/", "Referrer-Policy": "no-referrer"})


def session(handler):
    body, cookie = handler._session()
    return json_response(body, headers={"Set-Cookie": cookie} if cookie else {})


def rescan(handler, server_id):
    try:
        length = int(handler.headers.get("Content-Length", "0") or "0")
    except ValueError:
        raise RequestError("BAD_REQUEST") from None
    if length < 0:
        raise RequestError("BAD_REQUEST")
    if length > 1024:
        raise RequestError("BODY_TOO_LARGE")
    if not length:
        raise RequestError("BAD_REQUEST")
    try:
        text = handler.rfile.read(length).decode().lstrip()
        body, end = json.JSONDecoder().raw_decode(text)
        if text[end:].strip():
            raise ValueError
    except (ValueError, RecursionError):
        raise RequestError("BAD_REQUEST") from None
    if body != {}:
        raise RequestError("BAD_REQUEST")
    actor = handler._require_post_auth()
    runtime = handler.server.runtime
    if runtime.fleet is None:
        raise RescanDisabled()
    reveal(handler, server_id)
    if not runtime.runs_actors:
        runtime.fleet.lookup(server_id)
        raise RescanDisabled()
    result = runtime.fleet.request_rescan(server_id, actor)
    return json_response({"job": result["job"]}, 202)


def fleet(handler):
    runtime = handler.server.runtime
    source = runtime.fleet
    now = source.clock.monotonic()
    rows = []
    hidden = hidden_servers(handler)
    for view in source.views():
        if view.server.id in hidden:
            continue
        try:
            rows.append(server_bytes(view, now, runtime.capacity_thresholds))
        except Exception:
            logging.exception("failed to render server %s", view.server.id)
            rows.append(encode({"server_id": view.server.id, "status": "error", "error": {"code": "INTERNAL"}}))
    header = encode({"generated_unix": int(source.clock.time()), "rollout": source.rollout_view(),
                     "policy": {"capacity_thresholds": asdict(runtime.capacity_thresholds)}})
    return Response([header[:-1], b',"servers":[', b",".join(rows), b"]}"])


def network(handler):
    traffic = handler.server.runtime.network
    body = traffic.snapshot() if traffic else {"links": []}
    hidden = hidden_servers(handler)
    return json_response(dict(body, links=[link for link in body["links"] if link["server_id"] not in hidden]))


def checked_view(source, sid):
    view = source.view(sid)
    if view.error and view.publication is None:
        if view.error == StoreUnavailable.code:
            raise StoreUnavailable()
        raise RequestError(view.error)
    return view


def detail(handler, sid):
    runtime = handler.server.runtime
    reveal(handler, sid)
    view = checked_view(runtime.fleet, sid)
    return Response([server_bytes(view, runtime.fleet.clock.monotonic(), runtime.capacity_thresholds, detail=True)])


def activity(handler, sid):
    reveal(handler, sid)
    source = handler.server.runtime.fleet
    return json_response(activity_body(checked_view(source, sid), source.clock.monotonic()))


def capture(handler, sid, vid, sha):
    reveal(handler, sid)
    source = handler.server.runtime.fleet
    view = checked_view(source, sid)
    pub = view.publication
    manifest = pub.manifest if pub else None
    if manifest is None or manifest.volume(vid) is None:
        raise RequestError("UNKNOWN_VOLUME")
    if pub.captures.get(vid, {}).get("sha256") != sha:
        raise RequestError("CAPTURE_GONE")
    headers = {"Content-Encoding": "gzip", "ETag": f'"{sha}"',
               "Cache-Control": "private, max-age=31536000, immutable"}
    stream = source.open_capture(sid, vid, sha)
    try:
        headers["Content-Length"] = str(os.fstat(stream.fileno()).st_size)
    except OSError:
        stream.close()
        raise StoreUnavailable() from None
    return Response([], headers=headers, stream=stream)


ROUTES = (
    ("GET", r"/api/v2/session", session, "session"),
    ("GET", r"/api/v2/owner", owner, "owner"),
    ("DELETE", r"/api/v2/owner", owner, "owner"),
    ("GET", r"/api/v2/fleet", fleet, "read"),
    ("GET", r"/api/v2/network", network, "read"),
    ("GET", r"/api/v2/servers/([^/]+)", detail, "read"),
    ("GET", r"/api/v2/servers/([^/]+)/activity", activity, "read"),
    ("GET", r"/api/v2/servers/([^/]+)/volumes/([^/]+)/captures/([^/]+)", capture, "read"),
    ("POST", r"/api/v2/servers/([^/]+)/rescan", rescan, "rescan"),

)


def dispatch(handler, target):
    path = target.partition("?")[0]
    if (not path.startswith("/") or path.startswith("//") or posixpath.normpath(path) != path
            or any(c in path for c in "%\\\x00#")):
        raise RequestError("NOT_FOUND")
    allowed = []
    for method, pattern, action, access in ROUTES:
        match = re.fullmatch(pattern, path)
        if match is None:
            continue
        if handler.command != method:
            allowed.append(method)
            continue
        if access == "owner":
            return action(handler, target.partition("?")[2])
        if "?" in target or any(not regex.fullmatch(param) for regex, param in
                                zip((SERVER_ID_RE, VOLUME_ID_RE, SHA256_RE), match.groups())):
            raise RequestError("BAD_REQUEST")
        if access == "read":
            handler._require_read_auth()
            if handler.server.runtime.fleet is None:
                raise StoreUnavailable()
        return action(handler, *match.groups())
    if allowed:
        raise RequestError("METHOD_NOT_ALLOWED", headers={"Allow": ", ".join(allowed)})
    return static(handler, path)
