import json
import time
from pathlib import Path
from typing import List, Optional

_CACHE = {"rules": [], "mtime": 0.0}

def load_sanitization_rules() -> List[str]:
    path = Path(__file__).parent / "sanitization_rules.json"
    if not path.exists():
        return []
    
    mtime = path.stat().st_mtime
    if mtime > _CACHE["mtime"]:
        try:
            data = json.loads(path.read_text())
            _CACHE["rules"] = data.get("forbidden_patterns", [])
            _CACHE["mtime"] = mtime
        except Exception:
            return _CACHE["rules"] # Return stale if reload fails
            
    return _CACHE["rules"]
