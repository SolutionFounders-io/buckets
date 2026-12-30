import importlib
import io
import re
import stat
import sys
import threading
import time
import zipfile

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

import deploys

DEPLOY = "https://deploy.example.com"
DASHBOARD = "https://dash.example.com"
TOKEN = {"X-Admin-Token": "test-token-0123456789"}
GITHUB_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
OTHER_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
LINK = {"mode": "github", "repository": "ray/site", "refType": "branch", "ref": "main"}


@pytest.fixture()
def client(tmp_path, monkeypatch):
    for name, value in {
        "DATA_DIR": str(tmp_path / "buckets"), "ADMIN_TOKEN": TOKEN["X-Admin-Token"], "ADMIN_PASSWORD": "pw",
        "DASHBOARD_URL": DASHBOARD, "BUCKETS_URL": "http://192.0.2.1:8400", "DEPLOY_URL": DEPLOY,
        "DEPLOY_KEEP": "2", "DEPLOY_MAX_MB": "1", "MAX_UPLOAD_MB": "2",
    }.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(deploys, "_download_keys", lambda: {"k1": GITHUB_KEY.public_key()})
    monkeypatch.setattr(deploys, "_keys", {})
    monkeypatch.setattr(deploys, "_keys_tried", 0.0)
    sys.modules.pop("app", None)
    module = importlib.import_module("app")
    with module.app.test_client() as c:
        c.data_dir = tmp_path / "buckets"
        assert c.post("/api/buckets", json={"name": "site"}, headers=TOKEN).status_code == 201
        yield c


def site(files=None, **extra):
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as bundle:
        for name, data in (files or {"index.html": "v1", **extra}).items():
            bundle.writestr(name, data)
    return out.getvalue()


def token(key=GITHUB_KEY, headers=None, algorithm="RS256", **changes):
    now = int(time.time())
    claims = {
        "iss": deploys.GITHUB_ISSUER, "aud": DEPLOY, "iat": now, "nbf": now, "exp": now + 300,
        "repository": "ray/site", "repository_id": "42", "ref": "refs/heads/main",
        "event_name": "push", "sha": "a" * 40, "actor": "ray", **changes,
    }
    claims = {k: v for k, v in claims.items() if v is not None}
    return jwt.encode(claims, key, algorithm=algorithm, headers=headers or {"kid": "k1"})


def configure(client, settings, bucket="site"):
    return client.put(f"/api/buckets/{bucket}/deploy", json=settings, headers=TOKEN)


def send(client, credential, body=None, bucket="site", base_url=DEPLOY, **headers):
    return client.post(f"/deploy/{bucket}", data=site() if body is None else body, base_url=base_url,
                       headers={"Authorization": f"Bearer {credential}", **headers})


def live(client, path="", bucket="site"):
    return client.get(f"/b/{bucket}/{path}")


def test_buckets_are_closed_by_default(client):
    assert send(client, token()).status_code == 403
    assert send(client, TOKEN["X-Admin-Token"]).status_code == 403
    assert send(client, "").status_code == 403


def test_github_deploy_replaces_the_whole_site(client):
    client.post("/api/buckets/site/upload", headers=TOKEN, data={"file": (io.BytesIO(b"old"), "old.html")})
    configure(client, LINK)
    response = send(client, token(), site({
        "./index.html": "v1", "_astro/app.js": "js", ".well-known/security.txt": "s", ".nojekyll": ""}))
    assert response.status_code == 201, response.json
    assert response.json["files"] == 3
    assert live(client).data == b"v1"
    assert live(client, "_astro/app.js").data == b"js"
    assert live(client, ".well-known/security.txt").data == b"s"
    assert live(client, "old.html").status_code == 404
    assert client.get("/", headers={"X-Static-Bucket": "site"}).data == b"v1"


@pytest.mark.parametrize("changes", [
    {"repository": "evil/site"}, {"ref": "refs/heads/dev"}, {"ref": "refs/pull/1/merge", "event_name": "pull_request"},
    {"event_name": "pull_request_target"}, {"event_name": "workflow_run"}, {"ref": "refs/tags/main"},
    {"aud": "https://github.com/ray"}, {"iss": "https://evil.example"}, {"exp": 1}, {"exp": None},
    {"key": OTHER_KEY}, {"headers": {"kid": "unknown"}}, {"key": "x" * 40, "algorithm": "HS256"},
    {"key": None, "algorithm": "none"},
])
def test_github_token_has_to_match_exactly(client, changes):
    configure(client, LINK)
    response = send(client, token(**changes))
    assert response.status_code == 403
    assert b"placeholder" in live(client).data


def test_a_recreated_repository_with_the_same_name_is_refused(client):
    configure(client, LINK)
    assert send(client, token()).status_code == 201
    assert send(client, token(repository_id="43")).status_code == 403
    configure(client, {**LINK, "ref": "release"})  # changing the branch keeps the pin
    assert send(client, token(repository_id="43", ref="refs/heads/release")).status_code == 403
    assert send(client, token(ref="refs/heads/release")).status_code == 201


def test_version_tags(client):
    configure(client, {**LINK, "refType": "tag", "ref": "v*"})
    assert send(client, token(ref="refs/tags/v1.2.0", event_name="release")).status_code == 201
    assert send(client, token(ref="refs/tags/beta")).status_code == 403
    assert send(client, token(ref="refs/heads/v1")).status_code == 403


def test_key_works_for_one_bucket_until_replaced(client):
    client.post("/api/buckets", json={"name": "other"}, headers=TOKEN)
    key = configure(client, {"mode": "key"}).json["key"]
    configure(client, {"mode": "key"}, "other")
    assert send(client, key).status_code == 201
    assert send(client, key, bucket="other").status_code == 403
    assert send(client, token()).status_code == 403
    assert client.get("/api/buckets", headers={"Authorization": f"Bearer {key}"}).status_code == 401
    assert "key" not in configure(client, {"mode": "key"}).json
    assert key not in (client.data_dir / ".system/buckets/site/deploy.json").read_text()
    assert "keyHash" not in client.get("/api/buckets/site/deploy", headers=TOKEN).text
    newer = configure(client, {"mode": "key", "newKey": True}).json["key"]
    assert send(client, key).status_code == 403
    assert send(client, newer).status_code == 201
    configure(client, {"mode": "closed"})
    assert send(client, newer).status_code == 403


def test_deploy_address_answers_nothing_but_deploys(client):
    configure(client, LINK)
    for host in (DEPLOY, "https://DEPLOY.example.com.", "https://deploy.example.com:444"):
        for path in ("/", "/login", "/health", "/api/buckets", "/b/site/", "/deploy/site", "/_buckets/static/app.css"):
            assert client.get(path, base_url=host, headers=TOKEN).status_code == 404, (host, path)
        assert client.get("/", base_url=host, headers={"X-Static-Bucket": "site"}).status_code == 404
        assert client.post("/api/buckets", json={"name": "abc"}, base_url=host, headers=TOKEN).status_code == 404
    # And deploys are refused everywhere else.
    assert send(client, token(), base_url=DASHBOARD).status_code == 404
    assert send(client, token(), base_url="http://192.0.2.1:8400").status_code == 404
    assert send(client, token(), base_url="http://192.0.2.1:8400", **{"X-Static-Bucket": "site"}).status_code == 405


def link_entry():
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as bundle:
        bundle.writestr("index.html", "x")
        info = zipfile.ZipInfo("passwd")
        info.create_system, info.external_attr = 3, (stat.S_IFLNK | 0o777) << 16
        bundle.writestr(info, "/etc/passwd")
    return out.getvalue()


@pytest.mark.parametrize("body", [
    site({"index.html": "x", "../evil.html": "x"}),
    site({"index.html": "x", "a/../../evil.html": "x"}),
    site({"index.html": "x", "/etc/evil": "x"}),
    site({"index.html": "x", "a\\b": "x"}),
    site({"index.html": "x", ".env": "SECRET=1"}),
    site({"index.html": "x", "a/.git/config": "x"}),
    site({"index.html": "x", "a": "x", "a/b": "x"}),
    site({"page.html": "no index"}),
    site({"index.html": "x", "bomb": b"\0" * (1024 * 1024 + 1)}),
    link_entry(), b"", b"not a zip", site()[:-30],
])
def test_bad_uploads_change_nothing(client, body):
    configure(client, LINK)
    assert send(client, token()).status_code == 201
    response = send(client, token(), body)
    assert response.status_code == 400
    assert response.json["error"]
    assert live(client).data == b"v1"
    assert not list((client.data_dir / ".system/incoming").iterdir())
    assert sorted(p.name for p in client.data_dir.iterdir()) == [".system", "site"]


def test_versions_are_kept_restored_and_pruned(client):
    configure(client, LINK)
    ids = [send(client, token(), site({"index.html": f"v{n}"})).json["id"] for n in range(1, 5)]
    assert live(client).data == b"v4"
    info = client.get("/api/buckets/site/deploy", headers=TOKEN).json
    assert [r["id"] for r in info["releases"]] == [ids[2], ids[1]]
    kept = client.data_dir / ".system/buckets/site/releases"
    assert {p.name for p in kept.iterdir()} == {ids[2], ids[1]}
    info = client.post("/api/buckets/site/deploy/restore", json={"id": ids[1]}, headers=TOKEN).json
    assert live(client).data == b"v2"
    assert info["current"]["id"] == ids[1]
    assert [r["id"] for r in info["releases"]] == [ids[3], ids[2]]
    assert client.post("/api/buckets/site/deploy/restore", json={"id": "../../x"}, headers=TOKEN).status_code == 404


def test_new_bucket_never_inherits_settings(client):
    configure(client, LINK)
    assert send(client, token()).status_code == 201
    assert client.delete("/api/buckets/site?confirm=site", headers=TOKEN).status_code == 204
    assert send(client, token()).status_code == 403
    client.post("/api/buckets", json={"name": "site"}, headers=TOKEN)
    assert client.get("/api/buckets/site/deploy", headers=TOKEN).json["mode"] == "closed"
    assert send(client, token()).status_code == 403


def test_closing_a_bucket_stops_an_upload_under_way(client, monkeypatch):
    configure(client, LINK)
    real = deploys.unpack

    def slow(*args):
        sys.modules["app"].store.configure("site", {"mode": "closed"})
        return real(*args)

    monkeypatch.setattr(deploys, "unpack", slow)
    assert send(client, token()).status_code == 403
    assert b"placeholder" in live(client).data


def test_visitors_never_see_a_gap(client):
    configure(client, LINK)
    send(client, token())
    index = client.data_dir / "site" / "index.html"
    missing, stop = [], threading.Event()

    def watch():
        while not stop.is_set():
            if not index.is_file():
                missing.append(1)

    watcher = threading.Thread(target=watch)
    watcher.start()
    for _ in range(40):
        assert send(client, token()).status_code == 201
    stop.set()
    watcher.join()
    assert not missing


def test_settings_need_sign_in_and_are_checked(client):
    assert client.get("/api/buckets/site/deploy").status_code == 401
    assert client.put("/api/buckets/site/deploy", json=LINK).status_code == 401
    assert client.get("/api/buckets/.system/deploy", headers=TOKEN).status_code == 404
    assert live(client, bucket=".system").status_code == 404
    for bad in ({}, {"mode": "open"}, {**LINK, "repository": "nope"}, {**LINK, "ref": 'x"\n'}, {**LINK, "ref": "*"},
                {**LINK, "refType": "any"}):
        assert configure(client, bad).status_code == 400
    assert configure(client, {**LINK, "repository": "https://github.com/ray/site.git"}).json["repository"] == "ray/site"


def test_workflow_matches_the_settings(client):
    text = configure(client, LINK).json["workflow"]
    assert 'branches: ["main"]' in text and "id-token: write" in text and "secrets." not in text
    assert f'"{DEPLOY}/deploy/site"' in text
    text = configure(client, {"mode": "key"}).json["workflow"]
    assert "id-token" not in text and "${{ secrets.BUCKETS_DEPLOY_KEY }}" in text
    assert all(re.search(r"@[0-9a-f]{40} #", line) for line in text.splitlines() if "uses:" in line)


@pytest.mark.parametrize("changes", [
    {"DEPLOY_URL": "http://deploy.example.com"}, {"DEPLOY_URL": DASHBOARD}, {"DASHBOARD_URL": ""}])
def test_unsafe_deploy_settings_stop_startup(client, monkeypatch, changes):
    for name, value in changes.items():
        monkeypatch.setenv(name, value)
    sys.modules.pop("app", None)
    with pytest.raises(RuntimeError):
        importlib.import_module("app")
