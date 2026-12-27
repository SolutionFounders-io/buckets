import importlib
import io
import re
import sys

import pytest

TOKEN = "test-token-0123456789"
PASSWORD = "correct horse battery staple"


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "buckets"))
    monkeypatch.setenv("ADMIN_TOKEN", TOKEN)
    monkeypatch.setenv("ADMIN_USERNAME", "ray")
    monkeypatch.setenv("ADMIN_PASSWORD", PASSWORD)
    sys.modules.pop("app", None)
    module = importlib.import_module("app")
    module.app.config["TESTING"] = True
    with module.app.test_client() as c:
        c.data_dir = tmp_path / "buckets"
        yield c


def csrf_from(html):
    return re.search(r'name="csrf(?:-token)?" (?:value|content)="([^"]+)"', html).group(1)


def login(client, username="ray", password=PASSWORD):
    page = client.get("/login").get_data(as_text=True)
    return client.post("/login", data={"username": username, "password": password, "csrf": csrf_from(page)})


def auth():
    return {"X-Admin-Token": TOKEN}


def test_dashboard_requires_login(client):
    response = client.get("/")
    assert response.status_code == 302
    assert response.headers["Location"].endswith("/login")
    assert client.get("/api/buckets").status_code == 401


def test_login_flow_and_csrf(client):
    assert login(client, password="wrong").status_code == 401
    response = login(client)
    assert response.status_code == 302
    page = client.get("/").get_data(as_text=True)
    assert "Buckets" in page
    csrf = csrf_from(page)
    # Session alone may read, but writes need the CSRF header.
    assert client.get("/api/buckets").status_code == 200
    assert client.post("/api/buckets", json={"name": "site"}).status_code == 403
    assert client.post("/api/buckets", json={"name": "site"}, headers={"X-CSRF-Token": csrf}).status_code == 201
    client.post("/logout", data={"csrf": csrf})
    assert client.get("/api/buckets").status_code == 401


def test_token_still_works_for_api_and_as_password(client, monkeypatch):
    assert client.get("/api/buckets", headers=auth()).status_code == 200
    assert client.get("/api/buckets", headers={"Authorization": f"Bearer {TOKEN}"}).status_code == 200
    assert client.get("/api/buckets", headers={"X-Admin-Token": "nope"}).status_code == 401


def test_bucket_url_pattern_unchanged(client):
    assert client.post("/api/buckets", json={"name": "acme"}, headers=auth()).status_code == 201
    # Placeholder until index.html exists.
    assert b"placeholder bucket is ready" in client.get("/b/acme/").data
    client.post("/api/buckets/acme/upload", headers=auth(),
                data={"file": (io.BytesIO(b"<h1>hi</h1>"), "index.html")})
    client.post("/api/buckets/acme/upload", headers=auth(),
                data={"file": (io.BytesIO(b"body{}"), "site.css"), "path": "assets"})
    assert client.get("/b/acme/").data == b"<h1>hi</h1>"
    assert client.get("/b/acme/assets/site.css").data == b"body{}"
    # The NGINX domain header serves the bucket at the root, for any path.
    assert client.get("/", headers={"X-Static-Bucket": "acme"}).data == b"<h1>hi</h1>"
    assert client.get("/assets/site.css", headers={"X-Static-Bucket": "acme"}).data == b"body{}"
    assert client.get("/login", headers={"X-Static-Bucket": "acme"}).status_code == 404
    assert client.get("/api/buckets", headers={"X-Static-Bucket": "acme", **auth()}).status_code == 404
    assert client.get("/b/acme/../../etc/passwd").status_code == 404


def test_folders_move_and_recursive_delete(client):
    client.post("/api/buckets", json={"name": "site"}, headers=auth())
    assert client.post("/api/buckets/site/folders", json={"path": "img/icons"}, headers=auth()).status_code == 201
    client.post("/api/buckets/site/upload", headers=auth(), data={
        "file": [(io.BytesIO(b"a"), "a.png"), (io.BytesIO(b"b"), "b.png")], "path": "img/icons"})
    tree = client.get("/api/buckets/site/files", headers=auth()).get_json()
    assert tree[0]["name"] == "img"
    assert {c["name"] for c in tree[0]["children"][0]["children"]} == {"a.png", "b.png"}

    assert client.post("/api/buckets/site/move", json={"from": "img/icons/a.png", "to": "logo.png"}, headers=auth()).status_code == 200
    assert client.get("/b/site/logo.png").data == b"a"
    assert client.post("/api/buckets/site/move", json={"from": "img", "to": "img/inner"}, headers=auth()).status_code == 400
    assert client.post("/api/buckets/site/move", json={"from": "../x", "to": "y"}, headers=auth()).status_code == 404

    assert client.delete("/api/buckets/site/files/img", headers=auth()).status_code == 409
    assert client.delete("/api/buckets/site/files/img?recursive=1", headers=auth()).status_code == 204
    assert not (client.data_dir / "site" / "img").exists()


def test_delete_bucket_requires_confirmation_when_not_empty(client):
    client.post("/api/buckets", json={"name": "old-site"}, headers=auth())
    client.post("/api/buckets/old-site/upload", headers=auth(), data={"file": (io.BytesIO(b"x"), "index.html")})
    assert client.delete("/api/buckets/old-site", headers=auth()).status_code == 409
    assert client.delete("/api/buckets/old-site?confirm=wrong", headers=auth()).status_code == 409
    assert client.delete("/api/buckets/old-site?confirm=old-site", headers=auth()).status_code == 204
    assert client.get("/b/old-site/").status_code == 404


def test_bucket_list_has_stats(client):
    client.post("/api/buckets", json={"name": "stats"}, headers=auth())
    client.post("/api/buckets/stats/upload", headers=auth(), data={"file": (io.BytesIO(b"12345"), "index.html")})
    [bucket] = client.get("/api/buckets", headers=auth()).get_json()
    assert bucket["hasIndex"] and bucket["files"] == 1 and bucket["size"] == 5


def test_login_backoff(client):
    for _ in range(5):
        login(client, password="bad")
    response = login(client)  # correct password, but still blocked
    assert response.status_code == 401
    assert b"Too many attempts" in response.data


def test_permission_error_gives_a_clear_message(client, monkeypatch):
    client.post("/api/buckets", json={"name": "ray-lab"}, headers=auth())
    client.post("/api/buckets/ray-lab/folders", json={"path": "img"}, headers=auth())
    module = sys.modules["app"]

    def denied(path, *args, **kwargs):
        raise PermissionError(13, "Permission denied", str(path))

    monkeypatch.setattr(module.shutil, "rmtree", denied)
    for response in (
        client.delete("/api/buckets/ray-lab/files/img?recursive=1", headers=auth()),
        client.delete("/api/buckets/ray-lab?confirm=ray-lab", headers=auth()),
    ):
        assert response.status_code == 500
        assert "chown -R 1000:1000" in response.get_json()["error"]


def test_empty_folder_and_bucket_with_empty_folders_can_be_deleted(client):
    client.post("/api/buckets", json={"name": "ray-lab"}, headers=auth())
    client.post("/api/buckets/ray-lab/folders", json={"path": "img"}, headers=auth())
    client.post("/api/buckets/ray-lab/folders", json={"path": "css"}, headers=auth())
    assert client.delete("/api/buckets/ray-lab/files/img?recursive=1", headers=auth()).status_code == 204
    assert client.delete("/api/buckets/ray-lab?confirm=ray-lab", headers=auth()).status_code == 204


def test_home_screen_icon_and_manifest_are_public(client):
    # Phones fetch these without the login session when adding the app.
    login_page = client.get("/login").get_data(as_text=True)
    icon = re.search(r'rel="apple-touch-icon"[^>]* href="([^"]+)"', login_page).group(1)
    manifest_url = re.search(r'rel="manifest" href="([^"]+)"', login_page).group(1)
    response = client.get(icon)
    assert response.status_code == 200
    assert response.mimetype == "image/png"
    response = client.get(manifest_url)
    assert response.status_code == 200
    assert response.mimetype == "application/manifest+json"
    manifest = response.get_json()
    for entry in manifest["icons"]:
        assert client.get(manifest_url.rsplit("/", 1)[0] + "/" + entry["src"]).status_code == 200
    login(client)
    dashboard = client.get("/").get_data(as_text=True)
    assert icon in dashboard and manifest_url in dashboard
