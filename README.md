# NetStudio

NetStudio is a web lab manager for [containerlab](https://containerlab.dev). Teams draw network
topologies in the browser, start them on a shared lab host, open a terminal on any node, save and
restore the node configurations, and keep them in Git.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/img/lab-map-dark.png">
  <img alt="Map of a running EVPN-VXLAN lab: two spines, two leaves, a firewall and three hosts" src="docs/img/lab-map-light.png">
</picture>

| Studio | Labs |
| --- | --- |
| ![Studio: node palette, topology and lab panel](docs/img/studio.png) | ![Lab list with state, host, owner and tags](docs/img/labs.png) |

- **Studio**: draw a lab from templates (Nokia SR Linux, Arista cEOS, Cisco, Juniper, FortiGate
  and other vendor images), link the nodes, validate, start, stop, pause.
- **Lab host**: a Linux server with Docker that runs the NetStudio daemon (one Go binary,
  containerlab built in). The daemon polls NetStudio over HTTPS: NetStudio never connects to a
  host. NetStudio Core, this repository, manages one lab host with any number of labs; several
  hosts need NetStudio Enterprise, sold by Arolo Solutions.
- **Image library**: images pulled from registries, uploaded, or built from vrnetlab recipes, then
  sent by NetStudio to the hosts. Hosts hold no registry credentials.
- **Access**: web terminals, port forwards, packet captures, a lab gateway with stable addresses
  for the web apps of the labs.
- **Configurations**: extract, upload, diff, commit to a Git repository.
- **Teams and sharing**: roles, teams, lab shares, OIDC sign-in.
- **Automation**: a REST API and an MCP server, with API tokens.

## Quick start on one machine

To try NetStudio, the server and one lab host can be the same Linux machine: a virtual machine or
a physical server (not a container) with Docker 28 or later and the Compose plugin. `/dev/kvm` is
needed only for VM-based images. Keep 20 GB of disk free: the first lab below takes about 10 GB,
most of it the SR Linux image. The steps use the IP address of the machine, here `192.168.10.5`,
and the internal certificate authority of Caddy.

1. Get the files and fill in the environment:

   ```sh
   git clone https://github.com/Arolo-Solutions/netstudio.git
   cd netstudio
   cp deploy/netstudio.env.example .env
   ```

   In `.env`, set:

   - `NETSTUDIO_SITE_ADDRESS=192.168.10.5`
   - `NETSTUDIO_PUBLIC_URL=https://192.168.10.5` (never `127.0.0.1` or `localhost`: the lab
     hosts must reach it)
   - `NETSTUDIO_DAEMON_CA_CERT=/etc/ssl/netstudio-ca.crt`
   - `SECRET_KEY`, `FIELD_ENCRYPTION_KEY` and `DB_PASSWORD`; the comments in the file give the
     commands that generate them.

2. Start the stack and create the first administrator:

   ```sh
   docker compose up -d --wait
   docker compose exec web python manage.py createsuperuser
   ```

3. Put the root certificate of Caddy where the daemon install command expects it:

   ```sh
   docker compose cp caddy:/data/caddy/pki/authorities/local/root.crt ./netstudio-ca.crt
   sudo install -m 0644 netstudio-ca.crt /etc/ssl/netstudio-ca.crt
   ```

4. Open `https://192.168.10.5`, accept the certificate warning, and sign in. In
   **Infrastructure > Hosts**, add the host: address `192.168.10.5`, port range `20000-29999`,
   management subnet pool `10.200.0.0/16` (outside the networks Docker gives its own containers).
   Run the install command the page shows on the same machine. The host turns `online`.

5. Create a lab, drop two Nokia SR Linux nodes in the studio, link them, save and start. The
   first start pulls the SR Linux image into the library.

A public DNS name gets a Let's Encrypt certificate instead, with no step 3. The full procedure,
backups, upgrades and the lab gateway are in the administrator guide.

## Documentation

- [Administrator guide](guides/admin-guide.md): install, lab hosts, image library, templates,
  users and teams, troubleshooting.
- [User guide](guides/user-guide.md): labs, studio, access to the nodes, configurations, API.
  The MCP server serves it too.

## Layout

| Path | What |
|---|---|
| `apps/` | Django apps: accounts, api (REST and MCP), catalog (images, templates, packs), gateway, gitsync, hosts, labs, operations, terminals |
| `config/` | Django settings, URLs, Celery |
| `daemon/` | The Go daemon of the lab hosts, and its install script |
| `deploy/` | Production files: Caddyfile, gunicorn, entrypoint, environment example |
| `guides/` | Administrator and user guides |
| `static/` | Front-end files; third-party files are listed in `static/VENDORED.md` |
| `tests/` | Daemon API contract, JavaScript tests, browser scenarios |

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md). Security issues: see [SECURITY.md](SECURITY.md).

## License

NetStudio is licensed under the Apache License 2.0: see [LICENSE](LICENSE).
Copyright (c) 2026 Arolo Solutions. Third-party components and their licenses are listed in
[NOTICE](NOTICE).
