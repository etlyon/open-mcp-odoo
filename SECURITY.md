# Security

## Reporting a problem

Please report security problems **privately** to **contact@etlyon.com**, not in a public issue. We answer within a few working days and credit reporters who wish it.

## How it protects you

- **Only the person's own server, only over https.** The address a person types is checked before anything is sent: https on port 443, a public host name (no IP address, no user name or password in it, no query). Every address behind that name must be public: no private, loopback, link-local, carrier-grade NAT, multicast or metadata range, in IPv4 or IPv6. The connection goes to the checked address with the real host name for TLS, so DNS cannot change in between. No redirects are followed and no proxy settings are read from the environment. The operator can list the only servers allowed, and hosts that must never be called.
- **No master key.** Each connection's key is encrypted with its own random key, stored only wrapped by that connection's live sign-in (kept only as hashes) or, while you sign in, by a key in your browser's cookie. A copy of the database, the disk or a backup opens nothing. Thirty days without use, and the key can no longer be opened; it is then deleted.
- **Sign-in.** OAuth 2.1 with PKCE (S256), exact redirect addresses, each sign-in bound to one connector address, `iss` on every authorization response, one-time codes, rotating refresh tokens with reuse detection, revocation = disconnect. An assistant the connector does not know shows its return address and must be explicitly allowed; the operator can refuse such assistants entirely.
- **Pages.** No script; strict Content-Security-Policy; no framing; a CSRF token, a browser-bound cookie and a same-site check on every form.
- **Never more than the person's rights.** Every call uses the person's own key, so Odoo's access rules decide. Beyond them, users, access rights, passwords, mail and system models are closed, and so are the fields that send or sign something; search fields, order and context are checked.
- **Your yes.** Archiving, deleting and confirming or cancelling an order run only after your own answer in the assistant's confirmation form. An assistant that cannot ask you cannot run them.
- **It does not write to your customers.** No tool sends mail; records are saved without new followers or notifications.
- **Files travel only as bytes.** No tool reads a file from the connector's machine (a test scans the source to keep it so). PDF files are checked in a short-lived process with limits on size, memory and time.

## What to know before you run it

- **Updates run code.** `./update.sh` takes the image the release names by its digest, so a tag that moves changes nothing. A release is not signed: whoever can publish one can change what runs on your server. If you want to read it first, leave the weekly check off.
- Records and attachments are untrusted data, not instructions. A model that read hostile text can still ask for an ordinary change that can be undone; scopes and the per-account policy narrow what it may change.
- Rate limits are counted in one process. A second worker does not share them.
- A hostile document can cost its full time and memory limit once per call.
- Deleting the connection does not delete the key. Delete it in Odoo (your picture › My Preferences › Security).
- A connector reachable from the internet is a way to reach the servers people type. Keep the outgoing firewall of its machine tight, and list your own inside services with public names in `denied_hosts`.
- Someone who adds a look-alike connector address and pastes a key there gives that key away. The window always shows the server and the assistant asking.
