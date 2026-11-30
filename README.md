This code was written with the help of generative AI tools and reviewed by ETLYON. It is intended for professional use; test it in your environment before production. Provided as is, without warranty.

# open-mcp-odoo

Your AI assistant searches, reads and updates your Odoo, as you, with your own Odoo rights: contacts, leads, projects and tasks, products, sales and purchases. It works with Claude, ChatGPT, Le Chat, eBot and other assistants that can add a connector by its address. Odoo 19 or newer.

**Good to know first**

- **It does not write to your customers.** Notes stay internal, and activities go only to you.
- **It asks you first.** Archiving, deleting and confirming or cancelling an order always wait for your yes.
- **Invoices, payments and stock moves are not changed** unless whoever runs the connector opens them. Invoices and stock moves can be read.
- **Never more than your own rights.** Odoo decides what you may see and change. You connect with a key you make in Odoo and can delete there at any time.

## What your assistant can do

| | Yes | Asks you first | Never |
|---|---|---|---|
| Records | search, read, count and total; create and update; add an internal note, an activity for yourself or a text attachment | archive, delete | read or change users, passwords, access rights or system settings |
| Orders and leads | see their state | confirm or cancel an order, mark a lead won | e-mail the customer |

## Use ETLYON's hosted copy

**Today it accepts only the Odoo servers of organizations ETLYON has added.** If yours is not one of them, it refuses your address: run your own copy (below).

1. In your assistant, add a connector with this address: `https://odoo.apps.etlyon.ai/mcp`. Where to click in each assistant: [docs/assistants.md](docs/assistants.md).
2. A page opens. Type the address you open Odoo with, for example `erp.example.com`.
3. Click **Open Odoo**: your picture › **My Preferences** › **Security** › **Add API Key**. Copy the key, paste it on the page and click **Connect**.

To stop: remove the connector in your assistant, then delete the key in Odoo.

## Run your own

One Docker command behind your own https address: [docs/run-your-own.md](docs/run-your-own.md).

## Security

- Your key is stored encrypted; only your assistant's live sign-in can open it. A copy of the disk or of a backup opens nothing. No chat content is kept.
- Only public https Odoo servers can be connected, never a machine of a private network, and each person reaches only the server they connected.
- The code reviewed and the code published are the same version: **0.2.0**. What was checked: [SECURITY_REVIEW.md](SECURITY_REVIEW.md). How it protects you, and how to report a problem privately: [SECURITY.md](SECURITY.md).

## Licence

AGPL-3.0-or-later ([LICENSE](LICENSE)). Libraries: [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md). Not affiliated with Odoo S.A.
