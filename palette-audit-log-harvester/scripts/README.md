# Harvester Scripts

This directory contains the Python scripts that power the Palette audit log harvester.

## Files

- **harvest-audit-logs.py** - Main continuous harvester script that runs in the Kubernetes pod

## Development Workflow

### Local Testing

You can test the script locally before deploying:

```bash
# Set environment variables
export PALETTE_API_KEY=your-api-key-here
export PALETTE_API_HOST=api.spectrocloud.com
export POLL_INTERVAL_SECONDS=60
export LOOKBACK_MINUTES=5

# Run the script
python3 harvest-audit-logs.py
```

### Linting

Run pylint:

```bash
pylint harvest-audit-logs.py
```

### IDE Support

Since these are proper `.py` files (not embedded in YAML), you get:
- Full syntax highlighting
- Auto-completion
- Type checking
- Debugging support
- Refactoring tools

## How It Works

When you run `helm install` or `helm upgrade`:

1. Helm reads the Python script from this `scripts/` directory
2. The ConfigMap template uses `.Files.Get "scripts/harvest-audit-logs.py"`
3. The script content is injected into the ConfigMap
4. The ConfigMap is mounted into the pod at `/app/`
5. The pod runs `python3 /app/harvest-audit-logs.py`

This approach gives you:
- Clean separation of code and templates
- Proper Python file for linting and testing
- IDE support with syntax highlighting
- Easy local development
- Still packaged in the Helm chart (no external dependencies)

