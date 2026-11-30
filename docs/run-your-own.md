# Run your own

You need a machine with Docker, and a public https address that points to it (a reverse proxy with a certificate). The Odoo servers people connect must be reachable by public https too.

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

Which kinds of records it opens is set in the container's environment (`environment:` in `compose.yaml`):

| Variable | What it opens |
|---|---|
| `ODOO_ALLOWED_MODELS` | What can be read: a comma list of models, or `*`. Default: contacts, leads, projects, tasks, products, sales, purchases, invoices and stock moves |
| `ODOO_MUTABLE_MODELS` | What can be changed. Default: contacts, leads, projects, tasks, products, sales and purchases |
| `ODOO_PDF_ATTACHMENTS_ENABLED` | `true`: PDF files can be attached to a record. Default: no |
| `ODOO_MAX_LIMIT` | The most rows one search returns. Default 100, at most 500 |

Users, access rights, passwords, mail and system models stay closed even with `*`.

## 2. Start

```sh
docker compose up -d --build
```

It listens on `127.0.0.1:8110` only, keeps its data in a named volume, and runs read-only, without extra rights. Put your reverse proxy with https in front of it. The connector trusts `X-Forwarded-For` and `X-Forwarded-Proto` only from the proxy you name with `--forwarded-allow-ips`: name that one exactly.

Check that it answers: `curl https://odoo.example.org/healthz`

## 3. Connect

Add `https://odoo.example.org/mcp` in your assistant: [assistants.md](assistants.md). Then the page asks for the address of Odoo and for a key made there (your picture › My Preferences › Security › Add API Key).

Two Odoo servers in one assistant: add one address per server, with the server in it, for example `https://odoo.example.org/erp.example.com/mcp`.

## Good to know

- On Odoo Online the API works only on the Custom plan.
- A key can have an end date in Odoo. In its last seven days the assistant tells the person.
- A connection nobody uses for 30 days can no longer be opened, and is deleted.
- What it keeps: the key, encrypted; the person's name and address, to show who is signed in; and, for a change made with an idempotency key (so a repeat does not write twice), the key, a hash of the arguments and the answer.
