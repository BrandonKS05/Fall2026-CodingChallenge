import sys
from pathlib import Path

# Make the app modules importable as top-level modules.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
