# BEL Cyber Network Operations Status — monitoring state and throughput tests.
import asyncio
import sqlite3

import pytest

from app.audio import safe_audio_file
from app.database import HistoryStore
from app.models import MonitorConfig, MonitorList
from app.monitoring import MonitorEngine, bandwidth_delta, classify_probe_status, down_alert_due, normalize_mac_address, parse_arp_entries, parse_bridge_fdb_mac, parse_ping_failure, parse_ping_latency, should_emit_down_reminder, snmp_connected_clients, update_endpoint_reachability, update_state


def config(**overrides):
    values = {
        "id": "line-a", "name": "Line A", "type": "internet",
        "gateway_ip": "192.0.2.1", "target": "198.51.100.8",
        "failure_threshold": 3, "recovery_threshold": 2,
    }
    values.update(overrides)
    return MonitorConfig.model_validate(values)


def test_config_rejects_invalid_host_and_interval():
    with pytest.raises(ValueError):
        config(target="bad host!")
    with pytest.raises(ValueError):
        config(gateway_ip="gateway.local")
    with pytest.raises(ValueError):
        config(interval_seconds=1)


def test_monitor_list_allows_eight_and_rejects_nine():
    monitors = [config(id=f"line-{index}") for index in range(8)]
    assert len(MonitorList(monitors=monitors).monitors) == 8
    with pytest.raises(ValueError):
        MonitorList(monitors=monitors + [config(id="line-extra")])


def test_repeat_interval_is_configurable_and_validated():
    assert config().alert_repeat_minutes == 30
    assert config(alert_repeat_minutes=40).alert_repeat_minutes == 40
    assert config(alert_repeat_minutes=300).alert_repeat_minutes == 300
    with pytest.raises(ValueError):
        config(alert_repeat_minutes=0)
    with pytest.raises(ValueError):
        config(alert_repeat_minutes=1441)


def test_config_requires_complete_enabled_snmp_settings():
    with pytest.raises(ValueError):
        config(snmp={"enabled": True})
    configured = config(snmp={"enabled": True, "host": "192.0.2.2", "community": "readOnly", "interface_index": 2})
    assert configured.snmp.enabled


def test_snmp_client_discovery_requires_read_only_credentials():
    with pytest.raises(ValueError, match="SNMP client discovery requires host and read-only community"):
        config(snmp={"client_discovery_enabled": True})
    configured = config(snmp={"client_discovery_enabled": True, "host": "192.0.2.2", "community": "readOnly"})
    assert configured.snmp.client_discovery_enabled


def test_reminder_audio_uses_validated_audio_filename():
    configured = config(audio_reminder="repeat.wav")
    assert configured.audio_reminder == "repeat.wav"
    with pytest.raises(ValueError):
        config(audio_reminder="..\\outside.wav")
    with pytest.raises(ValueError):
        config(audio_reminder="repeat.ogg")


def test_down_and_recovery_audio_default_when_missing_and_allow_none_when_explicit():
    assert config().audio_down == "down-default-alert.mp3"
    assert config().audio_recovered == "restored-default-alert.mp3"
    configured = config(audio_down=None, audio_recovered=None)
    assert configured.audio_down is None
    assert configured.audio_recovered is None


def test_failure_and_recovery_threshold_transitions():
    monitor = config()
    state = {"status": "online", "failure_count": 0, "success_count": 0}
    for _ in range(2):
        state, transition = update_state(state, "upstream_down", monitor)
        assert transition is None
        assert state["status"] == "online"
    state, transition = update_state(state, "upstream_down", monitor)
    assert transition == "down"
    assert state["status"] == "down"
    state, transition = update_state(state, "online", monitor)
    assert transition is None
    assert state["status"] == "down"
    state, transition = update_state(state, "online", monitor)
    assert transition == "recovered"
    assert state["status"] == "online"


def test_failure_reason_and_alert_transition_are_deduplicated():
    state = {"status": "online", "failure_count": 0, "success_count": 0}
    for _ in range(3):
        state, transition = update_state(state, "gateway_down", config())
    assert transition == "down"
    assert state["status"] == "down"
    assert state["reason"] == "gateway_down"
    for _ in range(4):
        state, transition = update_state(state, "gateway_down", config())
        assert transition is None


def test_endpoint_reachability_uses_failure_and_recovery_thresholds():
    state = {"gateway_reachable": True}

    assert update_endpoint_reachability(state, "gateway", False, 3, 2) is True
    assert update_endpoint_reachability(state, "gateway", False, 3, 2) is True
    assert update_endpoint_reachability(state, "gateway", False, 3, 2) is False
    assert update_endpoint_reachability(state, "gateway", True, 3, 2) is False
    assert update_endpoint_reachability(state, "gateway", True, 3, 2) is True

    first_sample = {}
    assert update_endpoint_reachability(first_sample, "target", False, 3, 2) is None
    assert update_endpoint_reachability(first_sample, "target", False, 3, 2) is None
    assert update_endpoint_reachability(first_sample, "target", False, 3, 2) is False


def test_probe_status_counts_gateway_or_target_failure_as_down():
    assert classify_probe_status(False, True, True, 10, 10, 150) == "gateway_down"
    assert classify_probe_status(True, False, True, 10, None, 150) == "upstream_down"
    assert classify_probe_status(False, False, None, None, None, 150) == "gateway_down"
    assert classify_probe_status(True, True, False, 10, 10, 150) == "application_down"


def test_probe_status_is_degraded_only_when_either_latency_exceeds_threshold():
    assert classify_probe_status(True, True, None, 151, 10, 150) == "degraded"
    assert classify_probe_status(True, True, None, 10, 151, 150) == "degraded"
    assert classify_probe_status(True, True, None, 150, 150, 150) == "online"
    assert classify_probe_status(True, True, None, 10, 10, 150) == "online"


def test_bandwidth_handles_counter_wrap_and_reset():
    assert bandwidth_delta(100, 300, 2, 32) == 800
    assert bandwidth_delta((1 << 32) - 20, 10, 1, 32) == 240
    assert bandwidth_delta(9000, 20, 1, 32) is None
    assert bandwidth_delta(20, 30, 0, 32) is None


def test_ping_latency_preserves_windows_under_one_millisecond_reading():
    assert parse_ping_latency("Reply from 192.0.2.1: time<1ms TTL=128") == 0.5
    assert parse_ping_latency("Reply from 192.0.2.1: time=14ms TTL=128") == 14
    assert parse_ping_latency("Reply from 192.0.2.1: TTL=128") is None


def test_ping_failure_distinguishes_timeout_unreachable_and_local_error():
    assert parse_ping_failure("Request timed out.") == {
        "failure_reason": "timeout", "responder": None,
    }
    assert parse_ping_failure("Reply from 192.0.2.254: Destination host unreachable.") == {
        "failure_reason": "destination_unreachable", "responder": "192.0.2.254",
    }
    assert parse_ping_failure("General failure.") == {
        "failure_reason": "local_network_error", "responder": None,
    }


def test_parse_arp_entries_returns_only_valid_ipv4_rows():
    output = """
Interface: 192.168.1.5 --- 0x6
  Internet Address      Physical Address      Type
  192.168.1.1           aa-bb-cc-dd-ee-ff     dynamic
  192.168.1.25          11-22-33-44-55-66     dynamic
  invalid               xx-xx-xx-xx-xx-xx     dynamic
"""
    assert parse_arp_entries(output) == {"192.168.1.1", "192.168.1.25"}


def test_snmp_mac_parsing_filters_invalid_and_non_learned_rows():
    base_oid = "1.3.6.1.2.1.17.4.3.1.3"
    learned_oid = f"{base_oid}.0.17.34.51.68.85"
    mac = bytes.fromhex("001122334455")

    assert normalize_mac_address(mac) == "00:11:22:33:44:55"
    assert normalize_mac_address(bytes.fromhex("010000000001")) is None
    assert normalize_mac_address(bytes(6)) is None
    assert parse_bridge_fdb_mac(learned_oid, base_oid, 3) == "00:11:22:33:44:55"
    assert parse_bridge_fdb_mac(learned_oid, base_oid, 5) is None
    assert parse_bridge_fdb_mac(f"{base_oid}.999.17.34.51.68.85", base_oid, 3) is None


def test_snmp_client_discovery_deduplicates_arp_and_bridge_rows(monkeypatch):
    arp_base = "1.3.6.1.2.1.4.22.1.2"
    physical_base = "1.3.6.1.2.1.4.35.1.4"
    fdb_base = "1.3.6.1.2.1.17.4.3.1.3"
    qbridge_base = "1.3.6.1.2.1.17.7.1.2.2.1.3"

    async def walk_table(_engine, _auth, _target, base_oid, _timeout):
        if base_oid in (arp_base, physical_base):
            return [(f"{base_oid}.2.192.168.1.10", bytes.fromhex("001122334455"))]
        if base_oid == fdb_base:
            return [(f"{fdb_base}.0.17.34.51.68.85", 3)]
        return [
            (f"{qbridge_base}.100.0.17.34.51.68.86", 3),
            (f"{qbridge_base}.100.0.17.34.51.68.87", 5),
        ]

    monkeypatch.setattr("app.monitoring._walk_snmp_table", walk_table)
    monitor = config(snmp={"client_discovery_enabled": True, "host": "192.0.2.2", "community": "readOnly"})

    result = asyncio.run(snmp_connected_clients(monitor))

    assert result == {"count": 2, "source": "snmp", "endpoint": "192.0.2.2"}


def test_history_returns_gateway_and_target_reachability(tmp_path):
    store = HistoryStore(tmp_path / "history.sqlite3")
    store.save_sample({
        "monitor_id": "line-a", "checked_at": "2026-10-17T00:00:00+00:00", "status": "application_down",
        "gateway_reachable": 1, "target_reachable": 1, "gateway_latency_ms": 13.0,
        "latency_ms": 3.0, "packet_loss_pct": 0.0, "rx_bps": None, "tx_bps": None,
    })

    sample = store.recent_samples("line-a", 1)[0]

    assert sample["gateway_reachable"] == 1
    assert sample["target_reachable"] == 1
    assert sample["gateway_latency_ms"] == 13.0


def test_history_migration_preserves_legacy_loss_as_target_loss(tmp_path):
    path = tmp_path / "legacy-history.sqlite3"
    with sqlite3.connect(path) as connection:
        connection.execute(
            """CREATE TABLE samples (
                id INTEGER PRIMARY KEY, monitor_id TEXT NOT NULL, checked_at TEXT NOT NULL,
                status TEXT NOT NULL, gateway_reachable INTEGER, target_reachable INTEGER,
                gateway_latency_ms REAL, latency_ms REAL, packet_loss_pct REAL,
                rx_bps REAL, tx_bps REAL
            )"""
        )
        connection.execute(
            "INSERT INTO samples (monitor_id, checked_at, status, packet_loss_pct) VALUES (?, ?, ?, ?)",
            ("line-a", "2026-10-17T00:00:00+00:00", "online", 12.5),
        )

    sample = HistoryStore(path).recent_samples("line-a", 1)[0]

    assert sample["gateway_packet_loss_pct"] is None
    assert sample["target_packet_loss_pct"] == 12.5


def test_daily_uptime_is_based_on_saved_status_and_excludes_long_gaps(tmp_path):
    store = HistoryStore(tmp_path / "uptime.sqlite3")
    start = "2026-10-17T00:00:00+00:00"
    store.save_sample({
        "monitor_id": "line-a", "checked_at": start, "status": "online",
        "gateway_reachable": 1, "target_reachable": 1,
        "gateway_latency_ms": None, "latency_ms": None, "packet_loss_pct": None,
        "rx_bps": None, "tx_bps": None,
    })
    store.save_sample({
        "monitor_id": "line-a", "checked_at": "2026-10-17T00:00:10+00:00", "status": "application_down",
        "gateway_reachable": 1, "target_reachable": 1,
        "gateway_latency_ms": None, "latency_ms": None, "packet_loss_pct": None,
        "rx_bps": None, "tx_bps": None,
    })

    uptime, coverage = store.daily_uptime_metrics(
        "line-a", start, "2026-10-17T00:02:00+00:00", max_gap_seconds=30,
    )

    assert uptime == 25.0
    assert coverage == 33.33


def test_daily_uptime_has_no_value_without_samples(tmp_path):
    store = HistoryStore(tmp_path / "uptime.sqlite3")

    assert store.daily_uptime_metrics(
        "line-a", "2026-10-17T00:00:00+00:00",
        "2026-10-17T00:01:00+00:00", max_gap_seconds=30,
    ) == (None, 0.0)


def test_monitor_engine_tracks_gateway_and_target_packet_loss_separately(tmp_path, monkeypatch):
    store = HistoryStore(tmp_path / "history.sqlite3")
    monitor = config(throughput_enabled=False)

    async def ping(host, _timeout_ms, _source_ip=None):
        reachable = host == monitor.gateway_ip
        return {"reachable": reachable, "latency_ms": 4.0 if reachable else None}

    async def publish(_message):
        return None

    monkeypatch.setattr("app.monitoring.ping", ping)
    monkeypatch.setattr(
        "app.monitoring.connected_clients",
        lambda *_args: {"count": 0, "source": "windows-arp", "endpoint": monitor.gateway_ip},
    )
    engine = MonitorEngine([monitor], store, publish)

    async def run_one_probe():
        sample_saved = asyncio.Event()
        original_save_sample = store.save_sample

        def save_sample(sample):
            original_save_sample(sample)
            sample_saved.set()

        store.save_sample = save_sample
        task = asyncio.create_task(engine._run_monitor(monitor))
        await asyncio.wait_for(sample_saved.wait(), timeout=2)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    asyncio.run(run_one_probe())
    sample = store.recent_samples(monitor.id, 1)[0]

    assert sample["gateway_packet_loss_pct"] == 0
    assert sample["target_packet_loss_pct"] == 100


@pytest.mark.parametrize(
    ("gateway_reachable", "target_reachable", "expected_status", "expected_detail"),
    [
        (False, True, "gateway_down", "GATEWAY DOWN"),
        (True, False, "upstream_down", "TARGET DOWN"),
    ],
)
def test_monitor_engine_counts_failed_endpoint_as_down_despite_tcp_success(
    tmp_path, monkeypatch, gateway_reachable, target_reachable, expected_status, expected_detail,
):
    store = HistoryStore(tmp_path / "history.sqlite3")
    monitor = config(throughput_enabled=False, tcp_port=443, failure_threshold=1)

    async def ping(host, _timeout_ms, _source_ip=None):
        reachable = gateway_reachable if host == monitor.gateway_ip else target_reachable
        return {"reachable": reachable, "latency_ms": 10.0 if reachable else None}

    async def tcp_check(*_args):
        return True

    async def publish(_message):
        return None

    monkeypatch.setattr("app.monitoring.ping", ping)
    monkeypatch.setattr("app.monitoring.tcp_check", tcp_check)
    monkeypatch.setattr(
        "app.monitoring.connected_clients",
        lambda *_args: {"count": 0, "source": "windows-arp", "endpoint": monitor.gateway_ip},
    )
    engine = MonitorEngine([monitor], store, publish)

    async def run_one_probe():
        sample_saved = asyncio.Event()
        original_save_sample = store.save_sample

        def save_sample(sample):
            original_save_sample(sample)
            sample_saved.set()

        store.save_sample = save_sample
        task = asyncio.create_task(engine._run_monitor(monitor))
        await asyncio.wait_for(sample_saved.wait(), timeout=2)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    asyncio.run(run_one_probe())

    sample = store.recent_samples(monitor.id, 1)[0]
    assert sample["status"] == expected_status
    assert engine.snapshot()["monitors"][0]["status"] == expected_status
    assert store.recent_events()[0]["detail"] == expected_detail


def test_monitor_engine_keeps_tcp_and_http_results_separate(tmp_path, monkeypatch):
    store = HistoryStore(tmp_path / "history.sqlite3")
    monitor = config(throughput_enabled=False, tcp_port=443, http_url="https://service.example/health", failure_threshold=1)

    async def ping(_host, _timeout_ms, _source_ip=None):
        return {"reachable": True, "latency_ms": 10.0}

    async def tcp_check(*_args):
        return False

    async def http_check(*_args):
        return True

    async def publish(_message):
        return None

    monkeypatch.setattr("app.monitoring.ping", ping)
    monkeypatch.setattr("app.monitoring.tcp_check", tcp_check)
    monkeypatch.setattr("app.monitoring.http_check", http_check)
    monkeypatch.setattr(
        "app.monitoring.connected_clients",
        lambda *_args: {"count": 0, "source": "windows-arp", "endpoint": monitor.gateway_ip},
    )
    engine = MonitorEngine([monitor], store, publish)

    async def run_one_probe():
        sample_saved = asyncio.Event()
        original_save_sample = store.save_sample

        def save_sample(sample):
            original_save_sample(sample)
            sample_saved.set()

        store.save_sample = save_sample
        task = asyncio.create_task(engine._run_monitor(monitor))
        await asyncio.wait_for(sample_saved.wait(), timeout=2)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    asyncio.run(run_one_probe())

    sample = store.recent_samples(monitor.id, 1)[0]
    snapshot = engine.snapshot()["monitors"][0]
    assert sample["status"] == "application_down"
    assert sample["tcp_reachable"] == 0
    assert sample["http_reachable"] == 1
    assert snapshot["probe_diagnostics"]["tcp_reachable"] is False
    assert snapshot["probe_diagnostics"]["http_reachable"] is True


def test_down_audio_reminder_interval_is_thirty_minutes():
    last_alert = "2026-10-17T00:00:00+00:00"
    assert not down_alert_due(last_alert, "2026-10-17T00:29:59+00:00", 30)
    assert down_alert_due(last_alert, "2026-10-17T00:30:00+00:00", 30)
    assert not down_alert_due(last_alert, "2026-10-17T00:39:59+00:00", 40)
    assert down_alert_due(last_alert, "2026-10-17T00:40:00+00:00", 40)
    assert down_alert_due(last_alert, "2026-10-17T05:00:00+00:00", 300)


def test_recovered_incident_does_not_repeat_down_audio():
    now = "2026-10-17T01:00:00+00:00"
    active = {"status": "down", "incident_id": 9, "last_down_alert_at": "2026-10-17T00:00:00+00:00"}
    recovered = {"status": "online", "incident_id": None, "last_down_alert_at": None}

    assert should_emit_down_reminder(active, now, 30)
    assert not should_emit_down_reminder(recovered, now, 30)


def test_reminder_persistence_does_not_add_incident_timeline_rows(tmp_path):
    store = HistoryStore(tmp_path / "history.sqlite3")
    started = "2026-10-17T00:00:00+00:00"
    reminder = "2026-10-17T00:30:00+00:00"
    incident_id = store.save_event({
        "monitor_id": "line-a", "monitor_name": "Line A", "occurred_at": started,
        "kind": "down", "detail": "UPSTREAM DOWN",
    })
    assert store.open_incident("line-a")["id"] == incident_id

    reminder_id = store.save_alert_reminder("line-a", incident_id, reminder)

    assert reminder_id > 0
    assert store.latest_reminder("line-a", started) == reminder
    assert [event["kind"] for event in store.recent_events()] == ["down"]
    store.resolve_open_event("line-a", "2026-10-17T00:35:00+00:00")
    assert store.open_incident("line-a") is None


def test_audio_path_is_confined_to_audio_folder(tmp_path):
    audio = tmp_path / "audio"
    audio.mkdir()
    clip = audio / "down.wav"
    clip.write_bytes(b"RIFF")
    assert safe_audio_file(audio, "down.wav") == clip
    with pytest.raises(ValueError):
        safe_audio_file(audio, "..\\outside.wav")
    with pytest.raises(ValueError):
        safe_audio_file(audio, "other.txt")


def test_event_identity_supports_incident_deduplication():
    announced = set()
    incident_id = "event-14"
    assert incident_id not in announced
    announced.add(incident_id)
    assert incident_id in announced