# Releases: staging and production

Both environments release the same way. Everything up to the image build runs
on this machine and touches no server. Transfer and rollout are separate steps
that need the owner's go each time (SSH and deploy are approval gates).

| | Staging | Production |
| --- | --- | --- |
| Branch in every repo | `staging` | `main` |
| Compose project | `staging` | `deploy` |
| VPS folder | `/srv/fildah/staging` | `/srv/fildah/production` |
| Hosts | `fsandcube-*.fildah.com` behind the Cloudflare tunnel and Access | `*.fildah.com`, Caddy on 80/443 behind Cloudflare |
| Images | `fildah-staging/<app>:current` | `fildah-production/<app>:current` |

## 1. Gate and build locally

From the workspace root, with every repo (`ui`, `account`, `stock`, `care`,
`rxchat`, `index`, `console`, `www`, `deploy`) on the environment's branch,
clean and fetched (a paused app's repo is skipped):

```sh
make staging-plan       # the commits and build commands, nothing run
make staging-gate       # each repo's checks; logs and a receipt in .local/release/staging/
make staging-build      # 11 images loaded locally (16 with Care and Index), the config bundle and staging.release
```

`production-plan`, `production-gate` and `production-build` do the same from
`main` into `.local/release/production/`. A repo whose commit and inputs are
unchanged reuses its last passing log. The build refuses commits that are not
pushed, and any change since the gate.

When Index is open, its web installs `@fildah/ui` from its private git tag: set
`UI_BUILD_TOKEN` (a read-only GitHub token for `fildahs/ui`) for the build;
BuildKit passes it as a secret, never into a layer. The Account, Stock, Care,
RxChat, Console and fildah.com webs build from a context holding only `ui/` and their own repo.

## 2. Transfer (owner's go)

```sh
deploy/scripts/transfer-images staging root@HOST .local/release/staging/deploy-staging-<sha>.tar .local/release/staging/staging.release
```

It checks the bundle hash, the release fields and each local image's ID,
revision and environment label, then streams `docker save | gzip | ssh docker
load` under the server's rollout lock. No image archive is kept. Copy the
bundle and release file to a temporary upload folder on the VPS and extract its
`scripts/` there: never run the rollout from the folder it overwrites.

## 3. Roll out (owner's go)

```sh
cd /srv/fildah/staging
bash /upload/scripts/rollout staging /upload/deploy-staging-<sha>.tar /upload/staging.release
```

The rollout:

1. Validates the bundle, release and loaded images, then checks the expanded
   config (`assert_config.py`: project, services, local images, limits, hosts
   of this environment only, own volumes and networks) without printing it.
2. Stops app services and schedulers, dumps every database on the shared and
   any legacy RxChat PostgreSQL server (source-prefixed custom-format dumps, listed back) and copies every other volume into
   `/srv/fildah/backups/<env>/rollout-*`, with the `.env`.
3. Installs the config, pulls only public images (Postgres, Redis, Qdrant,
   Caddy, cloudflared), creates missing app databases, restores RxChat into shared PostgreSQL and
   Redis with content/sequence/extension and key/TTL checks, then migrates all seven
   APIs and starts everything. Nonempty transfer destinations are refused.
   Unacknowledged Celery work blocks cutover. Retained stopped legacy stores
   without a completed-consolidation marker block fresh initialization.
4. Checks each API's `/api/health/` on its host, each web's `/build.txt`
   against the release, the three Celery workers, that every service runs, and
   that each container runs the released image ID. After these checks, stops
   duplicate stores and records `.stores-consolidated`; source containers and
   volumes remain recoverable. Retired app containers are removed without volumes.
5. Fails if any container of the other environment changed.

A failure leaves the backup and stopped services for investigation; nothing is
restored automatically. Restoring a database is a separate, owner-approved step.

Inspect with both files and both env files:

```sh
cd /srv/fildah/staging
docker compose -p staging -f compose.yml -f staging/compose.staging.yml --env-file .env --env-file .release ps
cd /srv/fildah/production && scripts/compose-production ps
```

## Opening a paused app

Care and Index are paused: `PAUSED` in `scripts/release.py` names them. Their
code, databases and volumes are kept. To open one:

1. Remove its name from `PAUSED` and commit. The next release checks, builds and
   starts it, and gives its address to Stock and the Console by itself.
2. Fill its client names in the environment, register it with the Account (below)
   and add its DNS or tunnel address.
3. In the Console, set its product on fildah.com from "Coming soon" to live.

Until then Stock hides the screens that need Care, and the Console hides both apps.

## First staging rollout

1. Fill the staging env's missing names (`scripts/env-names-diff staging`):
   the `*_ACCOUNT_CLIENT_*` and `*_SERVICE_CLIENT_*` pairs come from the staging
   Account after it first starts:
   Skip `care` and `index` while they are paused.
   - `register_product <app>` for `stock`, `care`, `rxchat`, `index`, `console`
     (`--unlisted --always-code` for the Console) with
     `https://fsandcube-<app>.fildah.com/api/auth/callback/`,
     `/api/auth/signed-out/` and backchannel
     `http://<app>-api:8000/api/auth/backchannel-logout/`.
   - `register_service`: `stock` (`plan.read plan.pay care.notify care.share`), `care`
     (`directory ledger.care`), `rxchat`, `index` and `www` (`token.check`),
     `console` (`admin.account admin.stock admin.care admin.rxchat admin.index admin.www`).
2. Copy `deploy/staging/.env` to `/srv/fildah/staging/.env` (0600) and an RSA
   key to `/srv/fildah/staging/account-oidc.pem` (0600, `openssl genrsa 2048`).
3. Roll out, then seed demo accounts only (staging holds no real people) and
   `make www-seed`'s `seed_content` through `www-api`.
4. Sign in through the Account on all seven hosts.

## Before the first release with shop plans

The Account migration `payments.0002_shop_plans` deletes every old plan row, because
those were kept by shop name; payments and the ledger stay. Count them first with
`manage.py shell -c "from apps.payments.models import Plan; print(Plan.objects.count())"`
and tell the owner if any was paid for. `payments.0004_subscriptions` then puts each
owner's shops on one subscription. Shops that renewed on another card stop renewing until
their owner agrees to the shared one. `payments.0005_one_debit` goes with it.
`payments.0006_any_product` moves each saved card to its person, renames `stock_reminder_days` and
`stock_last_reminder_days` to `reminder_days` and `last_reminder_days` with their values, and renames the plan's
shop columns. It changes the addresses and names Stock and the Console use, so release the Account, Stock and the
Console together. Give Stock's service client `plan.pay` before Stock
goes out, or nobody can subscribe there (without `--new-secret` its secret stays):
`manage.py register_service stock --scope plan.read --scope plan.pay --scope care.notify --scope care.share`
in `account-api`. `account-jobs` charges saved cards as soon
as it starts, so check the provider key before the rollout. `stock_plan_price` is ₦10,000 until the Console
saves another, so Stock subscriptions are on from the start; save 0 there first to keep them off.

## Stock's offline key

`STOCK_PASS_KEY` signs the pass that lets a counter sell offline. One for each environment, and Stock does not start
without it. From the workspace root, for staging and then production:

1. `make stock-manage STOCK_ARGS="pass_key --env-file $PWD/deploy/staging/.env"` (then `production`) writes the key without showing it and
   prints the public half. Copy the `.env` to the server as usual.
2. Put the public half under that address in `stock/web/src/lib/passKeys.ts`, commit and release. `release.py build` refuses an address with none.
3. After the rollout, `manage.py pass_key` in `stock-api` prints the public half in use. It must be the one in that file.

To replace a key: make it in a spare file with `--env-file`, release the web with both halves, wait until devices have
updated (they look every hour), then change the server's key and roll out. Take the old half out a week later.
The first release adds `counter.0001_counters`, `counter.0002_device_key` and `inventory.0023_counters`, all to new tables or columns. Counters must connect once after it
before they can sell offline.

## Upgrading a checkout that used the company-site name `site`

The company-site repository is now `www` (`fildahs/www`), its services are
`www-api`/`www-web`, and its release keys are `WWW_SHA`, `WWW_API_IMAGE` and
`WWW_WEB_IMAGE`. Rebuild a release from the renamed sources; an old release
manifest cannot be used with the new configuration. Rename the environment
names `SITE_SECRET_KEY`, `SITE_SERVICE_CLIENT_ID`, `SITE_SERVICE_CLIENT_SECRET`
to `WWW_SECRET_KEY`, `WWW_SERVICE_CLIENT_ID`, `WWW_SERVICE_CLIENT_SECRET`,
preserving their values. Verify names with `scripts/env-names-diff`.

If an environment already ran `site-api`, stop its writers and back up before
cutover. Preserve its existing `fildah_site` database as `fildah_www` and copy
and verify the old `site_media` volume into `www_media` before starting the new
services. The rollout script creates an absent database; it does **not** migrate
this older site's content or uploads automatically. Retain the originals for
recovery and do not accept an empty new site as a successful upgrade. Account
migrations rename existing client/role/sign-in rows and service-token scopes;
client IDs and secrets stay the same. Historical Console log rows remain
immutable and are shown under `www`.

## First production rollout

1. Copy `/srv/fildah/production/.env` and `/srv/rxchat-open/.env` down into
   `deploy/production/.env` (never displayed), merge by name
   (`scripts/env-names-diff production`), drop names nothing reads, keep the
   old copies in `/srv/fildah/backups/production/`.
2. The rollout transfers RxChat from its standalone `rxchat` project (or existing
   environment `rxchat-postgres`/`rxchat-redis`) into shared `fildah_rxchat` and Redis
   DB 1. Quiesce schedulers and app writers first. Workers get a graceful stop;
   unacknowledged jobs must be reconciled before proceeding. Back up first; restore
   with destination ownership and compatible extensions; verify content, sequences,
   extensions, Redis values and TTLs before schema migrations. Production retains
   external `rxchat_qdrant` and `rxchat_media`; never mount Qdrant from two writers.
   The old PostgreSQL/Redis containers and volumes remain for recovery.
3. Before RxChat's `chat/0006_drop_care` runs, keep a verified live backup
   (the rollout's source-prefixed dump and verified restore receipt provide evidence).
4. Seed the Account with RxChat users (`seed_from_rxchat`, see the Account's
   seeding plan) and register RxChat's production client; RxChat then signs in
   through the Account. Delete RxChat's own Google client afterwards.
5. The old api's `fildah` database stays on Postgres, unread, until api is retired.


## Shared-store cutover and rollback checkpoints

This is part of each existing rollout, not a separate release. Batch 10 must review
final sources, capacity, exact volume paths and the full sequence before execution.
All containers use `fildah-<staging|production>-<service>` names; internal service
DNS and shared store volume names stay stable. Normal app commands contain no
legacy-store transfer logic.

- Before quiescence: validation failure leaves running apps unchanged. Fix the
  candidate and repeat validation; never weaken isolation checks.
- After quiescence/backup, before transfer: retained source stores are authoritative.
  Restore saved config/release/env, then restart the old writers and schedulers.
  The other environment must remain unchanged.
- Transfer or verification failure: keep apps stopped, preserve partial destination,
  dumps, Redis snapshot, media/Qdrant tar archives and source containers. Do not
  overwrite a database/namespace to retry. Inspect receipts, reconcile unacknowledged
  work, and restore to a fresh recovery database/namespace if necessary. Source role
  ownership is deliberately replaced with the existing shared database role; missing
  extensions or pg_restore errors refuse cutover.
- Migration failure: stop all new writers, snapshot the failed destination, and
  restore the pre-migration dump into a separate recovery database. Apply saved
  routing/config only after verifying recovery. Never run reverse migrations or
  reset/drop an existing database automatically.
- Health/login/chat failure before new writes: switch back to the retained sources
  with saved config and old images; preserve the failed destination for diagnosis.
- After new writes: a source restart would lose those writes. Quiesce again and
  snapshot/reconcile both sides before choosing a recovery destination. Copy relevant
  Redis queues/session state with TTLs, resolve unacked work and avoid duplicate
  schedulers. Do not flush shared Redis or stop a store used by another app.

Verify actual login, chat, media and connected product health after API/image checks;
health endpoints alone do not establish clinical or product correctness. Those
manual checks are a release hold point, and duplicate stores/volumes stay recoverable.
Only after owner acceptance may old configuration directories or source data be
retired destructively. Store transfer helpers and private receipts are retained for
investigation; there is no automatic destructive rollback or backup deletion.
