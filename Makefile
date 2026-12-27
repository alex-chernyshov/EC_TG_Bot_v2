MSG ?= auto

# --- Local development (uv) ---

install:
	uv sync

format:
	uv run ruff format .

fix:
	uv run ruff check --fix .

run_scheduler:
	uv run python entrypoints/scheduler.py

run_bot:
	uv run python entrypoints/bot.py

run_maintenance:
	uv run python entrypoints/maintenance.py

run_pi_client:
	uv run python entrypoints/start_pi_client.py

run_pi_server:
	uv run python entrypoints/start_pi_server.py

init_db:
	uv run python entrypoints/init_db.py

refresh_db:
	uv run python entrypoints/refresh_db.py

migrations:
	uv run alembic revision --autogenerate -m "$(MSG)"

migrate:
	uv run alembic upgrade head

downgrade:
	uv run alembic downgrade -1

# --- Droplet (docker-compose.yml) ---

docker_build:
	docker compose up -d --build

docker_stop:
	docker compose stop

# Pull latest code, apply migrations, rebuild and restart changed services.
# pi_server goes first and we wait one Pi heartbeat interval (10s by default) before restarting the scheduler,
# so it never reads a stale heartbeat left over from the restart and reports a false status change.
HEARTBEAT_SETTLE_SECONDS ?= 15

deploy:
	git pull --ff-only
	docker compose build
	docker compose up -d postgres
	docker compose run --rm bot alembic upgrade head
	docker compose up -d --wait pi_server
	sleep $(HEARTBEAT_SETTLE_SECONDS)
	docker compose up -d

# Bot-only deploy: pull, rebuild the image and force-recreate just the bot container.
# Skips migrations; scheduler and pi_server keep running on their current containers.
deploy_bot:
	git pull --ff-only
	docker compose build bot
	docker compose up -d --no-deps --force-recreate bot

# Also the first-time setup: migrations build the schema from an empty database.
docker_migrate:
	docker compose run --rm bot alembic upgrade head

ps:
	docker compose ps

logs_compact:
	docker compose logs -f bot scheduler pi_server

logs_all:
	docker compose logs -f

logs_bot:
	docker compose logs -f bot

logs-last-100:
	docker compose logs --tail=100

# --- Raspberry Pi (systemd, see systemd/) ---

PI_SERVICE = pi-client
UV ?= $(shell command -v uv 2>/dev/null || echo $(HOME)/.local/bin/uv)

# Changes made while the read-only overlay is on live in RAM and vanish on reboot, so refuse to make them.
_pi_writable:
	@if [ "$$(findmnt -n -o FSTYPE /)" = "overlay" ]; then \
		echo "Root filesystem is read-only (overlay). Run 'make pi_unprotect', reboot, then retry."; exit 1; fi

# One command for first install and every update: uv + deps, the service, the hardware watchdog, (re)start.
pi_up: _pi_writable
	@test -x "$(UV)" || curl -LsSf https://astral.sh/uv/install.sh | sh
	$(UV) sync --locked --no-default-groups --group pi
	sed -e "s|@USER@|$$(id -un)|g" -e "s|@APP_DIR@|$(CURDIR)|g" systemd/pi-client.service \
		| sudo tee /etc/systemd/system/$(PI_SERVICE).service >/dev/null
	sudo install -D -m 644 systemd/watchdog.conf /etc/systemd/system.conf.d/watchdog.conf
	sudo systemctl daemon-reexec
	sudo systemctl enable $(PI_SERVICE)
	sudo systemctl restart $(PI_SERVICE)

pi_down:
	sudo systemctl disable --now $(PI_SERVICE)

pi_restart:
	sudo systemctl restart $(PI_SERVICE)

# Pull latest code and reinstall/restart the client.
pi_deploy: _pi_writable
	git pull --ff-only
	$(MAKE) pi_up

pi_logs:
	journalctl -u $(PI_SERVICE) -f -n 100

pi_ps:
	systemctl status $(PI_SERVICE) --no-pager

# Read-only root: writes go to RAM, so a power cut can't corrupt the SD card. Takes effect after a reboot.
pi_protect:
	sudo raspi-config nonint enable_overlayfs
	@echo "Overlay enabled. Apply with: sudo reboot"

pi_unprotect:
	sudo raspi-config nonint disable_overlayfs
	@echo "Overlay disabled. Apply with: sudo reboot"

pi_temp:
	vcgencmd measure_temp
