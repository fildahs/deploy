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
`rxchat`, `index`, `console`, `fildah`, `deploy`) on the environment's branch,
clean and fetched:

```sh
make staging-plan       # the commits and build commands, nothing run
make staging-gate       # each repo's checks; logs and a receipt in .local/release/staging/
make staging-build      # 16 images loaded locally, the config bundle and staging.release
```

`production-plan`, `production-gate` and `production-build` do the same from
`main` into `.local/release/production/`. A repo whose commit and inputs are
unchanged reuses its last passing log. The build refuses commits that are not
pushed, and any change since the gate.

Index and fildah.com's webs install `@fildah/ui` from its private git tag: set
`UI_BUILD_TOKEN` (a read-only GitHub token for `fildahs/ui`) for the build;
BuildKit passes it as a secret, never into a layer. The Account, Stock, Care
and Console webs build from a context holding only `ui/` and their own repo.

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
2. Stops the app services, dumps every database on both Postgres servers
   (custom format, each listed back) and copies every other volume into
   `/srv/fildah/backups/<env>/rollout-*`, with the `.env`.
3. Installs the config, pulls only public images (Postgres, Redis, Qdrant,
   Caddy, cloudflared), creates any missing app database, migrates all seven
   APIs, starts everything and removes orphans (retired services; their
   volumes stay).
4. Checks each API's `/api/health/` on its host, each web's `/build.txt`
   against the release, the three Celery workers, that every service runs, and
   that each container runs the released image ID.
5. Fails if any container of the other environment changed.

A failure leaves the backup and stopped services for investigation; nothing is
restored automatically. Restoring a database is a separate, owner-approved step.

Inspect with both files and both env files:

```sh
cd /srv/fildah/staging
docker compose -p staging -f compose.yml -f staging/compose.staging.yml --env-file .env --env-file .release ps
cd /srv/fildah/production && scripts/compose-production ps
```

## First staging rollout

1. Fill the staging env's missing names (`scripts/env-names-diff staging`):
   the `*_ACCOUNT_CLIENT_*` and `*_SERVICE_CLIENT_*` pairs come from the staging
   Account after it first starts:
   - `register_product <app>` for `stock`, `care`, `rxchat`, `index`, `console`
     (`--unlisted --always-code` for the Console) with
     `https://fsandcube-<app>.fildah.com/api/auth/callback/`,
     `/api/auth/signed-out/` and backchannel
     `http://<app>-api:8000/api/auth/backchannel-logout/`.
   - `register_service`: `stock` (`plan.read care.notify care.share`), `care`
     (`directory ledger.care`), `rxchat`, `index` and `website` (`token.check`),
     `console` (`admin.account admin.stock admin.care admin.rxchat admin.index admin.website`).
2. Copy `deploy/staging/.env` to `/srv/fildah/staging/.env` (0600) and an RSA
   key to `/srv/fildah/staging/account-oidc.pem` (0600, `openssl genrsa 2048`).
3. Roll out, then seed demo accounts only (staging holds no real people) and
   `make site-seed`'s `seed_site` through `site-api`.
4. Sign in through the Account on all seven hosts.

## First production rollout

1. Copy `/srv/fildah/production/.env` and `/srv/rxchat-open/.env` down into
   `deploy/production/.env` (never displayed), merge by name
   (`scripts/env-names-diff production`), drop names nothing reads, keep the
   old copies in `/srv/fildah/backups/production/`.
2. The rollout adopts RxChat: it dumps the standalone `rxchat` project's
   database, stops that project, and starts `rxchat-*` on its existing volumes
   (`rxchat_postgres`, `rxchat_redis`, `rxchat_qdrant`, `rxchat_media`). The old
   project's containers and `/srv/rxchat-open` stay until retired by hand.
3. Before RxChat's `chat/0006_drop_care` runs, keep a verified live backup
   (the rollout's dump is that backup; check its `.list`).
4. Seed the Account with RxChat users (`seed_from_rxchat`, see the Account's
   seeding plan) and register RxChat's production client; RxChat then signs in
   through the Account. Delete RxChat's own Google client afterwards.
5. The old api's `fildah` database stays on Postgres, unread, until api is retired.
