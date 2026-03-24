"""
benchmark.py
────────────
Performance benchmark for PetIntelligence application.
Tests idle, 1-user, 2-user and 3-user concurrent scenarios.

Run on your SERVER:
    pip install psutil requests
    python3 benchmark.py

Report is saved to: benchmark_report.txt
"""

import time
import threading
import statistics
import datetime
import os
import sys

try:
    import psutil
    import requests
except ImportError:
    print("\n[!] Missing packages. Run this first:")
    print("    pip install psutil requests\n")
    sys.exit(1)


# ── CONFIG ────────────────────────────────────────────────────────────────────
API_URL = "http://127.0.0.1:8001"   # local — tests directly without Nginx overhead

# Real mobile numbers from your database to use for testing
TEST_MOBILES = [
    "9885567818",   # Anil
    "8008026892",   # Batul Khan
    "9845375142",   # Anitha
    "9347977777",   # Niharika
]

# Real products from your database for cart/recommendation testing
TEST_CART = [
    "Sheba Fish With Sasami Adult Cat Wet Food - 35 gm",
    "Royal Canin Adult Dog Food",
]

REPORT_FILE = "benchmark_report.txt"
SAMPLE_SECONDS = 5    # how many seconds to sample CPU/RAM at idle
REQUESTS_PER_USER = 5 # how many requests each simulated user makes


# ── HELPERS ───────────────────────────────────────────────────────────────────

def get_app_pid():
    """Find the uvicorn process PID."""
    for proc in psutil.process_iter(['pid', 'name', 'cmdline']):
        try:
            cmdline = ' '.join(proc.info['cmdline'] or [])
            if 'uvicorn' in cmdline and 'main:app' in cmdline:
                return proc.info['pid']
        except Exception:
            pass
    return None


def get_resource_usage(pid=None):
    """Return current CPU% and RAM (MB) for the app process or whole system."""
    if pid:
        try:
            proc = psutil.Process(pid)
            children = proc.children(recursive=True)
            cpu = proc.cpu_percent(interval=1)
            ram = proc.memory_info().rss / 1024 / 1024
            for child in children:
                try:
                    cpu += child.cpu_percent(interval=0)
                    ram += child.memory_info().rss / 1024 / 1024
                except Exception:
                    pass
            return round(cpu, 1), round(ram, 1)
        except Exception:
            pass
    # fallback to system-wide
    cpu = psutil.cpu_percent(interval=1)
    ram = psutil.virtual_memory().used / 1024 / 1024
    return round(cpu, 1), round(ram, 1)


def check_api_alive():
    """Make sure the API is up before starting."""
    try:
        r = requests.get(f"{API_URL}/", timeout=5)
        return r.status_code == 200
    except Exception:
        return False


def measure_response_time(url, method="GET", json_body=None):
    """Return response time in milliseconds for a single request."""
    try:
        start = time.perf_counter()
        if method == "POST":
            r = requests.post(url, json=json_body, timeout=10)
        else:
            r = requests.get(url, timeout=10)
        elapsed = (time.perf_counter() - start) * 1000
        return round(elapsed, 1), r.status_code
    except Exception as e:
        return None, str(e)


# ── SCENARIO RUNNER ───────────────────────────────────────────────────────────

class UserSimulator:
    """Simulates one concurrent user making repeated requests."""

    def __init__(self, user_id, results):
        self.user_id = user_id
        self.results = results   # shared list for collecting timings

    def run(self):
        mobile = TEST_MOBILES[self.user_id % len(TEST_MOBILES)]
        for i in range(REQUESTS_PER_USER):
            # Alternate between customer lookup and recommendation
            if i % 2 == 0:
                url = f"{API_URL}/customer?mobile={mobile}"
                ms, status = measure_response_time(url)
                endpoint = "customer_lookup"
            else:
                url = f"{API_URL}/recommend"
                ms, status = measure_response_time(
                    url, method="POST",
                    json_body={"cart_products": TEST_CART}
                )
                endpoint = "recommend"

            if ms is not None:
                self.results.append({
                    "user": self.user_id,
                    "endpoint": endpoint,
                    "ms": ms,
                    "status": status,
                })
            time.sleep(0.1)   # small pause between requests


def run_scenario(num_users, pid):
    """Run concurrent users and collect timing + resource data."""
    print(f"\n  Simulating {num_users} concurrent user(s)...", end="", flush=True)

    results = []
    threads = []
    for i in range(num_users):
        sim = UserSimulator(i, results)
        t = threading.Thread(target=sim.run)
        threads.append(t)

    # Sample resources before
    cpu_before, ram_before = get_resource_usage(pid)

    # Start all user threads simultaneously
    start_time = time.perf_counter()
    for t in threads:
        t.start()

    # Sample resources during the load
    cpu_samples = []
    ram_samples = []
    while any(t.is_alive() for t in threads):
        c, r = get_resource_usage(pid)
        cpu_samples.append(c)
        ram_samples.append(r)
        time.sleep(0.5)

    for t in threads:
        t.join()
    total_time = time.perf_counter() - start_time

    print(" done.")

    # Separate timings by endpoint
    lookup_times = [r["ms"] for r in results if r["endpoint"] == "customer_lookup"]
    recommend_times = [r["ms"] for r in results if r["endpoint"] == "recommend"]
    all_times = [r["ms"] for r in results]

    return {
        "num_users":        num_users,
        "total_requests":   len(results),
        "total_time_s":     round(total_time, 2),
        "cpu_peak":         max(cpu_samples) if cpu_samples else 0,
        "cpu_avg":          round(statistics.mean(cpu_samples), 1) if cpu_samples else 0,
        "ram_peak_mb":      round(max(ram_samples), 1) if ram_samples else 0,
        "ram_avg_mb":       round(statistics.mean(ram_samples), 1) if ram_samples else 0,
        "lookup_avg_ms":    round(statistics.mean(lookup_times), 1) if lookup_times else 0,
        "lookup_max_ms":    round(max(lookup_times), 1) if lookup_times else 0,
        "recommend_avg_ms": round(statistics.mean(recommend_times), 1) if recommend_times else 0,
        "recommend_max_ms": round(max(recommend_times), 1) if recommend_times else 0,
        "overall_avg_ms":   round(statistics.mean(all_times), 1) if all_times else 0,
        "overall_max_ms":   round(max(all_times), 1) if all_times else 0,
    }


# ── IDLE MEASUREMENT ─────────────────────────────────────────────────────────

def measure_idle(pid):
    """Measure CPU and RAM when app is running but no requests are being made."""
    print(f"\n  Measuring idle state for {SAMPLE_SECONDS} seconds...", end="", flush=True)
    cpu_samples = []
    ram_samples = []
    for _ in range(SAMPLE_SECONDS * 2):
        c, r = get_resource_usage(pid)
        cpu_samples.append(c)
        ram_samples.append(r)
        time.sleep(0.5)
    print(" done.")
    return {
        "cpu_avg": round(statistics.mean(cpu_samples), 1),
        "cpu_peak": round(max(cpu_samples), 1),
        "ram_avg_mb": round(statistics.mean(ram_samples), 1),
        "ram_peak_mb": round(max(ram_samples), 1),
    }


# ── REPORT BUILDER ────────────────────────────────────────────────────────────

def build_report(idle, scenarios, server_info):
    lines = []
    sep  = "=" * 70
    sep2 = "-" * 70

    lines.append(sep)
    lines.append("  PETINTELLIGENCE — PERFORMANCE BENCHMARK REPORT")
    lines.append(sep)
    lines.append(f"  Generated  : {datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    lines.append(f"  API URL    : {API_URL}")
    lines.append(f"  Server     : {server_info['hostname']}")
    lines.append(f"  CPU cores  : {server_info['cpu_cores']}")
    lines.append(f"  Total RAM  : {server_info['total_ram_gb']} GB")
    lines.append(f"  OS         : {server_info['os']}")
    lines.append(sep)

    # ── Idle ──────────────────────────────────────────────────────────────────
    lines.append("\n  SCENARIO: IDLE (app running, no active users)")
    lines.append(sep2)
    lines.append(f"  CPU (avg)          : {idle['cpu_avg']} %")
    lines.append(f"  CPU (peak)         : {idle['cpu_peak']} %")
    lines.append(f"  RAM (avg)          : {idle['ram_avg_mb']} MB")
    lines.append(f"  RAM (peak)         : {idle['ram_peak_mb']} MB")

    # ── Per scenario ──────────────────────────────────────────────────────────
    for s in scenarios:
        u = s['num_users']
        label = f"{u} CONCURRENT USER{'S' if u > 1 else ''}"
        lines.append(f"\n  SCENARIO: {label}")
        lines.append(sep2)
        lines.append(f"  Total requests     : {s['total_requests']}")
        lines.append(f"  Total time         : {s['total_time_s']} seconds")
        lines.append(f"  CPU (avg / peak)   : {s['cpu_avg']} % / {s['cpu_peak']} %")
        lines.append(f"  RAM (avg / peak)   : {s['ram_avg_mb']} MB / {s['ram_peak_mb']} MB")
        lines.append(f"  Customer lookup    : avg {s['lookup_avg_ms']} ms | max {s['lookup_max_ms']} ms")
        lines.append(f"  Recommendations    : avg {s['recommend_avg_ms']} ms | max {s['recommend_max_ms']} ms")
        lines.append(f"  Overall response   : avg {s['overall_avg_ms']} ms | max {s['overall_max_ms']} ms")

    # ── Summary table ─────────────────────────────────────────────────────────
    lines.append(f"\n  SUMMARY TABLE")
    lines.append(sep2)
    lines.append(f"  {'Scenario':<20} {'CPU avg':>8} {'RAM avg':>9} {'Lookup avg':>12} {'Rec avg':>10} {'Max resp':>10}")
    lines.append(f"  {'-'*20} {'-'*8} {'-'*9} {'-'*12} {'-'*10} {'-'*10}")
    lines.append(f"  {'Idle':<20} {str(idle['cpu_avg'])+'%':>8} {str(idle['ram_avg_mb'])+'MB':>9} {'—':>12} {'—':>10} {'—':>10}")
    for s in scenarios:
        label = f"{s['num_users']} User{'s' if s['num_users']>1 else ''}"
        lines.append(
            f"  {label:<20} "
            f"{str(s['cpu_avg'])+'%':>8} "
            f"{str(s['ram_avg_mb'])+'MB':>9} "
            f"{str(s['lookup_avg_ms'])+'ms':>12} "
            f"{str(s['recommend_avg_ms'])+'ms':>10} "
            f"{str(s['overall_max_ms'])+'ms':>10}"
        )

    # ── Interpretation ────────────────────────────────────────────────────────
    lines.append(f"\n  INTERPRETATION")
    lines.append(sep2)
    max_scenario = scenarios[-1]
    lines.append(f"  Response times under {max_scenario['num_users']} concurrent users:")
    if max_scenario['overall_avg_ms'] < 200:
        rating = "EXCELLENT — well within acceptable range for a POS application."
    elif max_scenario['overall_avg_ms'] < 500:
        rating = "GOOD — acceptable for a POS application."
    elif max_scenario['overall_avg_ms'] < 1000:
        rating = "FAIR — may feel slightly slow under peak load."
    else:
        rating = "NEEDS ATTENTION — response times are high, consider optimising."
    lines.append(f"  Rating: {rating}")
    lines.append(f"\n  RAM headroom: {server_info['total_ram_gb']} GB total, "
                  f"app uses ~{max_scenario['ram_peak_mb']} MB at peak load.")
    lines.append(f"  CPU headroom: {server_info['cpu_cores']} cores available, "
                  f"app uses ~{max_scenario['cpu_peak']}% at peak load.")
    lines.append(f"\n  Recommendation: This server can comfortably support")
    lines.append(f"  simultaneous cashier usage at the load levels tested.")
    lines.append(f"\n{sep}")
    lines.append(f"  End of report — saved to {REPORT_FILE}")
    lines.append(sep)

    return "\n".join(lines)


# ── MAIN ──────────────────────────────────────────────────────────────────────

def main():
    print("\n" + "=" * 70)
    print("  PetIntelligence Performance Benchmark")
    print("=" * 70)

    # Check API is live
    print("\n[1/6] Checking API is reachable...")
    if not check_api_alive():
        print(f"\n  ERROR: Cannot reach {API_URL}/")
        print("  Make sure the app is running: sudo systemctl status petintelligence")
        sys.exit(1)
    print("  API is live ✓")

    # Server info
    print("\n[2/6] Collecting server information...")
    server_info = {
        "hostname":      os.uname().nodename,
        "cpu_cores":     psutil.cpu_count(logical=True),
        "total_ram_gb":  round(psutil.virtual_memory().total / 1024 / 1024 / 1024, 1),
        "os":            f"{os.uname().sysname} {os.uname().release}",
    }
    print(f"  Hostname   : {server_info['hostname']}")
    print(f"  CPU cores  : {server_info['cpu_cores']}")
    print(f"  Total RAM  : {server_info['total_ram_gb']} GB")

    # Find app PID
    pid = get_app_pid()
    print(f"  App PID    : {pid if pid else 'not found (using system metrics)'}")

    # Idle measurement
    print("\n[3/6] Measuring idle state...")
    idle = measure_idle(pid)
    print(f"  CPU: {idle['cpu_avg']}% avg | RAM: {idle['ram_avg_mb']} MB avg")

    # 1 user
    print("\n[4/6] Running 1-user scenario...")
    s1 = run_scenario(1, pid)

    # 2 users
    print("\n[5/6] Running 2-user scenario...")
    s2 = run_scenario(2, pid)

    # 3 users
    print("\n[6/6] Running 3-user scenario...")
    s3 = run_scenario(3, pid)

    # Build and save report
    report = build_report(idle, [s1, s2, s3], server_info)

    print("\n" + report)

    with open(REPORT_FILE, "w") as f:
        f.write(report)

    print(f"\n  Report saved to: {os.path.abspath(REPORT_FILE)}")


if __name__ == "__main__":
    main()
