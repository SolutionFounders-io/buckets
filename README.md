# Buckets

A small, self-hosted, **S3-like static-site bucket host** for a Raspberry Pi.
It has a private, sign-in protected dashboard to create named buckets and
manage their files and folders (drag-and-drop uploads, folders, rename/move,
search, bulk delete). Each
bucket serves `index.html`, or a friendly placeholder until that file exists.
This is for static HTML and assets, **not an S3-compatible API**—the smaller
scope makes it practical and safe for domain placeholders.

## Deploy in Portainer

1. Ensure the NGINX stack uses an external Docker network named `proxy`. If it
   uses another name, update `networks.proxy.name` in `docker-compose.yml`. If
   NGINX does not run in Docker, remove that network section and change the
   port mapping to `"8181:8080"` (or a free Pi port).
2. In Portainer, create a stack from this folder as a Git repository/build
   context and set its environment variables (see `.env.example`):
   - `ADMIN_USERNAME` (default `admin`) and `ADMIN_PASSWORD`, a long unique
     password (`openssl rand -base64 24`). You can use `ADMIN_PASSWORD_HASH`
     instead; in a `.env` file write each `$` in the hash as `$$`.
   - `ADMIN_TOKEN` (optional), a secret for scripts and `curl`
     (`openssl rand -hex 32`). If `ADMIN_PASSWORD` is not set, the token is
     also the dashboard password, so existing stacks keep working.
   - `SESSION_COOKIE_SECURE=true` once the dashboard is only reached over HTTPS.
3. Deploy. The dashboard is at `http://PI-IP:8181/` and asks you to sign in.
   Repeated wrong passwords are slowed down with a growing delay. For a
   hardened setup, put the dashboard behind an
   authenticated HTTPS NGINX admin route and change the port binding to
   `127.0.0.1:8181:8080` (or omit `ports` when NGINX is on the shared network).

The named Docker volume `static-buckets-data` contains every site and survives
container upgrades. Back it up before deleting the stack with **Delete volumes**.

## Publish a bucket

1. Open the dashboard and sign in.
2. Click **New bucket** and name it, such as `acme-holding` (3–63 lowercase
   letters, numbers, and hyphens).
3. Drag your site's files or its whole folder onto the page, or use
   **Upload files** / **Upload folder**. Uploads go into the folder you are
   viewing and keep their sub-folders. An `index.html` at the bucket root
   makes the bucket **Live**.
4. It is immediately served at `http://HOST:8181/b/acme-holding/`, as well as
   through any NGINX mapping you add.

To attach a custom domain, include
`nginx/static-bucket-domain.conf.example` in that domain's NGINX server block,
replacing `placeholder` with the bucket name. To serve below a path instead,
use `nginx/static-bucket-path.conf.example`. Create a bucket first: the NGINX
route will then display its placeholder instantly, and turn into a site once
`index.html` is uploaded.

Do not point a public NGINX domain at the dashboard. The `X-Static-Bucket`
header is the trusted switch selecting a public bucket; only your reverse proxy
should set it. A request carrying it only ever serves that bucket: the
dashboard, sign-in page and API are not reachable through it. The API requires
a signed-in session or `ADMIN_TOKEN`; bucket content is intentionally public.

## No Git repository?

Portainer's web compose editor cannot build a multi-file image by itself. Copy
this folder to the Pi and run once inside it:

```sh
docker build -t local/static-buckets:1.0 .
```

Then remove the `build: .` line from the compose file, paste the rest into
Portainer's Web editor, set `ADMIN_PASSWORD` (and optionally `ADMIN_TOKEN`),
and deploy. A small private Git
repository for this folder is usually the easiest update path.

## Optional API

With `TOKEN` set locally:

```sh
curl -H "X-Admin-Token: $TOKEN" http://PI-IP:8181/api/buckets
curl -X POST -H "X-Admin-Token: $TOKEN" -H 'Content-Type: application/json' \
  -d '{"name":"my-site"}' http://PI-IP:8181/api/buckets
curl -X POST -H "X-Admin-Token: $TOKEN" \
  -F file=@index.html http://PI-IP:8181/api/buckets/my-site/upload
# Several files into a folder at once
curl -X POST -H "X-Admin-Token: $TOKEN" -F path=assets \
  -F file=@style.css -F file=@app.js http://PI-IP:8181/api/buckets/my-site/upload
```

| Method and path | Purpose |
| --- | --- |
| `GET /api/buckets` | List buckets with file count, size and whether they are live |
| `POST /api/buckets` | Create `{"name": "..."}` |
| `DELETE /api/buckets/<name>` | Delete an empty bucket; add `?confirm=<name>` to delete one with files |
| `GET /api/buckets/<name>/files` | File tree |
| `POST /api/buckets/<name>/upload` | Upload one or more `file` fields, optional `path` folder |
| `POST /api/buckets/<name>/folders` | Create `{"path": "assets/img"}` |
| `POST /api/buckets/<name>/move` | Rename or move `{"from": "a.html", "to": "pages/a.html"}` |
| `DELETE /api/buckets/<name>/files/<path>` | Delete a file; add `?recursive=1` for a folder |

## Development

```sh
pip install -r requirements.txt pytest
pytest
DATA_DIR=./data ADMIN_PASSWORD=dev python app.py   # sign in as admin / dev
```
