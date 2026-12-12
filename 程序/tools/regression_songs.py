"""Local recording names for optional integration checks, keyed by musical case."""
import json
from pathlib import Path


CONFIG = Path(__file__).resolve().parents[1] / "config/regression_songs.json"
SONGS = json.loads(CONFIG.read_bytes()) if CONFIG.is_file() else {}
