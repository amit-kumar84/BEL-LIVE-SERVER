# BEL Cyber Network Operations Status — probes, state transitions, and throughput collection.
from __future__ import annotations

import asyncio
import http.client
import ipaddress
import logging
import re
import socket
import subprocess
import time
from collections import deque
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import urlparse

import psutil

from .config import save_monitors
from .database import HistoryStore
from .models import MonitorConfig

DEFAULT_ALERT_REPEAT_MINUTES = 30
PING_LATENCY_RE = re.compile(r"\btime(?P<under><)?\s*(?:=\s*)?(?P<value>\d+(?:\.\d+)?)\s*ms", re.IGNORECASE)
PING_UNREACHABLE_RE = re.compile(
    r"\bReply from (?P<responder>[0-9a-f:.]+):\s*Destination host unreachable\b",
    re.IGNORECASE,
)
ARP_ENTRY_RE = re.compile(
    r"^\s*(?P<ip>\d{1,3}(?:\.\d{1,3}){3})\s+"
    r"(?P<mac>[0-9a-f]{2}(?:-[0-9a-f]{2}){5})\s+(?P<kind>\w+)\s*$",
    re.IGNORECASE,
)
logger = logging.getLogger(__name__)


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def down_alert_due(last_alert_at: str, now: str, repeat_minutes: int = DEFAULT_ALERT_REPEAT_MINUTES) -> bool:
    last = datetime.fromisoformat(last_alert_at)
    current = datetime.fromisoformat(now)
    return (current - last).total_seconds() >= repeat_minutes * 60


def should_emit_down_reminder(
    state: dict[str, Any], now: str, repeat_minutes: int = DEFAULT_ALERT_REPEAT_MINUTES,
) -> bool:
    return (
        state.get("status") == "down"
        and state.get("incident_id") is not None
        and bool(state.get("last_down_alert_at"))
        and down_alert_due(state["last_down_alert_at"], now, repeat_minutes)
    )


def bandwidth_delta(previous: int, current: int, elapsed_seconds: float, bits: int) -> float | None:
    if elapsed_seconds <= 0 or previous < 0 or current < 0:
        return None
    if current >= previous:
        delta = current - previous
    else:
        maximum = (1 << bits) - 1
        if previous > maximum * 0.9 and current < maximum * 0.1:
            delta = (maximum - previous) + current + 1
        else:
            return None
    return delta * 8 / elapsed_seconds


def update_state(state: dict[str, Any], raw_status: str, config: MonitorConfig) -> tuple[dict[str, Any], str | None]:
    if raw_status in ("online", "degraded"):
        state["success_count"] += 1
        state["failure_count"] = 0
        if state["status"] == "down":
            if state["success_count"] < config.recovery_threshold:
                return state, None
            state["status"] = raw_status
            state["reason"] = raw_status
            state["success_count"] = 0
            return state, "recovered"
        state["status"] = raw_status
        state["reason"] = raw_status
        return state, None
    state["reason"] = raw_status
    state["failure_count"] += 1
    state["success_count"] = 0
    if state["status"] != "down" and state["failure_count"] >= config.failure_threshold:
        state["status"] = "down"
        return state, "down"
    return state, None


def update_endpoint_reachability(
    state: dict[str, Any],
    endpoint: str,
    reachable: bool,
    failure_threshold: int,
    recovery_threshold: int,
) -> bool | None:
    key = f"{endpoint}_reachable"
    failure_key = f"{endpoint}_probe_failures"
    success_key = f"{endpoint}_probe_successes"
    current = state.get(key)
    if reachable:
        state[failure_key] = 0
        if current is True:
            state[success_key] = 0
        else:
            state[success_key] = state.get(success_key, 0) + 1
        if current is None or state[success_key] >= recovery_threshold:
            state[key] = True
            state[success_key] = 0
    else:
        state[success_key] = 0
        if current is False:
            state[failure_key] = 0
        else:
            state[failure_key] = state.get(failure_key, 0) + 1
            if state[failure_key] >= failure_threshold:
                state[key] = False
                state[failure_key] = 0
    return state.get(key)


def classify_probe_status(
    gateway_reachable: bool,
    target_reachable: bool,
    application_ok: bool | None,
    gateway_latency_ms: float | None,
    target_latency_ms: float | None,
    latency_warning_ms: float,
) -> str:
    if not gateway_reachable:
        return "gateway_down"
    if not target_reachable:
        return "upstream_down"
    if application_ok is False:
        return "application_down"
    if any(
        latency is not None and latency > latency_warning_ms
        for latency in (gateway_latency_ms, target_latency_ms)
    ):
        return "degraded"
    return "online"


def parse_ping_latency(output: str) -> float | None:
    match = PING_LATENCY_RE.search(output)
    if not match:
        return None
    value = float(match.group("value"))
    if match.group("under") and value == 1:
        return 0.5
    return value


def parse_ping_failure(output: str) -> dict[str, str | None]:
    unreachable = PING_UNREACHABLE_RE.search(output)
    if unreachable:
        return {
            "failure_reason": "destination_unreachable",
            "responder": unreachable.group("responder"),
        }
    if re.search(r"\bRequest timed out\b", output, re.IGNORECASE):
        return {"failure_reason": "timeout", "responder": None}
    if re.search(r"\bGeneral failure\b", output, re.IGNORECASE):
        return {"failure_reason": "local_network_error", "responder": None}
    return {"failure_reason": "no_response", "responder": None}


async def ping(host: str, timeout_ms: int, source_ip: str | None = None) -> dict[str, Any]:
    command = ["ping", "-n", "1", "-w", str(timeout_ms)]
    if source_ip:
        command += ["-S", source_ip]
    command.append(host)
    process = None
    try:
        process = await asyncio.wait_for(
            asyncio.create_subprocess_exec(
                *command, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            ),
            timeout=timeout_ms / 1000 + 1.0,
        )
        stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=timeout_ms / 1000 + 1.0)
        output = (stdout + b"\n" + stderr).decode(errors="replace")
        reachable = process.returncode == 0
        latency = parse_ping_latency(output) if reachable else None
        result = {"reachable": reachable, "latency_ms": latency}
        if not reachable:
            result.update(parse_ping_failure(output))
        return result
    except asyncio.CancelledError:
        if process and process.returncode is None:
            process.kill()
            await process.communicate()
        raise
    except (OSError, asyncio.TimeoutError, ValueError):
        if process and process.returncode is None:
            process.kill()
            await process.communicate()
        return {
            "reachable": False, "latency_ms": None,
            "failure_reason": "probe_error", "responder": None,
        }


async def tcp_check(host: str, port: int, timeout_ms: int, source_ip: str | None = None) -> bool:
    try:
        local_addr = (source_ip, 0) if source_ip else None
        reader, writer = await asyncio.wait_for(asyncio.open_connection(host, port, local_addr=local_addr), timeout_ms / 1000)
        writer.close()
        await writer.wait_closed()
        return True
    except (OSError, asyncio.TimeoutError, socket.gaierror):
        return False


async def http_check(url: str, timeout_ms: int, source_ip: str | None = None) -> bool:
    def request() -> bool:
        connection = None
        try:
            parsed = urlparse(url)
            host = parsed.hostname
            if not host:
                return False
            port = parsed.port or (443 if parsed.scheme == "https" else 80)
            source_address = (source_ip, 0) if source_ip else None
            if parsed.scheme == "https":
                connection = http.client.HTTPSConnection(host, port, timeout=timeout_ms / 1000, source_address=source_address)
            else:
                connection = http.client.HTTPConnection(host, port, timeout=timeout_ms / 1000, source_address=source_address)
            path = parsed.path or "/"
            if parsed.query:
                path += f"?{parsed.query}"
            connection.request("GET", path, headers={"User-Agent": "BEL-CyberNOC/1.0"})
            response = connection.getresponse()
            return 200 <= response.status < 400
        except Exception:
            return False
        finally:
            if connection:
                connection.close()
    return await asyncio.to_thread(request)


async def snmp_counters(config: MonitorConfig) -> tuple[int, int] | None:
    if not config.snmp.enabled:
        return None
    try:
        from pysnmp.hlapi.v3arch.asyncio import (
            CommunityData, ContextData, ObjectIdentity, ObjectType, SnmpEngine,
            UdpTransportTarget, get_cmd,
        )
        engine = SnmpEngine()
        target = await UdpTransportTarget.create((config.snmp.host, config.snmp.port), timeout=config.timeout_ms / 1000, retries=0)
        interface = config.snmp.interface_index
        base = "1.3.6.1.2.1.31.1.1.1" if config.snmp.counter_bits == 64 else "1.3.6.1.2.1.2.2.1"
        in_oid = f"{base}.{6 if config.snmp.counter_bits == 64 else 10}.{interface}"
        out_oid = f"{base}.{10 if config.snmp.counter_bits == 64 else 16}.{interface}"
        result = await get_cmd(
            engine, CommunityData(config.snmp.community, mpModel=1), target, ContextData(),
            ObjectType(ObjectIdentity(in_oid)), ObjectType(ObjectIdentity(out_oid)),
        )
        error_indication, error_status, _, var_binds = result
        if error_indication or error_status:
            return None
        return int(var_binds[0][1]), int(var_binds[1][1])
    except Exception:
        return None


def local_interface_counters(source_ip: str | None = None) -> tuple[int, int] | None:
    interfaces = psutil.net_io_counters(pernic=True)
    if not interfaces:
        return None
    selected_name: str | None = None
    if source_ip:
        for name, addresses in psutil.net_if_addrs().items():
            if any(address.address.split("%", 1)[0] == source_ip for address in addresses if address.family == socket.AF_INET):
                selected_name = name
                break
    stats = psutil.net_if_stats()
    candidates = [name for name in interfaces if not name.lower().startswith(("loopback", "lo"))]
    if selected_name is None:
        selected_name = next((name for name in candidates if stats.get(name) and stats[name].isup), None)
    counters = interfaces.get(selected_name) if selected_name else None
    if counters is None:
        return None
    return counters.bytes_recv, counters.bytes_sent


def parse_arp_entries(output: str) -> set[str]:
    """Return valid IPv4 addresses currently present in Windows ARP output."""
    entries: set[str] = set()
    for line in output.splitlines():
        match = ARP_ENTRY_RE.match(line)
        if not match:
            continue
        try:
            ipaddress.ip_address(match.group("ip"))
        except ValueError:
            continue
        entries.add(match.group("ip"))
    return entries


def normalize_mac_address(value: Any) -> str | None:
    try:
        octets = value.asOctets() if hasattr(value, "asOctets") else bytes(value)
    except (TypeError, ValueError):
        return None
    if len(octets) != 6 or not any(octets) or octets[0] & 1:
        return None
    return ":".join(f"{octet:02x}" for octet in octets)


def parse_bridge_fdb_mac(oid: str, base_oid: str, status: Any) -> str | None:
    try:
        if int(status) != 3:
            return None
    except (TypeError, ValueError):
        return None
    prefix = f"{base_oid}."
    if not oid.startswith(prefix):
        return None
    try:
        suffix = [int(part) for part in oid[len(prefix):].split(".")]
        if len(suffix) < 6:
            return None
        octets = bytes(suffix[-6:])
    except (ValueError, OverflowError):
        return None
    return normalize_mac_address(octets)


async def _walk_snmp_table(engine: Any, auth: Any, target: Any, base_oid: str, timeout_seconds: float) -> list[tuple[str, Any]] | None:
    from pysnmp.hlapi.v3arch.asyncio import ContextData, ObjectIdentity, ObjectType, walk_cmd

    async def collect() -> list[tuple[str, Any]] | None:
        rows: list[tuple[str, Any]] = []
        async for error_indication, error_status, _, var_binds in walk_cmd(
            engine, auth, target, ContextData(), ObjectType(ObjectIdentity(base_oid)),
            lexicographicMode=False,
        ):
            if error_indication or error_status:
                return None
            for oid, value in var_binds:
                oid_text = oid.prettyPrint()
                if oid_text.startswith(f"{base_oid}."):
                    rows.append((oid_text, value))
                if len(rows) >= 4096:
                    return rows
        return rows or None

    try:
        return await asyncio.wait_for(collect(), timeout=timeout_seconds)
    except (asyncio.TimeoutError, OSError, ValueError):
        return None


async def snmp_connected_clients(config: MonitorConfig) -> dict[str, Any] | None:
    if not config.snmp.client_discovery_enabled or not config.snmp.host or not config.snmp.community:
        return None
    engine = None
    try:
        from pysnmp.hlapi.v3arch.asyncio import CommunityData, SnmpEngine, UdpTransportTarget

        engine = SnmpEngine()
        target = await UdpTransportTarget.create(
            (config.snmp.host, config.snmp.port), timeout=config.timeout_ms / 1000, retries=0,
        )
        auth = CommunityData(config.snmp.community, mpModel=1)
        timeout_seconds = max(5.0, config.timeout_ms / 1000 * 4)
        table_oids = (
            "1.3.6.1.2.1.4.22.1.2",  # IP-MIB ipNetToMediaPhysAddress
            "1.3.6.1.2.1.4.35.1.4",  # IP-MIB ipNetToPhysicalPhysAddress
            "1.3.6.1.2.1.17.4.3.1.3",  # BRIDGE-MIB dot1dTpFdbStatus
            "1.3.6.1.2.1.17.7.1.2.2.1.3",  # Q-BRIDGE-MIB dot1qTpFdbStatus
        )
        tables = await asyncio.gather(*(
            _walk_snmp_table(engine, auth, target, base_oid, timeout_seconds)
            for base_oid in table_oids
        ))
        if all(rows is None for rows in tables):
            return None
        macs = {
            mac for _, value in (tables[0] or []) + (tables[1] or [])
            if (mac := normalize_mac_address(value)) is not None
        }
        for table_index in (2, 3):
            base_oid = table_oids[table_index]
            macs.update(
                mac for oid, status in tables[table_index] or []
                if (mac := parse_bridge_fdb_mac(oid, base_oid, status)) is not None
            )
        return {"count": len(macs), "source": "snmp", "endpoint": config.snmp.host}
    except Exception:
        return None
    finally:
        if engine is not None:
            try:
                engine.close_dispatcher()
            except Exception:
                pass


def _local_network_for(endpoint: str, source_ip: str | None) -> ipaddress.IPv4Network | None:
    try:
        endpoint_ip = ipaddress.ip_address(endpoint)
    except ValueError:
        return None
    if not isinstance(endpoint_ip, ipaddress.IPv4Address):
        return None
    addresses = psutil.net_if_addrs()
    preferred: list[tuple[str, str, str]] = []
    for name, values in addresses.items():
        for value in values:
            if value.family != socket.AF_INET or not value.netmask:
                continue
            if source_ip and value.address == source_ip:
                preferred.insert(0, (name, value.address, value.netmask))
            elif endpoint_ip in ipaddress.ip_network(f"{value.address}/{value.netmask}", strict=False):
                preferred.append((name, value.address, value.netmask))
    for _, address, netmask in preferred:
        try:
            network = ipaddress.ip_network(f"{address}/{netmask}", strict=False)
        except ValueError:
            continue
        if endpoint_ip in network:
            return network
    return None


def connected_clients(endpoint: str, source_ip: str | None = None) -> dict[str, Any]:
    """Estimate active local clients from the endpoint's Windows ARP subnet."""
    network = _local_network_for(endpoint, source_ip)
    if network is None:
        return {"count": None, "source": "unavailable", "endpoint": endpoint}
    try:
        completed = subprocess.run(
            ["arp", "-a"], capture_output=True, text=True, timeout=3,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return {"count": None, "source": "unavailable", "endpoint": endpoint}
    if completed.returncode != 0:
        return {"count": None, "source": "unavailable", "endpoint": endpoint}
    excluded = {endpoint}
    if source_ip:
        excluded.add(source_ip)
    clients = {
        address for address in parse_arp_entries(completed.stdout)
        if ipaddress.ip_address(address) in network and address not in excluded
    }
    return {"count": len(clients), "source": "windows-arp", "endpoint": endpoint}


class MonitorEngine:
    def __init__(self, monitors: list[MonitorConfig], store: HistoryStore, publish):
        self.monitors = {monitor.id: monitor for monitor in monitors}
        self.store = store
        self.publish = publish
        self.tasks: dict[str, asyncio.Task] = {}
        self.state: dict[str, dict[str, Any]] = {}
        self.bandwidth_previous: dict[str, tuple[int, int, float, str]] = {}
        self.running = False

    def _initial_state(self, monitor: MonitorConfig) -> dict[str, Any]:
        previous = self.store.recent_samples(monitor.id, 1)
        status = previous[-1]["status"] if previous else "unknown"
        reason = status
        if status in ("gateway_down", "upstream_down", "application_down"):
            status = "down"
        incident = self.store.open_incident(monitor.id)
        started_at = incident["occurred_at"] if incident else None
        latest_reminder = self.store.latest_reminder(monitor.id, started_at) if started_at else None
        if incident:
            status = "down"
            reason = incident["detail"].lower().replace(" ", "_")
        return {"status": status if status != "unknown" else "unknown", "reason": reason,
                "failure_count": 0, "success_count": 0,
                "loss_window": deque(maxlen=20), "gateway_loss_window": deque(maxlen=20),
                "gateway_reachable": bool(previous[-1]["gateway_reachable"]) if previous and previous[-1]["gateway_reachable"] is not None else None,
                "target_reachable": bool(previous[-1]["target_reachable"]) if previous and previous[-1]["target_reachable"] is not None else None,
                "gateway_probe_failures": 0, "gateway_probe_successes": 0,
                "target_probe_failures": 0, "target_probe_successes": 0,
                "incident_id": incident["id"] if incident else None,
                "down_started_at": started_at,
                "last_down_alert_at": latest_reminder or started_at}

    async def start(self) -> None:
        self.running = True
        await self.reconfigure(list(self.monitors.values()))

    async def stop(self) -> None:
        self.running = False
        for task in self.tasks.values():
            task.cancel()
        await asyncio.gather(*self.tasks.values(), return_exceptions=True)
        self.tasks.clear()

    async def reconfigure(self, monitors: list[MonitorConfig]) -> None:
        updated_monitors = {monitor.id: monitor for monitor in monitors}
        changed_ids = {
            monitor_id for monitor_id in self.tasks
            if monitor_id not in updated_monitors
            or self.monitors.get(monitor_id) != updated_monitors[monitor_id]
            or not updated_monitors[monitor_id].enabled
        }
        for monitor_id in changed_ids:
            self.tasks[monitor_id].cancel()
        await asyncio.gather(
            *(self.tasks[monitor_id] for monitor_id in changed_ids),
            return_exceptions=True,
        )
        for monitor_id in changed_ids:
            self.tasks.pop(monitor_id, None)
            self.bandwidth_previous.pop(monitor_id, None)
        self.monitors = updated_monitors
        self.state = {
            key: self.state[key] if key in self.state else self._initial_state(value)
            for key, value in self.monitors.items()
        }
        if self.running:
            for monitor in self.monitors.values():
                if monitor.enabled and monitor.id not in self.tasks:
                    self.tasks[monitor.id] = asyncio.create_task(self._run_monitor(monitor), name=f"monitor-{monitor.id}")

    def snapshot(self) -> dict[str, Any]:
        ist = timezone(timedelta(hours=5, minutes=30), name="IST")
        today_ist = datetime.now(ist).replace(hour=0, minute=0, second=0, microsecond=0)
        day_start = today_ist.astimezone(timezone.utc).isoformat()
        now = datetime.now(timezone.utc).isoformat()
        monitors = []
        for monitor in self.monitors.values():
            state = self.state.get(monitor.id, {})
            samples = self.store.recent_samples(monitor.id)
            latest = samples[-1] if samples else None
            uptime_pct, uptime_coverage_pct = self.store.daily_uptime_metrics(
                monitor.id, day_start, now, max_gap_seconds=monitor.interval_seconds * 2,
            )
            visible_status = "disabled" if not monitor.enabled else (
                state.get("reason") if state.get("status") == "down" else state.get("status", "unknown")
            )
            monitors.append({
                "config": monitor.model_dump(mode="json"),
                "status": visible_status,
                "failure_count": state.get("failure_count", 0),
                "last_check": latest.get("checked_at") if latest else None,
                "gateway_reachable": (
                    state.get("gateway_reachable", bool(latest["gateway_reachable"]) if latest and latest.get("gateway_reachable") is not None else None)
                ),
                "target_reachable": (
                    state.get("target_reachable", bool(latest["target_reachable"]) if latest and latest.get("target_reachable") is not None else None)
                ),
                "gateway_latency_ms": latest.get("gateway_latency_ms") if latest else None,
                "latency_ms": latest.get("latency_ms") if latest else None,
                "packet_loss_pct": latest.get("packet_loss_pct") if latest else None,
                "gateway_packet_loss_pct": latest.get("gateway_packet_loss_pct") if latest else None,
                "target_packet_loss_pct": latest.get("target_packet_loss_pct", latest.get("packet_loss_pct")) if latest else None,
                "probe_diagnostics": state.get("probe_diagnostics", {
                    "gateway_failure_reason": latest.get("gateway_failure_reason") if latest else None,
                    "gateway_responder": latest.get("gateway_responder") if latest else None,
                    "target_failure_reason": latest.get("target_failure_reason") if latest else None,
                    "target_responder": latest.get("target_responder") if latest else None,
                    "tcp_reachable": latest.get("tcp_reachable") if latest else None,
                    "http_reachable": latest.get("http_reachable") if latest else None,
                }),
                "last_probe_error": state.get("last_probe_error"),
                "rx_bps": latest.get("rx_bps") if latest else None,
                "tx_bps": latest.get("tx_bps") if latest else None,
                "uptime_pct_24h": uptime_pct,
                "uptime_coverage_pct": uptime_coverage_pct,
                "route_strategy": "source-address" if monitor.source_ip else "windows-default-route",
                "connected_clients": state.get("connected_clients", {"count": None, "source": "awaiting-sample", "endpoint": monitor.gateway_ip}),
                "history": samples,
            })
        return {"monitors": monitors, "events": self.store.recent_events(), "server_time": utc_now()}

    async def _run_monitor(self, monitor: MonitorConfig) -> None:
        state = self.state.setdefault(monitor.id, self._initial_state(monitor))
        while True:
            started = time.monotonic()
            try:
                gateway, target = await asyncio.gather(
                    ping(monitor.gateway_ip, monitor.timeout_ms, monitor.source_ip),
                    ping(monitor.target, monitor.timeout_ms, monitor.source_ip),
                )
                tcp_reachable: bool | None = None
                http_reachable: bool | None = None
                if monitor.tcp_port:
                    tcp_reachable = await tcp_check(monitor.target, monitor.tcp_port, monitor.timeout_ms, monitor.source_ip)
                if monitor.http_url:
                    http_reachable = await http_check(monitor.http_url, monitor.timeout_ms, monitor.source_ip)
                application_checks = [
                    result for result in (tcp_reachable, http_reachable) if result is not None
                ]
                application_ok = all(application_checks) if application_checks else None
                raw_status = classify_probe_status(
                    gateway["reachable"], target["reachable"], application_ok,
                    gateway["latency_ms"], target["latency_ms"], monitor.latency_warning_ms,
                )
                update_endpoint_reachability(
                    state, "gateway", gateway["reachable"],
                    monitor.failure_threshold, monitor.recovery_threshold,
                )
                update_endpoint_reachability(
                    state, "target", target["reachable"],
                    monitor.failure_threshold, monitor.recovery_threshold,
                )
                state["probe_diagnostics"] = {
                    "gateway_failure_reason": gateway.get("failure_reason"),
                    "gateway_responder": gateway.get("responder"),
                    "target_failure_reason": target.get("failure_reason"),
                    "target_responder": target.get("responder"),
                    "tcp_reachable": tcp_reachable,
                    "http_reachable": http_reachable,
                }

                gateway_loss_window = state["gateway_loss_window"]
                gateway_loss_window.append(0 if gateway["reachable"] else 100)
                gateway_loss = sum(gateway_loss_window) / len(gateway_loss_window)
                target_loss_window = state["loss_window"]
                target_loss_window.append(0 if target["reachable"] else 100)
                target_loss = sum(target_loss_window) / len(target_loss_window)
                counters = await snmp_counters(monitor) if monitor.throughput_enabled else None
                counter_source = "snmp"
                if counters is None and monitor.throughput_enabled:
                    counters = await asyncio.to_thread(local_interface_counters, monitor.source_ip)
                    counter_source = "local"
                rx_bps = tx_bps = None
                if counters:
                    now = time.monotonic()
                    previous = self.bandwidth_previous.get(monitor.id)
                    if previous and previous[3] == counter_source:
                        prior_rx, prior_tx, prior_at, _ = previous
                        counter_bits = monitor.snmp.counter_bits if counter_source == "snmp" else 64
                        rx_bps = bandwidth_delta(prior_rx, counters[0], now - prior_at, counter_bits)
                        tx_bps = bandwidth_delta(prior_tx, counters[1], now - prior_at, counter_bits)
                    self.bandwidth_previous[monitor.id] = (counters[0], counters[1], now, counter_source)
                now = time.monotonic()
                last_scan = state.get("connected_clients_scan_at", 0.0)
                if now - last_scan >= 60 or "connected_clients" not in state:
                    if monitor.snmp.client_discovery_enabled:
                        client_data = await snmp_connected_clients(monitor)
                        if client_data is None:
                            client_endpoint = monitor.gateway_ip
                            client_data = await asyncio.to_thread(connected_clients, client_endpoint, monitor.source_ip)
                            if client_data["count"] is None:
                                client_endpoint = monitor.target
                                client_data = await asyncio.to_thread(connected_clients, client_endpoint, monitor.source_ip)
                    else:
                        client_endpoint = monitor.gateway_ip
                        client_data = await asyncio.to_thread(connected_clients, client_endpoint, monitor.source_ip)
                        if client_data["count"] is None:
                            client_endpoint = monitor.target
                            client_data = await asyncio.to_thread(connected_clients, client_endpoint, monitor.source_ip)
                    state["connected_clients"] = client_data
                    state["connected_clients_scan_at"] = time.monotonic()

                state, transition = update_state(state, raw_status, monitor)
                checked_at = utc_now()
                record_status = state.get("reason") if state["status"] == "down" else state["status"]
                if record_status == "unknown":
                    record_status = raw_status
                sample = {
                    "monitor_id": monitor.id, "checked_at": checked_at, "status": record_status,
                    "gateway_reachable": int(gateway["reachable"]), "target_reachable": int(target["reachable"]),
                    "gateway_latency_ms": gateway["latency_ms"], "latency_ms": target["latency_ms"],
                    "packet_loss_pct": target_loss,
                    "gateway_packet_loss_pct": gateway_loss, "target_packet_loss_pct": target_loss,
                    "gateway_failure_reason": gateway.get("failure_reason"),
                    "gateway_responder": gateway.get("responder"),
                    "target_failure_reason": target.get("failure_reason"),
                    "target_responder": target.get("responder"),
                    "tcp_reachable": None if tcp_reachable is None else int(tcp_reachable),
                    "http_reachable": None if http_reachable is None else int(http_reachable),
                    "rx_bps": rx_bps, "tx_bps": tx_bps,
                }
                state["last_probe_error"] = None
                self.store.save_sample(sample)
                if transition:
                    event = {
                        "monitor_id": monitor.id, "monitor_name": monitor.name, "occurred_at": checked_at,
                        "kind": transition,
                        "detail": {
                            "gateway_down": "GATEWAY DOWN",
                            "upstream_down": "TARGET DOWN",
                            "application_down": "APPLICATION DOWN",
                        }.get(raw_status, raw_status.replace("_", " ").upper()),
                    }
                    event["id"] = self.store.save_event(event)
                    if transition == "down":
                        state["incident_id"] = event["id"]
                        state["down_started_at"] = checked_at
                        state["last_down_alert_at"] = checked_at
                    if transition == "recovered":
                        self.store.resolve_open_event(monitor.id, checked_at)
                        state["incident_id"] = None
                        state["down_started_at"] = None
                        state["last_down_alert_at"] = None
                    await self.publish({"type": "event", "event": event})
                if should_emit_down_reminder(state, checked_at, monitor.alert_repeat_minutes):
                    reminder = {
                        "monitor_id": monitor.id,
                        "monitor_name": monitor.name,
                        "occurred_at": checked_at,
                        "kind": "alert_reminder",
                        "detail": "DOWN REMINDER",
                    }
                    reminder["id"] = self.store.save_alert_reminder(
                        monitor.id, state["incident_id"], checked_at,
                    )
                    state["last_down_alert_at"] = checked_at
                    await self.publish({"type": "alert_reminder", "event": reminder})
                await self.publish({"type": "snapshot", "data": self.snapshot()})
            except asyncio.CancelledError:
                raise
            except Exception as error:
                state["last_probe_error"] = f"{type(error).__name__}: {error}"
                logger.exception("Monitor check failed for %s", monitor.id)
                await self.publish({
                    "type": "engine_error",
                    "monitor_id": monitor.id,
                    "message": state["last_probe_error"],
                })
            delay = max(0, monitor.interval_seconds - (time.monotonic() - started))
            await asyncio.sleep(delay)