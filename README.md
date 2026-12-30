# Buckets

A small, self-hosted, **S3-like static-site bucket host** for RayLab. A private,
sign-in protected dashboard creates named buckets and manages their files and
folders. Each bucket serves its `index.html`, or a friendly placeholder until
that file exists. It hosts static HTML and assets; it is **not an
S3-compatible API**.

It runs on **Forge** (Raspberry Pi 5) at `http://192.168.68.75:8400`.

| Thing | Where |
| --- | --- |
| Code and image build | this repo |
| Image | `ghcr.io/solutionfounders-io/buckets` (`linux/arm64`, tags `latest`, `sha-…`, versions) |
| How it runs | [`rveldhuizen/lab-infrastructure`](https://github.com/rveldhuizen/lab-infrastructure), `hosts/forge/buckets/` |
| Host port | `8400` → container `8080` (storage block, see `docs/ports.md` there) |
| Data | `/srv/raylab/buckets` on Forge, mounted at `/data`; buckets live in `/data/buckets/<name>/` |
| Health | `GET /health` returns `{"status": "ok"}` |

## Bucket URLs

Every bucket is reachable in two ways. This is the core of the app and does not
change between versions.

- **Path:** `http://192.168.68.75:8400/b/<bucket>/<path>`
- **Domain:** any request carrying the header `X-Static-Bucket: <bucket>` is
  served from that bucket at the root of the domain. The proxy sets this header
  per domain. A request with the header only ever reaches that bucket's files,
  never the dashboard, sign-in page or API.

Bucket names are 3–63 lowercase letters, numbers and hyphens, starting and
ending with a letter or number.

## Using the dashboard

Open `http://192.168.68.75:8400/` and sign in.

1. **New bucket** creates a bucket. It is served straight away, showing the
   placeholder page.
2. Drag files or a whole folder onto the page, or use **Upload files** /
   **Upload folder**. Uploads go into the folder you are viewing and keep their
   sub-folders. An `index.html` at the bucket root makes the bucket **Live**.
3. In the file list you can open, copy the public link, rename or move (type a
   new path), and delete files and folders, one at a time or several at once.
   Search with the box or by pressing `/`.
4. **Delete bucket** at the bottom of a bucket removes it with all its files,
   after you type its name.

## Configuration

All settings come from environment variables, set in the stack's `.env` in
lab-infrastructure.

| Variable | Default | Purpose |
| --- | --- | --- |
| `ADMIN_USERNAME` | `admin` | Dashboard username |
| `ADMIN_PASSWORD` | | Dashboard password |
| `ADMIN_PASSWORD_HASH` | | Instead of `ADMIN_PASSWORD`: a hash from `python -c "from werkzeug.security import generate_password_hash as g; print(g('your-password'))"`. In `.env`, write each `$` as `$$`. |
| `ADMIN_TOKEN` | | Token for scripts and `curl` (`X-Admin-Token` or `Authorization: Bearer`). If no password is set, it is also the dashboard password. |
| `MAX_UPLOAD_MB` | `100` | Largest single upload |
| `SESSION_DAYS` | `14` | How long "Keep me signed in" lasts |
| `DASHBOARD_URL` | | The dashboard's own address, for example `https://buckets.example.com`. Sign-in then works only there. See [below](#keep-sites-away-from-the-dashboard). |
| `BUCKETS_URL` | | Address that serves `/b/<bucket>/`, for example `http://192.168.68.75:8400`. Required with `DASHBOARD_URL`, on a different hostname. |
| `DEPLOY_URL` | | Public `https` address that accepts deploys and nothing else. Deploys are off without it. Needs `DASHBOARD_URL`. See [below](#deploying-a-site-from-github). |
| `DEPLOY_KEEP` | `5` | Earlier versions kept per bucket |
| `DEPLOY_MAX_MB` | `500` | Largest unpacked site. The zip itself is limited by `MAX_UPLOAD_MB`. |
| `SESSION_COOKIE_SECURE` | `false`, or `true` when `DASHBOARD_URL` is `https` | Send the session cookie over HTTPS only |
| `SECRET_KEY` | derived | Signs session cookies. By default it is derived from the secrets above, so changing a password signs everyone out. |
| `DATA_DIR` | `/data/buckets` | Where buckets are stored inside the container |

At least one of `ADMIN_PASSWORD`, `ADMIN_PASSWORD_HASH` or `ADMIN_TOKEN` must be
set, or the container stops at start-up. After five wrong passwords, sign-in is
slowed down with a growing delay.

## Deploying and updating

Every push to `main` runs the tests and publishes a new `latest` image through
GitHub Actions (`.github/workflows/image.yml`). A `v1.2.0` tag also publishes
`1.2.0`. Images are never built on a Pi.

On Forge, as described in the lab-infrastructure stack README:

```sh
ssh forge@192.168.68.75
cd /opt/raylab && git pull
/opt/raylab/scripts/up.sh buckets     # pulls the newest image and recreates the container
docker logs -f buckets
```

The container runs as uid 1000, so `/srv/raylab/buckets` must belong to
`1000:1000`.

Backups need nothing extra: buckets are plain files under `/srv/raylab`, which
Forge's nightly NVMe backup already covers.

## Giving a bucket its own domain

nginx-proxy-manager on Nexus (`http://192.168.2.10:8200`) handles every name.
Add a **Proxy Host**:

- Domain: for example `acme.veldhuizen.io`
- Forward to `http` `192.168.68.75` port `8400`
- **Advanced** tab, custom NGINX configuration (replace `acme-holding` with
  the bucket name):

  ```nginx
  location / {
      proxy_set_header X-Static-Bucket acme-holding;
      include conf.d/include/proxy.conf;
  }
  ```

  The header has to sit inside `location /`: NGINX ignores a server-level
  `proxy_set_header` once the location sets its own headers. NPM drops its
  default `location /` when the Advanced field has one, and `proxy.conf` adds
  the usual forward headers and the `proxy_pass` to the address above.

- **SSL** tab: request a Let's Encrypt certificate with the Route 53 DNS
  challenge, and turn on Force SSL.

`*.veldhuizen.io` already resolves through the Route 53 wildcard, so no DNS
change is needed. Create the bucket first: the domain then shows its
placeholder until `index.html` is uploaded.

## Keep sites away from the dashboard

Without `DASHBOARD_URL`, sites under `/b/<bucket>/` and the dashboard share one
address. A script in a site, for example from a bad npm package, can then act as
you if you open that site through `/b/` while signed in.

1. Add a separate Proxy Host for the dashboard, for example
   `buckets.example.com`, **without** the `X-Static-Bucket` header. Protect it
   with the LAN and VPN Access List and turn on Force SSL.
2. Set `DASHBOARD_URL=https://buckets.example.com` and
   `BUCKETS_URL=http://192.168.68.75:8400`, then restart the stack.

Sign-in then works only on the dashboard's name, and no site is served there.
Bucket URLs, public domains and `ADMIN_TOKEN` scripts keep working as before. To
undo it, remove both settings.

Never point a public domain at the dashboard.

## Deploying a site from GitHub

A GitHub action can replace a bucket's files on every push or version tag. Every
bucket is **closed** until you open it, under **Deploys** in the dashboard:

| Setting | Who can deploy |
| --- | --- |
| Closed (default) | Nobody. Only the dashboard and `ADMIN_TOKEN` change files. |
| One GitHub repository | Only that repository, from the branch or version tags you choose. GitHub signs a short-lived token for each run, so no key is stored. The first deploy also pins the repository's id: a new repository with the same name is refused. |
| Anyone with a key | Whoever has the key, for this bucket only. The key is shown once and can be replaced at any time. |

### Set up the server once

1. Set up the separate [dashboard address](#keep-sites-away-from-the-dashboard).
   Deploys don't work without it.
2. In nginx-proxy-manager, add a public Proxy Host, for example
   `deploy.example.com`, to `http` `192.168.68.75` port `8400`, with a
   certificate and Force SSL. On the **Advanced** tab:

   ```nginx
   client_max_body_size 100m;
   location /deploy/ {
       proxy_set_header X-Static-Bucket "";
       include conf.d/include/proxy.conf;
   }
   location / {
       return 404;
   }
   ```

3. Set `DEPLOY_URL=https://deploy.example.com` and restart the stack.

That address accepts deploys and nothing else. The app enforces this too, so a
mistake in the proxy doesn't expose the dashboard or the API. Forge must be able
to reach `token.actions.githubusercontent.com` to check GitHub's signatures.

### Set up each site

1. Open the bucket, choose **Change** under **Deploys**, and link the repository.
2. Choose **Show workflow** and save it in the site's repository as
   `.github/workflows/deploy.yml`. If the site needs a build, add those steps to
   the `build` job and set `SITE_DIR` to the output folder.

Anyone who can push to the linked branch or create a matching tag can publish the
site, so protect that branch or those tags in GitHub.

### What a deploy does

The zip is unpacked and checked next to the live files, then swapped in at once.
If anything is wrong, the live site stays as it was. A deploy replaces **all**
files in the bucket, including ones uploaded by hand. The replaced version is
kept, and **Restore** brings it back.

Refused: hidden files such as `.env` or `.git` (except `.well-known`), links,
paths that leave the bucket, and a zip without `index.html` at the top.

## API

The dashboard uses a JSON API. Scripts can call it with `ADMIN_TOKEN`:

```sh
B=http://192.168.68.75:8400
curl -H "X-Admin-Token: $TOKEN" $B/api/buckets
curl -X POST -H "X-Admin-Token: $TOKEN" -H 'Content-Type: application/json' \
  -d '{"name":"my-site"}' $B/api/buckets
curl -X POST -H "X-Admin-Token: $TOKEN" -F file=@index.html $B/api/buckets/my-site/upload
# Several files into a folder at once
curl -X POST -H "X-Admin-Token: $TOKEN" -F path=assets \
  -F file=@style.css -F file=@app.js $B/api/buckets/my-site/upload
```

| Method and path | Purpose |
| --- | --- |
| `GET /api/buckets` | List buckets with file count, size and whether they are live |
| `POST /api/buckets` | Create `{"name": "..."}` |
| `DELETE /api/buckets/<name>` | Delete an empty bucket; add `?confirm=<name>` to delete one with files |
| `GET /api/buckets/<name>/files` | File tree |
| `POST /api/buckets/<name>/upload` | Upload one or more `file` fields, with an optional `path` folder |
| `POST /api/buckets/<name>/folders` | Create a folder, `{"path": "assets/img"}` |
| `POST /api/buckets/<name>/move` | Rename or move, `{"from": "a.html", "to": "pages/a.html"}` |
| `GET /api/buckets/<name>/deploy` | Deploy settings and versions; `PUT` changes the settings |
| `POST /api/buckets/<name>/deploy/restore` | Make a kept version live, `{"id": "..."}` |
| `DELETE /api/buckets/<name>/files/<path>` | Delete a file; add `?recursive=1` for a folder |

From the dashboard, the API uses the sign-in session plus a CSRF token instead.

## Development

```sh
python -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt pytest
pytest
DATA_DIR=./data ADMIN_PASSWORD=dev python app.py   # http://localhost:8080, sign in as admin / dev
```

| Path | What |
| --- | --- |
| `app.py` | Flask app: bucket serving, sign-in, API |
| `deploys.py` | Deploy permissions, unpacking, version switching |
| `templates/` | Sign-in page, dashboard shell, GitHub workflow for sites |
| `static/` | Dashboard CSS and JavaScript (no build step) |
| `tests/` | pytest suite |
