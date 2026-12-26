# Raspberry Pi Internet Usage Monitor

A small, mobile-friendly web dashboard that tracks traffic on one of the Raspberry Pi's network interfaces (`eth0` by default): live speed, totals since reset, a speed history graph, and daily and monthly usage.

## Install

1. Copy this folder to your Raspberry Pi.
2. Make sure Docker Engine and the Docker Compose plugin are installed.
3. From this folder run:

```bash
docker compose up -d --build
```

4. Open `http://RASPBERRY_PI_IP:8787` from a device on your home network.

## Useful commands

```bash
docker compose logs -f
docker compose restart
docker compose down
docker compose up -d --build
docker inspect --format '{{.State.Health.Status}}' Internet-Data-Usage-Counter
```

## Configuration

Set these in `docker-compose.yml` under `environment`:

| Variable | Default | Meaning |
| --- | --- | --- |
| `INTERFACE` | `eth0` | Interface measured on first start. Later changes are made in the dashboard's Settings. |
| `PORT` | `8787` | Port the web server listens on. |
| `HOST` | `0.0.0.0` | Address the web server binds to. The Docker health check calls `127.0.0.1`, so keep a value that includes it. |
| `POLL_SECONDS` | `2` | How often the interface counters are read. |
| `FLUSH_SECONDS` | `30` | How often samples are written to SQLite (fewer writes = less SD-card wear). |
| `TZ` | `Asia/Kolkata` | Time zone for daily and monthly totals. |
| `DATA_DIR` | `/data` | Where the SQLite database is stored. |
| `DISPLAY_NAME` | `Internet Usage` | Dashboard title on first start. |

## Data persistence

SQLite data is stored as `usage.sqlite3` in the Docker volume `internetcounterdata`, mounted at `/data` in the container. It survives container rebuilds, restarts and `docker compose down`. `docker compose down -v` deletes the volume and all usage history.

To back it up, stop the container first. While it runs, recent usage is in `usage.sqlite3-wal`, so a copy of `usage.sqlite3` alone can be hours out of date. If another container also uses this volume, stop that one too.

```bash
docker compose stop
docker run --rm --entrypoint tar -v internetcounterdata:/data:ro internet-data-usage-counter:latest -C /data -cz . > internetcounterdata-backup.tar.gz
docker compose start
tar -tzf internetcounterdata-backup.tar.gz   # must list ./usage.sqlite3
```

To restore, which replaces the current data:

```bash
docker compose stop
docker run --rm -i --entrypoint sh -v internetcounterdata:/data internet-data-usage-counter:latest -c 'rm -f /data/usage.sqlite3* && tar -C /data -xz' < internetcounterdata-backup.tar.gz
docker compose start
```

The container runs as an unprivileged user (UID 1000). On start it makes `/data` owned by that user, so data created by an older, root-run version keeps working.

## How counters work

The app reads Linux `/sys/class/net/<interface>/statistics/rx_bytes` and `tx_bytes` every `POLL_SECONDS`. Live speed comes straight from those readings. The traffic deltas are kept in memory and written to SQLite in one transaction every `FLUSH_SECONDS`, and whenever the dashboard asks for history; pending samples are also written when the container stops.

- **Reset Usage** only moves the "since reset" baseline. Daily and monthly history is kept.
- **Reset All Data** deletes every total and all history for the selected interface.
- Daily and monthly totals roll over by calendar date in `TZ`.
- When the app starts again after being stopped, or you switch back to an interface, the traffic that passed in the meantime is added to the totals (the kernel counters kept counting). When exactly it happened is unknown, so it is spread evenly over the days in between and left off the speed graph.
- If the Pi itself rebooted while the app was stopped, the counters restarted from zero. Everything since boot is counted; traffic between the app stopping and the reboot cannot be recovered.

## Important limitations

- This measures traffic crossing the selected Raspberry Pi interface, not all devices on your router (unless their traffic passes through the Pi).
- The web UI has no login. Keep port 8787 on your trusted LAN or Tailscale network; do not expose it directly to the public internet. Requests that change data must come from the dashboard's own origin, which blocks other websites from resetting your data through your browser.
- `network_mode: host` is used so the app can see the host's network interfaces. If the dashboard shows no interfaces or "cannot read counters", uncomment the `/sys/class/net` volume in `docker-compose.yml`.

## Dashboard

- **Speed cards** show live and average speed in both Mbps (bytes/s × 8 ÷ 1,000,000) and MB/s (bytes/s ÷ 1,000,000).
- **Speed history graph**: 5 minutes to 24 hours, in Mbps or MB/s, line or filled area, auto or fixed scale. Points are placed by time, so periods when the app was stopped show as gaps. Seven days of samples are kept, aggregated to about 800 points per view. Hover, tap or use the arrow keys to read the exact speeds at a point. From the 30-minute range up, each point is an average over several samples, so its peak is shown too.
- **Peak and average speed** below the graph cover the selected range. The peak is the fastest single sample (`POLL_SECONDS` apart), not the highest averaged point. The average leaves out time when the app was not measuring.
- **Data usage**: totals since reset or over the last 1 minute to 24 hours. Since-reset totals come from the cumulative counters, so they are not limited by the seven-day sample retention.
- **Daily usage** for any month (kept for about 400 days) and **monthly usage** for the last 12 months (kept for 5 years).

### Settings

Open **Settings** in the dashboard to:

- change the dashboard name and the network interface (each interface keeps its own counters);
- choose which counter is Download and which is Upload (RX/TX), for interfaces that report traffic in the opposite direction;
- change the colours, title alignment, and upload a PNG, JPG, WEBP or SVG logo up to 500 KB.

Settings are stored in the SQLite database and persist across restarts. Graph style and scale are stored in your browser.

## Development

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements-dev.txt
.venv/bin/pytest
```

Run the app locally (on Linux, or point `INTERFACE` at an interface that exists):

```bash
DATA_DIR=./data .venv/bin/python app.py
```

The backend is `app.py` (Flask, served by waitress); the frontend is `templates/index.html`, `static/app.js` and `static/app.css`.
