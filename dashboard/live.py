"""
dashboard/live.py — Terminal dashboard showing live store metrics.
Updates every 3 seconds. Uses Rich for rendering.

Usage: python live.py --api http://localhost:8000 --store ST1008

Bonus Part E: Shows real-time metric updates as events flow in from detection pipeline.
"""

import argparse
import time
import urllib.request
import json
import sys
from datetime import datetime


def fetch_json(url: str) -> dict | None:
    try:
        with urllib.request.urlopen(url, timeout=5) as r:
            return json.loads(r.read())
    except Exception as e:
        return None


def render_bar(value: float, max_value: float = 100, width: int = 20) -> str:
    filled = int((value / max_value) * width) if max_value > 0 else 0
    filled = min(filled, width)
    return "█" * filled + "░" * (width - filled)


def render_dashboard(metrics: dict, funnel: dict, anomalies: dict, store_id: str):
    print("\033[2J\033[H", end="")  # Clear screen

    now = datetime.now().strftime("%H:%M:%S")
    print(f"╔══════════════════════════════════════════════════════╗")
    print(f"║   STORE INTELLIGENCE DASHBOARD — {store_id:<8}  {now}  ║")
    print(f"╚══════════════════════════════════════════════════════╝")

    if metrics:
        visitors = metrics.get("unique_visitors", 0)
        conv = metrics.get("conversion_rate", 0)
        queue = metrics.get("queue_depth", 0)
        abandon = metrics.get("abandonment_rate", 0)

        print(f"\n  📊 REAL-TIME METRICS")
        print(f"  {'─'*48}")
        print(f"  Visitors today : {visitors:>5}  {render_bar(min(visitors, 200), 200)}")
        print(f"  Conversion rate: {conv*100:>4.1f}%  {render_bar(conv*100)}")
        print(f"  Queue depth    : {queue:>5}  {render_bar(queue, 20)}")
        print(f"  Abandonment    : {abandon*100:>4.1f}%  {render_bar(abandon*100)}")

    if funnel:
        print(f"\n  🔽 CONVERSION FUNNEL")
        print(f"  {'─'*48}")
        for stage in funnel.get("stages", []):
            name = stage["stage"].ljust(16)
            count = stage["count"]
            drop = stage["drop_off_pct"]
            bar = render_bar(100 - drop)
            drop_str = f"-{drop:.0f}%" if drop > 0 else "    "
            print(f"  {name}: {count:>5}  {bar}  {drop_str}")

    if metrics and metrics.get("avg_dwell_per_zone"):
        zones = sorted(metrics["avg_dwell_per_zone"], key=lambda z: z["avg_dwell_ms"], reverse=True)[:5]
        print(f"\n  🗺️  TOP ZONES BY DWELL")
        print(f"  {'─'*48}")
        max_dwell = max(z["avg_dwell_ms"] for z in zones) if zones else 1
        for z in zones:
            name = z["zone_id"].ljust(14)
            dwell_s = z["avg_dwell_ms"] / 1000
            bar = render_bar(z["avg_dwell_ms"], max_dwell)
            print(f"  {name}: {dwell_s:>6.1f}s  {bar}")

    if anomalies and anomalies.get("anomalies"):
        print(f"\n  ⚠️  ACTIVE ANOMALIES ({len(anomalies['anomalies'])})")
        print(f"  {'─'*48}")
        severity_icon = {"CRITICAL": "🔴", "WARN": "🟡", "INFO": "🔵"}
        for a in anomalies["anomalies"][:5]:
            icon = severity_icon.get(a["severity"], "⚪")
            atype = a["anomaly_type"].ljust(22)
            print(f"  {icon} {atype}  {a['description'][:40]}")
    else:
        print(f"\n  ✅ No active anomalies")

    print(f"\n  {'─'*48}")
    print(f"  Refreshing every 3s  |  Ctrl+C to exit")


def main():
    parser = argparse.ArgumentParser(description="Store Intelligence Live Dashboard")
    parser.add_argument("--api", default="http://localhost:8000")
    parser.add_argument("--store", default="ST1008")
    parser.add_argument("--interval", type=int, default=3)
    args = parser.parse_args()

    print(f"Connecting to {args.api}...")
    while True:
        metrics = fetch_json(f"{args.api}/stores/{args.store}/metrics")
        funnel = fetch_json(f"{args.api}/stores/{args.store}/funnel")
        anomalies = fetch_json(f"{args.api}/stores/{args.store}/anomalies")

        if metrics is None:
            print(f"API not reachable at {args.api} — retrying...")
        else:
            render_dashboard(metrics, funnel, anomalies, args.store)

        try:
            time.sleep(args.interval)
        except KeyboardInterrupt:
            print("\nDashboard stopped.")
            sys.exit(0)


if __name__ == "__main__":
    main()
