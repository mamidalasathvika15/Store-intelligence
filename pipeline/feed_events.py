"""
feed_events.py — Feed a pre-generated events.jsonl into the running API.
Useful for replaying Kaggle-generated events into your local Docker API.

Usage:
    python feed_events.py --file data/events.jsonl --api http://localhost:8000
    python feed_events.py --file data/events.jsonl --api http://localhost:8000 --live  # simulated real-time
"""

import argparse
import json
import math
import time
import urllib.request
import urllib.error
from datetime import datetime


def ingest_batch(api_url: str, events: list[dict]) -> dict:
    payload = json.dumps({"events": events}).encode("utf-8")
    req = urllib.request.Request(
        f"{api_url}/events/ingest",
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read())
    except urllib.error.HTTPError as e:
        body = e.read().decode()
        return {"error": str(e), "body": body, "accepted": 0, "rejected": len(events), "duplicate": 0}
    except Exception as e:
        return {"error": str(e), "accepted": 0, "rejected": len(events), "duplicate": 0}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--file", default="data/events.jsonl")
    parser.add_argument("--api", default="http://localhost:8000")
    parser.add_argument("--batch-size", type=int, default=200)
    parser.add_argument("--live", action="store_true",
                        help="Simulate real-time — replay events at original timestamps")
    args = parser.parse_args()

    with open(args.file) as f:
        events = [json.loads(line) for line in f if line.strip()]

    print(f"Loaded {len(events)} events from {args.file}")
    print(f"Feeding to {args.api} in batches of {args.batch_size}")

    if args.live:
        # Sort by timestamp and replay with real delays
        events.sort(key=lambda e: e["timestamp"])
        first_ts = datetime.fromisoformat(events[0]["timestamp"].replace("Z", "+00:00"))
        replay_start = datetime.now().astimezone()
        print("Live replay mode — events will play at real-time speed")
        print("Press Ctrl+C to stop\n")

        for i, event in enumerate(events):
            event_ts = datetime.fromisoformat(event["timestamp"].replace("Z", "+00:00"))
            offset = (event_ts - first_ts).total_seconds()
            elapsed = (datetime.now().astimezone() - replay_start).total_seconds()
            wait = offset - elapsed
            if wait > 0:
                time.sleep(wait)

            result = ingest_batch(args.api, [event])
            status = "✓" if result.get("accepted", 0) > 0 else "⚑"
            print(f"\r{status} [{i+1}/{len(events)}] {event['event_type']:<22} {event.get('visitor_id', '')}", end="")
        print("\nDone.")
    else:
        # Batch mode — as fast as possible
        total = len(events)
        batches = math.ceil(total / args.batch_size)
        accepted = rejected = duplicate = 0

        for i in range(batches):
            batch = events[i * args.batch_size:(i + 1) * args.batch_size]
            result = ingest_batch(args.api, batch)
            accepted  += result.get("accepted", 0)
            rejected  += result.get("rejected", 0)
            duplicate += result.get("duplicate", 0)
            print(f"Batch {i+1:>3}/{batches}: "
                  f"accepted={result.get('accepted',0):>4}  "
                  f"duplicate={result.get('duplicate',0):>4}  "
                  f"rejected={result.get('rejected',0):>4}")

        print(f"\nTotal: {accepted} accepted / {duplicate} duplicate / {rejected} rejected")

    # Print final metrics
    print("\nCurrent metrics:")
    try:
        with urllib.request.urlopen(f"{args.api}/stores/ST1008/metrics", timeout=10) as r:
            m = json.loads(r.read())
        print(f"  Unique visitors  : {m.get('unique_visitors', 0)}")
        print(f"  Conversion rate  : {m.get('conversion_rate', 0)*100:.1f}%")
        print(f"  Queue depth      : {m.get('queue_depth', 0)}")
        print(f"  Abandonment rate : {m.get('abandonment_rate', 0)*100:.1f}%")
    except Exception as e:
        print(f"  (could not fetch metrics: {e})")


if __name__ == "__main__":
    main()
