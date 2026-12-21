# VPS runtime layout

The VPS keeps configuration and data volumes only. Images are built on the
owner's machine and loaded over SSH; no app source is checked out on the host,
and `compose.local.yml` never runs there.

```text
/srv/fildah/
  staging/          Compose project `staging`: compose.yml, staging/compose.staging.yml,
                    staging/Caddyfile.staging, scripts/,
                    .env and account-oidc.pem (0600), .release
  production/       Compose project `deploy`: compose.yml, production/compose.production.yml,
                    production/Caddyfile, scripts/,
                    .env and account-oidc.pem (0600), .release
  backups/
    staging/        rollout-* (database dumps, volume copies, .env)
    production/     rollout-* and dated configuration backups
/srv/rxchat-open/   the former standalone RxChat project; stopped by the first
                    production rollout, kept until retired by hand
```

Each project reads only its own `.env`. Never commit, display or copy them
into an image. The project names `deploy` and `staging` keep the existing
named volumes (`deploy_postgres_data`, `staging_postgres_data`, …).

## RxChat

RxChat runs inside each environment's project as `rxchat-*`, using shared PostgreSQL (`fildah_rxchat`) and Redis (DB 1), plus Qdrant.
Production retains external `rxchat_qdrant` and `rxchat_media` volumes. The
rollout restores and verifies the database and Redis namespace before stopping
duplicate stores; `rxchat_postgres` and `rxchat_redis` stay recoverable. The old
`deploy_default` network link and `rxchat-api-1` address are gone: like every
app, Caddy sends `/api` to `rxchat-api` and the rest to `rxchat-web`.

## Retired

The old api (`api`, `worker`, `attachment-worker`, `billing-beat`,
`embeddings`) and the auth-web, business-web, old care-web and fildah-web
services are not in either project. A rollout removes their containers; their
volumes (`deploy_django_media`, the api's `fildah` database) stay until the
api is retired.

## Operations and backups

Rollouts write under `/srv/fildah/backups/<env>/`. There is no automatic
backup deletion and no global Docker prune: a rollout removes only its own
environment's untagged images. Restoring data is a separate, owner-approved step.

Containers use `fildah-staging-<service>` or `fildah-production-<service>` names.
Service DNS names and existing shared volume names stay stable.
