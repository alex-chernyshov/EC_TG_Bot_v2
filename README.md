# Power Status App

![System design](docs/system_design.png)

Telegram bot and heartbeat pipeline that tells users when the power (and the building generator) goes on or off.

A Raspberry Pi plugged into the mains sends a heartbeat every few seconds. When the power goes out, the Pi goes dark, the
heartbeats stop, and the bot notifies subscribers. A second Pi on the generator line works the same way.

## How it works

Four processes share one Postgres database. They never talk to each other directly, only through the DB.

| Process     | Runs on       | What it does                                                                        |
|-------------|---------------|-------------------------------------------------------------------------------------|
| `pi_client` | each Pi       | `GET http://DROPLET_IP:DROPLET_PORT/heartbeat?label=` with a Bearer token            |
| `pi_server` | droplet       | FastAPI app that upserts one `heartbeat` row per `label`, stamped with server time  |
| `scheduler` | droplet       | Every N s marks each label on/off by heartbeat age and writes `statuses` on change  |
| `bot`       | droplet       | Telegram UI, and broadcasts `POWER` status changes to subscribed users             |

`HEARTBEAT_LABEL` on each Pi must be exactly one of `POWER` or `GENERATOR` (`src/enums.py`). Generator status is not
pushed; users check it on demand.

```
 Pi (POWER) ─┐
             ├─ HTTP :5566 ─► pi_server ─► Postgres ◄─ scheduler
 Pi (GEN) ───┘                               ▲
                                             └──── bot ◄─► Telegram
```

## Tech stack

Python 3.14, uv, FastAPI + Uvicorn, python-telegram-bot, SQLAlchemy (async) + asyncpg, Alembic, Loguru, Docker Compose,
Ruff.

## Repository layout

```
docker/Dockerfile        # single image for every droplet process (DEPS_GROUP build arg picks deps)
docker-compose.yml       # droplet stack: postgres, bot, scheduler, pi_server
systemd/                 # Raspberry Pi: pi_client service template + hardware watchdog config
pyproject.toml, uv.lock  # dependencies; groups: server, pi, dev
entrypoints/             # runnable scripts (always start processes from here)
src/bot/                 # Telegram handlers, jobs, keyboards, lang packs
src/pi_server/           # heartbeat API
src/pi_client/           # heartbeat sender
src/scheduler/           # power status detector
src/db/                  # models, init/refresh helpers
alembic/                 # migrations
```

## Configuration

All config lives in a `.env` file in the repo root (gitignored). Start from the template:

```bash
cp .env_example .env
```

The template is split into droplet, shared, and Pi sections. Each machine only needs its own section, but an extra
variable does no harm.

| Variable                                  | Where   | Notes                                                       |
|-------------------------------------------|---------|-------------------------------------------------------------|
| `POSTGRES_PASSWORD`                       | droplet | required                                                    |
| `POSTGRES_IMAGE_TAG`                      | droplet | **pin the major version** (e.g. `18`), see below            |
| `TELEGRAM_TOKEN`                          | droplet | required, from BotFather                                    |
| `PI_SERVER_PORT`                          | droplet | public heartbeat port, default `5566`                       |
| `LISTEN_HEARTBEAT_INTERVAL_SECONDS`       | droplet | scheduler tick, default `10`                                |
| `BOT_NOTIFICATION_POLL_INTERVAL_SECONDS`  | droplet | default `60`                                                |
| `HEARTBEAT_TOKEN`                         | both    | must be identical everywhere; auth is off if empty          |
| `DROPLET_IP`, `DROPLET_PORT`              | Pi      | where `pi_server` is reachable                              |
| `HEARTBEAT_LABEL`                         | Pi      | `POWER` or `GENERATOR`                                      |
| `SEND_HEARTBEAT_INTERVAL_SECONDS`         | Pi      | default `10`; keep it ≤ the scheduler interval              |

Optional tuning (not in the template): `LOG_LEVEL`, `LOGURU_COLORIZE`, `HEARTBEAT_PATH`, `HEARTBEAT_TIMEOUT`,
`BOT_NOTIF_RATE_LIMIT_PER_SEC`, `BOT_NOTIF_MAX_CONCURRENCY`, `BOT_BUTTON_RATE_LIMIT_PER_SEC`.

Containers get `.env` through `env_file` at runtime. It is never copied into an image (`.dockerignore`).

## Droplet deployment

Prerequisites: Docker Engine with the Compose plugin, `make`, `git`. The pi_server port (`5566`) must be open in the
firewall. Postgres stays bound to `127.0.0.1`.

### First time

```bash
git clone <repo-url> EC_TG_Bot_v2 && cd EC_TG_Bot_v2
cp .env_example .env && nano .env   # fill droplet + shared sections
make docker_migrate                 # start postgres, build the schema with `alembic upgrade head`
make docker_build                   # build and start everything
make logs_compact
```

> **Created the tables with `init_db.py` instead?** `create_all` builds the same schema but doesn't create the
> `alembic_version` table, so the next `alembic upgrade head` would try to create the tables again. Mark the DB as
> up to date once: `docker compose run --rm bot alembic stamp head`
>
> A DB stamped with a pre-squash revision (`8d30a0731ba0`, `eec23e5109cc`, `d5825fe9e5af`) fails with
> "Can't locate revision". If its schema is current, re-stamp it: `docker compose run --rm bot alembic stamp --purge head`

### Restoring data from a dump

`db_dumps/<date>/*.sql` are data-only `INSERT` dumps. Their columns match the current schema. Load them into a
database already at Alembic head. Skip `alembic_version.sql`: it points at a revision from before the migrations were
squashed, which no longer exists. Then move the id sequences past the restored rows, or the next insert fails with a
duplicate key:

```bash
for t in users statuses heartbeat; do
  docker compose exec -T postgres sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -v ON_ERROR_STOP=1' < db_dumps/15_05_2026/$t.sql
done
docker compose exec -T postgres sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB"' <<'SQL'
SELECT setval(pg_get_serial_sequence('statuses', 'id'), COALESCE(MAX(id), 1)) FROM statuses;
SELECT setval(pg_get_serial_sequence('heartbeat', 'id'), COALESCE(MAX(id), 1)) FROM heartbeat;
SQL
```

### Updating

```bash
make deploy    # git pull, build, alembic upgrade head, restart changed containers
```

### Day-to-day

```bash
make ps                # container status
make logs_compact      # follow bot/scheduler/pi_server
make logs-last-100
make docker_stop
make docker_migrate    # apply migrations only
```

Every service has `restart: unless-stopped`, so the stack comes back after crashes and droplet reboots.

### Maintenance mode

Run the stub bot that tells users "maintenance in progress", for example during a long migration:

```bash
docker compose stop bot
docker compose run -d --rm --name maintenance bot python entrypoints/maintenance.py
# ...do the work...
docker stop maintenance && docker compose up -d bot
```

### Postgres version

`POSTGRES_IMAGE_TAG=latest` will eventually pull a new major version, and that version can't open the old data
directory. Check what you're running and pin it in `.env`:

```bash
docker compose exec postgres postgres --version   # e.g. "postgres (PostgreSQL) 18.1" -> POSTGRES_IMAGE_TAG=18
```

## Raspberry Pi deployment

Each Pi runs `pi_client` as a systemd service, `pi-client`, installed from `systemd/pi-client.service`. One command
sets everything up, and the same command applies updates:

- **Restarts:** `Restart=always`, with no limit on attempts. The service is enabled, so it starts on every boot.
- **Health check:** systemd's watchdog. The client pings systemd on every loop iteration, and if it goes silent for
  60s systemd kills and restarts it.
- **Hardware watchdog:** if the whole Pi hangs, the board resets itself.
- **Read-only root (`make pi_protect`):** all writes go to RAM, so a power cut, even several in a row during boot,
  can't corrupt the SD card. Every boot starts from the same clean state.

The Pis are the power sensors and lose power on every outage, so the SD card has to survive power being pulled at any
moment. That's why they don't use Docker: its storage driver can't run on a read-only overlay root, and it adds
writes and start-up time to every boot.

### First time

```bash
# 1. Get the code and configure
sudo apt install -y git make
git clone <repo-url> EC_TG_Bot_v2 && cd EC_TG_Bot_v2
cp .env_example .env && nano .env  # fill the Pi + shared sections; HEARTBEAT_LABEL=POWER or GENERATOR

# 2. Install and start (installs uv and Python on first run; asks for sudo)
make pi_up
make pi_logs     # expect "Heartbeat sent. Status code: 200"

# 3. Make the SD card power-cut proof
make pi_protect
sudo reboot
```

After the reboot, `findmnt /` shows `overlay`. Anything you change on the Pi from now on is lost at the next reboot.
That's by design.

### Day-to-day

```bash
make pi_logs     # follow the logs (journalctl)
make pi_ps       # service status
make pi_restart
make pi_down     # stop and disable (comes back on the next boot while the overlay is on)
make pi_temp     # CPU temperature
```

### Updating

`pi_up`/`pi_deploy` refuse to run while the overlay is on, because their changes would be gone after a reboot:

```bash
make pi_unprotect && sudo reboot
make pi_deploy                     # git pull + uv sync + reinstall the unit + restart
make pi_protect && sudo reboot
```

The same goes for `apt upgrade`, Wi-Fi changes, and anything else you want to keep.

### Migrating from Docker

On a Pi that still runs the old `pi_client` container, stop it **before** pulling, while the old Makefile still has
the Docker targets:

```bash
make pi_down                                   # old target: docker compose down
sudo systemctl disable --now docker containerd # Docker isn't needed on the Pi anymore
git pull --ff-only
make pi_up
```

`make pi_up` overwrites a leftover `/etc/systemd/system/pi-client.service` from before the Docker setup.

## Local development

Requires [uv](https://docs.astral.sh/uv/). It installs the right Python (from `.python-version`) on its own.

```bash
uv sync              # creates .venv with all dependency groups
cp .env_example .env
docker compose up -d postgres
make migrate         # alembic upgrade head
make run_pi_server   # / run_scheduler / run_bot / run_pi_client
```

Dependencies:

```bash
uv add --group server <pkg>   # droplet-side dependency
uv add --group pi <pkg>       # pi_client dependency
uv add <pkg>                  # needed by both
uv lock --upgrade             # bump everything within constraints
```

Commit `uv.lock`. Docker builds use `uv sync --locked` and fail if the lockfile is stale.

Lint/format: `make fix`, `make format`. Migrations: `make migrations MSG="describe change"`, `make migrate`,
`make downgrade`.
