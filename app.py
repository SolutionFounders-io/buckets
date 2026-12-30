"""Private multi-bucket static-site host for a small Docker deployment.

Public URLs are unchanged:
  * ``/b/<bucket>/<path>`` serves a bucket directly.
  * Any request carrying the ``X-Static-Bucket`` header (set by NGINX for a
    public domain) serves that bucket at the root of the domain.

Everything else is the private dashboard, protected by a login session, and
the JSON API, which accepts either that session or the ``ADMIN_TOKEN``.
"""
import hashlib
import hmac
import os
import re
import secrets
import shutil
import threading
import time
from datetime import timedelta
from functools import wraps
from pathlib import Path
from urllib.parse import quote, urlsplit

from flask import (
    Flask,
    Response,
    abort,
    jsonify,
    redirect,
    render_template,
    request,
    send_from_directory,
    session,
    url_for,
)
from werkzeug.exceptions import HTTPException, RequestEntityTooLarge
from werkzeug.security import check_password_hash
from werkzeug.utils import secure_filename

import deploys

DATA_DIR = Path(os.getenv("DATA_DIR", "/data/buckets")).resolve()
ADMIN_TOKEN = os.getenv("ADMIN_TOKEN", "")
ADMIN_USERNAME = os.getenv("ADMIN_USERNAME", "admin")
ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "")
ADMIN_PASSWORD_HASH = os.getenv("ADMIN_PASSWORD_HASH", "")
MAX_UPLOAD_MB = int(os.getenv("MAX_UPLOAD_MB", "100"))
SESSION_DAYS = int(os.getenv("SESSION_DAYS", "14"))
# With DASHBOARD_URL set, sign-in works only on that hostname and buckets are
# never served there, so a script inside a site can't use the dashboard session.
DASHBOARD_URL = os.getenv("DASHBOARD_URL", "").strip().rstrip("/")
BUCKETS_URL = os.getenv("BUCKETS_URL", "").strip().rstrip("/")
# The only address that accepts deploys, and it accepts nothing else. Without it
# deploys are off.
DEPLOY_URL = os.getenv("DEPLOY_URL", "").strip().rstrip("/")
DEPLOY_KEEP = max(1, int(os.getenv("DEPLOY_KEEP", "5")))
DEPLOY_MAX_MB = int(os.getenv("DEPLOY_MAX_MB", "500"))
COOKIE_SECURE = os.getenv(
    "SESSION_COOKIE_SECURE", "true" if DASHBOARD_URL.startswith("https://") else "false"
).lower() in {"1", "true", "yes"}
BUCKET_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{1,61}[a-z0-9])?$")

if not (ADMIN_TOKEN or ADMIN_PASSWORD or ADMIN_PASSWORD_HASH):
    raise RuntimeError(
        "Set ADMIN_PASSWORD (or ADMIN_PASSWORD_HASH) and/or ADMIN_TOKEN to a long, unique secret"
    )
DATA_DIR.mkdir(parents=True, exist_ok=True)


def url_hostname(setting, value):
    parts = urlsplit(value)
    if parts.scheme not in {"http", "https"} or not parts.hostname or parts.path:
        raise RuntimeError(f"{setting} must look like https://buckets.example.com, without a path")
    return parts.hostname


DASHBOARD_HOST = url_hostname("DASHBOARD_URL", DASHBOARD_URL) if DASHBOARD_URL else ""
if DASHBOARD_HOST:
    if not BUCKETS_URL:
        raise RuntimeError("DASHBOARD_URL also needs BUCKETS_URL, the address that serves /b/<bucket>/")
    # Cookies ignore the port, so the hostnames themselves have to differ.
    if url_hostname("BUCKETS_URL", BUCKETS_URL) == DASHBOARD_HOST:
        raise RuntimeError("DASHBOARD_URL and BUCKETS_URL must use different hostnames")

DEPLOY_HOST = url_hostname("DEPLOY_URL", DEPLOY_URL) if DEPLOY_URL else ""
if DEPLOY_HOST:
    if not DEPLOY_URL.startswith("https://"):
        raise RuntimeError("DEPLOY_URL must start with https://")
    if not DASHBOARD_HOST:
        raise RuntimeError("DEPLOY_URL also needs DASHBOARD_URL, so deployed sites can't reach the dashboard")
    if DEPLOY_HOST in {DASHBOARD_HOST, url_hostname("BUCKETS_URL", BUCKETS_URL)}:
        raise RuntimeError("DEPLOY_URL must use a hostname of its own")

store = deploys.Store(DATA_DIR, keep=DEPLOY_KEEP, max_bytes=DEPLOY_MAX_MB * 1024 * 1024)


def find_unwritable(root, limit=5):
    """List a few folders the app can't change, e.g. after a uid change."""
    found = []
    for current, dirs, _files in os.walk(root):
        if not os.access(current, os.W_OK | os.X_OK):
            found.append(current)
            dirs[:] = []
            if len(found) >= limit:
                break
    return found

app = Flask(__name__, static_url_path="/_buckets/static")
app.config.update(
    MAX_CONTENT_LENGTH=MAX_UPLOAD_MB * 1024 * 1024,
    # Every gunicorn worker must sign cookies with the same key, so derive it
    # from the configured secrets when SECRET_KEY is not given explicitly.
    SECRET_KEY=os.getenv("SECRET_KEY")
    or hashlib.sha256(
        f"buckets-session:{ADMIN_TOKEN}:{ADMIN_PASSWORD}:{ADMIN_PASSWORD_HASH}".encode()
    ).hexdigest(),
    SESSION_COOKIE_NAME="buckets_session",
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=COOKIE_SECURE,
    PERMANENT_SESSION_LIFETIME=timedelta(days=SESSION_DAYS),
)


# --------------------------------------------------------------------------
# Paths and buckets
# --------------------------------------------------------------------------

def valid_bucket(name):
    return bool(BUCKET_RE.fullmatch(name or ""))


def bucket_dir(name):
    if not valid_bucket(name):
        abort(404)
    result = (DATA_DIR / name).resolve()
    if result.parent != DATA_DIR:
        abort(404)
    return result


def existing_bucket(name):
    directory = bucket_dir(name)
    if not directory.is_dir():
        abort(404)
    return directory


def clean_pieces(path):
    """Split a user-supplied relative path into safe pieces, or return None."""
    raw = [p for p in str(path or "").replace("\\", "/").split("/") if p]
    pieces = [secure_filename(p) for p in raw]
    if any(not p for p in pieces):
        return None
    return pieces


def inside(directory, relative):
    """Resolve an existing relative path inside a bucket, refusing escapes."""
    target = (directory / relative).resolve()
    if target == directory or directory not in target.parents:
        abort(404)
    return target


def bucket_stats(directory):
    files = size = 0
    for root, _dirs, names in os.walk(directory):
        for filename in names:
            files += 1
            try:
                size += os.path.getsize(os.path.join(root, filename))
            except OSError:
                pass
    return files, size


# --------------------------------------------------------------------------
# Public bucket serving (unchanged URL pattern)
# --------------------------------------------------------------------------

def bucket_placeholder(name):
    escaped = name.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    return Response(
        f'''<!doctype html><meta charset="utf-8"><title>{escaped}</title>
<style>body{{font:16px system-ui,sans-serif;max-width:42rem;margin:12vh auto;padding:0 1.5rem;color:#172033}}code{{background:#eef2f7;padding:.15rem .35rem;border-radius:.25rem}}</style>
<h1>{escaped}</h1><p>This placeholder bucket is ready.</p><p>Upload an <code>index.html</code> file to publish this site.</p>''',
        mimetype="text/html",
    )


def serve_bucket(name, path=""):
    root = bucket_dir(name)
    if not root.is_dir():
        abort(404)
    candidate = (root / Path(path)).resolve()
    if candidate != root and root not in candidate.parents:
        abort(404)
    if candidate.is_dir():
        candidate = candidate / "index.html"
    if candidate.is_file():
        return send_from_directory(root, str(candidate.relative_to(root)), conditional=True)
    if not path or path.endswith("/"):
        return bucket_placeholder(name)
    abort(404)


def request_host():
    try:
        return (urlsplit(f"//{request.host}").hostname or "").rstrip(".")
    except ValueError:
        return ""


@app.before_request
def deploy_host_only_deploys():
    """The deploy address is public, so nothing else may answer there."""
    if DEPLOY_HOST and request_host() == DEPLOY_HOST:
        if request.endpoint != "deploy" or request.headers.get("X-Static-Bucket"):
            abort(404)


def on_dashboard_host():
    """True where the dashboard may be used: everywhere, unless it has its own host."""
    if not DASHBOARD_HOST:
        return True
    return request_host() == DASHBOARD_HOST


@app.before_request
def separate_dashboard_host():
    if not DASHBOARD_HOST:
        return None
    if on_dashboard_host():
        # Site files must never load on the dashboard's own origin.
        if request.headers.get("X-Static-Bucket"):
            abort(404)
        if request.path.startswith("/b/"):
            if request.method not in {"GET", "HEAD"}:
                abort(405)
            return redirect(BUCKETS_URL + quote(request.path))
    elif not request.headers.get("X-Static-Bucket") and request.path in {"/", "/login", "/logout"}:
        if request.method not in {"GET", "HEAD"}:
            abort(404)
        return redirect(DASHBOARD_URL + "/")
    return None


@app.before_request
def domain_bucket():
    # NGINX sets this trusted routing header per public domain. When it is
    # present the whole domain belongs to that bucket: no dashboard, no API.
    name = request.headers.get("X-Static-Bucket")
    if name:
        if request.method not in {"GET", "HEAD"}:
            abort(405)
        return serve_bucket(name, request.path.lstrip("/"))
    return None


@app.get("/b/<name>/", defaults={"path": ""})
@app.get("/b/<name>/<path:path>")
def path_bucket(name, path):
    return serve_bucket(name, path)


@app.get("/b/<name>")
def path_bucket_no_slash(name):
    return redirect(f"/b/{name}/", code=308)


@app.get("/health")
def health():
    return {"status": "ok"}


# --------------------------------------------------------------------------
# Deploys
# --------------------------------------------------------------------------

@app.post("/deploy/<name>")
def deploy(name):
    """Replace a bucket's files with the zip in the request body."""
    if not DEPLOY_HOST or request_host() != DEPLOY_HOST:
        abort(404)
    scheme, _, token = request.headers.get("Authorization", "").partition(" ")
    try:
        if scheme.lower() != "bearer" or not token or not valid_bucket(name):
            raise deploys.Refused("no token, or not a bucket name")
        release = store.deploy(name, token.strip(), DEPLOY_URL, request.stream, app.config["MAX_CONTENT_LENGTH"])
    except deploys.Refused as reason:
        # The caller gets one answer for every reason, so it can't probe buckets.
        app.logger.warning("Deploy to %r refused: %s", name[:63], reason)
        return jsonify(error="Not allowed to deploy to this bucket. Check its deploy settings in the dashboard."), 403
    except deploys.BadUpload as problem:
        return jsonify(error=str(problem)), 400
    except deploys.Unavailable as problem:
        app.logger.error("Can't fetch GitHub's signing keys: %s", problem)
        return jsonify(error="Can't check the GitHub token right now. Try again in a minute."), 503
    app.logger.warning("Deployed %s to %s from %s", release["id"], name, release.get("repository", "a deploy key"))
    return jsonify(id=release["id"], files=release["files"], size=release["size"]), 201


# --------------------------------------------------------------------------
# Authentication
# --------------------------------------------------------------------------

_failures = {}
_failures_lock = threading.Lock()


def login_blocked(ip):
    with _failures_lock:
        _count, until = _failures.get(ip, (0, 0.0))
        return max(0.0, until - time.time())


def record_failure(ip):
    with _failures_lock:
        count, _until = _failures.get(ip, (0, 0.0))
        count += 1
        # Free attempts first, then an exponential back-off capped at 15 min.
        delay = 0 if count < 5 else min(900, 2 ** (count - 4))
        _failures[ip] = (count, time.time() + delay)


def clear_failures(ip):
    with _failures_lock:
        _failures.pop(ip, None)


def password_ok(username, password):
    user_ok = hmac.compare_digest(username.encode(), ADMIN_USERNAME.encode())
    if ADMIN_PASSWORD_HASH:
        pass_ok = check_password_hash(ADMIN_PASSWORD_HASH, password)
    else:
        # Without a dedicated password the admin token doubles as the password,
        # so existing deployments can sign in without new settings.
        expected = ADMIN_PASSWORD or ADMIN_TOKEN
        pass_ok = hmac.compare_digest(password.encode(), expected.encode())
    return user_ok and pass_ok


def token_ok():
    if not ADMIN_TOKEN:
        return False
    supplied = request.headers.get("X-Admin-Token", "")
    if not supplied:
        auth = request.headers.get("Authorization", "")
        if auth.startswith("Bearer "):
            supplied = auth[7:]
    return bool(supplied) and hmac.compare_digest(supplied.encode(), ADMIN_TOKEN.encode())


def logged_in():
    return on_dashboard_host() and session.get("user") == ADMIN_USERNAME


def csrf_token():
    if "csrf" not in session:
        session["csrf"] = secrets.token_urlsafe(32)
    return session["csrf"]


def api_auth(view):
    """Allow the API token (scripts) or a logged-in session (dashboard)."""

    @wraps(view)
    def wrapper(*args, **kwargs):
        if token_ok():
            return view(*args, **kwargs)
        if not logged_in():
            abort(401)
        if request.method not in {"GET", "HEAD", "OPTIONS"}:
            supplied = request.headers.get("X-CSRF-Token", "")
            if not supplied or not hmac.compare_digest(supplied, session.get("csrf", "")):
                return jsonify(error="Your session expired. Reload the page."), 403
        return view(*args, **kwargs)

    return wrapper


def no_framing(response):
    """Stop other sites, including hosted buckets, from framing the dashboard."""
    response.headers["Content-Security-Policy"] = "frame-ancestors 'none'"
    response.headers["X-Frame-Options"] = "DENY"
    return response


@app.route("/login", methods=["GET", "POST"])
def login():
    if logged_in():
        return redirect(url_for("dashboard"))
    error = None
    username = ""
    if request.method == "POST":
        ip = request.remote_addr or "unknown"
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        wait = login_blocked(ip)
        if not hmac.compare_digest(request.form.get("csrf", ""), session.get("csrf", "")):
            error = "Your sign-in form expired. Please try again."
        elif wait:
            error = f"Too many attempts. Try again in {int(wait) + 1} seconds."
        elif password_ok(username, password):
            clear_failures(ip)
            session.clear()
            session["user"] = ADMIN_USERNAME
            session.permanent = request.form.get("remember") == "on"
            csrf_token()
            target = request.args.get("next", "")
            if not target.startswith("/") or target.startswith("//"):
                target = url_for("dashboard")
            return redirect(target)
        else:
            record_failure(ip)
            error = "That username and password don't match."
    status = 401 if error else 200
    page = render_template("login.html", error=error, username=username, csrf=csrf_token())
    return no_framing(Response(page, status=status))


@app.post("/logout")
def logout():
    if hmac.compare_digest(request.form.get("csrf", ""), session.get("csrf", "")):
        session.clear()
    return redirect(url_for("login"))


@app.get("/")
def dashboard():
    if not logged_in():
        return redirect(url_for("login"))
    return no_framing(Response(render_template(
        "dashboard.html",
        csrf=csrf_token(),
        user=ADMIN_USERNAME,
        max_upload_mb=MAX_UPLOAD_MB,
        buckets_url=BUCKETS_URL if DASHBOARD_HOST else "",
    )))


# --------------------------------------------------------------------------
# JSON API
# --------------------------------------------------------------------------

@app.get("/api/session")
@api_auth
def api_session():
    return jsonify(user=ADMIN_USERNAME, maxUploadMb=MAX_UPLOAD_MB)


@app.get("/api/buckets")
@api_auth
def list_buckets():
    buckets = []
    for entry in sorted(DATA_DIR.iterdir()):
        if entry.is_dir() and valid_bucket(entry.name):
            files, size = bucket_stats(entry)
            buckets.append({
                "name": entry.name,
                "hasIndex": (entry / "index.html").is_file(),
                "files": files,
                "size": size,
                "modified": int(entry.stat().st_mtime),
            })
    return jsonify(buckets)


@app.post("/api/buckets")
@api_auth
def create_bucket():
    name = str((request.get_json(silent=True) or {}).get("name", "")).strip()
    if not valid_bucket(name):
        return jsonify(error="Use 3–63 lowercase letters, numbers, or hyphens; start and end with a letter or number."), 400
    directory = bucket_dir(name)
    if directory.exists():
        return jsonify(error="Bucket already exists"), 409
    with store.lock(name):
        store.forget(name)
        directory.mkdir()
    return jsonify(name=name), 201


@app.delete("/api/buckets/<name>")
@api_auth
def delete_bucket(name):
    directory = existing_bucket(name)
    # A non-empty bucket is only erased when the caller repeats its name.
    with store.lock(name):
        if request.args.get("confirm") == name:
            shutil.rmtree(directory)
        else:
            try:
                directory.rmdir()
            except OSError:
                return jsonify(error="Bucket is not empty. Confirm with its name to delete it and all its files."), 409
        store.forget(name)
    return "", 204


def deploy_settings(name, state, key=None):
    """What the dashboard may see: never the stored hash of a key."""
    shown = {k: state.get(k) for k in ("mode", "repository", "refType", "ref", "current", "releases")}
    shown.update(available=bool(DEPLOY_HOST), confirmed=bool(state.get("repositoryId")), workflow=None)
    if DEPLOY_HOST and state["mode"] != "closed":
        shown["workflow"] = render_template(
            "deploy-workflow.yml",
            bucket=name,
            mode=state["mode"],
            ref_type=state.get("refType", "branch"),
            ref=state.get("ref", "main"),
            deploy_url=DEPLOY_URL,
        )
    if key:
        shown["key"] = key
    return jsonify(shown)


@app.get("/api/buckets/<name>/deploy")
@api_auth
def get_deploy_settings(name):
    existing_bucket(name)
    return deploy_settings(name, store.load(name))


@app.put("/api/buckets/<name>/deploy")
@api_auth
def set_deploy_settings(name):
    existing_bucket(name)
    body = request.get_json(silent=True)
    try:
        state, key = store.configure(name, body if isinstance(body, dict) else {})
    except deploys.BadUpload as problem:
        return jsonify(error=str(problem)), 400
    return deploy_settings(name, state, key)


@app.post("/api/buckets/<name>/deploy/restore")
@api_auth
def restore_release(name):
    existing_bucket(name)
    body = request.get_json(silent=True)
    try:
        store.restore(name, str((body if isinstance(body, dict) else {}).get("id", "")))
    except LookupError:
        return jsonify(error="That version is no longer kept"), 404
    return deploy_settings(name, store.load(name))


@app.get("/api/buckets/<name>/files")
@api_auth
def list_bucket_files(name):
    directory = existing_bucket(name)

    def walk(current):
        items = []
        for entry in sorted(current.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower())):
            relative = entry.relative_to(directory).as_posix()
            stat = entry.stat()
            if entry.is_dir():
                items.append({
                    "name": entry.name,
                    "path": relative,
                    "type": "directory",
                    "modified": int(stat.st_mtime),
                    "children": walk(entry),
                })
            elif entry.is_file():
                items.append({
                    "name": entry.name,
                    "path": relative,
                    "type": "file",
                    "size": stat.st_size,
                    "modified": int(stat.st_mtime),
                })
        return items

    return jsonify(walk(directory))


@app.post("/api/buckets/<name>/upload")
@api_auth
def upload(name):
    directory = existing_bucket(name)
    uploads = [f for f in request.files.getlist("file") if f and f.filename]
    if not uploads:
        return jsonify(error="Choose at least one file"), 400
    pieces = clean_pieces(request.form.get("path", ""))
    if pieces is None:
        return jsonify(error="Invalid destination path"), 400
    saved = []
    for uploaded in uploads:
        filename = secure_filename(uploaded.filename.replace("\\", "/").split("/")[-1])
        if not filename:
            return jsonify(error=f"Invalid filename: {uploaded.filename}"), 400
        destination = directory.joinpath(*pieces, filename)
        if destination.is_dir():
            return jsonify(error=f"A folder named {filename} already exists here"), 409
        destination.parent.mkdir(parents=True, exist_ok=True)
        uploaded.save(destination)
        saved.append(destination.relative_to(directory).as_posix())
    return jsonify(path=saved[0], paths=saved), 201


@app.post("/api/buckets/<name>/folders")
@api_auth
def create_folder(name):
    directory = existing_bucket(name)
    pieces = clean_pieces((request.get_json(silent=True) or {}).get("path", ""))
    if not pieces:
        return jsonify(error="Enter a folder name using letters, numbers, dots, dashes or underscores."), 400
    target = directory.joinpath(*pieces)
    if target.exists():
        return jsonify(error="Something with that name already exists"), 409
    target.mkdir(parents=True)
    return jsonify(path="/".join(pieces)), 201


@app.post("/api/buckets/<name>/move")
@api_auth
def move_entry(name):
    directory = existing_bucket(name)
    body = request.get_json(silent=True) or {}
    source = inside(directory, str(body.get("from", "")))
    if not source.exists():
        abort(404)
    pieces = clean_pieces(body.get("to", ""))
    if not pieces:
        return jsonify(error="Enter a valid new name or path."), 400
    target = directory.joinpath(*pieces)
    if target.exists():
        return jsonify(error="Something already exists at that path"), 409
    if source.is_dir() and (target == source or source in target.parents):
        return jsonify(error="A folder cannot be moved into itself"), 400
    target.parent.mkdir(parents=True, exist_ok=True)
    source.rename(target)
    return jsonify(path="/".join(pieces))


@app.delete("/api/buckets/<name>/files/<path:relative_path>")
@api_auth
def delete_bucket_file(name, relative_path):
    directory = existing_bucket(name)
    target = inside(directory, relative_path)
    if target.is_file():
        target.unlink()
    elif target.is_dir():
        # Folders need an explicit opt-in so scripts never erase by accident.
        if request.args.get("recursive") not in {"1", "true"}:
            return jsonify(error="This is a folder. Pass recursive=1 to delete it with its contents."), 409
        shutil.rmtree(target)
    else:
        abort(404)
    return "", 204


# --------------------------------------------------------------------------
# Errors
# --------------------------------------------------------------------------

@app.errorhandler(RequestEntityTooLarge)
def too_large(_error):
    return jsonify(error=f"File exceeds the {MAX_UPLOAD_MB} MB upload limit"), 413


PERMISSION_HINT = (
    "The server isn't allowed to change this file or folder (permission denied). "
    "The data folder has to belong to uid 1000: on Forge run "
    "sudo chown -R 1000:1000 /srv/raylab/buckets"
)


@app.errorhandler(PermissionError)
def permission_denied(error):
    app.logger.error("Permission denied: %s. Run: sudo chown -R 1000:1000 on the data folder", error)
    if request.path.startswith("/api/"):
        return jsonify(error=PERMISSION_HINT), 500
    if request.path.startswith("/deploy/"):
        return jsonify(error="The server could not store the site"), 500
    return Response("Internal server error", status=500, mimetype="text/plain")


@app.errorhandler(OSError)
def os_error(error):
    app.logger.exception("File operation failed")
    if request.path.startswith("/api/"):
        return jsonify(error=f"The file operation failed: {error.strerror or error}"), 500
    if request.path.startswith("/deploy/"):
        return jsonify(error="The server could not store the site"), 500
    return Response("Internal server error", status=500, mimetype="text/plain")


@app.errorhandler(HTTPException)
def http_error(error):
    if request.path.startswith("/api/"):
        messages = {401: "Sign in to continue", 404: "Not found"}
        return jsonify(error=messages.get(error.code, error.description)), error.code
    return error


_unwritable = find_unwritable(DATA_DIR)
if _unwritable:
    app.logger.warning(
        "uid %s can't write to %s (and maybe more). Deleting, moving and uploading there will fail. "
        "Fix on the host: sudo chown -R 1000:1000 <data folder>",
        os.getuid(), ", ".join(_unwritable),
    )

if not DASHBOARD_HOST:
    app.logger.warning(
        "DASHBOARD_URL is not set: sites under /b/ share the dashboard's address, so a script in a "
        "site can act as you while you are signed in. See 'Keep sites away from the dashboard' in the README."
    )

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=8080)
