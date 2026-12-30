# Outside services (owner)

Settings outside this repo that deploy-1 needs, from each app's code.

## Cloudflare

| | Staging (+ local) | Production |
| --- | --- | --- |
| DNS / tunnel | Add `fsandcube-rxchat` to the tunnel with an Access rule like the others. Remove `fsandcube-auth`, `fsandcube-business`, `fsandcube-api`. | Add `account` and `stock` (A records to the VPS, proxied). Keep `auth` (Caddy redirects it to the Account). Remove `api` once nothing calls it. Add `care` and `index` only when they are opened. |
| Access | Owner and testers on every open `fsandcube-*` host. Paystack needs an Access bypass for exactly the Account's webhook path below. | none |

## Google sign-in (one client per environment, owned by the Account)

Authorised redirect URIs:

- Staging client: `https://fsandcube-account.fildah.com/api/google/callback/`
  and, for local, `http://localhost:5172/api/google/callback/`
- Production client: `https://account.fildah.com/api/google/callback/`

Delete RxChat's own Google client after RxChat production signs in through the Account.

## Turnstile (one widget per environment, RxChat reads it)

- Staging widget hostnames: `localhost`, `fsandcube-rxchat.fildah.com` (add the other `fsandcube-*` hosts as apps use it)
- Production widget hostnames: `fildah.com` and its product subdomains

Keys: `TURNSTILE_SITE_KEY`, `TURNSTILE_SECRET_KEY` in each environment's `.env`.

## DeepSeek

One staging key and one production key, shared by every app (`DEEPSEEK_API_KEY`).

## Paystack

The Account is Fildah's only payment gateway; one webhook per mode:

- Staging (test mode): `https://fsandcube-account.fildah.com/api/payments/paystack/webhook/`
- Production (live): `https://account.fildah.com/api/payments/paystack/webhook/`

Index gets no Paystack key, so its own checkout stays off until it pays through
the Account (backlog `index-pay-1`).

## Brevo

One account. Sender `no-reply@fildah.com`, reply-to `support@fildah.com` (already set).

## Didit

Nothing reads `DIDIT_*` today (licence checks are manage.py commands), so no
webhook is set yet.
