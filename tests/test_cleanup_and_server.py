from collections import deque
from pathlib import Path
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import app as probe_app


def test_cleanup_files_and_installer_hooks() -> None:
    cleanup_sh = (ROOT / "cleanup.sh").read_text(encoding="utf-8")
    install_sh = (ROOT / "install.sh").read_text(encoding="utf-8")
    service = (ROOT / "vps-latency-probe.service").read_text(encoding="utf-8")
    timer = (ROOT / "vps-latency-probe-cleanup.timer").read_text(encoding="utf-8")

    assert "__pycache__" in cleanup_sh
    assert "config.json.bak-*" in cleanup_sh
    assert "journalctl --vacuum-time" in cleanup_sh
    assert "PYTHONDONTWRITEBYTECODE=1" in service
    assert "MemoryMax=128M" in service
    assert "PYTHONDONTWRITEBYTECODE=1" in install_sh
    assert "MemoryMax=128M" in install_sh
    assert "vps-latency-probe-cleanup.timer" in install_sh or "${APP_NAME}-cleanup.timer" in install_sh
    assert "SystemMaxUse=50M" in install_sh
    assert "OnCalendar=" in timer


def test_http_server_hardening() -> None:
    assert probe_app.ProbeHTTPServer.daemon_threads is True
    assert probe_app.ProbeHTTPServer.allow_reuse_address is True
    assert probe_app.ProbeHTTPServer.request_queue_size >= 32


def test_send_json_swallows_connection_reset() -> None:
    class FailingWriter:
        def write(self, _data):
            raise ConnectionResetError(104, "Connection reset by peer")

    handler = object.__new__(probe_app.Handler)
    handler.headers = {}
    handler.wfile = FailingWriter()
    handler.close_connection = False
    handler.send_response = lambda _code: None
    handler.send_header = lambda _k, _v: None
    handler.end_headers = lambda: None

    handler.send_json({"ok": True})
    assert handler.close_connection is True


def test_compute_raw_stats_and_trim_peaks_filtering() -> None:
    now = probe_app.now_ms()
    samples = []
    # Simulate 2,000 normal samples (~65ms) + 140 TCP SYN retransmit spikes (~1100-2100ms) + 10 timeouts
    for i in range(2000):
        t = now - (2000 - i) * 5000
        if i % 200 == 0:
            samples.append((t, None, False, "timeout"))
        elif i % 15 == 0:
            samples.append((t, 1100.0 + ((i // 15) % 5) * 200.0, True, ""))
        else:
            samples.append((t, 63.0 + (i % 7), True, ""))

    stats = probe_app.compute_raw_stats(samples)
    assert stats["count"] == 2000
    assert stats["loss_pct"] == 0.5
    assert 60.0 <= stats["p50"] <= 72.0
    assert stats["max"] >= 1900.0
    assert stats["peak_cutoff"] is not None
    assert stats["peak_cutoff"] < 150.0
    assert stats["trimmed_count"] >= 100

    # Verify local_snapshot trim_peaks=False keeps spikes while trim_peaks=True removes them
    old_results = probe_app.STATE["results"]
    try:
        probe_app.STATE["results"] = {
            "test-target": {"latest": samples[-1], "series": deque(samples, maxlen=3000)}
        }
        snap_raw = probe_app.local_snapshot(include_history=True, hours=24, max_points=400, trim_peaks=False)
        snap_trim = probe_app.local_snapshot(include_history=True, hours=24, max_points=400, trim_peaks=True)
    finally:
        probe_app.STATE["results"] = old_results

    raw_vals = [p["latency_ms"] for p in snap_raw["results"]["test-target"]["series"] if p["latency_ms"] is not None]
    trim_vals = [p["latency_ms"] for p in snap_trim["results"]["test-target"]["series"] if p["latency_ms"] is not None]
    assert max(raw_vals) >= 1500.0
    assert max(trim_vals) <= stats["peak_cutoff"]
    assert max(trim_vals) < 80.0


def test_state_file_roundtrip() -> None:
    now = probe_app.now_ms()
    sample_a = (now - 10000, 42.5, True, "")
    sample_b = (now - 5000, None, False, "icmp timeout")

    with tempfile.TemporaryDirectory() as tmpdir:
        old_state_path = probe_app.STATE_PATH
        old_config_path = probe_app.CONFIG_PATH
        old_results = probe_app.STATE["results"]
        try:
            probe_app.STATE_PATH = Path(tmpdir) / "state.json.gz"
            probe_app.CONFIG_PATH = Path(tmpdir) / "missing-config.json"
            probe_app.CONFIG_CACHE["key"] = None
            probe_app.CONFIG_CACHE["data"] = None
            probe_app.STATE["results"] = {
                "cloudflare-dns": {
                    "latest": sample_b,
                    "series": deque([sample_a, sample_b], maxlen=200),
                }
            }
            probe_app.save_state_file()
            assert probe_app.STATE_PATH.exists()

            probe_app.STATE["results"] = {}
            probe_app.load_state_file()
            restored = probe_app.STATE["results"].get("cloudflare-dns")
            assert restored is not None
            assert list(restored["series"]) == [sample_a, sample_b]
            assert restored["latest"] == sample_b
        finally:
            probe_app.STATE_PATH = old_state_path
            probe_app.CONFIG_PATH = old_config_path
            probe_app.CONFIG_CACHE["key"] = None
            probe_app.CONFIG_CACHE["data"] = None
            probe_app.STATE["results"] = old_results


if __name__ == "__main__":
    test_cleanup_files_and_installer_hooks()
    test_http_server_hardening()
    test_send_json_swallows_connection_reset()
    test_compute_raw_stats_and_trim_peaks_filtering()
    test_state_file_roundtrip()
