#!/usr/bin/env python3
#
# Script to continuously harvest audit logs from Palette and output to stdout
# Designed to run in a Kubernetes pod where logs are collected by otel
#
import os
import json
import http.client
import urllib.parse
import time
import sys
from datetime import datetime, timedelta, timezone
from collections import deque
from pathlib import Path

# Configuration from environment variables
API_HOST = os.getenv("PALETTE_API_HOST", "api.spectrocloud.com")
API_PATH = "/v1/audits"
POLL_INTERVAL_SECONDS = int(os.getenv("POLL_INTERVAL_SECONDS", "300"))  # 5 minutes default
LOOKBACK_MINUTES = int(os.getenv("LOOKBACK_MINUTES", "10"))  # Look back 10 minutes by default
ENABLE_DEDUP = os.getenv("ENABLE_DEDUP", "false").lower() == "true"  # Enable in-memory deduplication
DEDUP_CACHE_SIZE = int(os.getenv("DEDUP_CACHE_SIZE", "10000"))  # Max items to track for dedup
ENABLE_BACKFILL = os.getenv("ENABLE_BACKFILL", "false").lower() == "true"  # Run backfill on startup
BACKFILL_DAYS = int(os.getenv("BACKFILL_DAYS", "30"))  # How many days of history to backfill
ENABLE_CHECKPOINT = os.getenv("ENABLE_CHECKPOINT", "true").lower() == "true"  # Enable stateful checkpointing
CHECKPOINT_FILE = os.getenv("CHECKPOINT_FILE", "/data/checkpoint.json")  # Path to checkpoint file


def fetch_logs(offset=0, cont_token=None, start_time=None):
    """Fetch a page of logs from the Palette API."""
    conn = http.client.HTTPSConnection(API_HOST)
    params = {"limit": 50, "offset": offset}

    if start_time:
        # Convert start_time to UTC ISO8601 string
        params["startTime"] = (
            start_time.astimezone(timezone.utc)
            .isoformat(timespec="seconds")
            .replace("+00:00", "Z")
        )
    if cont_token:
        params["continue"] = cont_token

    query = urllib.parse.urlencode(params)

    headers = {
        "Accept": "application/json",
        "ApiKey": os.getenv("PALETTE_API_KEY", ""),
    }

    try:
        conn.request("GET", f"{API_PATH}?{query}", headers=headers)
        res = conn.getresponse()
        data = res.read()
        conn.close()

        if res.status != 200:
            raise Exception(f"API returned {res.status}: {data.decode('utf-8')}")

        return json.loads(data)
    except Exception as e:
        conn.close()
        raise


def get_log_id(item):
    """Extract unique identifier from audit log item."""
    # Use metadata.uid as unique identifier
    return item["metadata"].get("uid", None)


def read_checkpoint():
    """Read the last processed timestamp from checkpoint file."""
    if not ENABLE_CHECKPOINT:
        return None
    
    try:
        checkpoint_path = Path(CHECKPOINT_FILE)
        if checkpoint_path.exists():
            with open(checkpoint_path, 'r') as f:
                data = json.load(f)
                timestamp_str = data.get("last_processed_timestamp")
                if timestamp_str:
                    # Parse ISO format timestamp
                    return datetime.fromisoformat(timestamp_str.replace('Z', '+00:00'))
    except Exception as e:
        print(f"WARNING: Failed to read checkpoint: {e}", file=sys.stderr, flush=True)
    
    return None


def write_checkpoint(timestamp):
    """Write the last processed timestamp to checkpoint file."""
    if not ENABLE_CHECKPOINT:
        return
    
    try:
        checkpoint_path = Path(CHECKPOINT_FILE)
        checkpoint_path.parent.mkdir(parents=True, exist_ok=True)
        
        data = {
            "last_processed_timestamp": timestamp.isoformat(),
            "updated_at": datetime.now(timezone.utc).isoformat()
        }
        
        # Write atomically using temp file
        temp_path = checkpoint_path.with_suffix('.tmp')
        with open(temp_path, 'w') as f:
            json.dump(data, f, indent=2)
        temp_path.replace(checkpoint_path)
        
    except Exception as e:
        print(f"ERROR: Failed to write checkpoint: {e}", file=sys.stderr, flush=True)


def format_log_entry(item):
    """Output audit log entry as-is from Palette API."""
    # Return the raw audit log item as JSON, preserving all original fields
    return json.dumps(item)


def harvest_logs_once(start_time, seen_ids=None, show_progress=False):
    """Harvest all logs since start_time and output to stdout."""
    items_fetched = 0
    items_output = 0
    items_deduplicated = 0
    offset = 0
    cont_token = None
    page_count = 0
    latest_timestamp = None
    
    try:
        # Continue fetching pages until items is empty
        while True:
            response = fetch_logs(offset, cont_token, start_time=start_time)
            items = response.get("items", [])
            if not items:
                break

            page_count += 1
            
            # Show progress during long operations (like backfill)
            if show_progress and page_count % 10 == 0:
                print(f"Progress: Fetched {page_count} pages, {items_output} logs output so far...", file=sys.stderr, flush=True)

            # Output logs immediately to avoid memory issues with large date ranges
            # Note: Logs are output in reverse chronological order (newest first)
            # Downstream systems can sort by metadata.creationTimestamp if needed
            for item in items:
                items_fetched += 1
                log_id = get_log_id(item)
                
                # Track latest timestamp for checkpointing
                timestamp_str = item["metadata"].get("creationTimestamp")
                if timestamp_str:
                    item_timestamp = datetime.fromisoformat(timestamp_str.replace('Z', '+00:00'))
                    if latest_timestamp is None or item_timestamp > latest_timestamp:
                        latest_timestamp = item_timestamp
                
                # If deduplication is enabled and we've seen this log before, skip it
                if ENABLE_DEDUP and seen_ids is not None and log_id and log_id in seen_ids:
                    items_deduplicated += 1
                    continue
                
                # Output log immediately (streaming approach to avoid memory issues)
                print(format_log_entry(item), flush=True)
                items_output += 1
                
                # Track this ID for future deduplication
                if ENABLE_DEDUP and seen_ids is not None and log_id:
                    seen_ids.append(log_id)

            listmeta = response.get("listmeta", {})
            cont_token = listmeta.get("continue")
            offset = listmeta.get("offset", 0)
            
            # Add small delay during backfill to avoid API rate limiting
            if show_progress and page_count > 0:
                time.sleep(0.1)  # 100ms delay between pages
        
        if ENABLE_DEDUP and items_deduplicated > 0:
            print(f"Deduplicated {items_deduplicated} duplicate log entries", file=sys.stderr, flush=True)
            
        return items_output, latest_timestamp
    except Exception as e:
        # Log error to stderr so it doesn't pollute the audit log stream
        print(f"ERROR: Failed to harvest logs: {e}", file=sys.stderr, flush=True)
        return items_output, latest_timestamp


def run_backfill(seen_ids=None):
    """Run one-time backfill of historical audit logs."""
    print(f"=== Starting Historical Backfill ===", file=sys.stderr, flush=True)
    
    # Calculate start time for backfill
    if BACKFILL_DAYS < 0:
        print(f"Retrieving ALL historical audit logs from the beginning of time", file=sys.stderr, flush=True)
        print(f"This may take a very long time depending on total log volume...", file=sys.stderr, flush=True)
        backfill_start = None  # No time filter = fetch everything
    else:
        print(f"Retrieving {BACKFILL_DAYS} days of historical audit logs", file=sys.stderr, flush=True)
        print(f"This may take several minutes for large date ranges...", file=sys.stderr, flush=True)
        backfill_start = datetime.now(timezone.utc) - timedelta(days=BACKFILL_DAYS)
    
    try:
        # Enable progress logging for backfill operations
        count, latest_timestamp = harvest_logs_once(backfill_start, seen_ids, show_progress=True)
        print(f"Backfill complete! Retrieved {count} historical audit log entries", file=sys.stderr, flush=True)
        
        # Save checkpoint after backfill
        if latest_timestamp:
            write_checkpoint(latest_timestamp)
            print(f"Checkpoint saved: {latest_timestamp.isoformat()}", file=sys.stderr, flush=True)
        
        print(f"=== Backfill Complete ===", file=sys.stderr, flush=True)
        return count, latest_timestamp
    except Exception as e:
        print(f"ERROR: Backfill failed: {e}", file=sys.stderr, flush=True)
        print(f"Continuing with normal operation...", file=sys.stderr, flush=True)
        return 0, None


def main():
    """Main loop that continuously harvests audit logs."""
    # Ensure API key is set
    if not os.getenv("PALETTE_API_KEY"):
        print("ERROR: PALETTE_API_KEY environment variable is not set", file=sys.stderr)
        sys.exit(1)

    print(f"Starting Palette audit log harvester", file=sys.stderr, flush=True)
    print(f"API Host: {API_HOST}", file=sys.stderr, flush=True)
    print(f"Poll Interval: {POLL_INTERVAL_SECONDS} seconds", file=sys.stderr, flush=True)
    print(f"Lookback Window: {LOOKBACK_MINUTES} minutes", file=sys.stderr, flush=True)
    print(f"In-Memory Deduplication: {'Enabled' if ENABLE_DEDUP else 'Disabled'}", file=sys.stderr, flush=True)
    print(f"Stateful Checkpointing: {'Enabled' if ENABLE_CHECKPOINT else 'Disabled'}", file=sys.stderr, flush=True)
    
    # Initialize deduplication cache if enabled
    # Using a deque with maxlen to automatically evict oldest entries
    seen_ids = deque(maxlen=DEDUP_CACHE_SIZE) if ENABLE_DEDUP else None
    
    if ENABLE_DEDUP:
        print(f"Dedup Cache Size: {DEDUP_CACHE_SIZE} entries", file=sys.stderr, flush=True)
    
    # Check for existing checkpoint
    checkpoint_timestamp = read_checkpoint()
    
    if checkpoint_timestamp:
        print(f"Checkpoint found: {checkpoint_timestamp.isoformat()}", file=sys.stderr, flush=True)
        print(f"Resuming from checkpoint (no backfill needed)", file=sys.stderr, flush=True)
    else:
        print(f"No checkpoint found - this is first run", file=sys.stderr, flush=True)
        
        # Run backfill only if no checkpoint exists and backfill is enabled
        if ENABLE_BACKFILL:
            if BACKFILL_DAYS != 0:
                if BACKFILL_DAYS < 0:
                    print(f"Running one-time backfill for ALL audit logs from beginning of time", file=sys.stderr, flush=True)
                else:
                    print(f"Running one-time backfill for {BACKFILL_DAYS} days", file=sys.stderr, flush=True)
                _, checkpoint_timestamp = run_backfill(seen_ids)
            else:
                print(f"Backfill enabled but BACKFILL_DAYS is 0, skipping", file=sys.stderr, flush=True)
        else:
            print(f"Backfill disabled - starting from now", file=sys.stderr, flush=True)
    
    print(f"", file=sys.stderr, flush=True)
    print(f"=== Starting Continuous Harvesting ===", file=sys.stderr, flush=True)

    while True:
        try:
            # Calculate start time for this harvest
            if checkpoint_timestamp and ENABLE_CHECKPOINT:
                # Use checkpoint with lookback window for safety (clock drift, overlap protection)
                start_time = checkpoint_timestamp - timedelta(minutes=LOOKBACK_MINUTES)
                print(f"Harvesting logs since checkpoint - {LOOKBACK_MINUTES}min: {start_time.isoformat()}", file=sys.stderr, flush=True)
            else:
                # Fall back to lookback window if no checkpoint
                start_time = datetime.now(timezone.utc) - timedelta(minutes=LOOKBACK_MINUTES)
                print(f"Harvesting logs since {start_time.isoformat()}", file=sys.stderr, flush=True)
            
            count, latest_timestamp = harvest_logs_once(start_time, seen_ids)
            print(f"Harvested {count} audit log entries", file=sys.stderr, flush=True)
            
            # Update checkpoint after successful harvest
            if latest_timestamp:
                checkpoint_timestamp = latest_timestamp
                write_checkpoint(checkpoint_timestamp)
                print(f"Checkpoint updated: {checkpoint_timestamp.isoformat()}", file=sys.stderr, flush=True)
            
            if ENABLE_DEDUP and seen_ids:
                print(f"Dedup cache contains {len(seen_ids)} IDs", file=sys.stderr, flush=True)
            
            # Sleep until next poll
            print(f"Sleeping for {POLL_INTERVAL_SECONDS} seconds", file=sys.stderr, flush=True)
            time.sleep(POLL_INTERVAL_SECONDS)
            
        except KeyboardInterrupt:
            print("Shutting down gracefully", file=sys.stderr, flush=True)
            break
        except Exception as e:
            print(f"ERROR: Unexpected error in main loop: {e}", file=sys.stderr, flush=True)
            # Sleep a bit before retrying to avoid tight error loops
            time.sleep(60)


if __name__ == "__main__":
    main()

