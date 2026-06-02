#!/bin/bash
# run.sh — One command to process all clips and feed into the API
# Usage: bash run.sh [clips_dir] [api_url]
# Example: bash run.sh ./clips http://localhost:8000

set -e

CLIPS_DIR="${1:-./clips}"
API_URL="${2:-http://localhost:8000}"
STORE_ID="ST1008"
OUTPUT_FILE="events.jsonl"
BATCH_SIZE=200

echo "========================================"
echo "  Store Intelligence Detection Pipeline "
echo "========================================"
echo "Clips dir : $CLIPS_DIR"
echo "API URL   : $API_URL"
echo "Store ID  : $STORE_ID"
echo ""

# Step 1: Run detection pipeline
echo "[1/3] Running detection pipeline..."
python detect.py \
    --video "$CLIPS_DIR" \
    --store-id "$STORE_ID" \
    --output "$OUTPUT_FILE" \
    --model yolov8m.pt

EVENT_COUNT=$(wc -l < "$OUTPUT_FILE" | tr -d ' ')
echo "[1/3] Done. Generated $EVENT_COUNT events → $OUTPUT_FILE"

# Step 2: Wait for API to be ready
echo ""
echo "[2/3] Waiting for API at $API_URL..."
MAX_WAIT=30
for i in $(seq 1 $MAX_WAIT); do
    if curl -sf "$API_URL/health" > /dev/null 2>&1; then
        echo "[2/3] API is ready."
        break
    fi
    if [ $i -eq $MAX_WAIT ]; then
        echo "[WARN] API not ready after ${MAX_WAIT}s — attempting to ingest anyway"
    fi
    sleep 1
done

# Step 3: Feed events into API in batches
echo ""
echo "[3/3] Feeding events into API (batch size: $BATCH_SIZE)..."

python3 - <<'PYTHON_EOF'
import json
import sys
import math
import urllib.request
import urllib.error

api_url = sys.argv[1] if len(sys.argv) > 1 else "http://localhost:8000"
output_file = sys.argv[2] if len(sys.argv) > 2 else "events.jsonl"
batch_size = int(sys.argv[3]) if len(sys.argv) > 3 else 200

with open(output_file) as f:
    events = [json.loads(line) for line in f if line.strip()]

total = len(events)
batches = math.ceil(total / batch_size)
success = 0
failed = 0

for i in range(batches):
    batch = events[i * batch_size : (i + 1) * batch_size]
    payload = json.dumps({"events": batch}).encode("utf-8")
    req = urllib.request.Request(
        f"{api_url}/events/ingest",
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            result = json.loads(resp.read())
            success += result.get("accepted", 0)
            print(f"  Batch {i+1}/{batches}: {result.get('accepted')} accepted, "
                  f"{result.get('duplicate')} duplicate, {result.get('rejected')} rejected")
    except Exception as e:
        failed += len(batch)
        print(f"  Batch {i+1}/{batches}: FAILED — {e}")

print(f"\nIngestion complete: {success}/{total} events accepted, {failed} failed")
PYTHON_EOF
"$API_URL" "$OUTPUT_FILE" "$BATCH_SIZE"

echo ""
echo "========================================"
echo "  Pipeline complete!"
echo ""
echo "  View metrics:"
echo "  curl $API_URL/stores/$STORE_ID/metrics | python3 -m json.tool"
echo ""
echo "  View funnel:"
echo "  curl $API_URL/stores/$STORE_ID/funnel | python3 -m json.tool"
echo ""
echo "  View anomalies:"
echo "  curl $API_URL/stores/$STORE_ID/anomalies | python3 -m json.tool"
echo "========================================"
