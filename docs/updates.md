# Updates and recovery

Keep the original installation directory, including its private `.runtime` folder, and the original Compose volume. Never run `docker compose down -v` against store data. A copy of the application ZIP contains no store data.

## Docker Compose

Install beta versions manually. A later beta of the same version sorts after an earlier beta. The corresponding stable version sorts after all of them. Automatic updates ignore beta tags.

From the original directory run `python3 tools/manage.py status`. Before a change, confirm a recent independent backup and enough space for another database copy and image. Read the release notes. Extract a trusted newer release elsewhere and run the following with its path.

```sh
python3 tools/manage.py update /path/to/new/ownmile
python3 tools/manage.py status
```

A manual update trusts your local files. The helper checks the declared storage format and builds a new image. It takes an integrity-checked online database backup under `/data/before-*.sqlite3` before switching. It waits up to 90 seconds for Compose readiness. A failed switch attempts to start the old image immediately. The next management command attempts recovery after an interrupted switch. The daily snapshot job prunes old pre-update copies to three after a successful snapshot. Keep the previous image locally. The launcher and Compose file stay at their installed version. Changes requiring a newer launcher or storage contract need separate migration instructions.

Test the operator login, a signed test lookup and the next import. To revert the application run `python3 tools/manage.py rollback`. This swaps images while keeping the current database. The automatic updater will skip the reverted version. Pre-update copies share the same disk. Copy any you need to keep longer to another place.

## Replace the Shopify credentials

Do this after you create a new client secret, or a new app for the same store.

1. Create the new secret in the Shopify Dev Dashboard. Keep the old one for now.
2. On the dashboard, open **Overview → System health → Replace Shopify credentials**. Enter the client ID and the new secret. The page checks that they belong to the connected store.
3. Confirm with **Use these credentials**. Imports use the new secret at once. No restart is needed, and order history and page settings stay.
4. Check your tracking page on the storefront. Then revoke the old secret in Shopify. The tracker accepts requests signed with the old secret for 24 hours. After that deadline the next successful cleanup removes the previous secret from the active credentials file. Existing backups keep their original contents.

For a native installation, set the new secret in the environment of each job. For the customer service, set `SHOPIFY_PROXY_SECRET_<CODE>` to `new-secret,old-secret` while Shopify changes over, and to the new secret alone afterwards.

## Optional weekly updates

Updates are off by default. They require a trusted publisher, stable annotated SSH-signed Git tags such as `v1.0.1`, Git with SSH signing support and a verified public signing key. There is no default release feed. Do not enable this until a publisher and its key have been confirmed independently.

1. Put the publisher's HTTPS Git URL alone in `.runtime/source`. Never embed credentials. Create `.runtime/allowed_signers` with the verified key in OpenSSH allowed-signers format, one identity and public key per line. Protect both files against modification.
2. Test in staging with `python3 tools/manage.py auto`. This can install an update. It verifies the tag signature, embedded tag name, package version and data format before building. It refuses to use an untrusted release. Review all failures.
3. For an installation at `~/ownmile`, review the [service](../deploy/ownmile-update.service) and [timer](../deploy/ownmile-update.timer) and adjust the working directory if necessary. Install both in the operator's user systemd configuration. Enable only the timer. The user manager must be running at the scheduled time and have Docker access. Monitor its journal. Disable the timer before maintenance.

## Recovery drill

Pause jobs, arrange a maintenance window and keep the original volume intact. Copy a verified snapshot to a fresh private directory and restore to a **new** file from the unpacked source.

```sh
umask 077
python3 -m ownmile backup /private/snapshot.sqlite3 /private/restored.sqlite3
```

Check a known test shipment and the last import on a separate network-isolated installation with jobs paused. To recover service, stop all writers, preserve an extra copy of the old volume including WAL files, and attach the verified restored database and matching store configuration to an empty volume with owner-only permissions for UID 10001. Never mix a restored file with old WAL or SHM files. Verify lookups before resuming imports. Restoring an older snapshot loses changes made after it.

On Render, keep automatic deployment off, review each revision, snapshot before deploying and use the hosting dashboard to return to a known good revision. Preserve the disk. For native installations, pin the previous release and follow the [backup instructions](deployment.md).

## Native Python

Keep each release and its own virtual environment in a separate directory. Pause scheduled jobs and writers. Preserving the old database, configuration, secret references and environment lets you undo a change. Use a new private backup directory each time.

```sh
umask 077
backup_dir=$(mktemp -d "$HOME/tracker-private/backup.XXXXXXXX")
ownmile backup "$TRACKING_DB" "$backup_dir/snapshot.sqlite3"
ownmile backup "$backup_dir/snapshot.sqlite3" "$backup_dir/restored.sqlite3"
ownmile health --db "$backup_dir/restored.sqlite3" --shop "$SHOP"
```

Run each command separately and stop on error. Use a current snapshot for this check. A stale checkpoint requires investigation. Compare a known order on an isolated copy with jobs paused. Keep encrypted off-host copies of the snapshot and matching configuration.

For a compatible update, verify the release and extract into a fresh folder. From that folder run the following with a supported system Python.

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements-server.txt
.venv/bin/python -m pip install .
.venv/bin/python -m pip check
.venv/bin/python -I tools/smoke_install.py
.venv/bin/ownmile health --db "$backup_dir/restored.sqlite3" --shop "$SHOP"
```

Switch all service paths together, preserving the original private environment and database location. Check login, lookup and a new import before resuming timers. To undo, stop writers and revert all service paths. If the data format changed, follow the release migration instructions or point every old service at a verified restore in a fresh directory. Reconcile changes since the snapshot before resuming external deliveries.
