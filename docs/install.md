# Set up one new store

You can try the gallery without a Shopify account. Open **demo/index.html** in the release ZIP, choose a theme and language, then select **Use this style**. Save your choices with **Download settings**. Keep the existing tracking page and customer emails in place throughout the test.

<p align="center">
  <img src="../.github/readme/mobile.png" width="300" alt="A fictional shipment with a vertical mobile timeline">
</p>

## Choose where it runs

| Option | Who it's for | What you need |
| --- | --- | --- |
| [Render](#render) | You prefer a hosting dashboard | A private copy of the code, a paid plan and persistent disk |
| [Docker Compose](#docker-compose) | You or your installer have a server | A fresh directory, Linux, Python 3.11–3.14, Docker and Compose v2 with support for `--wait` |
| [Native Python](deployment.md) | You run multiple stores or custom workers | A Linux operator who can configure HTTPS, processes, imports and backups |

The guided routes use one service and one local disk per store. The operator can see every order on that installation. Use a dedicated machine or account. Never point a fresh installation at an existing store database or another installation's disk.

## Render

This is an experimental deployment recipe. Confirm availability, pricing, TLS, disk persistence, permissions and recovery in a test deployment.

1. Make your own copy of this repository at a released version (a fork or a private copy). Use **New → Blueprint** in Render and select that repository. Check the [service definition](../render.yaml), the region, hosting price and [persistent disk costs](https://render.com/docs/disks) before creating anything. This step incurs costs.
2. Keep the disk mounted at `/data` and use one instance. Automatic deployments are disabled in the [Blueprint](https://render.com/docs/blueprint-spec). The service uses Render's HTTPS address. For a custom domain, set `TRACKER_ORIGIN` to its exact HTTPS origin without a trailing slash and redeploy.
3. In the service's environment, reveal the generated `TRACKER_OPERATOR_PASSWORD` privately. Save it in a password manager. Open the service URL in a new browser tab, enter **admin** and the generated password. Keep this address out of your store menu. Continue to [Connect Shopify](#connect-shopify).

If the service cannot write its disk, check the mount and permissions for UID 10001 before connecting. Don't remove the disk to retry. Check provider log retention and restrict access to logs and snapshots.

## Docker Compose

Use a fresh directory, a working Docker daemon, the Compose v2 plugin with `--wait`, and a free loopback port 8080. Confirm `docker version` and `docker compose version` work as your installer user. The build downloads the Python base image and pinned server package. From the top level of the extracted release run the install command.

```sh
python3 tools/manage.py install
```

Open [the local setup page](http://127.0.0.1:8080) on that host. Use **admin** and the random password in `.runtime/tracker.env`. Keep the entire folder in place. The installer creates a distinct Compose project and volume. A failed initial install can be retried from the same directory.

For Shopify, an installer must first provide an HTTPS address. Forward traffic to the loopback port, preserve the original Host and Authorization headers and exclude request bodies, authorization and URL parameters from logs. In `.runtime/tracker.env` add `TRACKER_ORIGIN=https://tracking.example.com` with your own hostname. Apply it with `python3 tools/manage.py restart` and open that HTTPS address. To choose another local port set `TRACKER_PORT` in the same file. Never expose the container's plain HTTP port to the internet.

Use a reverse proxy that buffers complete request headers and bodies, enforces size and timeout limits and rejects incomplete requests before they reach the app. The app drops a stalled request after five seconds, but that does not replace the proxy. Keep administrative paths behind a VPN or access gateway. On the first test, submit a lookup through the actual storefront and check that the form reaches the app. Signed proxy forms are limited to 4,096 bytes. Forward a valid Content-Length or use a server such as Gunicorn that sets `wsgi.input_terminated` on decoded streams. A missing length without this guarantee returns 400.

Shopify must be able to reach `/proxy` and its signed subroutes without an operator login. The health checker only needs `/healthz`.

## Connect Shopify

1. Start with a development store. Import your **stores.json** or fill in the store name, original Shopify address, language and style. Imported files supply these display choices only. Confirm the permanent domain before entering credentials.
2. In the [Shopify Dev Dashboard](https://dev.shopify.com/dashboard), [create a dedicated app](https://shopify.dev/docs/apps/build/dev-dashboard/create-apps-using-dev-dashboard) owned by the **same organization** as the store. Then complete these separate steps.

   - In **Apps → your app → Versions → Create a version**, disable embedding, enter the HTTPS app URL shown by the assistant and request `read_orders` and `write_app_proxy`.
   - Open **App proxy** in that version. The first app creation form may omit it. Set the prefix to `apps`, the subpath to `tracking` and the destination to the assistant’s HTTPS URL ending in `/proxy`. Check that the storefront path is available on the test store. The scope alone does not set up a route. If this section is unavailable, an installer can apply the [app proxy configuration](https://shopify.dev/docs/apps/build/online-store/app-proxies) with Shopify CLI using the [example](../examples/shopify.app.example.toml) for this dedicated app. Check the target app and review the full version before releasing it.
   - Confirm [protected customer data](https://shopify.dev/docs/apps/launch/protected-customer-data) access for the checkout email. If Shopify requests account verification, the account holder completes it directly in Shopify. Release the app version privately and install it on the development store.

3. Enter the app client ID and secret directly in the authenticated assistant. Never send these with the settings file. **Verify connection** obtains a [client credentials token](https://shopify.dev/docs/apps/build/authentication-authorization/access-tokens/client-credentials-grant) and reads the permanent shop domain and [granted scopes](https://shopify.dev/docs/api/admin-graphql/2026-10/queries/currentAppInstallation). Check the store name, address and permissions. Investigate unexpected permissions before continuing. Cancel to discard the pending credentials. Pending confirmations expire after ten minutes.
4. **Start read-only imports** saves the credentials on the private disk and starts an import of orders updated in the last 30 days. If it is interrupted, it resumes where it stopped. Later runs continue from a checkpoint every 15 minutes. This installation requires the checkout email for order lookups. It leaves paid carrier watches, notifications, product offers and Shopify order writes off.
5. Under **Overview → System health**, wait for the first import and verified backup. Look at **Shipments** for a test order you control. Check `/apps/tracking` on your Shopify storefront. Try a wrong email and then the right one. For each enabled language test a link such as `/apps/tracking?lang=fr`. Confirm a subsequent test shipment change appears. The permission check alone cannot verify access to a specific customer's email.
6. Only after approval, choose whether to add the **storefront** address to your store menu. Keep the old link ready for rollback.

### When something is wrong

| What you see | What to check |
| --- | --- |
| Sign-in prompt repeats | Use **admin** and this installation's password. Check whether the HTTPS gateway forwards Authorization. |
| Unknown host | Match the exact public hostname with `TRACKER_ORIGIN` and preserve Host. |
| No import recorded | Confirm the final step, check for a pause and check the scheduler. First imports may take several minutes. |
| Last attempt failed | Check app installation and permissions, disk space and service logs. A failed job retries after five minutes. |
| Invalid storefront request | Test via the Shopify store's app proxy. A direct visit to the server's proxy path has no Shopify signature. |
| No order found | Check email access and the 30-day initial window. The first import covers orders updated in the last 30 days. Look for an order with a fulfillment and tracking number. |
| No carrier scans | The guided service reads the events Shopify supplies. Separate [carrier workers](deployment.md) require their own configuration. |

## Keep it running

- **System health** reports the import checkpoint for the selected store. Carrier backlog, scan age and backups cover the whole database. The timestamp turns amber after 30 minutes for imports or 25 hours for backups. The public readiness check only confirms service availability.
- Each day the guided service verifies a SQLite snapshot and keeps the last seven under `/data/backups`. Local backups share the same disk. Arrange encrypted off-site copies of the database and store configuration separately. Limit access and define a retention policy for credentials, customer data and logs.
- Rotate the admin password in the hosting environment or `.runtime/tracker.env` and redeploy or run `python3 tools/manage.py restart`. Use a random printable ASCII value of at least 32 characters. Browser Basic authentication caches credentials. Close the private browser session after use. This edition has one administrator. For individual staff accounts, use an identity gateway.
- Use `python3 tools/manage.py pause` or `resume` for the Compose scheduler. On Render, create or remove the empty file `/data/paused` from the service shell. The current job can finish. Existing lookups continue to work. A pause also stops automatic backups.
- To delete old orders automatically, set `TRACKER_RETENTION_DAYS` (at least 30) in the hosting environment or `.runtime/tracker.env` and redeploy or run `python3 tools/manage.py restart`. Unset keeps everything. The job runs daily. See [retention](deployment.md#retention-and-customer-data-requests).
- If you rotate the Shopify client secret, [replace the stored credentials](updates.md#replace-the-shopify-credentials).
- For reports, use **Print → Save as PDF** in your browser. The lightweight image omits Chromium. See [updates and recovery](updates.md) before upgrading.
