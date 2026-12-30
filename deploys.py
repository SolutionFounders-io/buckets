"""Deploys: who may replace a bucket's files, and how that happens safely.

Every bucket is closed until its settings say otherwise. An open bucket accepts
either GitHub Actions identity tokens from one linked repository, or one key
that works for that bucket only.

A deploy is unpacked and checked in full next to the live files, then swapped
in with one rename. Replaced versions are kept so they can be restored.

Everything lives in ``<data>/.system``. That is not a valid bucket name, so none
of it can be served.
"""
import ctypes
import errno
import fcntl
import fnmatch
import hashlib
import hmac
import json
import os
import re
import secrets
import shutil
import stat
import tempfile
import threading
import time
import urllib.request
import zipfile
import zlib
from contextlib import contextmanager

import jwt

GITHUB_ISSUER = "https://token.actions.githubusercontent.com"
GITHUB_JWKS_URL = GITHUB_ISSUER + "/.well-known/jwks"
# pull_request_target is left out on purpose: it runs with the main branch as
# its ref, but can be started by a stranger's pull request.
GITHUB_EVENTS = {"push", "release", "workflow_dispatch"}

REPOSITORY_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9._-]{1,100}")
BRANCH_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,99}")
TAG_RE = re.compile(r"[A-Za-z0-9*][A-Za-z0-9._/*-]{0,99}")

MAX_FILES = 10_000
MAX_LISTING = 4 * 1024 * 1024  # size of the zip's own file list
SKIPPED_NAMES = {".nojekyll", ".DS_Store"}
CLOSED = {"mode": "closed", "current": None, "releases": []}


class Refused(Exception):
    """The caller may not deploy here. The reason is for the server log only."""


class BadUpload(Exception):
    """The upload itself is wrong. The message is shown to the caller."""


class Unavailable(Exception):
    """GitHub's signing keys can't be fetched right now."""


# --------------------------------------------------------------------------
# GitHub identity tokens
# --------------------------------------------------------------------------

_keys = {}
_keys_fetched = 0.0
_keys_tried = 0.0
_keys_lock = threading.Lock()


def _download_keys():
    with urllib.request.urlopen(GITHUB_JWKS_URL, timeout=10) as response:
        document = json.loads(response.read(1024 * 1024))
    return {key.key_id: key.key for key in jwt.PyJWKSet.from_dict(document).keys if key.key_id}


def _signing_key(kid):
    """Look up a GitHub key; an unknown id refetches at most every 30 seconds."""
    global _keys, _keys_fetched, _keys_tried
    with _keys_lock:
        now = time.monotonic()
        stale = not _keys or now - _keys_fetched > 3600
        if (stale or kid not in _keys) and (not _keys_tried or now - _keys_tried > 30):
            _keys_tried = now
            try:
                _keys = _download_keys()
                _keys_fetched = now
            except (OSError, ValueError, jwt.PyJWTError) as error:
                if not _keys:
                    raise Unavailable(str(error)) from error
        if not _keys:
            raise Unavailable("GitHub's keys could not be fetched a moment ago")
        if kid not in _keys:
            raise Refused("token is signed with an unknown key")
        return _keys[kid]


def github_claims(token, audience):
    try:
        kid = jwt.get_unverified_header(token).get("kid")
        if not isinstance(kid, str):
            raise Refused("token names no key")
        return jwt.decode(
            token,
            _signing_key(kid),
            algorithms=["RS256"],
            audience=audience,
            issuer=GITHUB_ISSUER,
            leeway=30,
            options={"require": ["exp", "iat", "aud", "iss", "repository", "repository_id", "ref", "event_name"]},
        )
    except jwt.PyJWTError as error:
        raise Refused(f"invalid GitHub token: {error}") from error


def authorize(state, token, audience):
    """Return who is deploying, or raise Refused."""
    if state["mode"] == "key":
        digest = hashlib.sha256(token.encode()).hexdigest()
        if not hmac.compare_digest(digest, state["keyHash"]):
            raise Refused("wrong key")
        return {"by": "key"}
    if state["mode"] != "github":
        raise Refused("bucket is closed for deploys")

    claims = github_claims(token, audience)
    repository, ref = str(claims["repository"]), str(claims["ref"])
    if repository.lower() != state["repository"].lower():
        raise Refused(f"repository {repository!r} is not linked")
    pinned = state.get("repositoryId")
    if pinned and str(claims["repository_id"]) != pinned:
        raise Refused(f"repository {repository!r} has a different id than the linked one")
    if claims["event_name"] not in GITHUB_EVENTS:
        raise Refused(f"event {claims['event_name']!r} may not deploy")
    if state["refType"] == "branch":
        allowed = ref == f"refs/heads/{state['ref']}"
    else:
        allowed = fnmatch.fnmatchcase(ref, f"refs/tags/{state['ref']}")
    if not allowed:
        raise Refused(f"ref {ref!r} is not linked")
    return {
        "by": "github",
        "repository": repository,
        "repositoryId": str(claims["repository_id"]),
        "ref": ref.split("/", 2)[-1],
        "commit": str(claims.get("sha", ""))[:40],
        "actor": str(claims.get("actor", ""))[:60],
    }


# --------------------------------------------------------------------------
# Unpacking
# --------------------------------------------------------------------------

def _clean_name(name):
    """Return the safe path pieces of a zip entry, or None to skip it."""
    pieces = name.rstrip("/").split("/")
    if pieces[0] == ".":
        pieces = pieces[1:]
        if not pieces:
            return None
    for piece in pieces:
        if piece in {"", ".", ".."} or "\\" in piece or not piece.isprintable() or len(piece.encode()) > 255:
            raise BadUpload(f"Unsafe path in the zip: {name!r}")
        if piece in SKIPPED_NAMES:
            return None
        # Hidden files are how secrets such as .env and .git get published.
        if piece.startswith(".") and piece != ".well-known":
            raise BadUpload(f"Hidden files can't be deployed: {name!r}. Leave it out of the zip.")
    return pieces


def _check_listing(archive):
    """Refuse a zip whose file list alone would fill the memory."""
    size = archive.seek(0, os.SEEK_END)
    archive.seek(max(0, size - 42))
    tail = archive.read()
    end = tail[-22:]
    if end[:4] != b"PK\x05\x06" or tail[:4] == b"PK\x06\x07":
        raise BadUpload("This is not a plain zip file")
    if int.from_bytes(end[12:16], "little") > MAX_LISTING:
        raise BadUpload(f"The zip holds more than {MAX_FILES} files")


def unpack(archive, target, max_bytes):
    """Unpack a zip into an empty folder and return (files, bytes)."""
    _check_listing(archive)
    files = total = 0
    try:
        with zipfile.ZipFile(archive) as bundle:
            entries = bundle.infolist()
            if len(entries) > MAX_FILES:
                raise BadUpload(f"The zip holds more than {MAX_FILES} files")
            for entry in entries:
                kind = stat.S_IFMT(entry.external_attr >> 16)
                if kind not in {0, stat.S_IFREG, stat.S_IFDIR}:
                    raise BadUpload(f"Links and special files can't be deployed: {entry.filename!r}")
                if entry.flag_bits & 0x1 or entry.compress_type not in {zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED}:
                    raise BadUpload(f"Unsupported zip entry: {entry.filename!r}")
                pieces = _clean_name(entry.filename)
                if pieces is None:
                    continue
                path = target.joinpath(*pieces)
                if entry.is_dir():
                    path.mkdir(parents=True, exist_ok=True)
                    continue
                path.parent.mkdir(parents=True, exist_ok=True)
                # "x" refuses a second entry with the same name.
                with bundle.open(entry) as source, open(path, "xb") as output:
                    while chunk := source.read(256 * 1024):
                        total += len(chunk)
                        if total > max_bytes:
                            raise BadUpload(f"The unpacked site is larger than {max_bytes // 1048576} MB")
                        output.write(chunk)
                files += 1
    except (FileExistsError, NotADirectoryError, IsADirectoryError) as error:
        raise BadUpload("The zip holds two entries with the same path") from error
    except (zipfile.BadZipFile, zlib.error, EOFError, NotImplementedError, UnicodeError, ValueError) as error:
        raise BadUpload("The zip file is damaged") from error
    if not (target / "index.html").is_file():
        raise BadUpload("There is no index.html at the top of the zip, so nothing was changed")
    return files, total


# --------------------------------------------------------------------------
# Swapping
# --------------------------------------------------------------------------

_RENAMEAT2 = {"x86_64": 316, "aarch64": 276}.get(os.uname().machine)


def exchange(first, second):
    """Swap two folders. Atomic on Linux; two quick renames elsewhere."""
    if _RENAMEAT2 and os.uname().sysname == "Linux":
        libc = ctypes.CDLL(None, use_errno=True)
        at_cwd, swap = -100, 2
        if libc.syscall(ctypes.c_long(_RENAMEAT2), ctypes.c_long(at_cwd), os.fsencode(first),
                        ctypes.c_long(at_cwd), os.fsencode(second), ctypes.c_ulong(swap)) == 0:
            return
        code = ctypes.get_errno()
        if code not in {errno.ENOSYS, errno.EINVAL, errno.EPERM}:
            raise OSError(code, os.strerror(code), str(first))
    aside = first.with_name(first.name + ".aside")
    os.rename(second, aside)
    try:
        os.rename(first, second)
    except OSError:
        os.rename(aside, second)
        raise
    os.rename(aside, first)


class Store:
    def __init__(self, data_dir, keep=5, max_bytes=500 * 1024 * 1024):
        self.data = data_dir
        self.root = data_dir / ".system"
        self.keep = keep
        self.max_bytes = max_bytes

    def _home(self, bucket):
        return self.root / "buckets" / bucket

    @contextmanager
    def lock(self, bucket):
        """One change per bucket at a time, across all gunicorn workers."""
        folder = self.root / "locks"
        folder.mkdir(parents=True, exist_ok=True)
        with open(folder / f"{bucket}.lock", "w") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            yield

    def load(self, bucket):
        try:
            return json.loads((self._home(bucket) / "deploy.json").read_text())
        except FileNotFoundError:
            return {**CLOSED, "releases": []}

    def _save(self, bucket, state):
        home = self._home(bucket)
        home.mkdir(parents=True, exist_ok=True)
        draft = home / "deploy.json.new"
        with open(draft, "w") as handle:
            json.dump(state, handle, indent=1)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(draft, home / "deploy.json")

    def forget(self, bucket):
        """Drop settings and old versions, so a new bucket never inherits them."""
        if self._home(bucket).exists():
            shutil.rmtree(self._home(bucket))

    def configure(self, bucket, wanted):
        """Save new settings. Returns (state, new key or None)."""
        mode = wanted.get("mode")
        if mode not in {"closed", "github", "key"}:
            raise BadUpload("Choose closed, github or key")
        link = {"mode": mode}
        if mode == "github":
            repository = str(wanted.get("repository", "")).strip()
            repository = re.sub(r"^https://github\.com/|(\.git)?/?$", "", repository)
            ref_type, ref = wanted.get("refType"), str(wanted.get("ref", "")).strip()
            if not REPOSITORY_RE.fullmatch(repository):
                raise BadUpload("Enter the repository as owner/name")
            if ref_type not in {"branch", "tag"}:
                raise BadUpload("Choose a branch or version tags")
            if not (BRANCH_RE if ref_type == "branch" else TAG_RE).fullmatch(ref):
                raise BadUpload("Enter a branch such as main, or tags such as v*")
            link.update(repository=repository, refType=ref_type, ref=ref)
        key = None
        with self.lock(bucket):
            old = self.load(bucket)
            if mode == "github" and old["mode"] == "github" and old["repository"].lower() == repository.lower():
                link["repositoryId"] = old.get("repositoryId")
            if mode == "key":
                if old["mode"] == "key" and not wanted.get("newKey"):
                    link["keyHash"] = old["keyHash"]
                else:
                    key = f"bkt_{secrets.token_urlsafe(32)}"
                    link["keyHash"] = hashlib.sha256(key.encode()).hexdigest()
            state = {**link, "current": old["current"], "releases": old["releases"]}
            self._save(bucket, state)
        return state, key

    def deploy(self, bucket, token, audience, stream, max_upload):
        # Check who is calling before reading a single byte of the upload.
        authorize(self.load(bucket), token, audience)
        work = self.root / "incoming"
        work.mkdir(parents=True, exist_ok=True)
        self._sweep(work)
        with tempfile.TemporaryDirectory(dir=work, ignore_cleanup_errors=True) as name:
            folder = work / name
            with open(folder / "site.zip", "w+b") as archive:
                received = 0
                while chunk := stream.read(256 * 1024):
                    received += len(chunk)
                    if received > max_upload:
                        raise BadUpload(f"The zip is larger than {max_upload // 1048576} MB")
                    archive.write(chunk)
                staged = folder / "site"
                staged.mkdir()
                files, size = unpack(archive, staged, self.max_bytes)
            with self.lock(bucket):
                # Settings may have changed, or the bucket gone, during the upload.
                state = self.load(bucket)
                source = authorize(state, token, audience)
                if source["by"] == "github":
                    state["repositoryId"] = source["repositoryId"]
                return self._activate(bucket, state, staged, {
                    "id": self._new_id(), "time": int(time.time()), "files": files, "size": size, **source,
                })

    def restore(self, bucket, release_id):
        with self.lock(bucket):
            state = self.load(bucket)
            release = next((r for r in state["releases"] if r["id"] == release_id), None)
            if release is None:
                raise LookupError(release_id)
            state["releases"].remove(release)
            return self._activate(bucket, state, self._home(bucket) / "releases" / release["id"], release)

    @staticmethod
    def _new_id():
        return time.strftime("%Y%m%d-%H%M%S-", time.gmtime()) + secrets.token_hex(3)

    @staticmethod
    def _sweep(work):
        """Clear what a crash or restart left behind."""
        for entry in work.iterdir():
            try:
                if time.time() - entry.stat().st_mtime > 6 * 3600:
                    shutil.rmtree(entry, ignore_errors=True)
            except FileNotFoundError:
                pass

    def _activate(self, bucket, state, staged, release):
        live = self.data / bucket
        if not live.is_dir():
            raise Refused("bucket was deleted during the upload")
        kept = self._home(bucket) / "releases"
        kept.mkdir(parents=True, exist_ok=True)
        exchange(staged, live)
        # The previous site now sits at `staged`.
        previous = state["current"]
        if previous is None and any(staged.iterdir()):
            previous = {"id": self._new_id(), "time": int(time.time()), "by": "dashboard"}
        if previous is not None:
            os.rename(staged, kept / previous["id"])
            state["releases"].insert(0, previous)
        state["current"] = release
        dropped = state["releases"][self.keep:]
        state["releases"] = state["releases"][:self.keep]
        self._save(bucket, state)
        for old in dropped:
            shutil.rmtree(kept / old["id"], ignore_errors=True)
        return release
