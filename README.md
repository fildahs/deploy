# Fildah deploy

Compose, Caddy and release tooling for Fildah's two environments on one VPS,
plus the local Docker stores. Every app is its own repo; this one only runs them.

```text
compose.yml          every service, shared by both environments
env.sample           every key name, grouped; never values
staging/             compose.staging.yml, Caddyfile.staging, .env (ignored)
production/          compose.production.yml, Caddyfile, .env (ignored backup)
scripts/             release.py, transfer-images, rollout, assert_config.py,
                     validate_release.py, env-names-diff, compose-production
docs/                releases, VPS layout, outside services
tests/               configuration and release-tooling tests
compose.local.yml    local shared PostgreSQL, Redis and Qdrant
```

## Services

Seven apps, each with its own address, database and `/api`:

| App | Services | Staging | Production |
| --- | --- | --- | --- |
| fildah.com | `www-api`, `www-web` | fsandcube-www | www.fildah.com |
| Fildah Account | `account-api`, `account-jobs`, `account-web` | fsandcube-account | account.fildah.com |
| Fildah Stock | `stock-api`, `stock-emails`, `stock-web` | fsandcube-stock | stock.fildah.com |
| Fildah Care | `care-api`, `care-worker`, `care-beat`, `care-web` | fsandcube-care | care.fildah.com |
| RxChat | `rxchat-api`, `-worker`, `-beat`, `-web`, `-qdrant` | fsandcube-rxchat | rxchat.fildah.com |
| Fildah Index | `index-api`, `index-worker`, `index-beat`, `index-web` | fsandcube-index | index.fildah.com |
| Fildah Console | `console-api`, `console-web` | fsandcube-console | console.fildah.com |

The apps share one Postgres (a database each: `fildah_account`, `fildah_stock`,
`fildah_care`, `fildah_index`, `fildah_console`, `fildah_www`, `fildah_rxchat`) and one Redis
(a database number each). RxChat uses Redis DB 1 and retains Qdrant.
Caddy refuses `/api/admin/` on every host: only `console-api` reaches it,
inside the network. `auth.fildah.com` redirects to the Account.

**Fildah Care and Fildah Index are paused.** They run only on a developer's
computer; staging and production do not check, build or start them. See
"Opening a paused app" in [docs/releases.md](docs/releases.md).

## Env files

`deploy/staging/.env` is the one file for staging **and** local: the root
Makefile reads it and sets local addresses; normal local AI/mail keys are blank.
`deploy/production/.env` is the local backup of production. Both are ignored;
on the VPS each lives at `/srv/fildah/<env>/.env` (0600). Check names, never
values, with `scripts/env-names-diff staging|production`.

## Releases

Both environments release the same way: gate and build locally, stream the
images over SSH, run the rollout on the VPS. Transfer and rollout need the
owner's go each time. See [docs/releases.md](docs/releases.md).

- [VPS layout](docs/vps-layout.md)
- [Outside services](docs/outside-services.md): DNS, Google, Turnstile, Paystack, Brevo

Local commands, preparation and data preservation: [docs/local.md](docs/local.md).
