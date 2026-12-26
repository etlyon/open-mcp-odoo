# Security review

Version **0.2.4** tells an address that does not exist apart from a failed lookup. A name service that is silent, slow, busy or broken no longer makes the page blame the address: it asks the person to try again. Only the name service's own word, no such name or no address for it, says the address is wrong. A system error during the lookup shows that same page instead of a server error. Tests ask through the real first page with a made-up name service.

Version 0.2.3 lets the operator open the account or server list for an exact assistant callback. Tests exercise the configured callback, a different callback on the same host, and access after removing the opt-in.

The findings and automated results below cover the earlier `v0.2.2` release.

## Result

One independent source review checked the sign-in fix in 0.2.0. Its complete findings list is kept separately; findings outside this release are planned for 0.2.x. The earlier independent reviews were on the code before it.

Automated checks on this version:

- Tests: **79 run; 75 passed; 4 skipped**. The skipped tests need a real account.
- `pip-audit` on the exact, hash-locked libraries: **no known vulnerabilities**.
- Semgrep, the free Python and secrets rules: **0 findings**.
- gitleaks on the complete history: **0 leaks**.
- Every library, and the tool that packs the code, is locked by hash; the container installs them with `--require-hashes --no-deps`, its base images are taken by digest, and it runs as uid 10001.

## What was looked at

- The sign-in (OAuth 2.1), the assistants' identities and redirect addresses; Odoo keys are never passed on to an assistant.
- A person can connect only a public https Odoo server that passes the address checks and the operator's list, if there is one.
- Read and write rights, the per-account policy, sizes, timeouts and rate limits are enforced by the connector, not by instructions to the assistant.
- Keys are encrypted at rest with a key that only the live sign-in opens. Logs and error pages contain no key.
- PDF checks and other hostile data are limited in size and time.
- Models, fields, contexts, order and record access are constrained; the connector is not an unrestricted Odoo console.

## What remains with whoever runs it

End https at a maintained reverse proxy; expose only the public https address; keep the container and the host up to date; protect and back up the data volume; set `allowed_servers` when the service is for a fixed set of Odoo servers; read the changes before you update. No particular proxy, firewall, host or assistant subscription was reviewed.

Report a suspected problem privately, as [SECURITY.md](SECURITY.md) says.
