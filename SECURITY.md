# Security policy

## Supported versions

Security fixes go into the newest release only. Before the first release, they go into the `main` branch.

## Scope

In scope: code in this repository. For example, access to another customer's or store's data, signature or login bypass, exposure of secrets, script or style injection, and unsafe defaults in the guided installation.

Out of scope: problems in Shopify, carrier services, email providers or your hosting; installations changed or configured against the documentation; the temporary demo, which has no login on purpose.

Only test installations that you own, with fictional data.

## Report a vulnerability

Do **not** open a public issue.

Use the [Report a vulnerability](https://github.com/BernKing/ownmile/security/advisories/new) form on GitHub. If the form is unavailable, use the security contact listed below. Keep all details private.

Security contact: <bernardoalmeida2004@gmail.com>.

Include the version or commit, the installation type, steps to reproduce and the effect. Remove tokens, passwords and customer data.

## What to expect

A maintainer reads the report, may ask questions, and tells you if it is accepted. Accepted problems are fixed in a new release and described in the changelog. There is no guaranteed response time and no bounty. Please wait for a fix before you publish details.

## Safeguards in the code

- **Standalone customer pages.** The tracker renders without JavaScript. The standalone response sets `Content-Security-Policy: default-src 'none'; img-src data: https://cdn.shopify.com; font-src data:; style-src 'unsafe-inline'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'`.
- **Signed Shopify app proxy requests** are checked with HMAC-SHA256 in constant time, a 90-second window and shop separation (`ownmile/storefront/proxy_auth.py`).
- **Storefront privacy.** Shopify renders Liquid inside the shop theme. Its scripts, policies, logs and other apps may see the page. Verify the [proxy configuration](https://shopify.dev/docs/apps/build/online-store/app-proxies/authenticate-app-proxies) and test your product data and links. Keep cache and analytics off personalized pages.
- **Separate WSGI apps** for the public page and the staff dashboard. The guided installation serves both on one listener; only the readiness check and signed Shopify proxy routes work without the admin login.
- **Staff login** uses HTTP Basic with a password of at least 32 characters. Use it only over HTTPS or loopback.
- **Outbound alert webhooks** require HTTPS and reject private, loopback, link-local and multicast addresses (`ownmile/operations/alerts.py`).
- **Settings forms** check a CSRF token. Staff share one login. Put administrative routes behind a VPN or access gateway, protect all routes with TLS and impose login throttling at the edge.
- **Lookups** use fixed one-minute counters. Standalone requests share a store and address budget of 15, with IPv6 grouped by /64. Shopify proxy budgets default to 600 attempts and 60 misses per store and verified customer. [Guests share a budget](docs/deployment.md#lookup-limits) unless a private gateway verifies their addresses. A guest can block other guests until the minute changes. Pending requests reserve a miss until a match is found. Apply separate edge controls for estimates, account requests, webhooks, the API and admin paths.
- **Outbound status and email webhooks** can reach private endpoints configured by the operator. Restrict configuration access to trusted staff. Use a network egress allowlist for all workers, including alerts. Never use a customer-supplied destination.
- **Webhooks** require signatures. The [Shopify receiver](https://shopify.dev/docs/apps/build/webhooks/verify-deliveries) checks the raw JSON body, delivery ID, shop and topic. Reuse one secret only for stores in the same trust boundary. Keep optional receivers private unless the exact ingress route is needed. Restrict size and concurrency at the gateway.
- **Tracking links** can be shared. Native configurations permit tracking-number access unless explicitly disabled. Guided setup disables it. With it enabled, anyone holding the number can see milestones and, if enabled, submit the first delivery rating. Enabling catalog access can additionally reveal items and recommendations. Use order and checkout email lookup when this is inappropriate.
- **Storage** is local and unencrypted by the application. SQLite, WAL files, exports, logs and backups can contain order references, tracking numbers, events, product data, optional customer IDs, deterministic email hashes and parcel ratings. Treat hashes as personal data. Feedback forms can include the submitted email. Limit retention and test [erasure and recovery](docs/deployment.md#retention-and-customer-data-requests).

The guided installation stores app credentials in owner-only files on the data volume. Protect and encrypt that storage, limit access to logs and backups, and rotate exposed keys. See [installation](docs/install.md) and [recovery](docs/updates.md).
