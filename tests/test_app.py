import os
import sqlite3
import sys
from contextlib import contextmanager
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app as usage_app  # noqa: E402

TZ = ZoneInfo('Asia/Kolkata')
JSON = {'Content-Type': 'application/json'}


class FakeSys:
    """A fake /sys/class/net with writable rx/tx counters."""

    def __init__(self, root):
        self.root = root

    def set(self, interface, rx, tx):
        stats = self.root / interface / 'statistics'
        stats.mkdir(parents=True, exist_ok=True)
        (stats / 'rx_bytes').write_text(f'{rx}\n')
        (stats / 'tx_bytes').write_text(f'{tx}\n')


class Clock:
    def __init__(self, start):
        self.now = start

    def __call__(self):
        return self.now

    def advance(self, **kwargs):
        self.now += timedelta(**kwargs)


@pytest.fixture
def env(tmp_path, monkeypatch):
    sysfs = FakeSys(tmp_path / 'sys')
    sysfs.set('eth0', 1000, 500)
    sysfs.set('wlan0', 0, 0)
    clock = Clock(datetime(2026, 3, 31, 23, 59, 0, tzinfo=TZ))
    monkeypatch.setattr(usage_app, 'SYS_NET', str(sysfs.root))
    monkeypatch.setattr(usage_app, 'DATA_DIR', str(tmp_path / 'data'))
    monkeypatch.setattr(usage_app, 'DB_PATH', str(tmp_path / 'data' / 'usage.sqlite3'))
    monkeypatch.setattr(usage_app, 'local_now', clock)
    monkeypatch.setattr(usage_app, 'METER', usage_app.Meter('eth0'))
    usage_app.init_db()
    usage_app.APP.config['TESTING'] = True
    return sysfs, clock, usage_app.APP.test_client()


def db_rows(sql, *args):
    con = sqlite3.connect(usage_app.DB_PATH)
    con.row_factory = sqlite3.Row
    try:
        return con.execute(sql, args).fetchall()
    finally:
        con.close()


def test_counter_delta_handles_counter_reset():
    assert usage_app.counter_delta(1500, 1000) == 500
    assert usage_app.counter_delta(1000, 1000) == 0
    # Lower reading = kernel counter restarted (e.g. reboot): count from zero.
    assert usage_app.counter_delta(300, 1000) == 300


def test_samples_accumulate_and_flush(env):
    sysfs, clock, client = env
    usage_app.sample_once()  # loads the baseline (1000, 500)
    for rx, tx in ((2000, 700), (5000, 1000)):
        clock.advance(seconds=2)
        sysfs.set('eth0', rx, tx)
        usage_app.sample_once()

    # Status includes pending, unflushed traffic.
    status = client.get('/api/status').get_json()
    assert status['rx_since_reset'] == 4000
    assert status['tx_since_reset'] == 500
    assert db_rows('SELECT total_rx FROM usage_state')[0]['total_rx'] == 0

    usage_app.flush()
    state = db_rows('SELECT * FROM usage_state WHERE interface=?', 'eth0')[0]
    assert (state['total_rx'], state['total_tx'], state['last_rx']) == (4000, 500, 5000)
    assert len(db_rows('SELECT * FROM usage_samples')) == 2
    assert client.get('/api/status').get_json()['rx_since_reset'] == 4000


def test_counter_reset_after_reboot_counts_new_traffic(env):
    sysfs, clock, _ = env
    usage_app.sample_once()
    clock.advance(seconds=2)
    sysfs.set('eth0', 300, 100)  # counters restarted below the last reading
    usage_app.sample_once()
    usage_app.flush()
    state = db_rows('SELECT total_rx,total_tx FROM usage_state')[0]
    assert (state['total_rx'], state['total_tx']) == (300, 100)


def test_day_and_month_rollover(env):
    sysfs, clock, client = env
    usage_app.sample_once()
    clock.advance(seconds=30)  # 31 Mar 23:59:30
    sysfs.set('eth0', 1100, 510)
    usage_app.sample_once()
    clock.advance(seconds=60)  # 1 Apr 00:00:30
    sysfs.set('eth0', 1300, 540)
    usage_app.sample_once()

    march = client.get('/api/daily?month=2026-03').get_json()['days']
    april = client.get('/api/daily?month=2026-04').get_json()['days']
    assert march == [{'date': '2026-03-31', 'rx_bytes': 100, 'tx_bytes': 10}]
    assert april == [{'date': '2026-04-01', 'rx_bytes': 200, 'tx_bytes': 30}]
    months = client.get('/api/monthly').get_json()['months']
    assert [(m['month'], m['rx_bytes']) for m in months] == [('2026-04', 200), ('2026-03', 100)]


def test_restart_traffic_counts_in_totals_but_not_graph(env, monkeypatch):
    sysfs, clock, client = env
    usage_app.sample_once()
    clock.advance(seconds=2)
    sysfs.set('eth0', 2000, 600)
    usage_app.sample_once()
    usage_app.flush()

    # Simulate a restart: new in-memory state, counters moved on meanwhile.
    monkeypatch.setattr(usage_app, 'METER', usage_app.Meter('eth0'))
    clock.advance(minutes=10)
    sysfs.set('eth0', 50_000_000, 600)
    usage_app.sample_once()
    clock.advance(seconds=2)
    sysfs.set('eth0', 50_001_000, 600)
    usage_app.sample_once()
    usage_app.flush()

    state = db_rows('SELECT total_rx FROM usage_state')[0]
    assert state['total_rx'] == 50_001_000 - 1000
    samples = db_rows('SELECT rx_bytes FROM usage_samples ORDER BY timestamp')
    # The catch-up delta (~50 MB) is not a graph sample.
    assert [s['rx_bytes'] for s in samples] == [1000, 1000]
    assert usage_app.METER.rate_rx > 0


def test_usage_history_buckets(env):
    sysfs, clock, client = env
    usage_app.sample_once()
    rx = 1000
    for _ in range(10):
        clock.advance(seconds=2)
        rx += 2000
        sysfs.set('eth0', rx, 500)
        usage_app.sample_once()

    data = client.get('/api/usage?seconds=60').get_json()
    assert data['rx_bytes'] == 20000
    assert data['bucket_seconds'] == usage_app.POLL_SECONDS
    assert len(data['samples']) == 10
    assert all(s['rx'] == pytest.approx(1000) for s in data['samples'])
    assert all(data['start'] <= s['time'] <= data['end'] for s in data['samples'])

    # Long ranges are aggregated into at most ~800 points.
    day = client.get('/api/usage?seconds=86400').get_json()
    assert day['bucket_seconds'] == pytest.approx(86400 / usage_app.MAX_GRAPH_POINTS)
    assert day['rx_bytes'] == 20000
    # A point only partly filled with samples still shows the real speed.
    assert all(s['rx'] == pytest.approx(1000) for s in day['samples'])

    assert client.get('/api/usage?seconds=7').status_code == 400


def test_since_reset_totals_do_not_read_samples(env, monkeypatch):
    sysfs, clock, client = env
    usage_app.sample_once()
    for i in range(1, 6):
        clock.advance(seconds=2)
        sysfs.set('eth0', 1000 + i * 2000, 500 + i * 100)
        usage_app.sample_once()

    queries = []
    real_connect = usage_app.connect

    @contextmanager
    def traced_connect():
        with real_connect() as con:
            con.set_trace_callback(queries.append)
            yield con

    monkeypatch.setattr(usage_app, 'connect', traced_connect)
    data = client.get('/api/usage?seconds=0').get_json()
    # Unsaved traffic is included, and the graph samples are never read.
    assert (data['rx_bytes'], data['tx_bytes']) == (10000, 500)
    assert data['samples'] == []
    assert queries
    assert not [q for q in queries if q.lstrip().startswith('SELECT') and 'usage_samples' in q]


def test_peak_is_the_fastest_sample_not_the_highest_average(env):
    sysfs, clock, client = env
    usage_app.sample_once()
    rx = 1000
    for step in range(100):
        clock.advance(seconds=2)
        rx += 20_000_000 if step == 50 else 2000
        sysfs.set('eth0', rx, 500)
        usage_app.sample_once()

    day = client.get('/api/usage?seconds=86400').get_json()
    assert max(s['peak_rx'] for s in day['samples']) == pytest.approx(10_000_000)
    assert max(s['rx'] for s in day['samples']) < 1_000_000
    assert day['average_rx'] == pytest.approx((20_000_000 + 99 * 2000) / 200)
    assert day['average_tx'] == 0


def test_traffic_after_a_pause_is_not_shown_as_a_speed(env):
    sysfs, clock, client = env
    usage_app.sample_once()
    clock.advance(seconds=2)
    sysfs.set('eth0', 3000, 500)
    usage_app.sample_once()
    # Counters unreadable for 10 minutes: the next sample holds all that traffic.
    clock.advance(minutes=10)
    sysfs.set('eth0', 60_003_000, 500)
    usage_app.sample_once()
    clock.advance(seconds=2)
    sysfs.set('eth0', 60_005_000, 500)
    usage_app.sample_once()

    for seconds in (300, 3600):  # the pause starts before, and inside, the range
        data = client.get(f'/api/usage?seconds={seconds}').get_json()
        assert data['rx_bytes'] >= 60_000_000
        assert max(s['peak_rx'] for s in data['samples']) == pytest.approx(1000)
        assert data['average_rx'] == pytest.approx(1000)


def test_late_sample_uses_the_time_it_really_covers(env):
    sysfs, clock, client = env
    usage_app.sample_once()
    for seconds, rx in ((2, 3000), (6, 9000), (2, 11000)):
        clock.advance(seconds=seconds)
        sysfs.set('eth0', rx, 500)
        usage_app.sample_once()
    data = client.get('/api/usage?seconds=300').get_json()
    assert [s['rx'] for s in data['samples']] == pytest.approx([1000, 1000, 1000])


def test_writes_require_json_and_same_origin(env):
    _, _, client = env
    # A plain cross-site form/fetch POST is rejected.
    assert client.post('/api/reset-all').status_code == 415
    assert client.post('/api/reset-all', data='x', content_type='text/plain').status_code == 415
    # JSON from another origin is rejected.
    response = client.post('/api/reset', json={}, headers={'Origin': 'http://evil.example'})
    assert response.status_code == 403
    # JSON from the dashboard itself is accepted.
    assert client.post('/api/reset', json={}, headers={'Origin': 'http://localhost'}).status_code == 200
    assert client.post('/api/reset', json={}).status_code == 200


def test_reset_keeps_history_and_reset_all_clears_it(env):
    sysfs, clock, client = env
    usage_app.sample_once()
    clock.advance(seconds=2)
    sysfs.set('eth0', 3000, 900)
    usage_app.sample_once()

    assert client.post('/api/reset', json={}).status_code == 200
    status = client.get('/api/status').get_json()
    assert status['rx_since_reset'] == 0
    assert len(db_rows('SELECT * FROM usage_daily WHERE rx_bytes>0')) == 1

    assert client.post('/api/reset-all', json={}).status_code == 200
    assert db_rows('SELECT * FROM usage_samples') == []
    assert db_rows('SELECT * FROM usage_daily WHERE rx_bytes>0') == []
    clock.advance(seconds=2)
    sysfs.set('eth0', 3500, 900)
    usage_app.sample_once()
    assert client.get('/api/status').get_json()['rx_since_reset'] == 500


def test_switching_interface_keeps_each_interface_totals(env):
    sysfs, clock, client = env
    usage_app.sample_once()
    clock.advance(seconds=2)
    sysfs.set('eth0', 1500, 500)
    usage_app.sample_once()

    response = client.post('/api/settings', json={'interface': 'wlan0'})
    assert response.status_code == 200
    assert usage_app.METER.interface == 'wlan0'
    assert client.post('/api/settings', json={'interface': 'nope0'}).status_code == 400

    usage_app.sample_once()
    clock.advance(seconds=2)
    sysfs.set('wlan0', 700, 0)
    sysfs.set('eth0', 9000, 500)  # eth0 traffic while not selected
    usage_app.sample_once()
    assert client.get('/api/status').get_json()['rx_since_reset'] == 700

    client.post('/api/settings', json={'interface': 'eth0'})
    usage_app.sample_once()
    usage_app.flush()
    totals = {r['interface']: r['total_rx'] for r in db_rows('SELECT interface,total_rx FROM usage_state')}
    assert totals == {'eth0': 8000, 'wlan0': 700}
    # Switching back did not create a graph spike for eth0.
    assert max(r['rx_bytes'] for r in db_rows("SELECT rx_bytes FROM usage_samples WHERE interface='eth0'")) == 500


def test_migrates_legacy_month_columns(tmp_path, monkeypatch):
    data_dir = tmp_path / 'data'
    data_dir.mkdir()
    db_path = data_dir / 'usage.sqlite3'
    con = sqlite3.connect(db_path)
    con.execute('''CREATE TABLE usage_state (
        interface TEXT PRIMARY KEY, last_rx INTEGER NOT NULL, last_tx INTEGER NOT NULL,
        total_rx INTEGER NOT NULL DEFAULT 0, total_tx INTEGER NOT NULL DEFAULT 0,
        reset_rx INTEGER NOT NULL DEFAULT 0, reset_tx INTEGER NOT NULL DEFAULT 0,
        month_key TEXT NOT NULL, month_rx INTEGER NOT NULL DEFAULT 0,
        month_tx INTEGER NOT NULL DEFAULT 0, updated_at TEXT)''')
    con.execute("INSERT INTO usage_state VALUES ('eth0', 10, 20, 100, 200, 0, 0, '2026-03', 5, 5, '2026-03-01T00:00:00+05:30')")
    con.commit()
    con.close()

    sysfs = FakeSys(tmp_path / 'sys')
    sysfs.set('eth0', 10, 20)
    sysfs.set('wlan0', 0, 0)
    monkeypatch.setattr(usage_app, 'SYS_NET', str(sysfs.root))
    monkeypatch.setattr(usage_app, 'DATA_DIR', str(data_dir))
    monkeypatch.setattr(usage_app, 'DB_PATH', str(db_path))
    monkeypatch.setattr(usage_app, 'METER', usage_app.Meter('eth0'))
    usage_app.init_db()

    columns = {r['name'] for r in db_rows('PRAGMA table_info(usage_state)')}
    assert not columns & {'month_key', 'month_rx', 'month_tx'}
    assert 'reset_at' in columns
    assert db_rows("SELECT total_rx FROM usage_state WHERE interface='eth0'")[0]['total_rx'] == 100
    # New interfaces can still be added after the migration.
    with usage_app.connect() as con:
        usage_app.ensure_interface_state(con, 'wlan0')
    assert len(db_rows('SELECT * FROM usage_state')) == 2


def test_health_reports_unreadable_interface(env):
    sysfs, _, client = env
    assert client.get('/health').status_code == 200
    for name in ('rx_bytes', 'tx_bytes'):
        (sysfs.root / 'eth0' / 'statistics' / name).unlink()
    assert client.get('/health').status_code == 503
    assert usage_app.sample_once() is False
    assert client.get('/api/status').get_json()['counter_error']


def test_index_serves_static_assets(env):
    _, _, client = env
    page = client.get('/').get_data(as_text=True)
    assert '/static/app.js' in page and '/static/app.css' in page
    assert client.get('/static/app.js').status_code == 200


def restart_app(monkeypatch):
    monkeypatch.setattr(usage_app, 'METER', usage_app.Meter('eth0'))


def test_traffic_while_stopped_is_spread_over_the_days(env, monkeypatch):
    sysfs, clock, client = env
    monkeypatch.setattr(usage_app, 'boot_timestamp', lambda: 0.0)
    clock.now = datetime(2026, 3, 30, 12, 0, tzinfo=TZ)
    usage_app.sample_once()
    usage_app.flush()

    restart_app(monkeypatch)
    clock.now = datetime(2026, 4, 1, 12, 0, tzinfo=TZ)  # 48 hours later
    sysfs.set('eth0', 1000 + 4001, 500)
    usage_app.sample_once()

    march = client.get('/api/daily?month=2026-03').get_json()['days']
    april = client.get('/api/daily?month=2026-04').get_json()['days']
    assert [(d['date'], d['rx_bytes']) for d in march + april] == [
        ('2026-03-30', 1000), ('2026-03-31', 2000), ('2026-04-01', 1001)]
    months = client.get('/api/monthly').get_json()['months']
    assert [(m['month'], m['rx_bytes']) for m in months] == [('2026-04', 1001), ('2026-03', 3000)]


def test_reboot_while_stopped_counts_everything_since_boot(env, monkeypatch, tmp_path):
    sysfs, clock, client = env
    boot_id = tmp_path / 'boot_id'
    boot_id.write_text('first\n')
    monkeypatch.setattr(usage_app, 'BOOT_ID_PATH', str(boot_id))
    (sysfs.root / 'eth0' / 'ifindex').write_text('2\n')
    usage_app.sample_once()
    clock.advance(seconds=2)
    sysfs.set('eth0', 5000, 500)
    usage_app.sample_once()
    usage_app.flush()

    # After the reboot the counter has already passed the saved value (5000).
    restart_app(monkeypatch)
    boot_id.write_text('second\n')
    boot = datetime(2026, 4, 2, 6, 0, tzinfo=TZ)
    monkeypatch.setattr(usage_app, 'boot_timestamp', boot.timestamp)
    clock.now = datetime(2026, 4, 2, 12, 0, tzinfo=TZ)
    sysfs.set('eth0', 6000, 100)
    usage_app.sample_once()
    status = client.get('/api/status').get_json()
    assert (status['rx_since_reset'], status['tx_since_reset']) == (4000 + 6000, 100)
    # None of it can have happened before the boot on 2 April.
    april = client.get('/api/daily?month=2026-04').get_json()['days']
    assert [(d['date'], d['rx_bytes']) for d in april] == [('2026-04-02', 6000)]

    # A plain app restart afterwards does not count it again.
    restart_app(monkeypatch)
    usage_app.sample_once()
    assert client.get('/api/status').get_json()['rx_since_reset'] == 10000


def test_held_connection_keeps_wal_between_saves(env):
    sysfs, clock, client = env
    wal = usage_app.DB_PATH + '-wal'
    held = usage_app.hold_database_open()
    try:
        usage_app.sample_once()
        sysfs.set('eth0', 5000, 900)
        usage_app.sample_once()
        usage_app.flush()
        assert client.get('/api/status').status_code == 200
        assert os.path.getsize(wal) > 0
        # An idle held connection must not block checkpoints, or the log grows forever.
        with usage_app.connect() as con:
            busy, log_pages, copied = con.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone()
        assert busy == 0
    finally:
        held.close()
    assert not os.path.exists(wal)
    assert db_rows('SELECT total_rx FROM usage_state')[0]['total_rx'] == 4000
