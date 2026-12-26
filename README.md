This code was written with the help of generative AI tools and reviewed by ETLYON. It is intended for professional use; test it in your environment before production. Provided as is, without warranty.

# open-mcp-odoo

Your AI assistant searches, reads and updates your Odoo, as you, with your own Odoo rights: contacts, leads, projects and tasks, products, sales and purchases. It works with Claude, ChatGPT, Le Chat, eBot and other assistants that can add a connector by its address. Odoo 19 or newer.

**Good to know first**

- **It does not write to your customers.** Notes stay internal, and activities go only to you.
- **It asks you first.** Archiving, deleting and confirming or cancelling an order always wait for your yes.
- **Invoices, payments and stock moves cannot be changed directly** unless whoever runs the connector opens them. Confirming or cancelling an order can create or change deliveries, draft invoices, receipts and stock moves; the connector shows those effects and waits for your yes. Invoices and stock moves can be read.
- **Never more than your own rights.** Odoo decides what you may see and change. You connect with a key you make in Odoo and can delete there at any time.

## What your assistant can do

| | Yes | Asks you first | Never |
|---|---|---|---|
| Records | search, read, count and total; create and update; add an internal note, an activity for yourself or a text attachment | archive, delete | read or change users, passwords, access rights or system settings |
| Orders and leads | see their state | confirm or cancel an order, mark a lead won | e-mail the customer |

## Install it

You need a server on the internet with port 443 open, and a domain name that points to it. The Odoo you connect must be reachable by https from the internet.

Set `allow_unlisted_targets = true` on a `[[assistant]]` entry with its exact HTTPS `redirect_uris` to exempt those callbacks from the destination-server allowlist.

### With your AI agent

Give this text to the coding agent on your server (Claude Code, Codex or any other). It installs the latest stable release, with https, and keeps it up to date.

```text
Install the open-mcp-odoo connector on this server and keep it up to date.

Ask me only this:
1. Which domain name points to this server? (for example odoo.example.org)
2. Which Odoo servers may people connect? If I do not say, any.

Then do this, as root, and stop and tell me if a step fails:
- Check that Docker with its Compose plugin, git, curl and ssh-keygen are
  here. Install what is missing, from the system's packages or Docker's own
  instructions.
- Clone https://github.com/etlyon/open-mcp-odoo into /opt/open-mcp-odoo and
  work in that folder.
- Copy config.example.toml to connector.toml, readable by everyone. Set
  public_url to https://<my domain>. If I gave
  servers, put their names in allowed_servers.
- If nothing listens on port 443, write a file .env with these two lines:
  DOMAIN=<my domain>
  COMPOSE_PROFILES=caddy
  If Nginx or Caddy already listens there, add one site for my domain to it,
  as docs/run-your-own.md shows, and leave its other sites as they are.
- Run ./update.sh. It takes the latest stable release, starts it and checks it.
- Run ./update.sh --weekly. Every week it looks for a newer stable release,
  installs it and checks it; if the check fails, the version before comes back.
- Check that https://<my domain>/healthz answers
  {"status":"ok","app":"odoo"} and that a POST to https://<my domain>/mcp
  without a sign-in answers 401.
- Tell me the address to add in my assistant, https://<my domain>/mcp, and
  everything you changed outside that folder.

Do not:
- ask for, show or store a password, token or key. None is needed here: each
  person signs in later, in their own browser.
- open any port other than 443.
- change anything outside that folder, except Docker and the tools above if
  they were missing, the one site, and the weekly check.
```

### By hand

```sh
sudo git clone https://github.com/etlyon/open-mcp-odoo /opt/open-mcp-odoo
cd /opt/open-mcp-odoo
sudo cp config.example.toml connector.toml
sudoedit connector.toml                    # set public_url, for example "https://odoo.example.org"
printf 'DOMAIN=odoo.example.org\nCOMPOSE_PROFILES=caddy\n' | sudo tee .env >/dev/null
sudo ./update.sh                          # the latest stable release, started and checked
sudo ./update.sh --weekly                 # a weekly check for a newer one
curl https://odoo.example.org/healthz
```

The last line answers `{"status":"ok","app":"odoo"}`. Every setting, your own Nginx or Caddy, building from source and how updates work: [docs/run-your-own.md](docs/run-your-own.md).

### With APT

Debian and Ubuntu can install it from this repository. One command adds the repository. A later system update brings a newer release.

```sh
curl -fsSL https://etlyon.github.io/open-mcp-odoo/open-connectors.asc | sudo tee /usr/share/keyrings/open-connectors.asc >/dev/null && printf '%s\n' 'deb [signed-by=/usr/share/keyrings/open-connectors.asc] https://etlyon.github.io/open-mcp-odoo stable main' | sudo tee /etc/apt/sources.list.d/open-mcp-odoo.list >/dev/null
sudo apt-get update
sudo apt-get install open-mcp-odoo
```

## Use it

1. In your assistant, add a connector with this address: `https://odoo.example.org/mcp` (your own name). Where to click in Claude, ChatGPT and Le Chat: [docs/assistants.md](docs/assistants.md).
2. A page opens. Type the address you open Odoo with, for example `erp.example.com`.
3. Click **Open Odoo**: your picture › **My Preferences** › **Security** › **Add API Key**. Copy the key, paste it on the page and click **Connect**. Then ask your assistant, for example, "Which orders are waiting to be confirmed?"

To stop: remove the connector in your assistant, then delete the key in Odoo.

## Rather not run it yourself?

ETLYON can set it up for you: write to contact@etlyon.com.

## Security

- Your key is stored encrypted; only your assistant's live sign-in can open it. A copy of the disk or of a backup opens nothing. No chat content is kept.
- Only public https Odoo servers can be connected, never a machine of a private network, and each person reaches only the server they connected.
- Each release is signed, and an update takes only a release signed with this key: `ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIBlpK+k6DYFEwD2PgGZlohvGNNxM9wvs88nk+Me1ANJN`.
- Version **0.2.4** tells an address that does not exist apart from a name service that is silent for a moment. Version 0.2.3 added an optional account or server policy for an exact assistant callback. [SECURITY_REVIEW.md](SECURITY_REVIEW.md) records the review scope.

## Licence

AGPL-3.0-or-later ([LICENSE](LICENSE)). Libraries: [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md). Not affiliated with Odoo S.A.

The other ETLYON connectors: [open-mcp-ksuite](https://github.com/etlyon/open-mcp-ksuite), [open-mcp-nextcloud](https://github.com/etlyon/open-mcp-nextcloud).
