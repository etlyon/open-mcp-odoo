# Run your own

The short way is in the [README](../README.md). This page is the reference. The Odoo servers people connect must be reachable by public https too.

## 1. Settings

Copy `config.example.toml` to `connector.toml` and set your own values. Nothing in this file is secret.

| Setting | What it is |
|---|---|
| `public_url` | Your public https address, for example `https://odoo.example.org` (no path) |
| `source_url` | Where people find the source of the code you run. If you changed it, your own copy (AGPL, section 13) |
| `state_dir` | Where the connector keeps its database. Leave `/data` |
| `allowed_servers` | The only Odoo servers people may connect (exact). Empty: any public Odoo |
| `other_assistants` | `false`: only the assistants the connector knows. `true`: any other one, after the person's explicit Allow |
| `denied_hosts` | Hosts the connector must never call |

Which kinds of records it opens is set in the container's environment, in a file `compose.override.yaml` of your own (do not change `compose.yaml`: updates replace it):

```yaml
services:
  connector:
    environment:
      ODOO_PDF_ATTACHMENTS_ENABLED: "true"
```

| Variable | What it opens |
|---|---|
| `ODOO_ALLOWED_MODELS` | What can be read: a comma list of models, or `*`. Default: contacts, leads, projects, tasks, products, sales, purchases, invoices and stock moves |
| `ODOO_MUTABLE_MODELS` | What can be changed. Default: contacts, leads, projects, tasks, products, sales and purchases |
| `ODOO_PDF_ATTACHMENTS_ENABLED` | `true`: PDF files can be attached to a record. Default: no |
| `ODOO_MAX_LIMIT` | The most rows one search returns. Default 100, at most 500 |

Users, access rights, passwords, mail and system models stay closed even with `*`.

## 2. Start

`./update.sh` takes the latest stable release, starts it and checks it. The connector listens on `127.0.0.1:8110` only, keeps its data in a named volume, and runs read-only, without extra rights.

### https with the Caddy that comes with it

Write `.env` with `DOMAIN=odoo.example.org` and `COMPOSE_PROFILES=caddy`. It opens port 443, and gets and renews its certificate by itself.

### Your own Caddy

One site in `/etc/caddy/Caddyfile`, then `systemctl reload caddy`:

```
odoo.example.org {
    reverse_proxy 127.0.0.1:8110
}
```

### Your own Nginx

One site, then `nginx -t`, `systemctl reload nginx` and `certbot --nginx --redirect -d odoo.example.org`, which adds the certificate and renews it (certbot's check needs port 80 as well):

```nginx
server {
    listen 80;
    listen [::]:80;
    server_name odoo.example.org;
    client_max_body_size 16m;

    location / {
        proxy_pass http://127.0.0.1:8110;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-For $remote_addr;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_read_timeout 330s;
    }
}
```

Either way the proxy runs on the same machine. `compose.yaml` gives the connector a network of its own (`172.31.110.0/24`) and makes it trust forwarded addresses only from the proxy, so that it counts each visitor separately. If that network is taken, put another one in `.env`: `SUBNET=172.31.200`.

### From source

```sh
docker compose -f compose.yaml -f compose.build.yaml up -d --build
```

without an `IMAGE` line in `.env`. The weekly check does not apply then: you update by pulling the source and building again.

## 3. Connect

Add `https://odoo.example.org/mcp` in your assistant: [assistants.md](assistants.md). Then the page asks for the address of Odoo and for a key made there (your picture › My Preferences › Security › Add API Key).

Two Odoo servers in one assistant: add one address per server, with the server in it, for example `https://odoo.example.org/erp.example.com/mcp`.

## 4. Updates

`./update.sh` by hand, or every week with `./update.sh --weekly` (a systemd timer, `open-mcp-odoo-update.timer`; `--no-weekly` takes it away). Each time:

1. It asks for the latest stable release of the place you cloned from. Pre-releases and older versions are never taken.
2. It checks the release's signature with the key in `release-key`, and takes exactly the files and the image the signature names. Without a right signature nothing is changed.
3. It stops the connector, copies its data aside, starts the new version and checks it: `/healthz` answers, and `/mcp` without a sign-in is refused.
4. If the check fails, the files, the image and the data of the version before come back, and that release is not tried again.

An update that was cut off half way is put right by the next run. Files of this folder that you changed by hand stop an update before it begins: your own settings belong in `.env`, `connector.toml` and `compose.override.yaml`.

What happened is in `update.log`. If there is a program `./notify`, it is called with a failure as its argument: put there what tells you (a mail, a chat message).

An update runs the code its publisher signed: if you want to read it first, leave the weekly check off. What the signature protects and what it does not: [SECURITY.md](../SECURITY.md).

To check a release yourself, download its `release.txt` and `release.txt.sig` and run:

```sh
ssh-keygen -Y verify -f release-key -I release -n open-mcp-release -s release.txt.sig < release.txt
```

## Good to know

- On Odoo Online the API works only on the Custom plan.
- A key can have an end date in Odoo. In its last seven days the assistant tells the person.
- A connection nobody uses for 30 days can no longer be opened, and is deleted.
- What it keeps: the key, encrypted; the person's name and address, to show who is signed in; and, for a change made with an idempotency key (so a repeat does not write twice), the key, a hash of the arguments and the answer.
