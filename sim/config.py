# -*- coding: utf-8 -*-
"""Project paths and a tiny stdlib .env loader.

No third-party dependency: KEY=VALUE lines, optional `export ` prefix, optional
single/double quotes. Existing environment variables always win, so real
deployments can override a local .env file.
"""
import os
import sys

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_ENV_FILE = os.path.join(PROJECT_ROOT, ".env")


def setup_utf8_stdio():
    """Force UTF-8 stdout/stderr so Chinese logs and ✓/✗ never crash on GBK consoles."""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass


def load_dotenv(path=None):
    """Load KEY=VALUE pairs from *path* into os.environ without overriding."""
    path = path or DEFAULT_ENV_FILE
    try:
        with open(path, encoding="utf-8") as f:
            lines = f.readlines()
    except FileNotFoundError:
        return
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if key.startswith("export "):
            key = key[len("export "):].strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        if key and key not in os.environ:
            os.environ[key] = value
