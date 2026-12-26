import atexit
import logging
import math
import os
import signal
import sqlite3
import sys
import threading
import time
from contextlib import contextmanager
from datetime import datetime, time as dt_time, timedelta
from typing import Dict, List, Optional, Tuple
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from flask import Flask, jsonify, render_template, request

APP = Flask(__name__)
LOG = logging.getLogger('internet_usage')

DATA_DIR = os.environ.get('DATA_DIR', '/data')
DB_PATH = os.path.join(DATA_DIR, 'usage.sqlite3')
POLL_SECONDS = max(1, int(os.environ.get('POLL_SECONDS', '2')))
# Samples are kept in memory and written in one transaction this often, to
# reduce SQLite writes on Raspberry Pi SD cards. Live speed is unaffected.
FLUSH_SECONDS = max(POLL_SECONDS, int(os.environ.get('FLUSH_SECONDS', '30')))
TZ_NAME = os.environ.get('TZ', 'Asia/Kolkata')
HOST = os.environ.get('HOST', '0.0.0.0')
PORT = int(os.environ.get('PORT', '8787'))
SYS_NET = '/sys/class/net'
BOOT_ID_PATH = '/proc/sys/kernel/random/boot_id'
SAMPLE_RETENTION_SECONDS = 7 * 86400
CLEANUP_INTERVAL_SECONDS = 6 * 60 * 60
USAGE_RANGES = (0, 60, 180, 300, 600, 1800, 3600, 10800, 21600, 43200, 86400)
MAX_GRAPH_POINTS = 800
# After a longer pause than this between two samples, the speed is unknown.
MAX_SAMPLE_GAP_SECONDS = max(30, 3 * POLL_SECONDS)

LOCK = threading.RLock()
DISPLAY_NAME = os.environ.get('DISPLAY_NAME', 'Internet Usage')

DEFAULT_APPEARANCE = {
    'primary_color': '#34d399', 'accent_color': '#60a5fa',
    'background_color': '#0b1220', 'card_color': '#172438',
    'text_color': '#e5edf7', 'title_alignment': 'center',
    'logo_data': '', 'logo_width': '120',
}
COLOR_KEYS = {'primary_color', 'accent_color', 'background_color', 'card_color', 'text_color'}
LOGO_PREFIXES = ('data:image/png;base64,', 'data:image/jpeg;base64,',
                 'data:image/webp;base64,', 'data:image/svg+xml;base64,')

# Set when an old database still has the unused month_* columns and SQLite is
# too old to drop them; inserts must then still fill the NOT NULL month_key.
_LEGACY_MONTH_KEY = False


class Meter:
    """In-memory sampling state for the interface being measured.

    Counter deltas accumulate here and are written to SQLite by flush().
    last_rx/last_tx are None until the persisted baseline has been loaded;
    the first sample after that is a "catch-up" sample covering the time
    the app was stopped (or the interface was not selected).
    """

    def __init__(self, interface: str):
        self.interface = interface
        self.last_rx: Optional[int] = None
        self.last_tx: Optional[int] = None
        self.counter_id: Optional[str] = None
        self.dirty = False
        self.rate_rx = 0.0
        self.rate_tx = 0.0
        self.last_rate_ts: Optional[float] = None
        self.updated_at: Optional[str] = None
        self.counter_error: Optional[str] = None
        self.clear_pending()

    def clear_pending(self):
        self.pending_rx = 0
        self.pending_tx = 0
        self.pending_samples: List[Tuple[float, int, int]] = []
        self.pending_daily: Dict[str, List[int]] = {}
        self.pending_monthly: Dict[str, List[int]] = {}


METER = Meter(os.environ.get('INTERFACE', 'eth0'))


def local_now():
    try:
        return datetime.now(ZoneInfo(TZ_NAME))
    except Exception:
        return datetime.now()


def available_interfaces():
    try:
        return sorted(x for x in os.listdir(SYS_NET) if os.path.isdir(os.path.join(SYS_NET, x, 'statistics')))
    except OSError:
        return [METER.interface]


def read_interface_counters(interface=None):
    root = os.path.join(SYS_NET, interface or METER.interface, 'statistics')
    with open(os.path.join(root, 'rx_bytes')) as f:
        rx = int(f.read().strip())
    with open(os.path.join(root, 'tx_bytes')) as f:
        tx = int(f.read().strip())
    return rx, tx


def read_counter_id(interface) -> Optional[str]:
    """Identify the kernel counter being read. It changes when the Pi reboots
    or the interface is recreated, which both restart the counter from zero.
    None when it cannot be determined."""
    try:
        with open(BOOT_ID_PATH) as f:
            boot_id = f.read().strip()
        with open(os.path.join(SYS_NET, interface, 'ifindex')) as f:
            return f'{boot_id}:{f.read().strip()}'
    except OSError:
        return None


def counter_delta(current: int, previous: int, restarted: bool = False) -> int:
    """Bytes since the previous reading. A lower reading also means the kernel
    counter restarted (reboot, driver reload), so count from zero."""
    return current if restarted or current < previous else current - previous


def boot_timestamp() -> float:
    return time.time() - time.clock_gettime(time.CLOCK_BOOTTIME)


def split_by_day(since: Optional[str], now: datetime, rx: int, tx: int) -> List[Tuple[str, int, int]]:
    """Spread traffic evenly over the days between `since` and `now`.

    When the traffic really happened is unknown, so this is an estimate, but
    the parts always add up to exactly rx and tx.
    """
    today = now.strftime('%Y-%m-%d')
    try:
        start = datetime.fromisoformat(since).astimezone(now.tzinfo)
        # After a reboot the counter only covers the time since boot.
        start = max(start, datetime.fromtimestamp(boot_timestamp(), now.tzinfo))
    except (TypeError, ValueError):
        return [(today, rx, tx)]
    total = (now - start).total_seconds()
    if total <= 0:
        return [(today, rx, tx)]
    parts = []
    used_rx = used_tx = 0
    day = start.date()
    while day < now.date():
        midnight = datetime.combine(day + timedelta(days=1), dt_time.min, tzinfo=now.tzinfo)
        fraction = (midnight - start).total_seconds() / total
        upto_rx, upto_tx = int(rx * fraction), int(tx * fraction)
        parts.append((day.isoformat(), upto_rx - used_rx, upto_tx - used_tx))
        used_rx, used_tx = upto_rx, upto_tx
        day += timedelta(days=1)
    parts.append((today, rx - used_rx, tx - used_tx))
    return parts


@contextmanager
def connect():
    os.makedirs(DATA_DIR, exist_ok=True)
    con = sqlite3.connect(DB_PATH, timeout=10)
    con.execute('PRAGMA busy_timeout=10000')
    # Sync each commit: with a connection held open, closing no longer does it.
    con.execute('PRAGMA synchronous=FULL')
    con.row_factory = sqlite3.Row
    try:
        yield con
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


def hold_database_open():
    """Return an idle connection to keep open while the app runs.

    When the last connection closes, SQLite copies the write-ahead log into
    the database and deletes it. Without this, that would happen on every save
    and dashboard request. Requests and the sampler still use their own
    short-lived connections, so nothing is shared between threads.
    """
    con = sqlite3.connect(DB_PATH, timeout=10)
    # SQLite only opens the file on first use. fetchall() ends the read, so
    # this connection never holds back a checkpoint.
    con.execute('SELECT 1 FROM settings LIMIT 1').fetchall()
    return con


def upsert_setting(con, key, value):
    con.execute('INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                (key, str(value)))


def init_db():
    global DISPLAY_NAME, METER, _LEGACY_MONTH_KEY
    os.makedirs(DATA_DIR, exist_ok=True)
    # WAL improves reader/writer concurrency for the dashboard and sampler.
    with sqlite3.connect(DB_PATH, timeout=10) as bootstrap:
        bootstrap.execute('PRAGMA journal_mode=WAL')
        bootstrap.execute('PRAGMA busy_timeout=10000')
    with connect() as con:
        con.execute('CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)')
        con.execute('''CREATE TABLE IF NOT EXISTS usage_state (
            interface TEXT PRIMARY KEY, last_rx INTEGER NOT NULL, last_tx INTEGER NOT NULL,
            total_rx INTEGER NOT NULL DEFAULT 0, total_tx INTEGER NOT NULL DEFAULT 0,
            reset_rx INTEGER NOT NULL DEFAULT 0, reset_tx INTEGER NOT NULL DEFAULT 0,
            updated_at TEXT, reset_at TEXT, counter_id TEXT)''')
        con.execute('''CREATE TABLE IF NOT EXISTS usage_samples (
            interface TEXT NOT NULL, timestamp REAL NOT NULL,
            rx_bytes INTEGER NOT NULL DEFAULT 0, tx_bytes INTEGER NOT NULL DEFAULT 0)''')
        con.execute('CREATE INDEX IF NOT EXISTS idx_usage_samples_interface_time ON usage_samples(interface,timestamp)')
        con.execute('''CREATE TABLE IF NOT EXISTS usage_daily (
            interface TEXT NOT NULL, date_key TEXT NOT NULL,
            rx_bytes INTEGER NOT NULL DEFAULT 0, tx_bytes INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY(interface,date_key))''')
        con.execute('''CREATE TABLE IF NOT EXISTS usage_monthly (
            interface TEXT NOT NULL, month_key TEXT NOT NULL,
            rx_bytes INTEGER NOT NULL DEFAULT 0, tx_bytes INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY(interface, month_key))''')

        columns = {r['name'] for r in con.execute('PRAGMA table_info(usage_state)').fetchall()}
        if 'reset_at' not in columns:
            con.execute('ALTER TABLE usage_state ADD COLUMN reset_at TEXT')
        if 'counter_id' not in columns:
            con.execute('ALTER TABLE usage_state ADD COLUMN counter_id TEXT')
        con.execute('UPDATE usage_state SET reset_at=COALESCE(reset_at, updated_at, ?)', (local_now().isoformat(),))
        # Older versions kept unused per-month counters in usage_state;
        # usage_monthly is the source of truth, so drop them.
        _LEGACY_MONTH_KEY = False
        for column in ('month_key', 'month_rx', 'month_tx'):
            if column in columns:
                try:
                    con.execute(f'ALTER TABLE usage_state DROP COLUMN {column}')
                except sqlite3.OperationalError:
                    LOG.warning('SQLite %s cannot drop column %s; leaving it in place', sqlite3.sqlite_version, column)
                    if column == 'month_key':
                        _LEGACY_MONTH_KEY = True

        default_interface = METER.interface
        # Preserve data from the original single-interface database on upgrade.
        if con.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='state'").fetchone():
            row = con.execute('SELECT * FROM state WHERE id=1').fetchone()
            if row and not con.execute('SELECT 1 FROM usage_state WHERE interface=?', (default_interface,)).fetchone():
                insert_state_row(con, default_interface, row['last_rx'], row['last_tx'], row['updated_at'],
                                 totals=(row['total_rx'], row['total_tx'], row['reset_rx'], row['reset_tx']))
            if con.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='monthly'").fetchone():
                for m in con.execute('SELECT * FROM monthly').fetchall():
                    con.execute('INSERT OR IGNORE INTO usage_monthly(interface,month_key,rx_bytes,tx_bytes) VALUES(?,?,?,?)',
                                (default_interface, m['month_key'], m['rx_bytes'], m['tx_bytes']))

        defaults = [('interface', default_interface), ('display_name', DISPLAY_NAME),
                    ('download_counter', 'rx'), ('upload_counter', 'tx'), *DEFAULT_APPEARANCE.items()]
        for key, value in defaults:
            con.execute('INSERT OR IGNORE INTO settings(key,value) VALUES(?,?)', (key, str(value)))
        interface = con.execute("SELECT value FROM settings WHERE key='interface'").fetchone()['value']
        DISPLAY_NAME = con.execute("SELECT value FROM settings WHERE key='display_name'").fetchone()['value']
        ensure_interface_state(con, interface)
    with LOCK:
        METER = Meter(interface)


def insert_state_row(con, interface, last_rx, last_tx, timestamp, totals=(0, 0, 0, 0), counter_id=None):
    columns = 'interface,last_rx,last_tx,total_rx,total_tx,reset_rx,reset_tx,updated_at,reset_at,counter_id'
    values = [interface, last_rx, last_tx, *totals, timestamp, timestamp, counter_id]
    if _LEGACY_MONTH_KEY:
        columns += ',month_key'
        values.append(local_now().strftime('%Y-%m'))
    con.execute(f'INSERT INTO usage_state({columns}) VALUES({",".join("?" * len(values))})', values)


def ensure_interface_state(con, interface):
    if con.execute('SELECT 1 FROM usage_state WHERE interface=?', (interface,)).fetchone():
        return
    try:
        rx, tx = read_interface_counters(interface)
    except (OSError, ValueError):
        rx, tx = 0, 0
    insert_state_row(con, interface, rx, tx, local_now().isoformat(), counter_id=read_counter_id(interface))


def sample_once():
    """Read the interface counters once and accumulate the delta in memory."""
    with LOCK:
        meter = METER
        try:
            rx, tx = read_interface_counters(meter.interface)
        except (OSError, ValueError) as exc:
            if meter.counter_error is None:
                LOG.warning('Cannot read traffic counters for %s: %s', meter.interface, exc)
            meter.counter_error = str(exc)
            return False
        if meter.counter_error is not None:
            LOG.info('Traffic counters for %s are readable again', meter.interface)
            meter.counter_error = None

        now = local_now()
        mono = time.monotonic()
        counter_id = read_counter_id(meter.interface)
        catch_up = meter.last_rx is None
        last_sample_at = None
        if catch_up:
            with connect() as con:
                ensure_interface_state(con, meter.interface)
                row = con.execute('SELECT last_rx,last_tx,updated_at,counter_id FROM usage_state WHERE interface=?',
                                  (meter.interface,)).fetchone()
            meter.last_rx, meter.last_tx = int(row['last_rx']), int(row['last_tx'])
            meter.counter_id = row['counter_id']
            last_sample_at = row['updated_at']

        restarted = None not in (counter_id, meter.counter_id) and counter_id != meter.counter_id
        drx = counter_delta(rx, meter.last_rx, restarted)
        dtx = counter_delta(tx, meter.last_tx, restarted)
        if not catch_up and meter.last_rate_ts is not None:
            elapsed = mono - meter.last_rate_ts
            if elapsed > 0:
                meter.rate_rx = drx / elapsed
                meter.rate_tx = dtx / elapsed
        meter.last_rate_ts = mono
        meter.last_rx, meter.last_tx = rx, tx
        meter.counter_id = counter_id
        meter.updated_at = now.isoformat()
        meter.dirty = True

        meter.pending_rx += drx
        meter.pending_tx += dtx
        days = split_by_day(last_sample_at, now, drx, dtx) if catch_up else [(now.strftime('%Y-%m-%d'), drx, dtx)]
        for date_key, day_rx, day_tx in days:
            for bucket, key in ((meter.pending_daily, date_key), (meter.pending_monthly, date_key[:7])):
                totals = bucket.setdefault(key, [0, 0])
                totals[0] += day_rx
                totals[1] += day_tx
        # Traffic from a catch-up sample happened at an unknown time while the
        # app was stopped: count it in the totals, but keep it off the speed
        # graph, where it would show as one huge spike.
        if not catch_up:
            meter.pending_samples.append((now.timestamp(), drx, dtx))
        return True


def flush():
    """Write the accumulated in-memory deltas to SQLite in one transaction."""
    with LOCK:
        meter = METER
        if not meter.dirty:
            return
        interface = meter.interface
        with connect() as con:
            ensure_interface_state(con, interface)
            con.execute('''UPDATE usage_state SET last_rx=?,last_tx=?,total_rx=total_rx+?,total_tx=total_tx+?,
                updated_at=?,counter_id=? WHERE interface=?''',
                (meter.last_rx, meter.last_tx, meter.pending_rx, meter.pending_tx, meter.updated_at,
                 meter.counter_id, interface))
            con.executemany('INSERT INTO usage_samples(interface,timestamp,rx_bytes,tx_bytes) VALUES(?,?,?,?)',
                            [(interface, ts, rx, tx) for ts, rx, tx in meter.pending_samples])
            con.executemany('''INSERT INTO usage_daily(interface,date_key,rx_bytes,tx_bytes) VALUES(?,?,?,?)
                ON CONFLICT(interface,date_key) DO UPDATE SET rx_bytes=rx_bytes+excluded.rx_bytes,
                tx_bytes=tx_bytes+excluded.tx_bytes''',
                [(interface, key, rx, tx) for key, (rx, tx) in meter.pending_daily.items()])
            con.executemany('''INSERT INTO usage_monthly(interface,month_key,rx_bytes,tx_bytes) VALUES(?,?,?,?)
                ON CONFLICT(interface,month_key) DO UPDATE SET rx_bytes=rx_bytes+excluded.rx_bytes,
                tx_bytes=tx_bytes+excluded.tx_bytes''',
                [(interface, key, rx, tx) for key, (rx, tx) in meter.pending_monthly.items()])
        meter.clear_pending()
        meter.dirty = False


def cleanup_history():
    """Prune old high-resolution samples and long-term aggregates."""
    now = local_now()
    sample_cutoff = now.timestamp() - SAMPLE_RETENTION_SECONDS
    daily_cutoff = (now.date() - timedelta(days=400)).strftime('%Y-%m-%d')
    monthly_cutoff = (now.date().replace(day=1) - timedelta(days=5 * 365)).strftime('%Y-%m')
    with LOCK:
        with connect() as con:
            con.execute('DELETE FROM usage_samples WHERE timestamp<?', (sample_cutoff,))
            con.execute('DELETE FROM usage_daily WHERE date_key<?', (daily_cutoff,))
            con.execute('DELETE FROM usage_monthly WHERE month_key<?', (monthly_cutoff,))


def sampler():
    # Schedule against monotonic time so processing delays do not accumulate drift.
    next_sample = time.monotonic()
    last_flush = next_sample
    last_cleanup = float('-inf')
    while True:
        try:
            sample_once()
        except Exception:
            LOG.exception('Sampling failed')
        now_mono = time.monotonic()
        if now_mono - last_flush >= FLUSH_SECONDS:
            last_flush = now_mono
            try:
                flush()
            except Exception:
                LOG.exception('Writing samples to the database failed; will retry')
        if now_mono - last_cleanup >= CLEANUP_INTERVAL_SECONDS:
            last_cleanup = now_mono
            try:
                cleanup_history()
            except Exception:
                LOG.exception('History cleanup failed')
        next_sample += POLL_SECONDS
        delay = next_sample - time.monotonic()
        if delay > 0:
            time.sleep(delay)
        else:
            # If the process was paused or overloaded, avoid a burst of catch-up reads.
            next_sample = time.monotonic()


def error(message, status):
    return jsonify({'error': message}), status


@APP.before_request
def protect_writes():
    """Block cross-site requests that change data (CSRF).

    Requiring a JSON body means a browser must send a CORS preflight for any
    cross-origin request, which this app never approves. The Origin check
    covers browsers that send one anyway.
    """
    if request.method not in ('POST', 'PUT', 'PATCH', 'DELETE'):
        return None
    if not request.is_json:
        return error('Requests that change data must send a JSON body.', 415)
    origin = request.headers.get('Origin')
    if origin and urlsplit(origin).netloc != request.host:
        return error('Cross-site requests are not allowed.', 403)
    return None


@APP.get('/')
def index():
    return render_template('index.html', interface=METER.interface, display_name=DISPLAY_NAME,
                           poll_seconds=POLL_SECONDS)


def read_appearance(con):
    values = {r['key']: r['value'] for r in con.execute('SELECT key,value FROM settings').fetchall()}
    result = dict(DEFAULT_APPEARANCE)
    result.update({k: values[k] for k in result if k in values})
    return result


def read_counter_mapping(con):
    mapping = {r['key']: r['value'] for r in con.execute(
        "SELECT key,value FROM settings WHERE key IN ('download_counter','upload_counter')").fetchall()}
    return mapping.get('download_counter', 'rx'), mapping.get('upload_counter', 'tx')


@APP.get('/api/interfaces')
def interfaces():
    with connect() as con:
        appearance = read_appearance(con)
        download_counter, upload_counter = read_counter_mapping(con)
    return jsonify({'interfaces': available_interfaces(), 'selected': METER.interface, 'display_name': DISPLAY_NAME,
                    'download_counter': download_counter, 'upload_counter': upload_counter,
                    'appearance': appearance})


def is_hex_color(value):
    return len(value) == 7 and value.startswith('#') and all(c in '0123456789abcdefABCDEF' for c in value[1:])


@APP.post('/api/settings')
def save_settings():
    global DISPLAY_NAME, METER
    data = request.get_json(silent=True) or {}
    new_interface = str(data.get('interface', METER.interface)).strip()
    new_name = str(data.get('display_name', DISPLAY_NAME)).strip()[:48] or 'Internet Usage'
    download_counter = str(data.get('download_counter', 'rx')).lower()
    upload_counter = str(data.get('upload_counter', 'tx')).lower()
    if download_counter not in ('rx', 'tx') or upload_counter not in ('rx', 'tx') or download_counter == upload_counter:
        return error('Choose RX for one direction and TX for the other.', 400)
    appearance = {}
    for key in COLOR_KEYS:
        if key in data:
            value = str(data[key]).strip()
            if not is_hex_color(value):
                return error(f'Invalid color value for {key}', 400)
            appearance[key] = value
    if 'title_alignment' in data:
        alignment = str(data['title_alignment'])
        if alignment not in ('left', 'center', 'right'):
            return error('Invalid title alignment', 400)
        appearance['title_alignment'] = alignment
    if 'logo_width' in data:
        try:
            width = max(40, min(320, int(data['logo_width'])))
        except (TypeError, ValueError):
            return error('Invalid logo width', 400)
        appearance['logo_width'] = str(width)
    if 'logo_data' in data:
        logo = str(data['logo_data'] or '')
        if logo and (not logo.startswith(LOGO_PREFIXES) or len(logo) > 700000):
            return error('Logo must be PNG, JPG, WEBP or SVG and under 500 KB', 400)
        appearance['logo_data'] = logo
    if new_interface not in available_interfaces():
        return error('Selected network interface is not available', 400)
    with LOCK:
        # Record the old interface's traffic before switching so its totals are kept.
        sample_once()
        flush()
        with connect() as con:
            ensure_interface_state(con, new_interface)
            upsert_setting(con, 'interface', new_interface)
            upsert_setting(con, 'display_name', new_name)
            upsert_setting(con, 'download_counter', download_counter)
            upsert_setting(con, 'upload_counter', upload_counter)
            for key, value in appearance.items():
                upsert_setting(con, key, value)
        if new_interface != METER.interface:
            # The new meter loads this interface's saved baseline on its first sample.
            METER = Meter(new_interface)
        DISPLAY_NAME = new_name
    with connect() as con:
        saved_appearance = read_appearance(con)
    return jsonify({'ok': True, 'interface': METER.interface, 'display_name': DISPLAY_NAME,
                    'download_counter': download_counter, 'upload_counter': upload_counter,
                    'appearance': saved_appearance})


@APP.get('/api/status')
def status():
    with LOCK:
        meter = METER
        with connect() as con:
            row = con.execute('SELECT * FROM usage_state WHERE interface=?', (meter.interface,)).fetchone()
        pending_rx, pending_tx = meter.pending_rx, meter.pending_tx
        rate_rx, rate_tx = meter.rate_rx, meter.rate_tx
        updated_at = meter.updated_at
        counter_error = meter.counter_error
    if row is None:
        return error('Usage database is not initialized', 500)
    reset_at = row['reset_at'] or row['updated_at']
    try:
        elapsed_since_reset = max(1.0, (local_now() - datetime.fromisoformat(reset_at)).total_seconds())
    except (TypeError, ValueError):
        elapsed_since_reset = 1.0
    rx_since_reset = max(0, int(row['total_rx']) + pending_rx - int(row['reset_rx']))
    tx_since_reset = max(0, int(row['total_tx']) + pending_tx - int(row['reset_tx']))
    return jsonify({'interface': meter.interface, 'display_name': DISPLAY_NAME,
                    'rx_bps': rate_rx, 'tx_bps': rate_tx,
                    'average_rx_bps': rx_since_reset / elapsed_since_reset,
                    'average_tx_bps': tx_since_reset / elapsed_since_reset,
                    'rx_since_reset': rx_since_reset, 'tx_since_reset': tx_since_reset,
                    'reset_at': reset_at, 'updated_at': updated_at or row['updated_at'],
                    'poll_seconds': POLL_SECONDS, 'counter_error': counter_error})


def speed_history(con, interface, start, bucket_seconds):
    """Group the samples since `start` into graph points and total their bytes.

    Each sample's speed is its bytes divided by the time since the sample
    before it. The first sample after a pause counts in the totals but not in
    the speeds, because the time its traffic took is unknown.
    """
    row = con.execute('SELECT MAX(timestamp) AS previous FROM usage_samples WHERE interface=? AND timestamp<?',
                      (interface, start)).fetchone()
    previous = row['previous']
    points = []
    bucket = None
    rx_bytes = tx_bytes = 0
    timed_rx = timed_tx = timed_seconds = 0
    for timestamp, rx, tx in con.execute('''SELECT timestamp,rx_bytes,tx_bytes FROM usage_samples
            WHERE interface=? AND timestamp>=? ORDER BY timestamp''', (interface, start)):
        rx_bytes += rx
        tx_bytes += tx
        gap = POLL_SECONDS if previous is None else timestamp - previous
        previous = timestamp
        if gap > MAX_SAMPLE_GAP_SECONDS:
            continue
        # Two readings almost at once would turn a few packets into a huge speed.
        gap = max(gap, 0.5)
        timed_rx += rx
        timed_tx += tx
        timed_seconds += gap
        index = int((timestamp - start) / bucket_seconds)
        if index != bucket:
            bucket = index
            point = {'time': start + (index + 1) * bucket_seconds, 'rx': 0, 'tx': 0,
                     'peak_rx': 0, 'peak_tx': 0, 'seconds': 0}
            points.append(point)
        point['rx'] += rx
        point['tx'] += tx
        point['seconds'] += gap
        point['peak_rx'] = max(point['peak_rx'], rx / gap)
        point['peak_tx'] = max(point['peak_tx'], tx / gap)
    for point in points:
        seconds = point.pop('seconds')
        point['rx'] /= seconds
        point['tx'] /= seconds
    return {'rx_bytes': rx_bytes, 'tx_bytes': tx_bytes, 'samples': points,
            'average_rx': timed_rx / timed_seconds if timed_seconds else 0,
            'average_tx': timed_tx / timed_seconds if timed_seconds else 0}


@APP.get('/api/usage')
def usage_history():
    try:
        seconds = int(request.args.get('seconds', '0'))
    except (TypeError, ValueError):
        return error('Invalid time range', 400)
    if seconds not in USAGE_RANGES:
        return error('Unsupported time range', 400)
    flush()
    now = local_now().timestamp()
    interface = METER.interface
    with connect() as con:
        state = con.execute('''SELECT COALESCE(reset_at,updated_at) AS reset_at,total_rx,total_tx,reset_rx,reset_tx
            FROM usage_state WHERE interface=?''', (interface,)).fetchone()
        if state is None:
            return error('Usage database is not initialized', 500)
        if seconds == 0:
            # The cumulative counters give these totals, including traffic
            # recorded while the app was stopped. The dashboard shows no graph
            # for them, so don't read what could be seven days of samples.
            return jsonify({'interface': interface, 'end': now, 'samples': [],
                            'start': datetime.fromisoformat(state['reset_at']).timestamp(),
                            'rx_bytes': max(0, int(state['total_rx']) - int(state['reset_rx'])),
                            'tx_bytes': max(0, int(state['total_tx']) - int(state['reset_tx']))})
        start = now - seconds
        # Whole multiples of POLL_SECONDS, so every bucket holds the same number of samples.
        bucket_seconds = float(POLL_SECONDS * max(1, math.ceil((now - start) / MAX_GRAPH_POINTS / POLL_SECONDS)))
        history = speed_history(con, interface, start, bucket_seconds)
    for point in history['samples']:
        point['time'] = min(now, point['time'])
    return jsonify({'interface': interface, 'start': start, 'end': now, 'bucket_seconds': bucket_seconds, **history})


@APP.get('/api/daily')
def daily_usage():
    month = request.args.get('month', local_now().strftime('%Y-%m'))
    try:
        first_day = datetime.strptime(month + '-01', '%Y-%m-%d').date()
    except ValueError:
        return error('Invalid calendar month', 400)
    next_month = (first_day.replace(day=28) + timedelta(days=4)).replace(day=1)
    flush()
    with connect() as con:
        rows = con.execute('''SELECT date_key,rx_bytes,tx_bytes FROM usage_daily
            WHERE interface=? AND date_key>=? AND date_key<? ORDER BY date_key''',
            (METER.interface, first_day.isoformat(), next_month.isoformat())).fetchall()
    return jsonify({'month': month, 'days': [{'date': r['date_key'], 'rx_bytes': int(r['rx_bytes']),
                                              'tx_bytes': int(r['tx_bytes'])} for r in rows]})


@APP.get('/api/monthly')
def monthly_usage():
    flush()
    with connect() as con:
        rows = con.execute('''SELECT month_key,rx_bytes,tx_bytes FROM usage_monthly
            WHERE interface=? ORDER BY month_key DESC LIMIT 12''', (METER.interface,)).fetchall()
    return jsonify({'months': [{'month': r['month_key'], 'rx_bytes': int(r['rx_bytes']),
                                'tx_bytes': int(r['tx_bytes'])} for r in rows]})


@APP.post('/api/reset')
def reset():
    """Start the since-reset totals from now. History is kept."""
    with LOCK:
        sample_once()
        flush()
        reset_time = local_now().isoformat()
        with connect() as con:
            row = con.execute('SELECT total_rx,total_tx FROM usage_state WHERE interface=?',
                              (METER.interface,)).fetchone()
            if row is None:
                return error('Usage database is not initialized', 500)
            con.execute('UPDATE usage_state SET reset_rx=?, reset_tx=?, reset_at=? WHERE interface=?',
                        (int(row['total_rx']), int(row['total_tx']), reset_time, METER.interface))
    return jsonify({'ok': True, 'reset_at': reset_time})


@APP.post('/api/reset-all')
def reset_all():
    """Clear all stored usage and history for the currently selected interface."""
    with LOCK:
        meter = METER
        interface = meter.interface
        try:
            rx, tx = read_interface_counters(interface)
        except (OSError, ValueError) as exc:
            return error(f'Cannot read interface counters: {exc}', 503)
        counter_id = read_counter_id(interface)
        now = local_now()
        reset_time = now.isoformat()
        with connect() as con:
            ensure_interface_state(con, interface)
            con.execute('''UPDATE usage_state SET last_rx=?,last_tx=?,total_rx=0,total_tx=0,
                reset_rx=0,reset_tx=0,updated_at=?,reset_at=?,counter_id=? WHERE interface=?''',
                (rx, tx, reset_time, reset_time, counter_id, interface))
            con.execute('DELETE FROM usage_samples WHERE interface=?', (interface,))
            con.execute('DELETE FROM usage_daily WHERE interface=?', (interface,))
            con.execute('DELETE FROM usage_monthly WHERE interface=?', (interface,))
            con.execute('INSERT INTO usage_daily(interface,date_key,rx_bytes,tx_bytes) VALUES(?,?,0,0)',
                        (interface, now.strftime('%Y-%m-%d')))
            con.execute('INSERT INTO usage_monthly(interface,month_key,rx_bytes,tx_bytes) VALUES(?,?,0,0)',
                        (interface, now.strftime('%Y-%m')))
        meter.clear_pending()
        meter.dirty = False
        meter.last_rx, meter.last_tx = rx, tx
        meter.counter_id = counter_id
        meter.rate_rx = meter.rate_tx = 0.0
        meter.last_rate_ts = time.monotonic()
        meter.updated_at = reset_time
    return jsonify({'ok': True, 'reset_at': reset_time, 'cleared': 'all_usage_history'})


@APP.get('/health')
def health():
    try:
        read_interface_counters()
        return jsonify({'ok': True, 'interface': METER.interface})
    except (OSError, ValueError) as e:
        return jsonify({'ok': False, 'interface': METER.interface, 'error': str(e)}), 503


def main():
    from waitress import serve

    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(name)s: %(message)s')
    init_db()
    held_open = hold_database_open()
    # On shutdown (docker stop sends SIGTERM), write pending samples and then
    # close, which merges the write-ahead log. atexit runs these last to first.
    atexit.register(held_open.close)
    atexit.register(flush)
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    threading.Thread(target=sampler, name='sampler', daemon=True).start()
    LOG.info('Measuring %s every %ss on http://%s:%s', METER.interface, POLL_SECONDS, HOST, PORT)
    serve(APP, host=HOST, port=PORT, threads=8)


if __name__ == '__main__':
    main()
