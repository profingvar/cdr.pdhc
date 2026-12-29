# cdr.pdhc — multi-instance deploy

Five demonstrator CDRs share this codebase. Each instance is a distinct
compose project with its own port pair, container namespace, and pgdata
volume. Per platform-plan execution §3.

## Port plan

| Instance | App port | DB port | Compose project    | Subdomain          |
|----------|----------|---------|--------------------|--------------------|
| CDR1     | 9046     | 9045    | `cdr_pdhc_1`       | `cdr1.pdhc.se`     |
| CDR2     | 9146     | 9145    | `cdr_pdhc_2`       | `cdr2.pdhc.se`     |
| CDR3     | 9246     | 9245    | `cdr_pdhc_3`       | `cdr3.pdhc.se`     |
| CDR4     | 9346     | 9345    | `cdr_pdhc_4`       | `cdr4.pdhc.se`     |
| CDR5     | 9446     | 9445    | `cdr_pdhc_5`       | `cdr5.pdhc.se`     |

Each block separated by 100 so a Rule-16 kill-own-ports script can
never reach a sibling (Rule 22).

## Stamping a new instance

```bash
deploy/stamp.sh 3
# wrote deploy/instances/cdr3/.env
# next steps: fill secrets, SSO operator, nginx operator, git-only deploy
```

## Operator-owned steps (per platform-plan §3.2 / §3.3)

These are not Claude actions — every one needs the operator on the
macmini console or in a CI pipeline.

1. **SSO registration.** In `sso.pdhc/.env`, add:
   - `SSO_CLIENT_ID_CDR{N}=...`
   - `SSO_CLIENT_SECRET_CDR{N}=...`
   - `ALLOWED_CALLBACK_URLS` += `https://cdr{N}.pdhc.se/auth/callback`
   Restart sso.pdhc gracefully so the new client pair becomes valid.
2. **Reverse-proxy server block.** Add an nginx server block for
   `cdr{N}.pdhc.se` proxying to `127.0.0.1:{APP_PORT}`. Same TLS chain
   as the rest of `pdhc.se`. After reload, verify with
   `curl -Iv https://cdr{N}.pdhc.se/healthz`.
3. **Git-only deploy (INV-12, Martin 2026-12-29).** Every deploy to the
   Mac mini goes `GitHub main → Mac mini`, nothing else: in the
   instance's checkout run `git pull --ff-only`, then
   `docker-compose up -d --build --no-deps <app>` for that instance's
   app service. Never copy files, `scp` a tarball or extract a release
   over a live checkout, and never force-push or stash to make the pull
   succeed. The instance's `.env` (mode 600) stays next to
   `docker-compose.yml` and is never in git; `.env.bak*` and `*.pre*`
   copies are excluded by `.gitignore` and `.dockerignore`.
4. **First DB password.** Compose creates the DB on first init using
   the `.env` password. **Do not change it later** — Postgres only
   reads `POSTGRES_PASSWORD` on first init; subsequent compose-up runs
   ignore changes (the silent killer documented in `CLAUDE.md` §9).
   If the password ever needs rotation, `ALTER USER ... WITH PASSWORD`
   via the trust-rule side door, then update `.env`.

## Startup guard (DEBT-27, INV-04)

Since QC batch 2 the app refuses to start unless the instance's `.env`
has `AUTH_MODE=sso` (or no `AUTH_MODE`: the default is now `sso`), a
real `FLASK_SECRET_KEY` (not empty, not `dev-secret` / `change-me`...)
and a `DATABASE_URL` / `POSTGRES_PASSWORD` that is not empty and not
`change-me-in-production`. Check all three on cdr1, cdr2 and cdr3 BEFORE
pulling this change: a failing instance stops at boot with
`refusing to start (INV-04 fail-closed): ...` in `docker logs`.
`CDR_ENV=development` relaxes the guard and is for local machines only.

## Local-dev backwards compatibility

The original local-dev cdr.pdhc DB binds to port 9047 (not 9045).
Defaults in `docker-compose.yml` honour this when env is empty so
existing local workflows keep working. Stamped instances 1..5 always
go to the new 9046/9045 pair (and 9146/9145, etc).

## Per-instance shared dir

Historical (tarball era, superseded by the Git-only deploy above; the
live layout on the Mac mini is unverified here). Each instance had its
own `shared/` directory next to `current` per CLAUDE.md §7:
```
/usr/local/www/cdr{N}.pdhc/
├── current -> releases/<ts>
├── releases/...
└── shared/
    ├── gunicorn.pid
    └── logs/
```

## Backups

`server_backup_all.sh` should pg_dump all five CDR DBs after Phase 3.5
lands. See `cdr.pdhc/deploy/server_backup_all.diff` for the suggested
diff (operator applies on miserver).
