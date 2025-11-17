# Palette Audit Log Harvester

A Kubernetes-native solution for continuously harvesting audit logs from SpectroCloud Palette and forwarding them to your logging infrastructure (Splunk, etc.) via OpenTelemetry.

## Overview

This solution runs a lightweight Python script in a Kubernetes pod that:
- Polls the Palette API for audit logs at regular intervals
- Outputs logs to stdout in JSON format
- Allows your existing OpenTelemetry collector to capture and forward logs
- Requires **no custom container image** - uses public `python:3.13.9-slim` image

## Architecture

```
┌──────────────────────────────────────────────────┐
│           Kubernetes Cluster                     │
│                                                  │
│  ┌────────────────────────────────────────────┐ │
│  │  palette-audit-harvester pod               │ │
│  │                                            │ │
│  │  • Polls Palette API every 5 min          │ │
│  │  • Runs backfill on startup (optional)    │ │
│  │  • Outputs JSON logs to stdout            │ │
│  │  • In-memory dedup (optional)             │ │
│  │  • Script mounted from ConfigMap          │ │
│  │  • API key from Secret                    │ │
│  └──────────────────┬─────────────────────────┘ │
│                     │ stdout                    │
│                     ↓                           │
│  ┌────────────────────────────────────────────┐ │
│  │  OpenTelemetry Collector                  │ │
│  │  (collects logs from pods)                │ │
│  └──────────────────┬─────────────────────────┘ │
│                     │                           │
└─────────────────────┼───────────────────────────┘
                      ↓
         ┌────────────────────────┐
         │   Splunk / Backend     │
         │  (optional dedup here) │
         └────────────────────────┘
```

## Prerequisites

- Kubernetes cluster with OpenTelemetry collector configured to scrape pod logs
- Palette API key with permissions to read audit logs
  - Learn more: https://docs.spectrocloud.com/api/introduction/#authentication
- Helm 3.x installed
- `kubectl` configured to access your cluster

## Quick Start

### Installation

```bash
# Install with inline API key
helm upgrade -i palette-audit-harvester ./helm/palette-audit-harvester \
  --create-namespace \
  --namespace palette-audit-harvester \
  --set palette.apiKey=YOUR_PALETTE_API_KEY_HERE

# Or install with custom values file
helm upgrade -i palette-audit-harvester ./helm/palette-audit-harvester \
  --create-namespace \
  --namespace palette-audit-harvester \
  --values my-values.yaml
```

### Verify the deployment

```bash
# Check if pod is running
kubectl get pods -n palette-audit-harvester

# View logs to confirm it's working
kubectl logs -n palette-audit-harvester -f deployment/palette-audit-harvester
```

You should see output like:

```
Starting Palette audit log harvester
API Host: api.spectrocloud.com
Poll Interval: 300 seconds
Lookback Window: 10 minutes
Harvesting logs since 2025-11-08T10:00:00.000000+00:00
{"metadata":{"uid":"abc123","creationTimestamp":"2025-11-08T10:05:32.123Z"},"spec":{"actionMsg":"John Doe logged in","contentMsg":""}}
{"metadata":{"uid":"def456","creationTimestamp":"2025-11-08T10:06:15.456Z"},"spec":{"actionMsg":"Jane Smith created dev-cluster Cluster","contentMsg":""}}
Harvested 2 audit log entries
Sleeping for 300 seconds
```

## Configuration

All configuration is done through Helm values. You can either:
1. Use `--set` flags for quick overrides
2. Create a custom `values.yaml` file

### Available Values

| Parameter | Description | Default |
|-----------|-------------|---------|
| `palette.apiHost` | Palette API host | `api.spectrocloud.com` |
| `palette.apiKey` | Palette API key | `""` (required) |
| `palette.existingSecret` | Use existing secret instead of creating one | `""` |
| `harvester.pollIntervalSeconds` | Polling interval in seconds | `300` (5 min) |
| `harvester.lookbackMinutes` | Time window for log retrieval | `10` |
| `harvester.enableDedup` | Enable in-memory deduplication | `false` |
| `harvester.dedupCacheSize` | Max log IDs to track for dedup | `10000` |
| `backfill.enabled` | Enable historical backfill on first run | `true` |
| `backfill.days` | Days of history to backfill (use `-1` for all time) | `-1` (all time) |
| `persistence.enabled` | Enable stateful checkpointing (PVC) | `true` |
| `persistence.size` | Size of checkpoint PVC | `1Gi` |
| `persistence.storageClass` | Storage class for PVC | `""` (default) |
| `image.repository` | Python image repository | `python` |
| `image.tag` | Python image tag | `3.13.9-slim` |
| `image.pullPolicy` | Image pull policy | `IfNotPresent` |
| `resources.requests.memory` | Memory request | `64Mi` |
| `resources.requests.cpu` | CPU request | `100m` |
| `resources.limits.memory` | Memory limit | `128Mi` |
| `resources.limits.cpu` | CPU limit | `200m` |

## Stateful Operation with Checkpoints

The harvester uses **persistent checkpoints** to track the last processed timestamp. This provides:

- **Efficient operation**: Only fetches NEW logs since last checkpoint
- **Fast restarts**: No backfill needed on pod restart (seconds instead of minutes)
- **No duplicates**: Exact tracking of what was processed
- **Guaranteed completeness**: No gaps even during long outages
- **Low API usage**: Minimal API calls

### How Checkpointing Works

1. **First run**: No checkpoint exists → Runs backfill for configured days → Saves checkpoint
2. **Subsequent runs**: Checkpoint found → Resumes from checkpoint → Updates checkpoint after each poll
3. **Pod restart**: Reads checkpoint → Continues from last timestamp (5-min safety lookback)

The checkpoint is stored in a small PVC (`/data/checkpoint.json`) and survives pod restarts.

## Handling Duplicates and Missing Logs (Legacy Stateless Mode)

If you disable persistence (`persistence.enabled: false`), the harvester runs in stateless mode with overlapping lookback windows.

### Default: Stateful Checkpointing (Recommended)

The harvester uses **persistent storage** to track the last processed timestamp. This is the recommended production configuration:

```yaml
# Default configuration - no changes needed
persistence:
  enabled: true               # Persistent checkpoint storage
  
backfill:
  enabled: true               # One-time full history import
  days: -1                    # All logs from beginning of time

harvester:
  enableDedup: false          # Not needed with checkpoints
  pollIntervalSeconds: 300    # Poll every 5 minutes
  lookbackMinutes: 10         # Safety margin when using checkpoint
```

**How it works:**
- **First deployment**: Runs one-time backfill (all historical logs), saves checkpoint
- **Continuous operation**: Resumes from `checkpoint_timestamp - lookbackMinutes` for safety
- **Pod restarts**: Reads checkpoint, continues from last position (no backfill needed)
- **Outages**: Checkpoint persists in PVC, harvester catches up from last timestamp

**Benefits:**
- Zero gaps (checkpoint survives pod restarts and outages)
- Minimal duplicates (only `lookbackMinutes` overlap for clock drift protection)
- Fast restarts (resume in seconds, no backfill)
- Efficient (only fetches new logs after checkpoint)

**Tradeoffs:**
- Requires persistent storage (1Gi PVC)
- Slightly more complex (PVC resource)

### Alternative: Downstream Deduplication (Splunk)

If you have Splunk or similar with native deduplication, you can run in stateless mode:

```yaml
persistence:
  enabled: false              # Stateless mode
  
harvester:
  enableDedup: false          # Rely on Splunk dedup
  lookbackMinutes: 60         # Large lookback for safety

backfill:
  enabled: true               # Optional: import history once
  days: 90                    # Or set to 0 to disable
```

**Splunk dedup example:**

```spl
index=audit sourcetype="palette-audit"
| dedup metadata.uid
| sort metadata.creationTimestamp
```

**Tradeoffs:**
- Sends duplicate logs (larger network/ingestion volume)
- Simpler deployment (no PVC needed)
- Slower restarts (no checkpoint to resume from)
- Pod restarts re-run backfill (if enabled)

### Alternative: In-Memory Deduplication (No Persistent Storage)

For environments without persistent storage:

```yaml
persistence:
  enabled: false              # No persistent storage available

harvester:
  enableDedup: true           # Track seen IDs in memory
  dedupCacheSize: 2000        # Cache size for ~5-10 min of logs
  lookbackMinutes: 15         # Look back 3x poll interval

backfill:
  enabled: true               # Import historical data once
  days: 30                    # Last 30 days
```

**Tradeoffs:**
- Dedup cache lost on pod restart
- Uses more memory (~128KB for 2000 IDs)
- Pod restarts re-run backfill (slower)
- Potential gaps during long outages

### Recommendation

- **Production (recommended)**: Use default stateful checkpointing
- **Splunk users**: Disable checkpoints, rely on downstream dedup
- **No persistent storage**: Use in-memory deduplication
- **Development/testing**: Disable backfill and dedup for simplicity

## Backfill Configuration

By default, backfill is **enabled** and retrieves **all historical logs** from the beginning of time (`backfill.days: -1`). This ensures complete audit history on first deployment. The harvester runs this one-time backfill on pod startup before beginning continuous harvesting.

### Default Behavior (All Historical Logs)

By default, the harvester retrieves **ALL** audit logs from the very beginning of your Palette tenant's history:

```bash
helm upgrade -i palette-audit-harvester ./helm/palette-audit-harvester \
  --namespace palette-audit-harvester \
  --create-namespace \
  --set palette.apiKey=YOUR_KEY
  # backfill.days=-1 is the default (all logs from beginning of time)
```

In `values.yaml` (default configuration):

```yaml
backfill:
  enabled: true
  days: -1  # Default: retrieve all logs from beginning of time
```

**Important notes:**
- Duration depends on total log volume (could be 30+ minutes for years of logs)
- Progress updates every 10 pages to track progress
- Only runs once on first startup (when no checkpoint exists)
- Uses API pagination to avoid memory issues
- Once complete, pod will resume with normal continuous harvesting

### Limit Backfill to Specific Number of Days

If you prefer to only retrieve a specific number of days (e.g., for faster initial deployment):

```bash
helm upgrade -i palette-audit-harvester ./helm/palette-audit-harvester \
  --namespace palette-audit-harvester \
  --create-namespace \
  --set palette.apiKey=YOUR_KEY \
  --set backfill.days=30  # Only retrieve last 30 days
```

Or in `values.yaml`:

```yaml
backfill:
  enabled: true
  days: 30  # Only retrieve last 30 days (or 90, 365, etc.)
```

### Monitor Backfill

Watch the pod logs to see backfill progress:

```bash
# View pod logs (backfill runs first, then continuous harvesting)
kubectl logs -n palette-audit-harvester -f deployment/palette-audit-harvester
```

You'll see output like:

```
Starting Palette audit log harvester
Historical Backfill: Enabled
=== Starting Historical Backfill ===
Retrieving ALL historical audit logs from the beginning of time
This may take a very long time depending on total log volume...
Progress: Fetched 10 pages, 450 logs so far...
Progress: Fetched 20 pages, 920 logs so far...
Progress: Fetched 30 pages, 1250 logs so far...
Backfill complete! Retrieved 1250 historical audit log entries
=== Backfill Complete ===

=== Starting Continuous Harvesting ===
Harvesting logs since 2025-11-08T10:50:00.000000+00:00
...
```

**Note:** Backfill duration depends on the number of days and audit log volume:
- 30 days: typically 1-3 minutes
- 90 days: typically 3-10 minutes
- 365 days: can take 10-30 minutes or more

Progress updates appear every 10 pages to show the backfill is still running.

**Important:** Logs are streamed immediately as they're fetched (not accumulated in memory). This means:
- Logs are output in reverse chronological order (newest first) during backfill
- Memory usage stays low even with large date ranges
- Your downstream system (Splunk, etc.) can sort by `metadata.creationTimestamp` if needed

### How It Works (Stateful Mode - Default)

1. **First pod startup**:
   - No checkpoint exists
   - Runs backfill for configured days (e.g., 365 days)
   - Saves checkpoint with latest timestamp
   - Begins continuous harvesting

2. **Pod restart** (rolling update, crash, etc.):
   - Checkpoint found → **No backfill needed!**
   - Resumes from checkpoint timestamp (with 5-min safety lookback)
   - Updates checkpoint after each poll
   - **Restarts in seconds, not minutes**

3. **Continuous operation**:
   - Polls every N minutes
   - Fetches only logs since last checkpoint
   - Updates checkpoint after each successful poll
   - No duplicate fetching, guaranteed completeness

### Example: Custom Values File

Create a file called `my-values.yaml`:

```yaml
palette:
  apiHost: "api.spectrocloud.com"
  apiKey: "your-api-key-here"

harvester:
  pollIntervalSeconds: 180  # Poll every 3 minutes
  lookbackMinutes: 6        # Look back 6 minutes

resources:
  requests:
    memory: "128Mi"
    cpu: "200m"
  limits:
    memory: "256Mi"
    cpu: "400m"
```

Then install:

```bash
helm upgrade -i palette-audit-harvester ./helm/palette-audit-harvester \
  --create-namespace \
  --namespace palette-audit-harvester \
  --values my-values.yaml
```

### Example: Command Line Overrides

```bash
helm upgrade -i palette-audit-harvester ./helm/palette-audit-harvester \
  --create-namespace \
  --namespace palette-audit-harvester \
  --set palette.apiKey=YOUR_KEY \
  --set harvester.pollIntervalSeconds=180 \
  --set harvester.lookbackMinutes=6
```

### Using an Existing Secret

If you prefer to manage the API key secret separately:

```bash
# Create secret manually
kubectl create secret generic my-palette-secret \
  --from-literal=api-key=YOUR_API_KEY \
  --namespace palette-audit-harvester

# Install referencing existing secret
helm upgrade -i palette-audit-harvester ./helm/palette-audit-harvester \
  --namespace palette-audit-harvester \
  --set palette.existingSecret=my-palette-secret
```

## Log Format

Audit logs are output as-is from the Palette API in their original JSON structure:

```json
{
  "metadata": {
    "uid": "69052a229ad0cb3df58cb62b",
    "creationTimestamp": "2025-10-31T21:29:06.940Z",
    "labels": {},
    "annotations": {}
  },
  "spec": {
    "actionMsg": "Itay T. deleted it-vsphere-addons Profile",
    "contentMsg": ""
  }
}
```

**Key fields:**
- `metadata.uid` - Unique identifier for the audit log (used for deduplication)
- `metadata.creationTimestamp` - When the action occurred
- `spec.actionMsg` - Description of the action (includes username)
- `spec.contentMsg` - Additional details about the action (if any)

All fields from Palette are preserved without modification. Metadata and diagnostic messages from the harvester are sent to stderr and won't be picked up as audit logs.

## Management

### Upgrade

```bash
# Upgrade with new values
helm upgrade -i palette-audit-harvester ./helm/palette-audit-harvester \
  --namespace palette-audit-harvester \
  --reuse-values \
  --set harvester.pollIntervalSeconds=180
```

### Uninstall

```bash
helm uninstall palette-audit-harvester --namespace palette-audit-harvester
```

### View Current Values

```bash
helm get values palette-audit-harvester --namespace palette-audit-harvester
```

## Troubleshooting

### Pod is not starting

```bash
# Check pod status
kubectl describe pod -n palette-audit-harvester -l app.kubernetes.io/name=palette-audit-harvester

# Check logs
kubectl logs -n palette-audit-harvester -l app.kubernetes.io/name=palette-audit-harvester
```

Common issues:
- **Missing API key**: Ensure `palette.apiKey` is set or `palette.existingSecret` points to valid secret
- **Permission denied**: Check if the API key has audit log read permissions
- **Network issues**: Verify the pod can reach the Palette API host

### Logs are not appearing in Splunk

1. Verify logs are being output by the pod:
   ```bash
   kubectl logs -n palette-audit-harvester -f deployment/palette-audit-harvester
   ```

2. Check if OpenTelemetry is collecting pod logs:
   ```bash
   kubectl logs -n <otel-namespace> -l app=opentelemetry-collector
   ```

3. Verify the pod has the correct labels/annotations for your otel configuration
   - You can add custom pod annotations via `podAnnotations` in values.yaml

### Duplicate logs appearing

If you see duplicate audit entries, reduce the `lookbackMinutes` value to match your `pollIntervalSeconds` more closely.

## Advanced Configuration

### Self-hosted Palette

```yaml
palette:
  apiHost: "palette.yourcompany.com"
  apiKey: "your-api-key"
```

### Custom Pod Annotations

Add annotations for log collection or other purposes:

```yaml
podAnnotations:
  prometheus.io/scrape: "true"
  custom.annotation/key: "value"
```

### Node Selector

Run on specific nodes:

```yaml
nodeSelector:
  workload-type: logging
```

### Resource Tuning

For high-volume environments:

```yaml
resources:
  requests:
    memory: "256Mi"
    cpu: "500m"
  limits:
    memory: "512Mi"
    cpu: "1000m"
```

## Development

### Local Development and Testing

The harvester script is located at `helm/palette-audit-harvester/scripts/harvest-audit-logs.py` as a proper Python file that can be:
- Linted with your favorite Python linter (pylint, flake8, ruff, etc.)
- Tested locally before deployment
- Edited with full IDE support and syntax highlighting

#### Testing Locally

```bash
# Set required environment variables
export PALETTE_API_KEY=your-api-key-here
export PALETTE_API_HOST=api.spectrocloud.com
export POLL_INTERVAL_SECONDS=60
export LOOKBACK_MINUTES=5

# Run the script locally
cd helm/palette-audit-harvester/scripts
python3 harvest-audit-logs.py
```

#### Linting the Script

```bash
pylint helm/palette-audit-harvester/scripts/harvest-audit-logs.py
```

### Updating the Harvester Script

The Python script is stored as a proper `.py` file and dynamically loaded into the ConfigMap at Helm render time:

1. Edit `helm/palette-audit-harvester/scripts/harvest-audit-logs.py`
2. Test your changes locally (see above)
3. Upgrade the deployment:
   ```bash
   helm upgrade palette-audit-harvester ./helm/palette-audit-harvester \
     --namespace palette-audit-harvester \
     --reuse-values
   ```

The deployment will automatically roll out the new ConfigMap (checksums ensure pod restarts).

### Testing the Helm Chart

```bash
# Lint the chart
helm lint ./helm/palette-audit-harvester

# Dry-run install to see rendered templates
helm upgrade -i palette-audit-harvester ./helm/palette-audit-harvester \
  --dry-run \
  --debug \
  --set palette.apiKey=test-key

# Template to see what will be deployed
helm template palette-audit-harvester ./helm/palette-audit-harvester \
  --set palette.apiKey=test-key
```

## Security Considerations

- API key is stored in a Kubernetes Secret (base64 encoded by default)
- For enhanced security, consider:
  - HashiCorp Vault
  - [Sealed Secrets](https://github.com/bitnami-labs/sealed-secrets)
  - [External Secrets Operator](https://external-secrets.io/)
  - Cloud provider secret management (AWS Secrets Manager, Azure Key Vault, etc.)
  - Use `palette.existingSecret` to reference externally managed secrets
- Pod runs as non-root user (UID 1000) with minimal privileges
- Script is mounted read-only from ConfigMap

## Project Structure

```
palette-audit-harvester/
├── README.md                          # This file
├── get-audit-logs-from-spectro-example/  # Original prototype
│   ├── get-audit-logs.py
│   └── README.md
└── helm/
    └── palette-audit-harvester/       # Helm chart
        ├── Chart.yaml
        ├── values.yaml
        ├── .helmignore
        ├── scripts/
        │   └── harvest-audit-logs.py  # Main harvester script (editable!)
        └── templates/
            ├── NOTES.txt
            ├── _helpers.tpl
            ├── configmap.yaml         # Dynamically loads scripts/harvest-audit-logs.py
            ├── deployment.yaml
            └── secret.yaml
```
