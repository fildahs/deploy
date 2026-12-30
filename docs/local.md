# Local workspace

Run commands from `dev/`. Plain `make` prints help first. Application processes
run in WSL in the background; only PostgreSQL, Redis and Qdrant run in Docker.
Containers have explicit `fildah-local-<service>` names. Every app uses its own
database. Redis databases are RxChat 1, Account 2, Stock 3, Care 4, Index 5,
Console 6 and the company site 7. PostgreSQL is on 5433; Redis on 6379;
Qdrant on 6343, using the existing RxChat Qdrant volume.

| App | API / web | Background work | Required apps |
| --- | --- | --- | --- |
| www | 8000 / 5170 | none | none (Account prices are optional) |
| console | 8001 / 5171 | none | Account; individual admin areas need their product API |
| account | 8002 / 5172 | none | none |
| rxchat | 8003 / 5173 | worker and scheduler | Account |
| care | 8004 / 5174 | worker and scheduler | Account; Stock only for connected Find actions |
| index | 8005 / 5175 | worker and scheduler | Account |
| stock | 8006 / 5176 | none; `make stock-emails` sends the owners' emails that are due, for real when there is a Brevo key | Account |

## Lifecycle

`make up-rxchat` starts Account and RxChat plus PostgreSQL, Redis and Qdrant.
`make up-index` starts Account and Index plus PostgreSQL and Redis. All APIs
and webs are checked for an HTTP response; workers must answer a targeted
Celery ping. A scheduler must remain alive after startup. Commands are locked
against concurrent lifecycle changes. Readiness failure rolls back the newly
started services, retaining existing app requests and dependencies.

`make down-<app>` removes that explicit request. Dependencies stay while another
app still needs them. Explicit `up-account` survives `down-rxchat`; `up-infra`
pins all three stores. `down-infra` releases the pin, stopping only unused stores.
Repeated starts are idempotent. `up-all` requests all seven apps. `down-all`
releases all requests, stops tracked process trees (workers before stores), and
stops all three stores without deleting volumes. It never kills arbitrary port
owners. An occupied port is reported before startup.

`make status` shows requested apps, live/failed processes and container status.
`make logs-<app>`, `logs-infra`, or `logs-all` prints the last 100 lines. Process
logs/state and persistent scheduler files live in `.local/stack/`, protected by
local filesystem permissions. Treat logs and all backups as private.

## Explicit preparation

The ignored `deploy/staging/.env` supplies local credentials internally. Never
print it. Each command overrides staging addresses with local addresses and
local Django keys. AI and mail provider keys are blank in normal local commands,
preventing paid/background provider calls. RxChat now uses a stable local-only
Django signing key; sessions created with its former staging-derived signing key
require sign-in again. Chat/account data and Redis session records are retained. Live provider validation is separate
and requires owner approval. There are no automatic installs, client rotations,
schema changes, seeds, or data transfers during startup.

For a new checkout: create the staging env from the **names** in `env.sample`,
run `<app>-setup` to install that app's dependencies, then `up-infra`, `<app>-db`,
and `<app>-migrate` (the company site is `www`, so `www-*`/`WWW_ARGS`). Use `account-setup` to create the local
OIDC signing key if it does not exist. Register product and service clients
explicitly with `<app>-client` and `<app>-service`. These are deliberate secret
rotation operations; never run them on every start. `www-seed` and `find-demo`
are explicit data operations. A prepared checkout needs only `up-<app>`.

## Existing local RxChat stores

Do not create an empty `fildah_rxchat` over an untransferred local installation.
`make consolidation-plan` inventories the intended operation without changing data.
After owner approval, run:

```sh
python3 deploy/scripts/consolidate_local.py --apply
```

The procedure takes the lifecycle lock, refuses running app writers, starts the
old stores if necessary, dumps every local PostgreSQL database, snapshots both
Redis stores, and backs up Qdrant and host RxChat/Care media under
`AAA/backups/local-stores-<UTC time>/` (private, unversioned). PostgreSQL restores
RxChat into the previously absent shared `fildah_rxchat`, owned by the existing
shared database role; pg_restore uses one transaction, no source ACL/ownership,
and stops on any error. The destination must support the dump's extensions.
Table-content hashes, sequences and extension inventories must match before a
verified receipt is written. An existing target without that receipt is refused.

Redis copies DB 0 to the empty shared DB 1 using DUMP/RESTORE, preserving TTLs,
queues, sessions and quota/cache keys; other database numbers remain untouched.
Unacknowledged Celery work blocks transfer and must be reconciled first. Expired
keys are allowed to expire. Source stores are stopped only after both restores
verify. The original copies remain a frozen rollback point; do not restart their
writers while the shared destination is in use. Source containers/volumes stay intact. Qdrant reuses its original volume;
it must have only one active writer. Upload directories stay where the app uses
them. Docker-only upload volumes require a reviewed copy before host use.

If a step fails, do not overwrite or delete anything to retry. Keep apps stopped,
inspect the backup/receipts and reconcile the partial destination. Restore recovery
into a fresh database/namespace, or switch back to the retained source with the
previous configuration. Restarting old writers after new writes requires explicit
reconciliation: the retained source is a pre-cutover snapshot, not a live replica.
The new launcher never performs recovery or migration silently.

## Verification

Run `python3 -m unittest discover -s tests -v` inside `deploy/`. Tests include
synthetic PostgreSQL and Redis restore trials in disposable containers, real
process-tree cleanup and dependency lifecycle checks; they never use existing
workspace data. Every app's `<prefix>-check` uses the shared local configuration.
Product flow/browser and provider checks remain in the product review batches.
