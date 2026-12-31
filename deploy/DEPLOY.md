# Deploying FRIDAY 24/7 on a server

FRIDAY runs headless on any always-on Linux box (a small VPS, a home server,
or a Raspberry Pi) with `python main.py serve`. The trading core and the
browser dashboard/API start together; your laptop app window can then connect
to it remotely.

## 1. Install on the server

    git clone <this-repo> friday-app && cd friday-app
    python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
    cp .env.example .env

Edit `.env` on the server:

- `PAPER_TRADING=true` (keep it always on — live trading is not implemented)
- `FRIDAY_API_TOKEN=<a long random secret>` — required before exposing the
  API beyond localhost; the laptop must use the same token
- `FRIDAY_API_HOST=0.0.0.0` if you reach the server over a private network
  such as Tailscale (the default `127.0.0.1` keeps it on the box only)
- `FRIDAY_API_PORT=8765` (default)
- Nothing else: alerts are recorded in the database (there are no external
  alert keys to configure)

Run the checks, then start it in the foreground once to see it come up:

    .venv/bin/python main.py doctor
    .venv/bin/python main.py serve

## 2. Run it as a systemd service

Create `/etc/systemd/system/friday.service` (adjust paths and user):

    [Unit]
    Description=FRIDAY paper-trading core + API
    After=network-online.target
    Wants=network-online.target

    [Service]
    Type=simple
    User=friday
    WorkingDirectory=/opt/friday-app
    ExecStart=/opt/friday-app/.venv/bin/python main.py serve
    Restart=on-failure
    RestartSec=10

    [Install]
    WantedBy=multi-user.target

Then:

    sudo systemctl daemon-reload
    sudo systemctl enable --now friday
    sudo systemctl status friday
    journalctl -u friday -f        # live logs

Stop it with `sudo systemctl stop friday`. A clean stop (Ctrl+C on the
foreground run, or SIGTERM via systemctl) sends one final "FRIDAY stopped"
alert and saves all paper positions/stop-losses.

Health check: `curl http://127.0.0.1:8765/health` on the server should
answer `200`. With a token set, add the header
`-H "Authorization: Bearer <FRIDAY_API_TOKEN>"` to API calls.

## 3. Connect your laptop

On your laptop's copy of the repo, set in its `.env`:

    FRIDAY_SERVER=http://100.x.y.z:8765     # the server's Tailscale/private IP
    FRIDAY_API_TOKEN=<same token as the server>

Then run `python main.py app` — the window shows the server's live state
instead of starting a second core. The browser dashboard works too:
`http://<server>:8765/` (it asks for the token once and remembers it).

Only ever expose this over a private network (Tailscale/WireGuard) or
localhost. Never port-forward it to the public internet.

## 4. Backups

Trade history and paper positions live in one SQLite file (`friday.db` by
default, or `$DB_PATH`). Back it up regularly — the backup uses SQLite's
online-backup API, so it is safe while FRIDAY is running:

    ./deploy/backup.sh                      # ./backups/friday-<timestamp>.db
    ./deploy/backup.sh /path/to/other.db /path/to/backups

Backups older than 14 days are pruned automatically. Add it to cron on the
server if you like, e.g. `0 3 * * * cd /opt/friday-app && ./deploy/backup.sh`.
FRIDAY also writes one backup a day by itself (`daily-backup` agent into
`./backups/`, 14-day pruning). To restore, stop FRIDAY, then run
`python main.py restore backups/friday-<timestamp>.db` (a safety backup of
the current database is taken first), or replace `friday.db` with a backup
copy manually, and start again.

## 5. Updating

    cd /opt/friday-app
    git pull
    .venv/bin/pip install -r requirements.txt
    .venv/bin/python -m pytest -q     # should pass before restarting
    sudo systemctl restart friday

## 6. Troubleshooting

- **"Live trading is NOT implemented…"** on every command: `.env` is missing
  or `PAPER_TRADING=true` is not set on the server.
- **Browser dashboard loads but commands fail with 401:** the page token
  does not match `FRIDAY_API_TOKEN`; clear it in the browser and re-enter.
- **API unreachable from the laptop:** check `FRIDAY_API_HOST` (not
  `127.0.0.1` for remote access), the firewall/Tailscale ACLs, and that the
  service is active (`systemctl status friday`).
- **Laptop app says FRIDAY is not running:** the server may be down or the
  heartbeat is stale — check `journalctl -u friday`.
- **Price gaps in the weekly digest:** the server was asleep/offline or
  network-less during a session; see `python main.py holidays` for the
  calendars FRIDAY skips.
