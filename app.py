#!/usr/bin/env python3
from collections import deque
from concurrent.futures import ThreadPoolExecutor
import copy
import gzip
import hashlib
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import math
import os
from pathlib import Path
import re
import signal
import socket
import subprocess
import threading
import time
import urllib.request
from urllib.parse import parse_qs, urlencode, urlparse


APP_DIR = Path(__file__).resolve().parent
CONFIG_PATH = Path(os.environ.get("PROBE_CONFIG", APP_DIR / "config.json"))
STATE_PATH = Path(os.environ.get("PROBE_STATE", APP_DIR / "state.json.gz"))
STATIC_DIR = APP_DIR / "static"
ALL_TARGETS = "__all__"

DEFAULT_MAX_POINTS = 1000
MAX_ALLOWED_POINTS = 4000
SNAPSHOT_CACHE_TTL_SEC = 2.0
STATE_SAVE_INTERVAL_SEC = 900.0
GZIP_MIN_BYTES = 512

STATE_LOCK = threading.Lock()
STATE = {
    "started_at": int(time.time() * 1000),
    "results": {},   # tid -> {"latest": (t, lat, ok, err), "series": deque[(t, lat, ok, err)]}
    "targets": [],
    "network": {},
}

CONFIG_LOCK = threading.Lock()
CONFIG_CACHE = {"key": None, "data": None}

SNAPSHOT_CACHE_LOCK = threading.Lock()
SNAPSHOT_CACHE = {}  # cache_key -> (expires_at, raw_bytes, gzip_bytes)

STATIC_CACHE_LOCK = threading.Lock()
STATIC_CACHE = {}  # str(path) -> (stat_key, raw_bytes, gzip_bytes, etag)

PROBE_EXECUTOR = ThreadPoolExecutor(max_workers=8, thread_name_prefix="probe")
REMOTE_EXECUTOR = ThreadPoolExecutor(max_workers=8, thread_name_prefix="remote")


def now_ms():
    return int(time.time() * 1000)


def json_bytes(payload):
    return json.dumps(
        payload,
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")


def invalidate_snapshot_cache():
    with SNAPSHOT_CACHE_LOCK:
        SNAPSHOT_CACHE.clear()


def read_network_counters():
    dev_path = Path("/proc/net/dev")
    if not dev_path.exists():
        return None
    rx_bytes = 0
    tx_bytes = 0
    try:
        content = dev_path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return None
    for line in content.splitlines()[2:]:
        if ":" not in line:
            continue
        iface, values = line.split(":", 1)
        if iface.strip() == "lo":
            continue
        fields = values.split()
        if len(fields) < 16:
            continue
        try:
            rx_bytes += int(fields[0])
            tx_bytes += int(fields[8])
        except ValueError:
            continue
    return {"rx_bytes": rx_bytes, "tx_bytes": tx_bytes}


def update_network_snapshot(min_interval_ms=0):
    timestamp = now_ms()
    with STATE_LOCK:
        previous = STATE.get("network") or {}
        if min_interval_ms > 0 and previous.get("updated_at"):
            if timestamp - int(previous["updated_at"]) < min_interval_ms:
                return dict(previous)

    counters = read_network_counters()
    with STATE_LOCK:
        previous = STATE.get("network") or {}
        if counters is None:
            return dict(previous)
        prev_ts = int(previous.get("updated_at", 0))
        elapsed = (timestamp - prev_ts) / 1000.0 if prev_ts else 0.0
        if "rx_bytes" in previous and "tx_bytes" in previous and elapsed >= 0.2:
            rx_rate = max(0.0, (counters["rx_bytes"] - int(previous["rx_bytes"])) / elapsed)
            tx_rate = max(0.0, (counters["tx_bytes"] - int(previous["tx_bytes"])) / elapsed)
        else:
            rx_rate = float(previous.get("rx_bytes_per_sec", 0.0))
            tx_rate = float(previous.get("tx_bytes_per_sec", 0.0))
        current = {
            "rx_bytes": counters["rx_bytes"],
            "tx_bytes": counters["tx_bytes"],
            "rx_bytes_per_sec": round(rx_rate, 2),
            "tx_bytes_per_sec": round(tx_rate, 2),
            "updated_at": timestamp,
        }
        STATE["network"] = current
        return dict(current)


def network_snapshot():
    return update_network_snapshot(min_interval_ms=1500)


def parse_snapshot_query(parsed):
    params = parse_qs(parsed.query)
    include_history = (params.get("history") or ["1"])[-1] != "0"
    raw_mode = (params.get("raw") or ["0"])[-1] in ("1", "true", "yes")
    trim_peaks = (params.get("trim_peaks") or ["0"])[-1] in ("1", "true", "yes")

    hours = None
    raw_hours = (params.get("hours") or [""])[-1].strip()
    if raw_hours:
        try:
            val = float(raw_hours)
            if 0 < val <= 168:
                hours = val
        except ValueError:
            pass

    since_ms = None
    raw_since = (params.get("since") or [""])[-1].strip()
    if raw_since:
        try:
            val = int(raw_since)
            if val > 0:
                since_ms = val
        except ValueError:
            pass

    if raw_mode:
        max_points = 0
    else:
        raw_mp = (params.get("max_points") or [""])[-1].strip()
        if raw_mp:
            try:
                val = int(raw_mp)
                max_points = 0 if val <= 0 else min(MAX_ALLOWED_POINTS, max(60, val))
            except ValueError:
                max_points = DEFAULT_MAX_POINTS
        else:
            max_points = DEFAULT_MAX_POINTS

    return {
        "include_history": include_history,
        "hours": hours,
        "since_ms": since_ms,
        "max_points": max_points,
        "raw": raw_mode,
        "trim_peaks": trim_peaks,
    }


def default_config():
    return {
        "node_id": "local",
        "node_name": socket.gethostname(),
        "location": "local",
        "bind_host": "0.0.0.0",
        "port": 8099,
        "admin_token": "",
        "dashboard_enabled": True,
        "interval_seconds": 5,
        "history_minutes": 1440,
        "selected_target": ALL_TARGETS,
        "targets": [
            {
                "id": "cloudflare-dns",
                "name": "Cloudflare DNS",
                "kind": "icmp",
                "host": "1.1.1.1",
            },
            {
                "id": "google-dns",
                "name": "Google DNS",
                "kind": "icmp",
                "host": "8.8.8.8",
            },
        ],
        "remote_nodes": [],
    }


def load_config(mutable=False):
    with CONFIG_LOCK:
        try:
            st = CONFIG_PATH.stat()
            stat_key = (st.st_mtime_ns, st.st_size)
        except OSError:
            stat_key = None

        if CONFIG_CACHE["data"] is not None and CONFIG_CACHE["key"] == stat_key:
            data = CONFIG_CACHE["data"]
            return copy.deepcopy(data) if mutable else data

        cfg = default_config()
        if stat_key is not None:
            with CONFIG_PATH.open("r", encoding="utf-8") as f:
                user_config = json.load(f)
            cfg.update(user_config)
        CONFIG_CACHE["key"] = stat_key
        CONFIG_CACHE["data"] = cfg
        return copy.deepcopy(cfg) if mutable else cfg


def save_config(config):
    CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = CONFIG_PATH.with_suffix(CONFIG_PATH.suffix + ".tmp")
    with tmp_path.open("w", encoding="utf-8") as f:
        json.dump(config, f, ensure_ascii=False, indent=2)
        f.write("\n")
    tmp_path.replace(CONFIG_PATH)
    with CONFIG_LOCK:
        try:
            st = CONFIG_PATH.stat()
            CONFIG_CACHE["key"] = (st.st_mtime_ns, st.st_size)
        except OSError:
            CONFIG_CACHE["key"] = None
        CONFIG_CACHE["data"] = copy.deepcopy(config)
    invalidate_snapshot_cache()


def public_config(config):
    safe = {
        "node_id": config.get("node_id", "local"),
        "node_name": config.get("node_name", socket.gethostname()),
        "location": config.get("location", ""),
        "port": config.get("port", 8099),
        "interval_seconds": config.get("interval_seconds", 5),
        "history_minutes": config.get("history_minutes", 1440),
        "dashboard_enabled": bool(config.get("dashboard_enabled", True)),
        "selected_target": str(config.get("selected_target") or ALL_TARGETS),
        "targets": sanitize_targets(config.get("targets", [])),
        "remote_nodes": [],
        "admin_enabled": bool(config.get("admin_token")),
    }
    for node in config.get("remote_nodes", []):
        item = dict(node)
        item.pop("admin_token", None)
        item.pop("token", None)
        safe["remote_nodes"].append(item)
    return safe


def dashboard_enabled(config):
    return bool(config.get("dashboard_enabled", True))


def normalize_id(raw, fallback="target"):
    return re.sub(r"[^a-zA-Z0-9_-]+", "-", str(raw).strip().lower()).strip("-") or fallback


def target_id(target):
    raw = target.get("id") or target.get("name") or target.get("host") or target.get("url")
    return normalize_id(raw)


def sanitize_targets(targets):
    clean = []
    for target in targets:
        item = dict(target)
        item["id"] = target_id(item)
        item.setdefault("name", item["id"])
        item.setdefault("kind", "icmp")
        clean.append(item)
    return clean


def selected_target_for(config, targets):
    selected = str(config.get("selected_target") or ALL_TARGETS)
    if selected == ALL_TARGETS:
        return ALL_TARGETS
    target_ids = {target.get("id") for target in targets}
    return selected if selected in target_ids else ALL_TARGETS


def validate_selected_target(payload):
    raw = str(payload.get("selected_target") or payload.get("target_id") or ALL_TARGETS).strip()
    if not raw or raw == ALL_TARGETS:
        return ALL_TARGETS
    return normalize_id(raw)


def validate_remote_node(node):
    item = dict(node)
    url = str(item.get("url", "")).strip().rstrip("/")
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError("VPS URL must start with http:// or https://")
    item["url"] = url
    item["id"] = re.sub(
        r"[^a-zA-Z0-9_-]+",
        "-",
        str(item.get("id") or item.get("name") or parsed.netloc).lower(),
    ).strip("-")
    if not item["id"]:
        raise ValueError("VPS ID is required")
    item["name"] = str(item.get("name") or item["id"]).strip()
    item["location"] = str(item.get("location") or "").strip()
    token = str(item.get("admin_token") or item.get("token") or "").strip()
    if token:
        item["admin_token"] = token
    item.pop("token", None)
    return item


def validate_node_profile(payload):
    item = dict(payload)
    name = str(item.get("name") or item.get("node_name") or "").strip()
    if not name:
        raise ValueError("VPS name is required")
    return {
        "name": name,
        "location": str(item.get("location") or "").strip(),
    }


def public_node_profile(config):
    return {
        "id": config.get("node_id", "local"),
        "name": config.get("node_name", socket.gethostname()),
        "location": config.get("location", ""),
    }


def update_local_node_profile(config, profile):
    config["node_name"] = profile["name"]
    config["location"] = profile["location"]
    save_config(config)
    return public_node_profile(config)


def validate_target(target):
    item = dict(target)
    item["kind"] = str(item.get("kind", "icmp")).lower()
    if item["kind"] not in ("icmp", "http", "tcp"):
        raise ValueError("target kind must be icmp, http, or tcp")
    item["id"] = target_id(item)
    item["name"] = str(item.get("name") or item["id"]).strip()
    item["timeout_seconds"] = float(item.get("timeout_seconds", 3))
    if item["kind"] == "http":
        url = str(item.get("url", "")).strip()
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise ValueError("HTTP target URL must start with http:// or https://")
        item["url"] = url
        item.pop("host", None)
        item.pop("port", None)
    elif item["kind"] == "tcp":
        host = str(item.get("host", "")).strip()
        port = int(item.get("port", 0))
        if not host or port < 1 or port > 65535:
            raise ValueError("TCP target requires host and valid port")
        item["host"] = host
        item["port"] = port
        item.pop("url", None)
    else:
        host = str(item.get("host", "")).strip()
        if not host:
            raise ValueError("ICMP target requires host")
        item["host"] = host
        item.pop("url", None)
        item.pop("port", None)
    return item


def upsert_by_id(items, item):
    result = [old for old in items if old.get("id") != item.get("id")]
    result.append(item)
    return result


def remove_by_id(items, item_id):
    return [old for old in items if old.get("id") != item_id]


def parse_node_ids(payload):
    if "node_ids" not in payload:
        return None
    node_ids = payload.get("node_ids")
    if not isinstance(node_ids, list):
        raise ValueError("node_ids must be a list")
    clean = {str(item).strip() for item in node_ids if str(item).strip()}
    if not clean:
        raise ValueError("select at least one VPS node")
    return clean


def post_remote_json(node, path, body):
    request = urllib.request.Request(
        node["url"].rstrip("/") + path,
        data=json_bytes(body),
        headers={
            "Content-Type": "application/json",
            "Accept-Encoding": "gzip",
        },
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=4) as response:
        response.read()


def sync_target_to_remote_nodes(config, target, node_ids=None):
    synced = []
    skipped = []
    for node in config.get("remote_nodes", []):
        node_id = node.get("id")
        if node_ids is not None and node_id not in node_ids:
            continue
        token = node.get("admin_token") or ""
        if not token:
            skipped.append({"id": node_id, "reason": "missing remote token"})
            continue
        try:
            post_remote_json(
                node,
                "/api/targets",
                {
                    "admin_token": token,
                    "target": target,
                    "sync": False,
                },
            )
            synced.append({"id": node_id, "ok": True, "action": "upsert"})
        except Exception as exc:
            skipped.append({"id": node_id, "reason": str(exc)[:120]})
    return synced, skipped


def delete_target_from_remote_nodes(config, target_id_value, node_ids=None):
    synced = []
    skipped = []
    for node in config.get("remote_nodes", []):
        node_id = node.get("id")
        if node_ids is not None and node_id not in node_ids:
            continue
        token = node.get("admin_token") or ""
        if not token:
            skipped.append({"id": node_id, "reason": "missing remote token"})
            continue
        try:
            post_remote_json(
                node,
                "/api/targets/delete",
                {
                    "admin_token": token,
                    "target_id": target_id_value,
                },
            )
            synced.append({"id": node_id, "ok": True, "action": "delete"})
        except Exception as exc:
            skipped.append({"id": node_id, "reason": str(exc)[:120]})
    return synced, skipped


def apply_target_to_node_ids(config, target, node_ids):
    local_id = str(config.get("node_id", "local"))
    target_id_value = target["id"]
    if local_id in node_ids:
        config["targets"] = upsert_by_id(config.get("targets", []), target)
    else:
        config["targets"] = remove_by_id(config.get("targets", []), target_id_value)
    save_config(config)

    remote_ids = {str(node.get("id")) for node in config.get("remote_nodes", [])}
    add_ids = node_ids & remote_ids
    delete_ids = remote_ids - node_ids
    added, add_skipped = sync_target_to_remote_nodes(config, target, add_ids)
    deleted, delete_skipped = delete_target_from_remote_nodes(config, target_id_value, delete_ids)
    return added + deleted, add_skipped + delete_skipped


def ping_latency(host, timeout=2):
    started = time.perf_counter()
    try:
        proc = subprocess.run(
            ["ping", "-n", "-c", "1", "-W", str(timeout), host],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout + 1,
            check=False,
        )
    except Exception as exc:
        return None, str(exc)[:120]
    output = proc.stdout + proc.stderr
    match = re.search(r"time[=<]([0-9.]+)\s*ms", output)
    if proc.returncode == 0 and match:
        return float(match.group(1)), ""
    if proc.returncode == 0:
        return (time.perf_counter() - started) * 1000, ""
    return None, "icmp timeout"


def http_latency(url, timeout=4):
    request = urllib.request.Request(
        url,
        headers={"User-Agent": "vps-latency-probe/2.1"},
        method="GET",
    )
    started = time.perf_counter()
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            response.read(512)
            latency = (time.perf_counter() - started) * 1000
            if response.status >= 500:
                return latency, f"http {response.status}"
            return latency, ""
    except Exception as exc:
        return None, str(exc)[:120]


def tcp_latency(host, port, timeout=3):
    started = time.perf_counter()
    try:
        with socket.create_connection((host, int(port)), timeout=timeout):
            return (time.perf_counter() - started) * 1000, ""
    except Exception as exc:
        return None, str(exc)[:120]


def probe_target(target):
    kind = target.get("kind", "icmp").lower()
    timeout = float(target.get("timeout_seconds", 3))
    if kind == "http":
        return http_latency(target["url"], timeout=timeout)
    if kind == "tcp":
        return tcp_latency(target["host"], target["port"], timeout=timeout)
    return ping_latency(target["host"], timeout=max(1, int(timeout)))


def sample_to_dict(sample, include_empty_error=False):
    t, lat, ok, err = sample
    item = {"t": t, "latency_ms": lat, "ok": ok}
    if err or include_empty_error:
        item["error"] = err
    return item


def quantile_sorted(vals, q):
    n = len(vals)
    if n == 0:
        return None
    idx = (n - 1) * q
    lo = int(math.floor(idx))
    hi = int(math.ceil(idx))
    if lo == hi:
        return vals[lo]
    return vals[lo] + (vals[hi] - vals[lo]) * (idx - lo)


def compute_raw_stats(samples):
    total = len(samples)
    if total == 0:
        return {
            "count": 0,
            "ok_count": 0,
            "loss_pct": 0.0,
            "min": None,
            "p50": None,
            "avg": None,
            "p95": None,
            "p99": None,
            "max": None,
            "peak_cutoff": None,
            "trimmed_count": 0,
        }

    vals = [s[1] for s in samples if s[1] is not None and s[2]]
    ok_count = len(vals)
    loss_pct = round(((total - ok_count) / total) * 100.0, 2)
    if not vals:
        return {
            "count": total,
            "ok_count": 0,
            "loss_pct": loss_pct,
            "min": None,
            "p50": None,
            "avg": None,
            "p95": None,
            "p99": None,
            "max": None,
            "peak_cutoff": None,
            "trimmed_count": 0,
        }

    vals.sort()
    q1 = quantile_sorted(vals, 0.25)
    p50 = quantile_sorted(vals, 0.50)
    q3 = quantile_sorted(vals, 0.75)
    p90 = quantile_sorted(vals, 0.90)
    p95 = quantile_sorted(vals, 0.95)
    p99 = quantile_sorted(vals, 0.99)
    avg = sum(vals) / ok_count

    # Robust peak cutoff computed on FULL RAW distribution (immune to downsampling bias)
    iqr = max(q3 - q1, 1.0)
    spread = max(iqr, p90 - p50, 1.0)
    peak_cutoff = max(q3 + spread * 3.0, p50 + max(20.0, p50 * 0.35))
    # Count how many raw valid samples exceed peak_cutoff
    trimmed_count = 0
    if ok_count >= 5:
        for v in reversed(vals):
            if v > peak_cutoff:
                trimmed_count += 1
            else:
                break
        # Safety: never trim more than 50% of samples
        if trimmed_count > ok_count // 2:
            peak_cutoff = p95
            trimmed_count = sum(1 for v in vals if v > peak_cutoff)

    return {
        "count": total,
        "ok_count": ok_count,
        "loss_pct": loss_pct,
        "min": round(vals[0], 2),
        "p50": round(p50, 2),
        "avg": round(avg, 2),
        "p95": round(p95, 2),
        "p99": round(p99, 2),
        "max": round(vals[-1], 2),
        "peak_cutoff": round(peak_cutoff, 2),
        "trimmed_count": trimmed_count,
    }


def downsample_mean(samples, max_points):
    n = len(samples)
    if max_points <= 0 or n <= max_points:
        return [sample_to_dict(s) for s in samples]

    start_t = samples[0][0]
    end_t = samples[-1][0]
    span = max(1, end_t - start_t)
    bucket_count = max(1, max_points)
    scale = bucket_count / span

    sum_t = [0.0] * bucket_count
    sum_lat = [0.0] * bucket_count
    cnt = [0] * bucket_count
    fail_sample = [None] * bucket_count

    for s in samples:
        b = int((s[0] - start_t) * scale)
        if b < 0:
            b = 0
        elif b >= bucket_count:
            b = bucket_count - 1
        lat = s[1]
        if lat is None:
            if fail_sample[b] is None:
                fail_sample[b] = s
            continue
        sum_t[b] += s[0]
        sum_lat[b] += lat
        cnt[b] += 1

    out = []
    for b in range(bucket_count):
        c = cnt[b]
        if c > 0:
            out.append({
                "t": int(sum_t[b] / c),
                "latency_ms": round(sum_lat[b] / c, 2),
                "ok": True,
            })
        elif fail_sample[b] is not None:
            out.append(sample_to_dict(fail_sample[b]))
    # Ensure exact latest point is represented cleanly
    if out and samples[-1][1] is not None and out[-1]["t"] < samples[-1][0]:
        out[-1] = sample_to_dict(samples[-1])
    return out


def downsample_minmax(samples, max_points):
    n = len(samples)
    if max_points <= 0 or n <= max_points:
        return [sample_to_dict(s) for s in samples]

    first = samples[0]
    last = samples[-1]
    middle = samples[1:-1]
    bucket_count = max(1, (max_points - 2) // 2)
    start_t = first[0]
    span = max(1, last[0] - start_t)
    scale = bucket_count / span

    min_item = [None] * bucket_count
    min_idx = [-1] * bucket_count
    max_item = [None] * bucket_count
    max_idx = [-1] * bucket_count
    fail_item = [None] * bucket_count

    for idx, sample in enumerate(middle):
        b = int((sample[0] - start_t) * scale)
        if b < 0:
            b = 0
        elif b >= bucket_count:
            b = bucket_count - 1
        lat = sample[1]
        if lat is None:
            if fail_item[b] is None:
                fail_item[b] = sample
            continue
        cur_min = min_item[b]
        if cur_min is None or lat < cur_min[1]:
            min_item[b] = sample
            min_idx[b] = idx
        cur_max = max_item[b]
        if cur_max is None or lat > cur_max[1]:
            max_item[b] = sample
            max_idx[b] = idx

    out = [sample_to_dict(first)]
    for b in range(bucket_count):
        lo = min_item[b]
        hi = max_item[b]
        if lo is None:
            if fail_item[b] is not None:
                out.append(sample_to_dict(fail_item[b]))
            continue
        if min_idx[b] == max_idx[b]:
            out.append(sample_to_dict(lo))
        elif min_idx[b] < max_idx[b]:
            out.append(sample_to_dict(lo))
            out.append(sample_to_dict(hi))
        else:
            out.append(sample_to_dict(hi))
            out.append(sample_to_dict(lo))
    out.append(sample_to_dict(last))
    return out


def local_snapshot(
    include_history=True,
    hours=None,
    since_ms=None,
    max_points=DEFAULT_MAX_POINTS,
    raw=False,
    trim_peaks=False,
):
    config = load_config()
    now = now_ms()
    min_t = None
    if hours is not None:
        min_t = now - int(hours * 3600 * 1000)
    if since_ms is not None:
        min_t = max(min_t, since_ms) if min_t is not None else since_ms

    raw_buckets = {}
    with STATE_LOCK:
        for tid, bucket in STATE["results"].items():
            latest = bucket.get("latest")
            series_copy = list(bucket.get("series") or ()) if include_history else None
            raw_buckets[tid] = (latest, series_copy)

    results = {}
    eff_max = 0 if raw else max_points
    for tid, (latest, series_copy) in raw_buckets.items():
        if latest is None and not series_copy:
            continue
        entry = sample_to_dict(latest, include_empty_error=True) if latest is not None else {}
        if include_history:
            if min_t is not None and series_copy:
                if since_ms is not None:
                    filtered = [s for s in series_copy if s[0] > min_t]
                else:
                    filtered = [s for s in series_copy if s[0] >= min_t]
            else:
                filtered = series_copy or []

            stats = compute_raw_stats(filtered)
            entry["stats"] = stats
            entry["total_samples"] = len(filtered)

            if trim_peaks:
                cutoff = stats["peak_cutoff"]
                if cutoff is not None and stats["trimmed_count"] > 0:
                    clean = [s for s in filtered if s[1] is None or s[1] <= cutoff]
                else:
                    clean = filtered
                # Use smooth bucket mean for peak-trimmed view so baseline is crisp & noise-free
                entry["series"] = downsample_mean(clean, eff_max)
            else:
                entry["series"] = downsample_minmax(filtered, eff_max)
        results[tid] = entry

    return {
        "node": {
            "id": config.get("node_id", "local"),
            "name": config.get("node_name", socket.gethostname()),
            "location": config.get("location", ""),
            "status": "online",
            "updated_at": now,
            "started_at": STATE["started_at"],
            "network": network_snapshot(),
        },
        "targets": sanitize_targets(config.get("targets", [])),
        "results": results,
    }


def fetch_remote_node(node, query_opts):
    base = node.get("url", "").rstrip("/")
    if not base:
        raise ValueError("missing url")
    q = {}
    if not query_opts["include_history"]:
        q["history"] = "0"
    else:
        q["history"] = "1"
        if query_opts["hours"] is not None:
            q["hours"] = str(query_opts["hours"])
        if query_opts["since_ms"] is not None:
            q["since"] = str(query_opts["since_ms"])
        if query_opts["trim_peaks"]:
            q["trim_peaks"] = "1"
        if query_opts["raw"]:
            q["raw"] = "1"
        elif query_opts["max_points"] is not None:
            q["max_points"] = str(query_opts["max_points"])
    path = "/api/local" + ("?" + urlencode(q) if q else "")
    req = urllib.request.Request(
        base + path,
        headers={
            "Accept-Encoding": "gzip",
            "User-Agent": "vps-latency-probe/2.1",
        },
        method="GET",
    )
    timeout = 2.5 if not query_opts["include_history"] else 4.0
    with urllib.request.urlopen(req, timeout=timeout) as response:
        raw_data = response.read()
        if (response.headers.get("Content-Encoding") or "").lower() == "gzip":
            raw_data = gzip.decompress(raw_data)
        data = json.loads(raw_data.decode("utf-8"))
    data.setdefault("node", {})
    data["node"]["id"] = node.get("id") or data["node"].get("id") or node.get("name") or base
    if node.get("name"):
        data["node"]["name"] = node.get("name")
    else:
        data["node"].setdefault("name", data["node"]["id"])
    if node.get("location"):
        data["node"]["location"] = node.get("location")
    data["node"]["status"] = "online"
    return data


def combined_snapshot(query_opts):
    config = load_config()
    remote_nodes = config.get("remote_nodes", [])
    snapshots = [
        local_snapshot(
            include_history=query_opts["include_history"],
            hours=query_opts["hours"],
            since_ms=query_opts["since_ms"],
            max_points=query_opts["max_points"],
            raw=query_opts["raw"],
            trim_peaks=query_opts["trim_peaks"],
        )
    ]

    def fetch_one(node):
        try:
            return fetch_remote_node(node, query_opts)
        except Exception as exc:
            return {
                "node": {
                    "id": node.get("id") or node.get("name") or node.get("url", "remote"),
                    "name": node.get("name") or node.get("url", "Remote"),
                    "location": node.get("location", ""),
                    "status": "offline",
                    "updated_at": now_ms(),
                    "error": str(exc)[:120],
                },
                "targets": [],
                "results": {},
            }

    if remote_nodes:
        futures = [REMOTE_EXECUTOR.submit(fetch_one, node) for node in remote_nodes]
        for fut in futures:
            snapshots.append(fut.result())

    targets = {}
    for snap in snapshots:
        for target in snap.get("targets", []):
            targets[target["id"]] = target
    target_list = list(targets.values())

    return {
        "generated_at": now_ms(),
        "interval_seconds": config.get("interval_seconds", 5),
        "selected_target": selected_target_for(config, target_list),
        "trim_peaks": query_opts["trim_peaks"],
        "targets": target_list,
        "nodes": snapshots,
    }


def cached_combined_snapshot_bytes(query_opts, wants_gzip):
    if query_opts["since_ms"] is not None:
        payload = combined_snapshot(query_opts)
        raw_bytes = json_bytes(payload)
        if wants_gzip and len(raw_bytes) >= GZIP_MIN_BYTES:
            return gzip.compress(raw_bytes, compresslevel=5), True
        return raw_bytes, False

    cache_key = (
        query_opts["include_history"],
        query_opts["hours"],
        query_opts["max_points"],
        query_opts["raw"],
        query_opts["trim_peaks"],
    )
    now_mono = time.monotonic()
    with SNAPSHOT_CACHE_LOCK:
        entry = SNAPSHOT_CACHE.get(cache_key)
        if entry and entry[0] > now_mono:
            _, raw_bytes, gz_bytes = entry
            if wants_gzip and len(raw_bytes) >= GZIP_MIN_BYTES:
                if gz_bytes is None:
                    gz_bytes = gzip.compress(raw_bytes, compresslevel=5)
                    SNAPSHOT_CACHE[cache_key] = (entry[0], raw_bytes, gz_bytes)
                return gz_bytes, True
            return raw_bytes, False

    payload = combined_snapshot(query_opts)
    raw_bytes = json_bytes(payload)
    gz_bytes = gzip.compress(raw_bytes, compresslevel=5) if (wants_gzip and len(raw_bytes) >= GZIP_MIN_BYTES) else None
    ttl = SNAPSHOT_CACHE_TTL_SEC if not query_opts["include_history"] else 3.0
    with SNAPSHOT_CACHE_LOCK:
        if len(SNAPSHOT_CACHE) > 32:
            SNAPSHOT_CACHE.clear()
        SNAPSHOT_CACHE[cache_key] = (time.monotonic() + ttl, raw_bytes, gz_bytes)
    if wants_gzip and gz_bytes is not None:
        return gz_bytes, True
    return raw_bytes, False


def save_state_file():
    with STATE_LOCK:
        if not STATE["results"]:
            return
        compact = {}
        for tid, bucket in STATE["results"].items():
            rows = []
            for t, lat, ok, err in bucket.get("series") or ():
                if err:
                    rows.append([t, lat, 1 if ok else 0, err])
                else:
                    rows.append([t, lat, 1 if ok else 0])
            if rows:
                compact[tid] = rows
    if not compact:
        return
    try:
        payload = json.dumps(
            {"version": 2, "saved_at": now_ms(), "results": compact},
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
        gz_data = gzip.compress(payload, compresslevel=6)
        tmp_path = STATE_PATH.with_name(STATE_PATH.name + ".tmp")
        tmp_path.write_bytes(gz_data)
        tmp_path.replace(STATE_PATH)
    except OSError:
        pass


def load_state_file():
    if not STATE_PATH.exists():
        return
    try:
        raw = gzip.decompress(STATE_PATH.read_bytes())
        data = json.loads(raw.decode("utf-8"))
    except Exception:
        return
    config = load_config()
    interval = max(2, int(config.get("interval_seconds", 5)))
    history_minutes = max(10, int(config.get("history_minutes", 1440)))
    cutoff = now_ms() - history_minutes * 60 * 1000
    max_len = max(120, int(history_minutes * 60 / interval) + 120)
    active_ids = {t["id"] for t in sanitize_targets(config.get("targets", []))}

    loaded = {}
    for tid, rows in (data.get("results") or {}).items():
        if active_ids and tid not in active_ids:
            continue
        dq = deque(maxlen=max_len)
        for row in rows:
            if not isinstance(row, list) or len(row) < 3:
                continue
            t = int(row[0])
            if t < cutoff:
                continue
            lat = row[1]
            ok = bool(row[2])
            err = str(row[3]) if len(row) > 3 and row[3] else ""
            dq.append((t, lat, ok, err))
        if dq:
            loaded[tid] = {"latest": dq[-1], "series": dq}
    if loaded:
        with STATE_LOCK:
            STATE["results"].update(loaded)


def probe_loop():
    update_network_snapshot(min_interval_ms=0)
    last_state_save = time.monotonic()
    while True:
        loop_start = time.monotonic()
        config = load_config()
        interval = max(2, int(config.get("interval_seconds", 5)))
        targets = sanitize_targets(config.get("targets", []))
        history_minutes = max(10, int(config.get("history_minutes", 1440)))
        history_limit = history_minutes * 60 * 1000
        max_len = max(120, int(history_minutes * 60 / interval) + 120)
        timestamp = now_ms()
        cutoff = timestamp - history_limit
        active_target_ids = {target["id"] for target in targets}

        update_network_snapshot(min_interval_ms=0)

        if targets:
            futures = [(target, PROBE_EXECUTOR.submit(probe_target, target)) for target in targets]
            measured = []
            for target, fut in futures:
                try:
                    latency, error = fut.result()
                except Exception as exc:
                    latency, error = None, str(exc)[:120]
                sample = (
                    timestamp,
                    round(latency, 2) if latency is not None else None,
                    bool(latency is not None and not error),
                    error or "",
                )
                measured.append((target["id"], sample))
        else:
            measured = []

        with STATE_LOCK:
            for tid, sample in measured:
                bucket = STATE["results"].get(tid)
                if bucket is None:
                    bucket = {"latest": sample, "series": deque(maxlen=max_len)}
                    STATE["results"][tid] = bucket
                series = bucket["series"]
                if series.maxlen != max_len:
                    series = deque(series, maxlen=max_len)
                    bucket["series"] = series
                series.append(sample)
                while series and series[0][0] < cutoff:
                    series.popleft()
                bucket["latest"] = sample

            for tid in list(STATE["results"].keys()):
                if tid not in active_target_ids:
                    STATE["results"].pop(tid, None)
                    continue
                series = STATE["results"][tid]["series"]
                while series and series[0][0] < cutoff:
                    series.popleft()
            STATE["targets"] = targets

        now_mono = time.monotonic()
        if now_mono - last_state_save >= STATE_SAVE_INTERVAL_SEC:
            save_state_file()
            last_state_save = now_mono

        elapsed = now_mono - loop_start
        time.sleep(max(0.5, interval - elapsed))


def load_static_cached(path):
    try:
        st = path.stat()
    except OSError:
        return None
    if not path.is_file():
        return None
    stat_key = (st.st_mtime_ns, st.st_size)
    cache_key = str(path)
    with STATIC_CACHE_LOCK:
        cached = STATIC_CACHE.get(cache_key)
        if cached and cached[0] == stat_key:
            return cached
    raw_bytes = path.read_bytes()
    gz_bytes = gzip.compress(raw_bytes, compresslevel=6) if len(raw_bytes) >= GZIP_MIN_BYTES else None
    etag = '"' + hashlib.sha256(raw_bytes).hexdigest()[:16] + '"'
    entry = (stat_key, raw_bytes, gz_bytes, etag)
    with STATIC_CACHE_LOCK:
        STATIC_CACHE[cache_key] = entry
    return entry


class ProbeHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 64


class Handler(BaseHTTPRequestHandler):
    server_version = "VPSLatencyProbe/2.1"

    def setup(self):
        super().setup()
        try:
            self.connection.settimeout(15)
        except OSError:
            pass

    def handle_one_request(self):
        try:
            super().handle_one_request()
        except (BrokenPipeError, ConnectionResetError, TimeoutError, socket.timeout):
            self.close_connection = True

    def log_message(self, fmt, *args):
        return

    def accepts_gzip(self):
        return "gzip" in (self.headers.get("Accept-Encoding") or "").lower()

    def send_raw_json(self, body, status=200, is_gzip=False):
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Vary", "Accept-Encoding")
            if is_gzip:
                self.send_header("Content-Encoding", "gzip")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, TimeoutError, socket.timeout):
            self.close_connection = True

    def send_json(self, payload, status=200):
        body = json_bytes(payload)
        is_gzip = False
        if self.accepts_gzip() and len(body) >= GZIP_MIN_BYTES:
            body = gzip.compress(body, compresslevel=5)
            is_gzip = True
        self.send_raw_json(body, status=status, is_gzip=is_gzip)

    def read_json(self):
        length = int(self.headers.get("Content-Length", "0") or "0")
        if length > 65536:
            raise ValueError("request body too large")
        if length <= 0:
            return {}
        raw = self.rfile.read(length).decode("utf-8")
        return json.loads(raw)

    def is_admin(self, payload):
        config = load_config()
        expected = str(config.get("admin_token") or "")
        if not expected:
            return True
        provided = str(
            self.headers.get("X-Probe-Admin-Token")
            or payload.get("admin_token")
            or "",
        )
        return hmac.compare_digest(provided, expected)

    def send_file(self, path, content_type):
        cached = load_static_cached(path)
        if cached is None:
            return self.send_json({"error": "not found"}, status=404)
        _, raw_bytes, gz_bytes, etag = cached
        if_none_match = (self.headers.get("If-None-Match") or "").strip()
        try:
            if if_none_match and if_none_match == etag:
                self.send_response(304)
                self.send_header("ETag", etag)
                self.send_header("Cache-Control", "no-cache")
                self.end_headers()
                return
            use_gz = self.accepts_gzip() and gz_bytes is not None
            body = gz_bytes if use_gz else raw_bytes
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Cache-Control", "no-cache")
            self.send_header("ETag", etag)
            self.send_header("Vary", "Accept-Encoding")
            if use_gz:
                self.send_header("Content-Encoding", "gzip")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, TimeoutError, socket.timeout):
            self.close_connection = True

    def do_GET(self):
        parsed = urlparse(self.path)
        if parsed.path == "/api/local":
            opts = parse_snapshot_query(parsed)
            return self.send_json(
                local_snapshot(
                    include_history=opts["include_history"],
                    hours=opts["hours"],
                    since_ms=opts["since_ms"],
                    max_points=opts["max_points"],
                    raw=opts["raw"],
                    trim_peaks=opts["trim_peaks"],
                )
            )
        if parsed.path == "/api/snapshot":
            opts = parse_snapshot_query(parsed)
            body, is_gzip = cached_combined_snapshot_bytes(opts, self.accepts_gzip())
            return self.send_raw_json(body, status=200, is_gzip=is_gzip)
        if parsed.path == "/api/config":
            return self.send_json(public_config(load_config()))
        if parsed.path == "/api/health":
            with STATE_LOCK:
                sample_count = sum(len(b["series"]) for b in STATE["results"].values())
            now = now_ms()
            return self.send_json(
                {
                    "ok": True,
                    "version": "2.1",
                    "time": now,
                    "uptime_ms": now - STATE["started_at"],
                    "samples": sample_count,
                }
            )
        if parsed.path in ("/", "/index.html"):
            if not dashboard_enabled(load_config()):
                return self.send_json({"error": "dashboard disabled"}, status=404)
            return self.send_file(STATIC_DIR / "index.html", "text/html; charset=utf-8")
        self.send_json({"error": "not found"}, status=404)

    def do_POST(self):
        try:
            payload = self.read_json()
            if not self.is_admin(payload):
                return self.send_json({"error": "invalid admin token"}, status=401)

            parsed = urlparse(self.path)
            config = load_config(mutable=True)
            if parsed.path == "/api/auth":
                return self.send_json({"ok": True, "admin": True})

            if parsed.path == "/api/preferences":
                selected = validate_selected_target(payload)
                config["selected_target"] = selected
                save_config(config)
                return self.send_json({"ok": True, "selected_target": selected})

            if parsed.path == "/api/node":
                profile = validate_node_profile(payload)
                node = update_local_node_profile(config, profile)
                return self.send_json({"ok": True, "node": node})

            if parsed.path == "/api/nodes":
                node = validate_remote_node(payload.get("node") or payload)
                config["remote_nodes"] = upsert_by_id(
                    config.get("remote_nodes", []),
                    node,
                )
                save_config(config)
                public_node = dict(node)
                public_node.pop("admin_token", None)
                return self.send_json({"ok": True, "node": public_node})

            if parsed.path == "/api/nodes/update":
                node_id = str(payload.get("node_id") or payload.get("id") or "").strip()
                if not node_id:
                    raise ValueError("node_id is required")
                profile = validate_node_profile(payload)
                if node_id == str(config.get("node_id", "local")):
                    node = update_local_node_profile(config, profile)
                    return self.send_json({"ok": True, "node": node, "synced": [], "skipped": []})

                synced = []
                skipped = []
                remote_nodes = config.get("remote_nodes", [])
                for index, node in enumerate(remote_nodes):
                    if str(node.get("id")) != node_id:
                        continue
                    updated = dict(node)
                    updated["name"] = profile["name"]
                    updated["location"] = profile["location"]
                    remote_nodes[index] = updated
                    config["remote_nodes"] = remote_nodes
                    save_config(config)
                    token = updated.get("admin_token") or ""
                    if token:
                        try:
                            post_remote_json(
                                updated,
                                "/api/node",
                                {
                                    "admin_token": token,
                                    "name": profile["name"],
                                    "location": profile["location"],
                                },
                            )
                            synced.append({"id": node_id, "ok": True, "action": "update"})
                        except Exception as exc:
                            skipped.append({"id": node_id, "reason": str(exc)[:120]})
                    else:
                        skipped.append({"id": node_id, "reason": "missing remote token"})
                    public_node = dict(updated)
                    public_node.pop("admin_token", None)
                    return self.send_json(
                        {
                            "ok": True,
                            "node": public_node,
                            "synced": synced,
                            "skipped": skipped,
                        }
                    )
                raise ValueError("VPS node not found")

            if parsed.path == "/api/nodes/delete":
                node_id = str(payload.get("node_id") or payload.get("id") or "").strip()
                if not node_id:
                    raise ValueError("node_id is required")
                if node_id == str(config.get("node_id", "local")):
                    raise ValueError("cannot delete the center node")
                remote_nodes = config.get("remote_nodes", [])
                deleted = None
                kept = []
                for node in remote_nodes:
                    if str(node.get("id")) == node_id:
                        deleted = dict(node)
                    else:
                        kept.append(node)
                if deleted is None:
                    raise ValueError("VPS node not found")
                config["remote_nodes"] = kept
                save_config(config)
                deleted.pop("admin_token", None)
                deleted.pop("token", None)
                return self.send_json({"ok": True, "node": deleted})

            if parsed.path == "/api/targets":
                target = validate_target(payload.get("target") or payload)
                node_ids = parse_node_ids(payload)
                synced, skipped = [], []
                if node_ids is None:
                    config["targets"] = upsert_by_id(config.get("targets", []), target)
                    save_config(config)
                else:
                    synced, skipped = apply_target_to_node_ids(config, target, node_ids)
                if node_ids is None and payload.get("sync", True):
                    synced, skipped = sync_target_to_remote_nodes(config, target)
                return self.send_json(
                    {
                        "ok": True,
                        "target": target,
                        "assigned_node_ids": sorted(node_ids) if node_ids is not None else None,
                        "synced": synced,
                        "skipped": skipped,
                    }
                )

            if parsed.path == "/api/targets/delete":
                raw_id = payload.get("target_id") or payload.get("id") or ""
                target_id_value = normalize_id(raw_id)
                config["targets"] = remove_by_id(config.get("targets", []), target_id_value)
                if str(config.get("selected_target") or ALL_TARGETS) == target_id_value:
                    config["selected_target"] = ALL_TARGETS
                save_config(config)
                synced, skipped = [], []
                if payload.get("sync", False):
                    synced, skipped = delete_target_from_remote_nodes(config, target_id_value)
                return self.send_json(
                    {
                        "ok": True,
                        "target_id": target_id_value,
                        "synced": synced,
                        "skipped": skipped,
                    }
                )

            return self.send_json({"error": "not found"}, status=404)
        except Exception as exc:
            return self.send_json({"error": str(exc)}, status=400)

    def do_HEAD(self):
        parsed = urlparse(self.path)
        if parsed.path in ("/", "/index.html"):
            if not dashboard_enabled(load_config()):
                self.send_response(404)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            return
        if parsed.path.startswith("/api/"):
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.end_headers()
            return
        self.send_response(404)
        self.end_headers()


def main():
    config = load_config()
    load_state_file()
    threading.Thread(target=probe_loop, daemon=True).start()
    address = (config.get("bind_host", "0.0.0.0"), int(config.get("port", 8099)))
    httpd = ProbeHTTPServer(address, Handler)

    def handle_shutdown(signum, _frame):
        save_state_file()
        threading.Thread(target=httpd.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, handle_shutdown)
    signal.signal(signal.SIGINT, handle_shutdown)

    print(f"VPS Latency Probe v2.1 listening on http://{address[0]}:{address[1]}", flush=True)
    try:
        httpd.serve_forever()
    finally:
        save_state_file()
        httpd.server_close()


if __name__ == "__main__":
    main()
