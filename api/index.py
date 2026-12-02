import os
import sys

# Ensure repository root is importable for `backend.*` packages on Vercel
ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

# Mark serverless environment before importing app/settings
os.environ.setdefault("VERCEL", "1")

from backend.app.main import app  # noqa: E402, F401
