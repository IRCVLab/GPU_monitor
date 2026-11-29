"""Owner-only servers: invisible without the owner cookie, like any other server with it."""
import dataclasses

import pytest

from api import auth
from api.test_routes import rescan_headers

KEY = "k" * 20 + "0123456789abcdefABCDEF-_"
HIDDEN, UNKNOWN = "beta-2", "gamma-3"


@pytest.fixture
def owner_api(collector_api, monkeypatch):
    host, request, origin = collector_api
    host.servers[1] = dataclasses.replace(host.servers[1], visibility="owner")
    host.restart()
    host.settle()
    host.use_fleet()
    monkeypatch.setattr(auth, "OWNER_KEY", KEY)
    return host, request, origin


def owner_cookie(request, key=KEY):
    code, _, headers = request("GET", f"/api/v2/owner?key={key}")
    assert code == 303 and headers["Location"] == "/"
    return headers["Set-Cookie"].split(";", 1)[0]


def same_error(a, b):
    (code_a, body_a, _), (code_b, body_b, _) = a, b
    strip = lambda body: {k: v for k, v in body["error"].items() if k != "request_id"}
    return code_a == code_b and strip(body_a) == strip(body_b)


def capture_path(host, request, cookie):
    _, detail, _ = request("GET", f"/api/v2/servers/{HIDDEN}", headers={"Cookie": cookie})
    volume = detail["volumes"][0]
    return f"/volumes/{volume['volume_id']}/captures/{volume['capture']['sha256']}"


def test_without_the_owner_cookie_the_server_does_not_exist(owner_api):
    host, request, origin = owner_api
    _, fleet, _ = request("GET", "/api/v2/fleet")
    assert [row["server_id"] for row in fleet["servers"]] == ["alpha-1"]
    tail = capture_path(host, request, owner_cookie(request))
    for suffix in ("", "/activity", tail):
        hidden = request("GET", f"/api/v2/servers/{HIDDEN}{suffix}")
        unknown = request("GET", f"/api/v2/servers/{UNKNOWN}{suffix}")
        assert hidden[0] == 404 and same_error(hidden, unknown), suffix
    post = rescan_headers(request, origin)
    hidden = request("POST", f"/api/v2/servers/{HIDDEN}/rescan", "{}", post)
    unknown = request("POST", f"/api/v2/servers/{UNKNOWN}/rescan", "{}", post)
    assert hidden[0] == 404 and same_error(hidden, unknown)


def test_the_owner_sees_and_rescans_it_like_any_server(owner_api):
    host, request, origin = owner_api
    cookie = owner_cookie(request)
    _, fleet, _ = request("GET", "/api/v2/fleet", headers={"Cookie": cookie})
    rows = {row["server_id"]: row for row in fleet["servers"]}
    assert list(rows) == ["alpha-1", HIDDEN]
    assert rows[HIDDEN]["visibility"] == "owner" and "visibility" not in rows["alpha-1"]
    for suffix in ("", "/activity", capture_path(host, request, cookie)):
        assert request("GET", f"/api/v2/servers/{HIDDEN}{suffix}", headers={"Cookie": cookie})[0] == 200, suffix
    post = rescan_headers(request, origin)
    post["Cookie"] += "; " + cookie
    host.fleet.start()
    code, body, _ = request("POST", f"/api/v2/servers/{HIDDEN}/rescan", "{}", post)
    assert code == 202, body


def test_network_links_of_a_hidden_server_are_dropped(owner_api):
    host, request, _ = owner_api

    class Traffic:
        def snapshot(self):
            return {"links": [{"server_id": "alpha-1"}, {"server_id": HIDDEN}], "sample_seconds": 10}

    host.runtime.network = Traffic()
    _, body, _ = request("GET", "/api/v2/network")
    assert body == {"links": [{"server_id": "alpha-1"}], "sample_seconds": 10}
    _, body, _ = request("GET", "/api/v2/network", headers={"Cookie": owner_cookie(request)})
    assert [link["server_id"] for link in body["links"]] == ["alpha-1", HIDDEN]


def test_the_owner_cookie_is_httponly_strict_and_lasts_400_days(owner_api, monkeypatch):
    _, request, _ = owner_api
    code, _, headers = request("GET", f"/api/v2/owner?key={KEY}")
    attrs = headers["Set-Cookie"].split("; ")
    assert code == 303 and headers["Referrer-Policy"] == "no-referrer"
    assert attrs[1:] == ["Path=/", f"Max-Age={400 * 86400}", "SameSite=Strict", "HttpOnly"]
    monkeypatch.setattr(auth, "SESSION_COOKIE_SECURE", True)
    assert request("GET", f"/api/v2/owner?key={KEY}")[2]["Set-Cookie"].endswith("; HttpOnly; Secure")


@pytest.mark.parametrize("query", ["", "?key=" + KEY[:-1] + "x", "?key=" + KEY + "x", f"?key={KEY}&key={KEY}",
                                   f"?key={KEY}&x=1", "?key=", "?key=%E2%82%AC", "?other=1"])
def test_a_wrong_key_is_an_unknown_path(owner_api, query):
    _, request, _ = owner_api
    code, body, headers = request("GET", "/api/v2/owner" + query)
    assert code == 404 and body["error"]["code"] == "NOT_FOUND" and "Set-Cookie" not in headers
    assert same_error((code, body, headers), request("GET", "/api/v2/nothing-here"))


def test_bad_cookies_show_nothing(owner_api):
    _, request, _ = owner_api
    good = owner_cookie(request).split("=", 1)[1]
    encoded, sig = good.rsplit(".", 1)
    bad = [
        encoded + "." + ("0" if sig[0] != "0" else "1") + sig[1:],  # tampered signature
        auth._b64(b'{"exp":9999999999,"iat":0,"scope":"owner"}') + "." + sig,  # tampered payload
        auth.make_owner_cookie(KEY, now=1),  # expired
        auth.make_owner_cookie("x" * 40),  # another key, or a rotated one
        "garbage", "", encoded + ".\u00e9",
    ]
    for value in bad:
        _, fleet, _ = request("GET", "/api/v2/fleet", headers={"Cookie": f"{auth.OWNER_COOKIE}={value}"})
        assert HIDDEN not in [row["server_id"] for row in fleet["servers"]], value


def test_without_a_key_file_no_one_is_the_owner(owner_api, monkeypatch):
    _, request, _ = owner_api
    cookie = owner_cookie(request)
    monkeypatch.setattr(auth, "OWNER_KEY", None)
    assert request("GET", f"/api/v2/owner?key={KEY}")[0] == 404
    _, fleet, _ = request("GET", "/api/v2/fleet", headers={"Cookie": cookie})
    assert HIDDEN not in [row["server_id"] for row in fleet["servers"]]


def test_logout_clears_the_cookie(owner_api):
    _, request, _ = owner_api
    code, _, headers = request("GET", "/api/v2/owner?logout=1")
    assert code == 303 and headers["Location"] == "/" and "Max-Age=0" in headers["Set-Cookie"]
    code, _, headers = request("DELETE", "/api/v2/owner")
    assert code == 204 and headers["Set-Cookie"].startswith(f"{auth.OWNER_COOKIE}=; ")
    code, body, headers = request("POST", "/api/v2/owner")
    assert code == 405 and headers["Allow"] == "GET, DELETE"


def test_owner_key_file_is_validated(tmp_path):
    assert auth.load_owner_key("") is None
    with pytest.raises(SystemExit, match="unreadable"):
        auth.load_owner_key(str(tmp_path / "missing"))
    for text in ("short", "has space " * 5, "x" * 300):
        (tmp_path / "key").write_text(text)
        with pytest.raises(SystemExit, match="URL-safe"):
            auth.load_owner_key(str(tmp_path / "key"))
    (tmp_path / "key").write_text(KEY + "\n")
    assert auth.load_owner_key(str(tmp_path / "key")) == KEY
