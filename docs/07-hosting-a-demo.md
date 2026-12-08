# Hosting a public demo

The `demo` branch turns VoidTrader from a single-user app behind one API key into a
multi-user server: people sign in with a username and password, each sees only their own
paper accounts, bots, strategies, backtests and watchlists, and an admin decides who gets
in and what they may do.

## What changes compared with self-hosting

| | Self-hosted (`main`) | Demo (`demo`) |
|---|---|---|
| Sign-in | `VT_API_KEY` in the browser | username + password, HttpOnly session cookie, CSRF token |
| Users | one | many, each with their own data |
| Sign-ups | — | off by default; the admin turns them on (and can require approval) |
| Strategy code | anything | built-in library only, unless the admin allows a user to write code |
| Limits | server-wide | per user, set on the Admin page |
| `VT_API_KEY` | how you sign in | optional script access as the primary admin; off in the demo config |

## Deploying

```sh
git checkout demo                       # or download the demo release
cp .env.demo.example .env
# fill in the three secrets (openssl rand -hex 32), VT_PUBLIC_ORIGIN, the admin user
docker compose -f docker-compose.yml -f docker-compose.demo.yml up --build -d
docker compose logs backend | grep -A3 "Created the admin"   # if you left the password empty
```

Point your reverse proxy / cloudflared at `http://127.0.0.1:8080` (or `VT_UI_BIND:VT_UI_PORT`).
That is the only port the demo publishes: the database, Redis and the API are reachable
from inside the Docker network only.

Sign in as the admin, change the password on the **Profile** page, then open **Admin**:

* **Allow new accounts to sign up**: the checkbox that opens or closes `/signup`.
* **New sign-ups need approval**: new accounts start disabled until you tick *Active*.
* **New sign-ups may write strategy code**: leave this off for strangers (see below).
* **Notice shown on every page**: e.g. "Demo: data is reset on Sundays".
* **Limits per user**: paper accounts, strategies, watchlists, running bots, concurrent
  backtests, API keys, webhooks. Admins have no limits.
* **Users**: create, edit (display name, role, notes, reset password), enable/disable,
  allow code, unlock after too many wrong passwords, sign out of every browser, delete
  (with everything they own).
* **Overview**: user, session, bot and backtest counts, and a site-wide bot kill switch.
* **Activity log**: sign-ins, failed sign-ins, lockouts, sign-ups and every admin action,
  with the visitor's address.

From the command line (inside the backend container):

```sh
docker compose exec backend voidtrader users list
docker compose exec backend voidtrader users set-password admin   # forgot it
docker compose exec backend voidtrader users signup off            # close sign-ups now
```

Upgrading from a self-hosted install: the migration adds the user tables, and on start
`voidtrader users bootstrap` creates the admin and gives it every existing account,
strategy, backtest and watchlist.

## Deploying automatically on every push

`deploy/autodeploy.sh` keeps the server on the latest `demo` commit. The server pulls,
GitHub never connects in: nothing to open in your firewall, and no server credentials
stored on GitHub (a self-hosted Actions runner would be the alternative, but on a public
repo anyone's pull request could run code on it).

Every 2 minutes it fetches the `demo` branch. When it has moved on, it:

1. waits until GitHub CI has finished on the new commit, and skips commits whose CI failed;
2. checks the commit out and runs `docker compose ... up --build -d` (if the build fails,
   the running version is left alone);
3. waits up to 5 minutes for the backend to report healthy; if it doesn't, it goes back to
   the previous commit, rebuilds, and never tries the failed commit again.

Set it up once on the server, from the checkout the demo runs in:

```sh
sudo apt install -y git curl python3       # usually already there
deploy/autodeploy.sh --dry-run             # checks git, GitHub and CI; changes nothing
sudo deploy/install-autodeploy.sh          # or: ... install-autodeploy.sh 5  (minutes)
journalctl -u voidtrader-deploy -f         # watch it
```

Settings live in `/etc/default/voidtrader-deploy`:

* `VT_DEPLOY_BRANCH`: the branch to follow, `demo` by default.
* `VT_DEPLOY_REQUIRE_CI`: set to `false` to deploy without waiting for CI.
* `VT_DEPLOY_HEALTH_TIMEOUT`: how long to wait for a healthy backend, in seconds.
* `VT_DEPLOY_GITHUB_TOKEN`: only needed for a private repo. Use a fine-grained token with
  read-only *Contents* and *Checks* on this one repo.

Things to know:

* **Don't edit tracked files on the server.** The script refuses to deploy over local
  changes. `.env` is not tracked, so it is safe to edit.
* **To retry a commit that failed,** delete its line from `.deploy/failed`.
* **Rolling back undoes the code but not database migrations.** The migrations so far only
  add tables and columns, so older code runs fine on a newer database. Still, read a release
  that changes the schema before pushing it.
* **Anyone who can push to `demo` can run code on the server.** Protect the branch on
  GitHub (Settings → Branches) if anyone else has write access.

## Why custom strategy code is off by default

A strategy is real Python that runs on your server. Live bots run as an unprivileged user
with no secrets in their environment and memory/time limits, but backtests run inside the
backend container, whose environment holds the database password and your Alpaca keys.
Anyone who may write code could read those. Python can't be sandboxed reliably from the
inside, so the demo doesn't try: users without the permission can use the built-in
strategy library (the code must match a library file exactly, checked on the server when
the strategy is saved, backtested, optimised, turned into a bot or started), and can still
change every parameter. Give the permission only to people you would give a shell.

## What the demo does for security

* **Passwords**: scrypt hashes, at least 10 characters, common and username-containing
  passwords refused. Wrong-password lockout (5 tries → 15 minutes), timing-safe for unknown
  usernames.
* **Sessions**: random 256-bit token in an `HttpOnly; Secure; SameSite=Strict` cookie, only
  its hash stored; 7-day sliding expiry, 30 days at most. Changing a password signs out
  every other browser; disabling a user signs them out and stops their bots, API keys and
  webhooks at once.
* **CSRF**: every change needs the `X-CSRF-Token` header matching a second cookie, and with
  `VT_PUBLIC_ORIGIN` set, an `Origin` from your site (the live-data WebSocket too).
* **Isolation**: every route checks ownership; someone else's account, order, bot,
  strategy, backtest, API key or webhook is "not found". The live stream only lets you
  follow your own accounts.
* **Rate limits**: nginx limits sign-in/sign-up (10 a minute per visitor) and the API
  (20 requests a second per visitor); the backend limits sign-ins, sign-ups (5 an hour per
  address), API requests per user and live-data connections per user.
* **Headers**: Content-Security-Policy (nothing loads from other sites), no framing,
  `nosniff`, a strict referrer policy and permissions policy.
* **Containers**: only the UI port is published, Redis needs a password, Postgres needs a
  strong one, `no-new-privileges`, memory and process limits, rotated logs.

## More ideas for running it in public

Cloudflare (you already have the tunnel):

1. **Cloudflare Access** in front of `/admin` and `/api/v1/admin/*` (or the whole site
   while you test): a second sign-in through your email or identity provider before anyone
   reaches the admin pages. Free for small teams.
2. **WAF rate-limiting rule** on `/api/v1/auth/*` (e.g. 20 requests per 10 minutes per
   IP) so brute-force attempts never reach your server. Also turn on Bot Fight Mode.
3. **Turnstile** on the sign-up form if bots start creating accounts. Approval mode (the
   checkbox) is the zero-code alternative.
4. **"Always use HTTPS"** and **HSTS** in the Cloudflare dashboard; **minimum TLS 1.2**.
5. Optionally block countries you don't expect visitors from.

On the server:

6. **Keep the tunnel the only way in.** The demo binds the UI to 127.0.0.1; double-check
   with `ss -ltnp` that nothing else from the stack listens on a public address, and that
   your firewall still only opens the VPN port.
7. **Back up the database** (`docker compose exec db pg_dump -U voidtrader voidtrader`)
   on a schedule, off the machine. Test a restore once.
8. **Use a separate Alpaca account** for the demo, not your personal one: its keys sit in
   the server's environment and its rate limits are shared by every visitor.
9. **Mind the market-data limits.** Live prices stream for every symbol on anyone's
   watchlist, chart or open position. Crypto (Coinbase) is unlimited; Alpaca's free plan
   caps how many stock symbols one connection may stream, so with many visitors some stock
   quotes may stop updating. Keep the watchlist limit modest, or upgrade the Alpaca plan.
10. **Reset the demo** on a schedule if you want a clean slate (delete non-admin users from
   the Admin page, or wipe the volume and start again), and say so in the site notice.
11. **Watch the activity log** for bursts of `login failed` / `account locked`, and the
    Overview for runaway bots. `docker stats` shows per-container memory against the limits.
12. **Keep images patched**: `docker compose pull && docker compose ... up --build -d`
    monthly (Postgres, Redis, nginx and Python base images).
13. **Run the host's Docker daemon rootless or with user namespaces** if you plan to let
    anyone write strategy code, and consider a separate VM for the whole stack.
14. **Uptime monitoring** on `/api/v1/health` (Cloudflare health checks, Uptime Kuma, …).
15. **Don't turn `VT_ALLOW_API_KEY_AUTH` on** unless you need script access; when you do,
    rotate `VT_API_KEY` afterwards.

## Configuration reference

| Variable | Default (demo) | |
|---|---|---|
| `VT_PUBLIC_ORIGIN` | required | `https://demo.example.com`; enforced on writes and the stream |
| `VT_CLIENT_IP_HEADER` | `CF-Connecting-IP` | where the visitor's address comes from |
| `VT_ADMIN_USERNAME` / `VT_ADMIN_PASSWORD` | `admin` / random | the first admin, created once |
| `VT_ALLOW_API_KEY_AUTH` | `false` | accept `VT_API_KEY` as the admin |
| `VT_COOKIE_SECURE` | on in prod | cookies over HTTPS only |
| `VT_DOCS_ENABLED` | `true` | `/api/v1/docs` |
| `VT_RATE_LIMIT_PER_MINUTE` | `600` | API requests per user |
| `VT_WS_MAX_PER_USER` | `4` | live-data connections per user |
| `VT_REDIS_PASSWORD`, `VT_POSTGRES_PASSWORD` | required | |
