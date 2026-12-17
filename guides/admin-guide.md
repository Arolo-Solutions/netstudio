# NetStudio: administrator guide

For the people who install NetStudio, register the lab hosts, and manage the image library, the
templates, users and teams. The lab users' side is in `guides/user-guide.md`.

Written from NetStudio 0.1.0. Pages are named as in the left rail: **Labs**, then
**Infrastructure** (Hosts, Images, Templates, Packs), then **Administration** (Teams,
Activity). The
Infrastructure and Administration pages are for administrators only.

## 1. How NetStudio fits together

- **NetStudio server**: one web app (Django, gunicorn behind Caddy), a Celery worker and a Celery
  beat, PostgreSQL and Redis. It holds every topology, image and saved configuration.
- **Lab hosts**: Linux servers with Docker, where the labs run. Each one runs the
  **NetStudio daemon**, a single binary with containerlab built in.
- The daemon opens the connection: it polls NetStudio over HTTPS for jobs and posts the results.
  NetStudio never connects to a host, over SSH or otherwise. A host needs outbound HTTPS to
  NetStudio, and inbound only the port forward range, for the lab users.
- Images reach the hosts from NetStudio only. Hosts never pull from a registry and hold no
  registry credentials. Git repositories are reached by NetStudio only, never by the hosts.

## 2. Install the server

### 2.1 Requirements

- A Linux server with Docker and the Compose plugin.
- Disk for the image library: vendor images are large (several tens of GB). The library quota
  is `IMAGE_STORE_QUOTA_GB` (default 500). A build (section 5.5) also keeps its vendor file
  there while it runs.
- An address for NetStudio that the users' browsers and every lab host can reach
  (`NETSTUDIO_PUBLIC_URL`), served in HTTPS by Caddy. Either:
  - a public DNS name: Caddy gets a certificate from Let's Encrypt on its own (ports 80 and 443
    of the server reachable from the internet);
  - a private name or an IP address: Caddy signs the certificate with its own internal
    authority, which the lab hosts and the browsers must then trust (section 2.3).

NetStudio needs HTTPS. Outside debug mode its session and CSRF cookies are `Secure`: a browser
sends them back only over HTTPS, so sign-in fails over plain HTTP. `NETSTUDIO_SITE_ADDRESS=:80`
(plain HTTP) is only for a NetStudio placed behind another reverse proxy that serves it in HTTPS
to the browsers and to the lab hosts; the shipped files do not set up that proxy.

### 2.2 First start

From a copy of the repository (it holds `docker-compose.yml` and `deploy/`):

```sh
cp deploy/netstudio.env.example .env      # next to docker-compose.yml
# fill in .env (below)
docker compose up -d --wait
```

The values to fill in `.env`:

| Variable | What |
|---|---|
| `NETSTUDIO_SITE_ADDRESS` | The one name or IP address Caddy serves, without `https://` (`netstudio.example.com`, `192.168.10.5`). A public name gets a Let's Encrypt certificate, an IP address a certificate of Caddy's internal authority. `:80` serves plain HTTP (section 2.1). |
| `NETSTUDIO_TLS` | `auto` (default) or `internal`. `internal` makes Caddy sign the certificate with its internal authority: set it for a private name (section 2.3). |
| `NETSTUDIO_IMAGE` | The NetStudio image to run. `docker compose build` builds it from the repository instead. |
| `SECRET_KEY` | A long random value: `python3 -c "import secrets; print(secrets.token_urlsafe(50))"` |
| `ALLOWED_HOSTS` | Can stay empty: the host name of `NETSTUDIO_PUBLIC_URL` is allowed on its own. List here, separated by commas, the other names users reach NetStudio under. |
| `NETSTUDIO_PUBLIC_URL` | The URL the lab hosts use to reach NetStudio, in the daemon install command: `https://` and the site address (`https://netstudio.example.com`, `https://192.168.10.5`). Never a loopback address (`127.0.0.1`, `localhost`): no host can reach it, and the host page says so above the command. The install script refuses plain HTTP unless given `--insecure-http` (development only). |
| `NETSTUDIO_DAEMON_CA_CERT` | Empty, unless the lab hosts trust Caddy's internal authority through `--ca-cert` (section 2.3): the path of its root certificate on the hosts. |
| `FIELD_ENCRYPTION_KEY` | Fernet key that encrypts registry credentials, Git keys and tokens, and license files: `python3 -c "import base64, os; print(base64.urlsafe_b64encode(os.urandom(32)).decode())"`. Keep a copy outside the server: without it the stored secrets cannot be read. |
| `DB_NAME`, `DB_USER`, `DB_PASSWORD` | PostgreSQL, used by the `db` service and by NetStudio. |
| `DAEMON_MIN_VERSION`, `DAEMON_LATEST_VERSION` | Daemon versions (section 4.6). |
| `OIDC_*` | Optional: sign-in through your OpenID Connect provider (section 3.1). Callback URL to register: `<public URL>/oidc/callback/`. |

The other variables of the file are optional and documented there: gunicorn workers and threads
(about 40 hosts per default stack, because each online daemon holds one request open while it
waits for a job), daemon API rate limits, display time zone, log level.

Only the `web` container migrates the database and collects the static files; `celery` (the
worker) and `celery-beat` start once `web` is healthy. `GET /health/` answers 200 when the stack is up.

### 2.3 Without a public DNS name

When NetStudio has no public DNS name (a private name, or an IP address), Caddy signs its
certificate with its own internal authority. Nothing trusts that authority at first. The lab
hosts must trust it, or the install command and the daemon refuse the server. The browsers
show a certificate warning until it is trusted on the users' machines.

1. Set the address in `.env`:
   - an IP address: `NETSTUDIO_SITE_ADDRESS=192.168.10.5` and
     `NETSTUDIO_PUBLIC_URL=https://192.168.10.5`. Caddy uses its internal authority for an IP
     address on its own.
   - a private name (in your DNS, or in `/etc/hosts` of every lab host and user machine):
     `NETSTUDIO_SITE_ADDRESS=netstudio.lab`, `NETSTUDIO_TLS=internal` and
     `NETSTUDIO_PUBLIC_URL=https://netstudio.lab`. Without `NETSTUDIO_TLS=internal`, Caddy asks
     Let's Encrypt, which refuses a private name, and the site gets no certificate.
2. Start the stack (`docker compose up -d --wait`), then copy the root certificate of the
   authority out of the Caddy container, in the folder of `docker-compose.yml`:

   ```sh
   docker compose cp caddy:/data/caddy/pki/authorities/local/root.crt ./netstudio-ca.crt
   ```

   Copy the root (`root.crt`), not the intermediate (`intermediate.crt`): Caddy replaces the
   intermediate every few days, the root stays valid for 10 years. The file is public: it holds
   no key.
3. Make every lab host trust the root, in one of the two ways below. Then add the host and run
   its install command (section 4).
4. On the users' machines, add `netstudio-ca.crt` as a trusted authority (the system trust
   store, or the certificate settings of the browser). Until then the browsers show a warning.

**Way 1: the system trust store of the host.** Every program of the host then trusts the
authority, curl and the daemon included, with no option: the install command of the host page
works as shown. Leave `NETSTUDIO_DAEMON_CA_CERT` empty.

```sh
# Debian, Ubuntu (the file name must end in .crt)
sudo cp netstudio-ca.crt /usr/local/share/ca-certificates/netstudio-ca.crt
sudo update-ca-certificates

# Rocky Linux
sudo cp netstudio-ca.crt /etc/pki/ca-trust/source/anchors/netstudio-ca.crt
sudo update-ca-trust
```

**Way 2: `--ca-cert`, for NetStudio only.** The trust store of the host stays as it is.

1. In `.env`, set `NETSTUDIO_DAEMON_CA_CERT` to a path for the root on the hosts, the same on
   every host, for example `/etc/ssl/netstudio-ca.crt`. Apply it with
   `docker compose up -d --wait`.
2. On each lab host, copy the root to that path, readable by the user who runs the install
   command (curl reads it as that user, before `sudo`):

   ```sh
   sudo install -m 0644 netstudio-ca.crt /etc/ssl/netstudio-ca.crt
   ```

3. The install and update commands of the host page now pass it to curl and to the script:

   ```sh
   curl -fsSL --cacert /etc/ssl/netstudio-ca.crt https://192.168.10.5/install/daemon.sh \
     | sudo sh -s -- --token <enrollment token> --ca-cert /etc/ssl/netstudio-ca.crt
   ```

   The script checks the file, keeps a copy as `/etc/netstudio-daemon/ca.pem` and names it in
   the daemon configuration (`ca_file` in `/etc/netstudio-daemon/config.yaml`). The daemon then
   trusts the system store plus that file. An update run without `--ca-cert` keeps the copy.

**If the Caddy data volume is lost** (the `caddy_data` volume deleted, or a new server), Caddy
creates a new authority with a new root at its next start. The hosts no longer trust the
server: the daemons log certificate errors (`journalctl -u netstudio-daemon`) and the hosts go
`offline`. Copy the new root (step 2) and trust it again on every host:

- way 1: replace the file in the trust store, run `update-ca-certificates` or `update-ca-trust`
  again, then `sudo systemctl restart netstudio-daemon`;
- way 2: replace the file at the `NETSTUDIO_DAEMON_CA_CERT` path, then run the update command
  with the new root, which installs the new copy and restarts the daemon:

  ```sh
  curl -fsSL --cacert /etc/ssl/netstudio-ca.crt https://192.168.10.5/install/daemon.sh \
    | sudo sh -s -- --upgrade --ca-cert /etc/ssl/netstudio-ca.crt
  ```

The users' machines need the new root too. To avoid all this, back up `caddy_data` with the
other volumes (section 2.6).

### 2.4 Quick start on one machine

To try NetStudio, the server and a lab host can be the same Linux machine: a virtual machine
or a physical server (not a container) that meets both lists of requirements (sections 2.1 and
4.1). The steps below use the IP address of the machine and Caddy's internal authority.

1. Find the address of the machine on its network, for example `192.168.10.5`
   (`ip -4 addr show`). Do not use `127.0.0.1` or `localhost`: the URL goes into the install
   command and into the links users open, and the host page warns about a loopback address.
2. In `.env` (section 2.2): `NETSTUDIO_SITE_ADDRESS=192.168.10.5`,
   `NETSTUDIO_PUBLIC_URL=https://192.168.10.5`,
   `NETSTUDIO_DAEMON_CA_CERT=/etc/ssl/netstudio-ca.crt`, and the secrets.
3. Start the stack and make the first administrator (section 2.5):

   ```sh
   docker compose up -d --wait
   docker compose exec web python manage.py createsuperuser
   ```

4. Put the root certificate where the install command expects it (section 2.3, way 2):

   ```sh
   docker compose cp caddy:/data/caddy/pki/authorities/local/root.crt ./netstudio-ca.crt
   sudo install -m 0644 netstudio-ca.crt /etc/ssl/netstudio-ca.crt
   ```

5. Pick a management subnet pool that does not collide with the networks of Docker itself.
   By default Docker gives its own networks (the networks of the NetStudio containers among
   them) subnets from `172.17.0.0/16` to `172.31.0.0/16`, then from `192.168.0.0/16`. The pool
   the Add host form proposes, `172.20.0.0/16`, is inside that range: on this machine, use a
   pool outside it, for example `10.200.0.0/16`. Check that no Docker network and no route of
   the machine uses it:

   ```sh
   docker network inspect $(docker network ls -q) \
     --format '{{.Name}} {{range .IPAM.Config}}{{.Subnet}} {{end}}'
   ip -4 route
   ```

   If `/etc/docker/daemon.json` sets `default-address-pools`, keep the pool out of those too.
6. Open `https://192.168.10.5` (accept the certificate warning, or trust the root first),
   sign in, and add the host (section 4.2): address `192.168.10.5`, port range
   `20000-29999`, management subnet pool `10.200.0.0/16`. Run the install command it shows on
   the same machine. The host turns `online`.
7. Create a lab, drop two Nokia SR Linux nodes in the studio, link them, save and start it
   (user guide, sections 2, 3 and 6). The first start pulls the SR Linux image into the library
   on its own (section 6).

### 2.4b Lab gateway (stable addresses of the lab web apps)

The gateway gives each web app of a running lab an address with no port,
`https://<node>-<lab number>.<domain>`. Caddy, already in front of NetStudio, serves
these names; the worker writes the routes and has Caddy load them. **No access check**: anyone
who can reach the server opens the web apps of every running lab, each app keeps its own login.
Keep the server on a private network (behind a VPN, for example) if the labs hold apps with no
login.

1. DNS: a wildcard record `*.<domain>` to the server, in your DNS or the DNS of your VPN. For
   example, with the zone `lab` and `*.lab` pointing to the server, `GATEWAY_DOMAIN=lab` and the
   names are `atlantic-maestro-9.lab`. `<domain>` itself is not needed.
2. Certificate of the wildcard, in `.env`:
   a private domain such as `lab` cannot get a public (Let's Encrypt) certificate, so:
   - `GATEWAY_TLS=internal` (default): Caddy's own authority, a browser warning until its root
     (`/data/caddy/pki/authorities/local/root.crt` in the `caddy_data` volume) is trusted;
   - `GATEWAY_TLS=files` (a domain of two labels or more, such as `lab.example.net`: clients
     refuse a wildcard right under a one-label domain like `lab`): put `gateway.pem` and
     `gateway.key` (the wildcard certificate and its
     key) in a `certs/` folder next to `docker-compose.yml` and mount it in caddy with an
     override file (`./certs:/certs:ro`), as for the server's own certificate.
3. `GATEWAY_DOMAIN=<domain>` in `.env`, then `docker compose up -d --wait`.

The compose file already shares the `gateway` volume between caddy (read) and celery (write),
mounts the Caddyfile in celery, and points the worker at Caddy's admin API (`caddy:2019`,
inside the compose network only, never published). After a change of a forward or a lab state,
the route follows in about 2 s; the Access tab of a lab shows the address and its state.
"Not published" there means Caddy refused the last routes: an administrator sees the reason on
the same tab (the worker log has it too) and the previous routes keep working. To turn the
gateway off, empty `GATEWAY_DOMAIN` and restart: the worker empties Caddy's routes at its next
run (10 min at most).

A change of `deploy/Caddyfile` is loaded by the worker at its next gateway sync (10 minutes at
most); `docker compose exec caddy caddy reload --config /etc/caddy/Caddyfile` loads it at once.

### 2.4c Read the settings

Administration > **Settings** (`/settings/`, administrators) lists the settings of the server:
the value in force, **Set in environment** or **Default**, and what each one does. It is
read-only: edit `.env`, then `docker compose up -d --wait`. A few values are set by
`docker-compose.yml` itself (`DB_HOST`, `DB_PORT`, `CELERY_BROKER_URL`, `CACHE_URL`,
`GATEWAY_CADDY_ADMIN`, `GATEWAY_CADDYFILE`, `GATEWAY_CONFIG_DIR`): a line in `.env` does not
change them. Secrets show only **Set** or **Not set**, and URLs with their password masked.
When Caddy did not load the last routes of the lab gateway (2.4b), the page says why at its
top; the routes loaded before stay in force. The same list: `GET /api/v1/settings`, MCP `get_settings`.

### 2.5 First administrator

```sh
docker compose exec web python manage.py createsuperuser
```

From a shell without a terminal (a script, an automation), give the password in the environment
and the rest on the command line:

```sh
docker compose exec -e DJANGO_SUPERUSER_PASSWORD='...' web \
  python manage.py createsuperuser --noinput --username admin --email admin@example.com
```

A superuser is an administrator. Sign in with it (under "or with a local account" when SSO is
on). Make the other accounts in Administration > Teams > **Users** with **New user** (section
3.1), or let them sign in through the SSO, then give the Administrator role to those who need it
(section 3.2). `createsuperuser` is only needed for this first account.

### 2.6 Back up

Back up together:

- the `pgdata` volume (or a `pg_dump`): every topology, saved configuration, host, user;
- the `node-configs` volume: the saved configurations made of several files or binary ones
  (tar files; the text ones are in the database);
- the `git` volume: NetStudio's working copies of the lab Git repositories, with the commits not
  pushed yet;
- the `caddy_data` volume when Caddy's internal authority signs the certificate (section 2.3):
  a new authority means trusting a new root on every host;
- `FIELD_ENCRYPTION_KEY`, outside the server.

The `images` volume can be rebuilt by pulling and uploading the images again. With a new
database and the `images` volume kept, `web` adds the archives of the volume back to the library at
start (`manage.py adopt_image_archives`): no pull again. Vendor and OS / model are entered again;
an archive that cannot be added is kept in `.orphans/` of the volume. App volume data
lives on the lab hosts only (section 4.10).

### 2.7 Upgrade

Pull the new image (or rebuild it) and run `docker compose up -d --wait` again: `web` applies the
migrations at start. The daemon version follows the NetStudio version; update the daemons when the
host pages say so (section 4.6).

Before every upgrade, `pg_dump` the database.

### 2.8 Rotate the encryption key

1. Move the current key to `FIELD_ENCRYPTION_OLD_KEYS` (comma-separated, still used to decrypt).
2. Set a new `FIELD_ENCRYPTION_KEY`, restart the stack.
3. `docker compose exec web python manage.py rotate_encryption_key` re-encrypts every stored
   secret in one transaction.
4. Remove the old key from `FIELD_ENCRYPTION_OLD_KEYS`.

Secrets are never shown back in the UI and never written in the logs: tokens, Authorization
headers, Git URL user info and temporary key paths are masked.

## 3. Users, roles and teams

### 3.1 Sign-in

With the `OIDC_*` variables set, users sign in with your OpenID Connect provider (SSO). An
account is created at the first sign-in, with the **Lab user** role.

Local accounts work with or without OIDC. The first administrator is made with
`createsuperuser` (section 2.5); the others are made by an administrator in Administration >
Teams > **Users** > **New user**: username, optional name and email, role (Administrator, Lab
user or Viewer) and password. Passwords follow Django's rules: at least 8 characters, not only
digits, not a common password, not close to the username or the name. Two accounts cannot share
an email: the SSO links a local account to the SSO account of the same email at its first SSO
sign-in.

The user name in the list (or its edit button) opens the account:

- **Set password**: a new password for a local account. The user is signed out of their open
  sessions; their API tokens keep working. An account from the SSO has no password in
  NetStudio: the dialog says so and offers no reset.
- **Deactivate**: the user can no longer sign in, their open sessions end at their next request
  and their API tokens are refused. Nothing is deleted: their labs, shares and tokens stay, and
  administrators still see and act on their labs. **Reactivate** gives everything back. An
  administrator cannot deactivate their own account, and the last active administrator cannot be
  deactivated.

Each local user changes their own password from the user menu (**Change password**): the current
password, then the new one twice.

OIDC is on when `OIDC_RP_CLIENT_ID` is set. Set `OIDC_RP_CLIENT_ID`, `OIDC_RP_CLIENT_SECRET` and
`OIDC_OP_DISCOVERY_ENDPOINT` (`https://<issuer>/.well-known/openid-configuration`). NetStudio reads the document when it starts (5 seconds at most) and takes the four
endpoints from it. If it cannot be read, a warning is logged and the `OIDC_OP_AUTHORIZATION_ENDPOINT`,
`OIDC_OP_TOKEN_ENDPOINT`, `OIDC_OP_USER_ENDPOINT` and `OIDC_OP_JWKS_ENDPOINT` variables are used;
if one of them is missing too, NetStudio does not start and says which. The discovery URL must be
`https://`. Register the client as a confidential Web application (authorization code with PKCE),
with the redirect URI `<public URL>/oidc/callback/`; `OIDC_RP_SIGN_ALGO` (RS256) and
`OIDC_RP_SCOPES` (`openid email profile`) rarely need a change. `OIDC_PROVIDER_NAME` names the
provider on the sign-in page and in the texts: empty, the button reads "Sign in with SSO";
`OIDC_PROVIDER_NAME="Acme SSO"` makes it "Sign in with Acme SSO". The server must be able to reach
the provider.

### 3.2 Roles

Administration > Teams > **Users** lists the accounts with their role, teams, labs owned and last
sign-in. Change the role in the list. An administrator cannot change their own role, and the last
active administrator cannot be given another role. A superuser given another role stops being a
superuser.

| Role | Can do |
|---|---|
| Administrator | Everything: hosts, images, templates, users and teams; sees and acts on every lab. |
| Lab user | Creates labs; edits, starts and stops the labs they own or that are shared with them read-write; manages their port forwards, saved configurations and Git link. |
| Viewer | Reads the labs shared with them. No action, even through a read-write share. |

### 3.3 Teams

Administration > Teams > **Teams**: create a team and tick its members in the team dialog (the
team name or the edit button opens it; the Members count lists them on hover). Teams only serve
to share labs: a lab shared with a team is shared with every member. A lab can also be shared
with **Everyone** (lab dialog or Settings > Shares). A user gets the highest access among the
Everyone access of the lab, their own share and the shares of their teams. Deleting a team keeps its members and their
roles, and removes the lab shares of the team.

### 3.4 API tokens

Every user with a role makes their own personal API tokens (user menu > API tokens) for the REST
API (`/api/v1/`) and the MCP server (`/mcp`); see the user guide, section 9. A token acts as its
user: role and lab shares, narrowed by its scope (read only, or read and write). Only an
administrator creates a token that never expires; others pick 30, 90 or 365 days. NetStudio
stores only the SHA-256 of a token.

Administration > Teams > **API tokens** lists every token: user, name, first characters, scope,
status, expiry, last use (date and client address). Revoke a token there when it leaks or its
user leaves: its next call gets 401. A token also stops when its user is deactivated or loses
their role. Operations started through a token show "via API token <name>" in the Activity.

Limits (`.env`, per minute): `API_RATE_LIMIT_PER_TOKEN` (600) calls of one token,
`API_RATE_LIMIT_PER_USER` (1200) of all the tokens of one user,
`API_RATE_LIMIT_AUTH_FAILURES` (30) refused calls from one address; over a limit the client
gets 429 with `Retry-After`. Behind Caddy, the address is the one Caddy sees
(`TRUST_X_FORWARDED_FOR`). The MCP endpoint refuses browser requests from another site
(`Origin` not in `ALLOWED_HOSTS`). `wait_operation` holds a gunicorn thread up to 20 s: at most
`API_WAITS_PER_USER` (2) waits of one user and `API_WAITS_TOTAL` (shared with the web terminal
waits; default a quarter of
`GUNICORN_WORKERS` x `GUNICORN_THREADS`) at once; beyond, the call answers at once. A
never-expiring token shows "Suspended" and stops working once its user is no longer an
administrator.

Hosts can be administered through the API and the MCP server as on their pages, with an
administrator's read and write token: `POST /api/v1/hosts` registers a host (the tool
`add_host`), `PATCH` and `DELETE /api/v1/hosts/<id>` change its settings or delete it
(`set_host`, `delete_host`), `POST .../enrollment-token` issues a new token or reinstalls the
daemon (`add_host_token`), `POST .../revoke` cuts the daemon off (`revoke_host_daemon`). The
same checks apply as on the pages. Registering a host and issuing a token return the
enrollment token and the install command once, as the host page shows them: keep them, no
later call returns them. A script waits for a new host with `GET /api/v1/hosts/<id>` until
`status` is `online` (`daemon.enrolled` is true once the daemon has enrolled).

The tabs of a host have their endpoints too: `/api/v1/hosts/<id>/networks` (external
management networks), `/images` (push an image with `POST`, remove one with `DELETE`),
`/volumes` (remove an orphan volume), `/checks` and `/unmanaged` (the labs started by hand).
Manage of a lab started by hand takes three calls, as the dialog: `POST
.../unmanaged/<name>/read`, then `GET .../proposal?operation=<id>` once the read is over, then
`POST .../manage` with the name of the new lab and the subnet of the proposal. With `restart`
the lab started by hand is stopped as well: the call must name it again in `confirm_destroy`.
The MCP tools are `list_host_networks`, `add_host_network`, `set_host_network`,
`remove_host_network`, `list_host_images`, `add_host_image`, `remove_host_image`,
`list_host_volumes`, `remove_host_volume`, `list_host_checks`, `list_host_unmanaged`,
`read_unmanaged_lab`, `get_unmanaged_proposal` and `manage_unmanaged_lab`.

The image registries have their endpoints under `/api/v1/images/registries`: list, declare
(`POST`, the fields of the registry dialog: `name`, `url`, `auth`, `username`, `secret`),
change (`PATCH`: a field left out keeps its value), delete, `POST .../test`, and the browsing
of the pull dialog, `GET .../repositories?q=` and `GET .../tags?repository=`. A registry is
tested once saved, as in the dialog. The password or token is write-only: no answer returns it
(`has_secret` says one is stored), and it must be sent again when the URL or the
authentication type changes. The MCP tools are `list_registries`, `get_registry`,
`add_registry`, `set_registry`, `delete_registry`, `test_registry`,
`list_registry_repositories` and `list_registry_tags`.

The row actions of the Library are `GET /api/v1/images/<id>` (what the row shows, with the
templates and labs that use the image, the hosts it is on or can be pushed to, and why it
cannot be deleted), `PATCH` (vendor and OS), `DELETE` (with the refusals of the Delete
dialog), `POST .../check` and `POST .../repull`; the tools `get_image`, `set_image_platform`,
`delete_image`, `check_image` and `repull_image`. A pull (`POST /api/v1/images/pull`,
`pull_image`) and a pull again answer with the operation to wait on. Pushing an image to hosts
is done one host at a time, with `POST /api/v1/hosts/<id>/images` (`add_host_image`).

Builds have their endpoints too. Build sources: `/api/v1/images/build-sources` (list, add with
the fields of the dialog and `scan`, change, delete), `POST .../scan`, `GET .../refs` and
`GET .../recipes`; the tools `list_build_sources`, `get_build_source`, `add_build_source`,
`set_build_source`, `delete_build_source`, `scan_build_source`, `list_build_source_refs` and
`list_build_recipes`. A source's HTTPS token is never returned; a new SSH source answers with
the public key to add as a read-only deploy key. Builds: `POST /api/v1/images/builds` (the tool
`start_build`) with `source`, `recipe`, `vendor_upload` (a file of `GET
.../builds/vendor-files`, the tool `list_vendor_files`), `version`, `host` and the options of
the dialog; the file name and the image reference take the values the dialog proposes when
left out. The answer gives the operation: its log is the build log (`GET
/api/v1/operations/<id>`, `wait_operation`). `GET /api/v1/images/builds` and `.../<id>` list and
read builds, `POST .../<id>/cancel` (`cancel_build`) cancels one.

An image archive (`docker save`, `.tar` or `.tar.gz`) or a vendor file is uploaded by a script
with the chunked protocol of the upload dialog; there is no MCP tool for it (a file of
gigabytes does not go through a tool). Start it, send the chunks in order, then wait for the
verification:

```
curl -H "Authorization: Bearer nst_..." -H "Content-Type: application/json" \
  -d '{"filename": "ceos-4.33.tar", "size_bytes": 2147483648, "purpose": "archive"}' \
  https://<netstudio>/api/v1/images/uploads
# for each chunk of chunk_size bytes (64 MB), from received_bytes on:
curl -X PUT -H "Authorization: Bearer nst_..." --data-binary @chunk-000 \
  "https://<netstudio>/api/v1/images/uploads/<id>/chunk?offset=0"
curl -H "Authorization: Bearer nst_..." https://<netstudio>/api/v1/images/uploads/<id>
```

The upload is `verifying` once the last byte is in, then `done` (an archive names the `image`
added; a vendor file gives its `sha256`, and `purpose` `vendor_file` makes it a choice of
`start_build`) or `failed` with the reason. A chunk sent at the wrong offset answers 409 with the
state to resume from; starting the same file again resumes the upload where it stopped.

Teams and users can be administered through the API and the MCP server as on the Teams and
users page, with an administrator's token. Teams: `/api/v1/teams` (list, create with `name`,
`description` and `members`, user ids or usernames) and `/api/v1/teams/<id>` (read, change the
fields given, delete); the tools `list_teams`, `get_team`, `add_team`, `set_team` and
`delete_team`. Users: `/api/v1/users` (list, create a local account with `username`, `email`,
`first_name`, `last_name`, `role` and `password`), `GET /api/v1/users/<id>`, and `PUT` on
`/role`, `/password` and `/active` (`true` or `false`); the tools `list_users`, `get_user`,
`add_user`, `set_user_role`, `set_user_password`, `deactivate_user` and `reactivate_user`. The
rules of the page apply: nobody changes their own role or deactivates their own account, the
last active administrator keeps the role, the password of an SSO account stays with the SSO.
A password is never returned. A token never sets the password of its own user: change your own
password from the user menu.

### 3.5 Who to trust

**Write access to a lab on a host means trust on that host.** containerlab starts most
router and firewall nodes privileged (checked for Nokia SR Linux, Arista cEOS and Cisco XRd:
`docker inspect -f '{{.HostConfig.Privileged}}' <container>` prints `true`). A root shell in
such a node is root on the lab host. A user with write access to a lab has ways to get a
shell in its nodes: the web terminal, **Run command**, the advanced settings of a node.

What follows from it:

- Give write access to a lab (Lab user role, read-write share) only to people you would trust
  with root on its host. That person can reach the other labs of the host, their
  configurations, volumes and terminals, and the daemon credential of the host.
- Use separate lab hosts for groups that must not reach each other: the isolation between the
  labs of one host (their own management networks) holds against the lab traffic, not against
  root on the host.
- Read access (Viewer, read-only share) shows the logins of the nodes and the saved
  configurations, but runs nothing on the host.

What the allow-list of the advanced node settings does: a topology cannot name host files or
host namespaces. The keys `binds` (of host paths), `env-files`, `runtime`, `privileged`,
`pid-mode`, `cgroup*` and `security-opts` are refused, in the studio and at the import of a
topology file. It keeps an imported file or a mistake from mounting a host folder. It does not
make a lab a security boundary: the nodes above run privileged anyway, and `cap-add` and
`devices` are allowed, so a user with write access can still reach the host.

## 4. Lab hosts

### 4.1 What a host needs

- Linux x86_64 or arm64 with systemd. Tested: Debian 12, Ubuntu 22.04, 24.04 and 26.04, Rocky
  Linux 9.
- A virtual machine or a physical server, not a container. In an unprivileged LXC container
  (Proxmox default), Docker 29 cannot unpack images whose files carry `security.*` extended
  attributes (cEOS among them): the start fails with `failed to setxattr ... operation not
  permitted`. The host page warns about a container host.
- `/dev/kvm` for VM-based images (vrnetlab: FortiGate, PAN-OS, N9Kv, C8000V, OcNOS, RouterOS,
  generic VM): a physical server with virtualization on, or a VM with nested virtualization. Without it the
  host page says so and the start dialog names the nodes that cannot boot.
- Docker 28 or later, running, with its default iptables firewall backend. NetStudio checks the
  isolation rules of each lab network at every start; Docker with `iptables: false` or with the
  `nftables` backend fails that check, and the start fails.
- Nothing else: containerlab is built into the daemon, so every host runs the version NetStudio
  was tested with. Do not install another containerlab for NetStudio.
- Outbound HTTPS from the host to NetStudio (`NETSTUDIO_PUBLIC_URL`; HTTP in development, the
  host page names the scheme in use). No inbound connection from NetStudio.
- The port forward range of the host open to the lab users in the host firewall (and any
  firewall in front of it). Docker writes its own rules for the published ports.
- Free disk for the images of the labs and the app volumes. NetStudio checks the free space
  before sending an image and refuses a transfer that does not fit.

**Do not run other containerlab labs on a NetStudio host.** A lab deployed by hand with the
containerlab CLI adds firewall rules for its own network (`external-access: true` by default)
that also let it reach every NetStudio lab of the host. If you must, set
`mgmt: {external-access: false}` in that lab's topology. Labs deployed outside NetStudio show on
the host page as **unmanaged**. **Manage** copies one into a NetStudio lab of the host (user
guide, section 2), deployed by NetStudio at its first start; stop the lab started by hand
first, NetStudio never stops it.

### 4.1.1 External management networks (bridged to the outside)

By default each lab has its own isolated management network with NAT. When the lab nodes
must sit on a real L2 segment (routers outside the lab, the real gateway, direct access over a
VPN), prepare a Docker network bridged to a host interface, then declare it on the host page
(**Settings > External management networks > Add network**, or **Declare** next to a Docker
network the daemon reports). Labs of that host can then pick it (user guide 4.1). Example of
host `lab-host-1`: NIC `ens19` on the segment `172.31.0.0/24`, gateway `172.31.0.254`,
host address `172.31.0.250`.

1. Create the Docker network, masquerade off (the segment has its own gateway), with the host
   address as the Docker gateway (it is the address of the bridge):

   ```sh
   docker network create -d bridge \
     --subnet 172.31.0.0/24 --gateway 172.31.0.250 \
     -o com.docker.network.bridge.name=br-devmgmt \
     -o com.docker.network.bridge.enable_ip_masquerade=false \
     clab-devmgmt
   ```

   Naming the bridge (`br-devmgmt`) makes the next steps stable; without it Docker names it
   `br-<first 12 characters of the network id>`.

   When other machines already sit on the segment (routers, VMs: addresses NetStudio cannot
   see), give the network an `--ip-range` that holds none of them, for example
   `--ip-range 172.31.0.128/26`. containerlab refuses a node management address outside the
   range ("management address ... is outside IP range"): NetStudio then takes the automatic
   addresses in it, refuses a fixed address outside it in the studio, and the host page shows
   it ("node addresses in 172.31.0.128/26"). Without `--ip-range` the nodes may use the whole
   subnet, and an automatic address starts at `.11`: fix the addresses of the nodes, or the
   first lab may take the address of a machine of the segment.
2. Make the NIC a port of that bridge, without an address of its own (the host address is on
   the bridge):

   ```sh
   ip addr flush dev ens19
   ip link set ens19 master br-devmgmt up
   ```
3. Persist it. Docker recreates the bridge at each start but not the port. Either a netplan
   file that brings `ens19` up without an address (`/etc/netplan/60-ens19.yaml`:
   `network: {version: 2, ethernets: {ens19: {dhcp4: false, dhcp6: false}}}`) plus a systemd
   unit that adds it to the bridge once Docker is up:

   ```ini
   # /etc/systemd/system/clab-devmgmt-port.service
   [Unit]
   Description=Bridge ens19 into the Docker network clab-devmgmt
   After=docker.service
   Requires=docker.service

   [Service]
   Type=oneshot
   ExecStartPre=/bin/sh -c 'for i in $(seq 30); do ip link show br-devmgmt && exit 0; sleep 1; done; exit 1'
   ExecStart=/sbin/ip link set ens19 master br-devmgmt up
   RemainAfterExit=yes

   [Install]
   WantedBy=multi-user.target
   ```

   then `systemctl enable --now clab-devmgmt-port`. On a VM, the hypervisor port of `ens19`
   must accept the MAC addresses of the containers (Proxmox: no MAC filter on that bridge).
4. Check from the host: `bridge link show master br-devmgmt` lists `ens19`; the host page shows
   the network **Present**, "bridged to ens19". When the bridge has no host interface any more (step 3
   skipped, then a reboot), the host page (Overview and Settings) warns "No host interface in
   the bridge of clab-devmgmt": add the NIC back (step 2) and persist it (step 3).

What NetStudio does with it: a lab on it gets the subnet and gateway you declared, keeps its
fixed addresses, has no NAT, and is **not isolated** from anything on that segment (other labs
on it, the host, the machines behind the NIC). The daemon never creates, changes or removes the
network; it adds one rule, `DOCKER-USER -i <bridge> -o <bridge> -j ACCEPT` (comment "set by
netstudio"), so that Docker forwards the traffic between the ports of the bridge, and removes
it when the last container leaves. It does not add containerlab's broader rules: the isolated
labs of the host stay out of reach of the segment. A lab started by hand with the containerlab
CLI on that network adds those broader rules (`external-access: true`): remove them
(`iptables -S DOCKER-USER | grep 'set by containerlab'`) or set `external-access: false` in its
topology, or the segment can reach the isolated labs. The daemon reports those rules: the host
page (Overview and Settings) warns about them on a declared network and gives the
`sudo iptables -D DOCKER-USER ...` command of each one; NetStudio never removes them itself. The start of a lab is refused while the
network is missing on the host or one of its addresses is used by a container on it (for
example the lab started by hand that it replaces: stop that one first).

### 4.2 Register a host

NetStudio Core manages **one lab host**, with any number of labs: once it is registered, **Add
host** is no longer offered, and the API and the MCP server refuse a second one
(`edition_limit`). Several hosts need NetStudio Enterprise. To change the machine of the host, see
section 4.9.

Infrastructure > Hosts > **Add host** opens a dialog:

- **Name** (unique) and description.
- **Address**: FQDN or IP of the host. **Public address**, if different: the address shown to
  users in the access strings of their port forwards (`<public address>:<host port>`).
- **Port range** for port forwards, for example `20000-29999`. Host ports always come from it.
- **Management subnet pool**, for example `172.20.0.0/16`: each lab gets its own `/24` from it at
  its first start and keeps it until it is deleted. Pick a range that does not overlap the
  networks the labs must reach, nor the Docker networks of the host (section 2.4, step 5, gives
  the command that lists them).
- A note (optional).

The host is `pending` until its daemon connects. Saving it opens the host page, which shows the
install procedure.

### 4.3 Install the daemon

The host page shows the prerequisites and **one command** to run as root on the host:

```sh
curl -fsSL https://netstudio.example.com/install/daemon.sh | sudo sh -s -- --token <enrollment token>
```

It checks the prerequisites, downloads the daemon of the NetStudio version and checks its
SHA-256, installs it as `/usr/local/bin/netstudio-daemon` with the systemd unit
`netstudio-daemon.service`, enrolls with the token, and starts the service. The host page turns
`online` within a few seconds, without reloading. With `NETSTUDIO_DAEMON_CA_CERT` set, the
command passes the root certificate to curl (`--cacert`) and to the script (`--ca-cert`), and
the host page lists the file in the prerequisites (section 2.3).

- The token works once and expires after 24 hours. It is shown only once: NetStudio keeps only
  its hash. Lost or expired before the daemon enrolled: on the host page, click **Generate a new
  one** under the command, which revokes the previous token.
- Without the UI: `docker compose exec web python manage.py issue_enrollment_token <host name>`
  prints a new token.
- The daemon's files: `/etc/netstudio-daemon/` (configuration and credential),
  `/var/lib/netstudio-daemon/labs/<lab>/` (topology, startup configurations, containerlab lab
  folder). Logs: `journalctl -u netstudio-daemon`.

### 4.4 Host status

| Status | Meaning |
|---|---|
| `pending` | Daemon not installed yet. |
| `online` | The daemon reports. |
| `offline` | No news from the daemon for more than one minute. Its labs show as unknown; other hosts keep working. |
| `error` | The daemon is connected but Docker is missing or broken, or the daemon is below the minimum version. |
| `maintenance` | Set by an administrator (section 4.7). |

The host page (tabs Labs, Port forwards, Subnets, Images, Volumes, Unmanaged, Checks, Daemon,
Settings) shows the daemon, Docker and containerlab versions, CPU, memory and disk, the labs
of the host, the used host ports and subnets, the images present, the app volumes with their
size, and the history of checks. **Refresh** asks the daemon for a report now.

### 4.5 Daemon access

On the Daemon tab:

- **Reinstall daemon**: a new enrollment token bound to this host, for a reinstall (section 4.9).
  Revokes the previous unused token.
- **Revoke daemon**: cuts the daemon off at once (lost or reinstalled host). Type the host name to
  confirm. The host goes offline, its labs show as unknown, containers are not touched. The daemon
  stops on its own (it does not restart in a loop). The host needs a reinstall (section 4.9).

### 4.6 Update the daemon

The Daemon tab shows the daemon version against `DAEMON_MIN_VERSION` and `DAEMON_LATEST_VERSION`.
When a newer daemon is available it gives the update command:

```sh
curl -fsSL https://netstudio.example.com/install/daemon.sh | sudo sh -s -- --upgrade
```

The labs keep running during the update; the registration and the `--ca-cert` file of the
install are kept. A daemon below the minimum
version puts the host in `error` until it is updated.

The daemon version carries its build, the commit it was built from (`0.1.0+3f2a9c1`). NetStudio
reads the build of the binaries it serves from `version.txt` next to them (`/srv/daemon` in the
image). When a host reports another build, the host page says "Update available: this daemon
build differs from the one NetStudio serves" with the same command: within one version, a newer
build can bring features the host page relies on (network inventory, node files). Builds are
not ordered: any difference counts.

### 4.7 Maintenance, edit, delete

- **Maintenance**: no new start on the host; deployed labs keep running and can be stopped.
- **Edit** (Settings tab): name, addresses and note at any time. The port range and the subnet
  pool cannot shrink below what the labs of the host use.
- **Delete**: only when no lab is assigned to the host. To keep a lab, export
  it first (its volume data is not exported), then delete it.

### 4.8 Uninstall the daemon

```sh
sudo netstudio-daemon uninstall
```

Stops and removes the service, the binary, `/etc/netstudio-daemon`, the image downloads of
`/var/lib/netstudio-daemon` (the `data_dir`) and the folders of the labs no longer on the host.
Docker, containerlab containers and the labs are left as they are: a lab whose containers are
still there keeps its folder (containerlab needs it to destroy the lab), and the command lists
each folder it keeps. Destroy the labs from NetStudio first for a clean host.

The command does not tell NetStudio: the host goes `offline` and its credential stays active
until **Revoke daemon** or a reinstall (section 4.9). To remove the host for good, delete it
(section 4.7).

### 4.9 Reinstall the daemon

Use it after an uninstall, a rebuilt system, a lost `/etc/netstudio-daemon/credentials`, or a
revoke. The host keeps its id and its history: labs, operations, checks and images.

1. On the host page, Daemon tab, row **Reinstall daemon**, click **Reinstall**, then confirm.
2. The Daemon tab shows the install command with a new token bound to this host (shown once,
   valid 24 hours, the previous unused token stops working).
3. Run it as root on the host. If a daemon is still installed, the command replaces it (the
   labs keep running); there is no need to uninstall first.
4. The new daemon enrolls the same host, which turns `online`. Its enrollment revokes the
   previous credential: an old daemon that still runs (on this system or on a copy of it) gets
   401 at its next call and stops.

Until the new daemon enrolls, the current daemon keeps working. A job the previous daemon was
running when it was replaced has no news for 10 minutes and expires; start the
operation again. Without the UI: `manage.py issue_enrollment_token <host name>` issues the same
token.

**To move the host to another machine**, keep the host in NetStudio:

1. Stop its labs from NetStudio: nothing cleans the old machine afterwards.
2. In the Settings tab, set the address of the new machine, and its public address if it has one.
3. Follow the steps above, with the install command run on the new machine.

The labs, their saved configurations and their history stay. **The data of the app volumes does
not follow**: it stays on the old machine, and the next start creates the volumes empty. Copy
what you need out of the applications first.

### 4.10 Volumes on the host

App volumes are Docker volumes on the host (`netstudio-<lab id>-<volume id>`). NetStudio
keeps no copy of them: reinstalling the
host loses their data (the next start creates them empty and the
start log says so). The Volumes tab of the host lists them with their size. A NetStudio volume
whose lab no longer exists (the lab was deleted while the volume could not be removed, for
example a container still used it) shows as an **Orphan**, with the containers that still use it;
**Remove** deletes it from the host.

### 4.11 Disk and resource history

The Overview tab of a host shows its CPU, memory and disk over the last hour, 24 hours, 7 days
or a custom period (**Custom**: from / to, within the last 7 days). CPU and memory have one line
for the whole machine and one per lab. **Use by lab** then gives, for each lab with containers
on the host (unmanaged labs included, grouped as on the Unmanaged tab, under the NetStudio lab
name once managed), the charts of its lab page: one band per node, stacked up to the lab total,
and the memory limit dashed. Samples are averaged over 5 minutes after 24
hours and deleted after 7 days by the Celery beat task `compact-samples` (hourly): beat must
run (the `celery-beat` service of `docker-compose.yml`).

Above 85 % of disk used, the host page shows a warning. **Free disk space** (Disk panel, or the
warning) asks the daemon what can be freed and frees what you tick: the build cache and the
unused images by default, stopped containers of no lab and library images no lab of the host
uses on demand. Running containers, the containers of any lab, volumes and the images any
container uses are never touched. The result is in the activity of the host.

### 4.12 Web terminals

The daemon of a host runs the web terminals of its labs (user guide 5.3): SSH from the host to
the management addresses of the nodes, or `docker exec` for apps. Nothing to open on the host
firewall. Settings (`.env`): `TERMINAL_IDLE_MINUTES` (15), `TERMINAL_MAX_MINUTES`
(240), `TERMINAL_PER_USER` (4, 0 turns terminals off), `TERMINAL_PER_HOST` (16),
`TERMINAL_OUTPUT_KEPT_KB` (256), `TERMINAL_WAITS_PER_USER` (output long-polls of one user; all
long waits share `API_WAITS_TOTAL`, a quarter of the gunicorn threads), `TERMINAL_RETENTION_DAYS`
(30: ended sessions kept, their activity line stays), `TERMINAL_RATE_LIMIT_PER_USER`,
`DAEMON_RATE_LIMIT_TERMINAL`. Keystrokes and output pass through the database and are deleted
within minutes; backups taken meanwhile may hold them. Celery beat (`sweep-terminals`, every 30 s) ends the terminals
nobody polls. The activity of the lab lists each terminal (who, node, when, how long, the SSH
host key in its log), never the keystrokes.

The packet captures of the web terminals run tcpdump on the host, in the network namespace of
the node: the host needs `tcpdump` 4.99 or newer and `nsenter` (util-linux); the install
script warns when one is missing. tcpdump drops root for its `tcpdump` user before it reads a
packet; the daemon gives it `<data dir>/captures` (0700). Settings: `CAPTURE_MAX_MINUTES` (10,
1 to 30), `CAPTURE_MAX_MB` (100), `CAPTURE_PER_USER` (2, 0 turns captures off),
`CAPTURE_PER_HOST` (4, 0 for no limit), `CAPTURE_KEEP_DAYS` (7), `CAPTURE_ROOT` (where the pcaps
are kept: `/srv/captures` in the image, the `captures` volume of `docker-compose.yml`; never
served by Caddy, a pcap may hold clear-text credentials of the lab: only the download of the
lab page, with read access on the lab, reads it). Celery beat (`sweep-terminals`) deletes the
pcaps `CAPTURE_KEEP_DAYS` after their capture; the activity line stays.

## 5. Image library

NetStudio is the only source of images for the hosts. Infrastructure > **Images** has three
tabs: Library, Registries and Builds.

### 5.1 Registries

Registries tab > **Add a registry**: name, URL (`registry-1.docker.io`, `ghcr.io`,
`registry.example.com`...), and optional credentials (user and password or access
token), stored encrypted and never shown back. Without credentials the registry is used
anonymously. **Test connection** checks that it answers and accepts the credentials. A new
install declares three registries, all anonymous: Docker Hub, the GitHub Container Registry
(`ghcr.io`) and the Arolo registry (`registry.arolo-solutions.com`, the default of the Pull
dialog, for the images of the Arolo tools). Edit a registry to rotate its token. Deleting a registry keeps the
images pulled from it; they can no longer be checked for updates.

### 5.2 Add an image

- **Pull from a registry**: pick the registry (**Create** next to the list declares another one
  and comes back), then search its repositories in the field (a search list that closes when you
  pick) or type the reference, and pick the tag. NetStudio pulls the image once (for `IMAGE_ARCH`,
  default `amd64`) and stores it. Typing a folder, such as `netos/`, offers **All images of
  netos/**: tick the images and pull them at once, each at its `latest` tag (or its newest).
  The list comes from the registry catalog; **Harbor** refuses the catalog to robot accounts, so
  NetStudio lists the `project/image` the account sees through the Harbor API, and **JFrog
  Artifactory** through its Docker repositories (`repo-key/image`; written from the JFrog
  documentation, not yet checked on a live instance). Elsewhere type the repository.
- **From the studio or the import of a lab**: an image a node uses and the library lacks shows
  **Pull it from the registries** (administrators): the registry that the reference names, or
  else the first declared one that has it, pulls it. An undeclared registry is said, with where to
  add it. The import of a lab started by hand lists the missing images with **Pull from <registry>**
  or **Add the registry <host>**.
- **Another version of a node's image**: in the studio, the Image list of a node offers the other
  versions of its image that are in the library (another Collector tag, another cEOS release).
- **Upload an image archive**: for vendor images that are on no registry (cEOS, XRd, vrnetlab
  builds). A `docker save` archive, `.tar` or `.tar.gz`. The upload is sent in chunks and resumes
  if the connection drops.

- **Build an image** from a vrnetlab recipe (section 5.5).

All show a progress bar or steps. The library records name and tag, image id, size, source,
date and who added it.

The **Vendor** and **OS / model** columns (library and host Images tab, each with a filter) are
derived: from the containerlab kind of the templates that use or allow the image (a
`cisco_n9kv` template makes it Cisco N9Kv), else from the repository name
(`vrnetlab/fortinet_fortigate` is Fortinet FortiGate), else "Unknown". To set them, use the
pencil of the image (**Vendor and OS**): a value set there wins, applies to the other tags of
the same repository that have none, and is kept when the image is pulled again. Clear a field
to go back to the derived value.

Several tags of one repository (`vrnetlab/fortinet_fortigate:7.4.5` and `7.6.7`) share one
library row: click it (or its chevron, Enter or Space) to list the tags, newest first, each with
its own actions.

### 5.3 Updates

For a pulled image, NetStudio compares the tag in the registry with the copy in the library
(useful for moving tags such as `latest`). **Pull again** replaces the copy: labs use it from
their next start, and the old copy is removed from the hosts where no deployed lab uses it. Users
can also take the new versions when they start a lab (user guide, section 6.1).

### 5.4 Distribution to hosts

A start sends the missing images of the lab to its host first (the start log shows the
transfer). To send an image in advance, use **Push to hosts** on it (one or several hosts).
**Remove** an image from a host (host page, Images tab) when no deployed lab uses it. The
"Present on" column of the library and the Images tab of each host show where each image is.

An image used by a template or a lab cannot be deleted from the library.

### 5.5 Build images from vrnetlab recipes

FortiGate, PAN-OS, Nexus 9000v, Catalyst 8000V and other VM-based images are built with
vrnetlab: NetStudio does it for you on a lab host.

**Build sources** (Builds tab > **Add build source**): the URL and branch of a vrnetlab
repository. The form comes prefilled with the upstream project,
`https://github.com/srl-labs/vrnetlab.git`, branch `master`, credentials **None** (it is
public); replace it with your own fork if you keep one. Sources already saved are not changed.
With upstream, FortiGate, PAN-OS, Nexus 9000v, Catalyst 8000V, CSR 1000v (folder
`cisco/csr1000v`), OcNOS, RouterOS, Ubuntu VM (folder `ubuntu`, at the top of the repository)
and vJunos are known recipes; the other folders build as unknown recipes (type the file name
the Makefile expects). The known recipes follow upstream:
FortiGate makes `vrnetlab/fortinet_fortios:<version>`, and the Nexus 9000v disk is renamed
`n9kv-<version>.qcow2` on the build host, the name its Makefile reads the version from.
RouterOS takes the `chr-<version>.vmdk.zip` MikroTik distributes; type its version (`7.16.2`):
`make` tags `vrnetlab/mikrotik_routeros:<version>-amd64`, and `<version>` on an amd64 build
host, the tag NetStudio proposes. Ubuntu VM takes an Ubuntu cloud image
(`jammy-server-cloudimg-amd64.img` from `cloud-images.ubuntu.com`, or one already named
`<codename>-ubuntu-cloud.qcow2`); type its codename as the version (`jammy`): the disk is
renamed `jammy-ubuntu-cloud.qcow2` on the build host and `make` tags
`vrnetlab/canonical_ubuntu:jammy`. The build does not boot the VM, so the build host needs no
`/dev/kvm`. Use a fork whose `ubuntu` recipe installs Docker at the first boot (the Arolo fork
does); the upstream one gives a plain Ubuntu. A fork
that names an image otherwise still builds: NetStudio takes the image `make` produced. Images
built before with another name (`vrnetlab/fortinet_fortigate:<version>`) stay in the library and
in the templates that use them; a new build proposes the upstream name as **Image in the
library**: type the old repository there to keep the tags in one row. Credentials:

- **HTTPS token** (recommended): a GitLab deploy token (or project access token) with
  `read_repository` only, and its user name. Stored encrypted, never shown back, never sent to a
  host. Rotate it by editing the source (the token field left empty keeps the stored one unless
  the URL changes).
- **SSH key**: NetStudio generates a key pair when you save; add the public key shown in the
  form as a read-only deploy key of the repository, then **Scan**. The server key is kept at the
  first connection.
- **None** for a public repository.

Do not put a token in the URL (refused), and do not reuse a personal token: use a token made
for NetStudio, with read access only.

**Who can push to the branch is root on the build hosts.** The recipes run as root (`make`,
`docker build`). Use a protected branch that only trusted people can push to, a read-only
deploy token or key for NetStudio, and preferably a dedicated build host (not a host that runs
labs). Before each build, read the commit and the list of files changed since the last build of
the source, shown at the top of the dialog.

Saving a source scans it only when **Scan this branch now** is ticked; otherwise click **Scan**
once you checked the branch. A scan lists the recipes found at the current commit of the
branch, with the commit. **Scan** again after a push to the branch; builds use the
commit of the last scan. Deleting a source keeps the images built from it.

**Build host requirements.** Any host with a daemon can build. It needs:

- Docker and `make` (Debian/Ubuntu: `apt install make`), used by the vrnetlab Makefiles; the
  daemon runs `make` as root in `/var/lib/netstudio-daemon/builds/<id>`, removed after the build;
- `/dev/kvm` for the recipes that boot the VM during `make` (Catalyst 8000V, CSR 1000v): the
  host page shows whether the daemon found it;
- free disk of about 3 times the vendor file (`IMAGE_BUILD_DISK_FACTOR`): the PAN-OS build copies
  its 6.4 GB disk image twice, then the image and its `docker save` archive take as much again;
- no access to the Git server nor to a registry: the recipe and the vendor file come from
  NetStudio, the image goes back to NetStudio.

**Build an image** (Builds tab, or the button above the tabs): pick the source and the recipe,
upload the vendor disk image (`.qcow2`, `.vmdk` or the vendor `.zip`; resumable: select the
same file again after a drop), type the version, check the image name and the file name the
Makefile expects (proposed from NetStudio's recipe table; for a recipe it does not know, type
what its Makefile wants), pick the build host and read its checks. Options: keep the image on
the host, keep the vendor file in NetStudio for another build (otherwise it is removed after
the build; licensed files should not stay around), push to a declared registry (NetStudio
copies the archive with skopeo, the registry credentials need push access), make it the default
image of a template of its kind (pick the template; the first one by default).

The vendor file name (and the name of the disk image inside a zip) may only hold letters,
digits, `.`, `_`, `+` and `-`: rename the file otherwise. One build at a time per host: start
the next one when the first ends. **Cancel** (Builds tab, while it prepares or builds) stops
`make` on the host within a minute and removes what the build created there.

The build is an operation (Activity, and the log under each row of the Builds tab). `make` is
stopped after `IMAGE_BUILD_TIMEOUT_MINUTES` (120). In the library the image shows as **Built**,
with the recipe, the commit and the vendor file hash. Limits: `IMAGE_BUILD_MAX_VENDOR_GB` (20)
and `IMAGE_BUILD_MAX_ARCHIVE_GB` (30).

When a build fails, the log says where: a refused vendor file name (`make` finds no disk
image: fix the file name expected by the Makefile), a missing `make` on the host, no
`/dev/kvm`, not enough disk, or the last lines of `make`.

## 6. Templates

Infrastructure > **Templates** lists the templates users drop in their labs, by category:
Routers, Firewalls, Apps. A template is what you make of an image: the allowed image(s), the
containerlab kind, the name, the icon, the interfaces, CPU, memory, services and credentials.
Several templates can use one image. Once placed in a lab, a template becomes a node.

NetStudio ships one template per supported kind (Nokia SR Linux, Arista cEOS, Cisco XRd,
Cisco Nexus 9000v, Cisco Catalyst 8000V, Juniper cRPD, FortiGate, Palo Alto PAN-OS, Linux
host), created by the first `migrate`. An upgrade never overwrites a template: a kind that
already has one is skipped. The FortiGate template ships with 1 vCPU, 2048 MB and the login
`admin / NetStudio#2026`: above 1 vCPU and 2 GB an evaluation license stays Invalid and
FortiOS blocks its whole API, and FortiOS 7.6 refuses the password `admin` (12 characters or
more, upper and lower case, a digit and a symbol). Each FortiGate node gets `FORTIGATE_UUID`,
a UUID derived from the node, so its serial, hence its license, survives a redeploy; set
`FORTIGATE_UUID` in the node environment to choose it yourself.

**SR Linux starts with no image step.** Its default image, `ghcr.io/nokia/srlinux:25.7.1`, is
public on the GitHub Container Registry, which a new install declares (section 5.1); so is the
image of the Linux host, `ghcr.io/srl-labs/network-multitool:latest`. When a lab starts and the
library lacks the image of a node, NetStudio pulls it from the declared registry that the
reference names (for a bare name, the first declared registry that has it), keeps it in the
library and sends it to the host: the start log shows the pull. The studio says it in advance
("the start pulls it from ... and sends it to the host"). Nobody adds an image for a first SR
Linux lab.

The other templates need an image you provide. cEOS, XRd, cRPD, N9Kv, C8000V, FortiGate, PAN-OS,
OcNOS, RouterOS and Ubuntu VM ship with **no image**: vendor images need an account with the
vendor, the RouterOS image is built from the MikroTik CHR disk and the Ubuntu VM image from an
Ubuntu cloud image. The Templates page marks them
"No image yet", the studio palette too. Upload the image, pull it from your own registry, or
build it (section 5), then choose it as the default image of the template (the template page
says so). Until then a node of such a template has no image: the studio says "The template ...
has no image: upload one or pull it from your registry, then choose it here" (with a link to
the Images page for an administrator), its Image field offers every image of the library, and
the lab cannot start. The vrnetlab kinds (N9Kv, C8000V, FortiGate, PAN-OS) name their data
interfaces `eth{n}` and need a large memory limit (N9Kv 12 GB): keep it above the memory of the
VM inside the container.

The **Ubuntu VM** template (kind `generic_vm`) is a Linux VM under KVM in which users run Docker
containers. It is in the Router category, so its nodes are always on the management network,
get an SSH Terminal (`clab` / `clab@123`) and the serial Console. The node container gets 2 vCPU
and 4 GB; the VM inside gets 2 GB and 1 vCPU unless the node environment sets `QEMU_MEMORY`
(MB) and `QEMU_SMP`: keep the memory limit above `QEMU_MEMORY`. The first boot takes about
2 minutes (cloud-init installs Docker), the next ones about 40 s. Tell your users its limits:

- Stop removes the node container and the VM disk with it: Docker, its images, containers and
  data are lost. Pause keeps them.
- Only the ports vrnetlab forwards reach the guest: TCP 22, 80, 443, 830, 6030, 8080, 9339,
  32767, 50051, 57400 and UDP 161. A container published on another port in the guest cannot
  be reached, neither by a port forward nor by the lab gateway.
- The guest needs Internet access at its first boot: Docker comes from the Ubuntu mirrors.

A template has:

- name, category, vendor, icon, and the containerlab **kind** (`nokia_srlinux`, `arista_ceos`,
  `juniper_crpd`, `cisco_xrd`, `cisco_n9kv`, `cisco_c8000v`, `ipinfusion_ocnos`, `mikrotik_ros`,
  `fortinet_fortigate`, `paloalto_panos`, `generic_vm`, `linux`...);
- default image and allowed images, from the library: type in the field to filter by reference,
  vendor or OS (Down / Up, Enter to pick; for allowed images Enter adds or removes, each chosen
  image is a chip with its remove button);
- interface naming pattern and maximum number of data interfaces (`e1-{n}`, 1 to 32 for SR Linux;
  `eth{n}` for Linux);
- default CPU and memory limits;
- default startup configuration (text or file, used when the node has no saved configuration;
  `{{ node_name }}` is replaced by the node name), environment variables, and a license file
  for the kinds that need one (stored encrypted, written in the lab folder at each start and
  passed as containerlab `license:`; a node can have its own; never exported);
- **containerlab type** (`type:`, `ixr-d2l` for an SR Linux chassis, `autonomous` for a C8000V),
  empty for the kind default; a node can override it;
- default port forwards (`22/tcp` for routers and firewalls, none for apps) and, for apps only,
  default volumes (name and mount path);
- **Configuration extraction**: on by default for router and firewall templates whose kind
  extracts (`nokia_srlinux`, `arista_ceos`, `cisco_xrd`, `juniper_crpd`, `fortinet_fortigate`,
  `paloalto_panos`, `cisco_n9kv`, `cisco_c8000v`, `mikrotik_ros`); you can turn it off. Forced off for the
  `linux` and `generic_vm` kinds and always off for apps: the switch is off
  and disabled, and saving keeps it off. With extraction off, a router or firewall still keeps
  saved configurations (upload, Import, Manage, Git) and boots with them; only apps have none;
- **default username and password**: rendered as containerlab `credentials:` and shown to users
  as the login (lab images ship with known logins); the password is stored encrypted. A node
  can override them. The **login hint** (free text) is shown only when no username is set.

Changes apply to nodes created after saving; existing nodes keep their settings. A template used
by a lab cannot be deleted, only **disabled**: it leaves the studio palette and the labs that use
it keep working.

Templates can be administered through the API and the MCP server too, with an administrator's
token: `POST /api/v1/templates` creates one with the fields of the page (a field left
out takes what the page fills for the kind and the category; `GET
/api/v1/template-defaults` lists those values), `GET`, `PATCH` and `DELETE
/api/v1/templates/<id>` read, change (a field left out keeps its value) and delete it,
and `PUT .../enabled` enables or disables it. The ids are those of `GET
/api/v1/templates`. The rows (`services`, `port_forwards`, `env`, `volumes`) are lists
of objects; the license file and the icon are `{"name": ..., "content": ...}` (text) or
`{"name": ..., "content_base64": ...}` (an image), 256 KB at most. The license is never
returned: a read says `has_license` and its file name. The MCP tools are `get_template`,
`get_template_defaults`, `add_template`, `set_template`, `set_template_enabled` and
`delete_template`.

### 6.1 Stacks

The **Stacks** section of the Templates page lists the stacks: several apps a user drops in a
lab in one go. **New stack** opens a form with three panels:

- **Identity**: name, vendor (who makes the tool: Arolo for the shipped stacks, Generic by
  default), logo, instance name (`collector` gives `collector1`, `collector2`...) and a description.
- **Tool**: the default login and password, shown to users with write access like a node login
  (anyone who can write in NetStudio can read them), and the secrets, separated by commas.
- **Members**: one card per container. The card has the name, the template, the icon on the map
  (server, database or PC), the image (a list of the library: no free text, with an **Add an image** link to the Images page), CPU and memory, "Starts after", the environment variables,
  volumes, port forwards (a port, a tcp or udp list and a description) and files (a line each, with **+** and **×**), and under "More" the
  entrypoint, cmd, exec commands, the management network switch and an Advanced block (YAML:
  healthcheck, sysctls and the other node Advanced settings). The **web member** radio marks the
  member whose port forward is the tool address. **Add a member** adds a card.

The page keeps the same definition as YAML, read only (**Show the YAML**): copy it or compare it.
For example, the Collector stack reads:

```yaml
web: collector                       # its port forward is the tool address
login: {username: admin, password: "..."}   # shown to users with write access
secrets: [db_password]               # generated per instance, never shown
members:
  collector:
    template: linux
    image: registry.arolo-solutions.com/prelude/prelude-collector:v1.3.0-rc.1
    env: {COLLECTOR_DB_HOST: "${node:db}", COLLECTOR_DB_PASSWORD: "${secret:db_password}"}
    volumes: {data: /app/storage}
    forwards: ["4030/tcp HTTPS"]
    wait_for: [db]                   # db needs a healthcheck
  db:
    template: linux
    image: postgres:18-alpine
    env: {POSTGRES_PASSWORD: "${secret:db_password}"}
    advanced:
      healthcheck: {test: ["CMD-SHELL", "pg_isready"], interval: 5, retries: 10}
```

Save checks the form: placeholders other than `${node:<member>}`,
`${secret:<name>}`, `${instance}`, `${lab}`, Advanced keys outside the node allow-list (no
`binds`, `privileged`...), a `wait_for` on a member without healthcheck, a template that is not
an app: each problem shows in the callout at the top of the page, with its member and setting. An image not in the library is only a warning:
the start of a lab pulls it when a declared registry has it (section 6). NetStudio ships
Prelude Collector, Maestro (v0.1.0 drives IOS-XR only; set `dev-latest` for the other NOS),
Topology Engine, NetBox and Infrahub; edit their images and default logins as needed, an upgrade never
overwrites them. A stack used by a lab cannot be deleted, only
disabled: it leaves the palette, its instances keep working. Changes apply to instances dropped
afterwards only: an instance keeps the definition it was dropped with (members, web member,
secrets), so renaming, adding or removing a member never locks a lab. The instance name has at
most 27 characters. The logo shows in the studio palette, the instance panel and the Nodes
tab, and the map draws it for the collapsed instance. Once expanded, each member has the icon of
its card. A template that a stack has a member on cannot be deleted either, only disabled: the
Templates page says which stacks use it.
The shipped stacks set the storage folder, the time zone (Europe/Paris), all log modules to
stdout and a healthcheck on each tool (a TCP connect to its port).

**Provisioning** panel of a stack: the API address of the tool (`https://${ip:collector}:4030`,
`${ip:<member>}` is the management address of a member), the `Authorization` header sent with
every call (`Bearer ${capture:token}`), a switch for a self-signed certificate, then the **steps**:
a collapsed line per step (a coloured verb, the path or the command, the values it keeps, small tags for the options), **Collapse all** and **Expand all**, and the order by dragging ⋮⋮. A card has a label, **Skip if kept** (skip
the step when that value is already kept) and, for `exec` and `http`, **Keep a value**
(`stdout` of a command, or a path like `$.id` or `$.items[?name=pe1].id` of the answer, optionally
secret). Make a step safe to run again: ask for the status the tool answers when the object is
already there (**Accepted statuses**, `409`), or look the object up after creating it.
**Reading another instance**: `${peer:maestro1:<kept value>}` is a value the provisioning of the instance
`maestro1` of the same lab kept; `${generated:<name>}` is a random value made once per instance.
An instance that reads another is provisioned after it, and the panel says so. In a member environment
the value is empty on the first start (the tool is not provisioned yet): the provisioning steps of the
application read it as soon as it exists, and a redeploy gives it to the environment.
**Settings of an instance** declares the values a user chooses per instance, one row each: name,
default and label (`bgp_as`, `65000`, AS number of the BGP peers; **+ Add a setting** adds a row, ×
removes one, an empty row declares nothing); a step reads one as
`${setting:bgp_as}`, and so can the API address and header. A stack has no pack of its own: the
packs are chosen per lab, and each instance receives the section of its stack.

### 6.2 Packs

**Packs** in the Infrastructure menu: files (models, transforms, MIBs, an archive, up to 10 MB
each) and steps in the same format. Upload a file under its name or a path (`mibs/X.my`); an
existing name is replaced. A step reads a file with `${file:name}` (the text) or
`${filejson:name}` (as a JSON string), or sends it with `file`. A pack a lab applies cannot be
deleted. The **Packs** page is one table grouped by source: a row opens on its detail (description,
steps by stack, labs, versions read); search by name, description or folder, and filter the Sections
and Used by columns. A pack page has four tabs: Overview (choose the version shown, read another
one), Steps and Files (a filter per column), Versions (the labs that apply each).

A pack read from Git is **one demo**: its `pack.json` has one section of steps per stack it
sets up, and the files under `files/` are shared by the sections. An instance runs
only the section of its stack; a stack with no section gets no step from the pack.

    {
      "name": "Atlantic L3VPN",
      "description": "Collector and Maestro of the L3VPN demo",
      "stacks": {
        "prelude-collector": {"steps": [...]},
        "prelude-maestro": {"steps": [...]}
      }
    }

The old layout (`"stacks": ["prelude-collector"]` and one `"steps"`) is still read: the same steps
for each stack it lists. A section for a stack NetStudio does not have refuses the version,
with the reason.

### 6.2.1 Packs and Git

Packs have their own Git repositories (sources, on the **Packs** page); the Git of a lab holds no
pack. A lab pins each of its packs to a version in its **Packs** tab; the Export of the lab writes
them under `packs/<name>/`.

A new database lists one source, **NetStudio packs**: the public repository
`https://github.com/Arolo-Solutions/netstudio-packs.git`, branch `main`, no credential. Its
packs appear after **Refresh** on its page (NetStudio needs to reach github.com). The repository
describes the layout of a pack folder in its README.

Sources are added and changed through the API and the MCP server too, with the fields of their
dialog: `POST /api/v1/pack-sources`, `GET` and `PATCH .../pack-sources/<id>` (a field
left out keeps its value), the tools `add_pack_source`, `set_pack_source`, `get_pack_source`
and `list_pack_sources`. As in the dialog, a new SSH source answers with the public key to add
as a read-only deploy key (read it then with `POST .../refresh`), another source is read at
once. An HTTPS token is never returned (`has_token` says one is stored) and must be sent again
when the URL changes. Changing the URL or the branch removes the packs whose folder is gone,
unless a lab applies them.

### 6.2.2 The steps editor

Every step is a **collapsed line**: a drag handle, its number, a verb (POST green, GET blue, PUT amber, EXEC black, WAIT grey, FOR EACH teal), the path or the command, the values it keeps on the right (a violet tag for a secret), small grey tags for the options (failure allowed, skip if kept, a file). Click to open it. A sequence written as JSON before this editor shows as it is.

- **An API request** has the method and the path (`{base}` is the address of the tool) and tabs: **Body** (a text, or **a file of a pack** picked in two lists, pack then file, the content type deduced from the file), **Authentication** (the sequence header, none, another value, basic), **Accepted status** (`422` for "already there"), **Keep** and **Options** (a label, skip if a value is already kept).
- **A command** is written in a terminal block with the container as the prompt, on several lines with `\` at the end of a line. NetStudio cuts it into arguments (`shlex`); **no shell runs**: a `$`, a `;` or a `|` is a plain character. Secrets show as dots in the preview.
- **Keep a value** is a sentence: *in a field of the answer / in a list, the item whose field equals … / item number …, then keep its field … as … (secret or not)*. It makes the JSON path (shown read only); **Advanced path** is there for what the sentence cannot say, and an optional **example response** fills the menus with the real names. A command keeps its output.
- The files of a pack with no step are listed under the lists with **+ Create the step**.
- In the stack form, the **Packs** block has a check box per pack, a summary (*N files · M steps*) and the order by dragging.

## 7. Activity

Administration > **Activity** lists every operation of every lab, host and image: start, pause,
resume, stop, configuration extraction, port forward changes, topology saves, volume clears and
removals, image transfers, Git commit, push and pull, with the user, the date, the result and the
full log.

## 8. Troubleshooting

| Symptom | Where to look |
|---|---|
| The install script stops with an error | It says which prerequisite failed (root, systemd, Docker socket, architecture, download, checksum). |
| Host stays `pending` | The daemon cannot reach `NETSTUDIO_PUBLIC_URL`, or the token expired: `journalctl -u netstudio-daemon`, then a new token. |
| Host `offline` | Daemon stopped or no outbound HTTPS. `systemctl status netstudio-daemon`. A revoked or uninstalled daemon stays stopped: reinstall it (section 4.9). |
| Host `error` | Docker missing or broken, or daemon below the minimum version (Daemon tab). |
| A start fails on the isolation check | Docker runs with `iptables: false` or the `nftables` backend, or another containerlab lab added rules on the host (section 4.1). |
| A start fails with "The host cannot unpack this image" | The host is an unprivileged container (LXC): use a VM as lab host (section 4.1). Not advised: a privileged LXC, or the containerd image store turned off in `/etc/docker/daemon.json` (`{"features": {"containerd-snapshotter": false}}`, then load the images again). |
| A start fails on a host port | A process or container outside the lab holds a port of the range; the log names it. |
| An image transfer fails | Not enough free disk on the host; the log gives the sizes. |
| The install command fails with `curl: (60) SSL certificate problem` | The host does not trust the authority that signed the NetStudio certificate: section 2.3. |
| The daemon log shows `x509: certificate signed by unknown authority` | Same cause, after the install (the root was not trusted, or Caddy made a new one): section 2.3, "If the Caddy data volume is lost". |
| Sign-in comes back to the sign-in page, or answers 403 (CSRF) | NetStudio is reached over plain HTTP: it needs HTTPS (section 2.1). |
| `web` stays `unhealthy`, `celery` never starts | `docker compose logs web`: a required variable is missing (`SECRET_KEY`, `FIELD_ENCRYPTION_KEY`, `DB_PASSWORD`, `NETSTUDIO_PUBLIC_URL`), or the database is not reachable. |
| A lab start fails: "... is not in the library and was not found in ..." | The image of a node is on no declared registry: upload it or declare its registry (section 5), or pick another image (section 6). |
