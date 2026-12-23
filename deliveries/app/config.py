"""Settings: Home Assistant app options, or environment variables when run standalone."""
import json, os
from pathlib import Path
from zoneinfo import ZoneInfo

DATA = Path(os.getenv("DATA_DIR", "/data"))
MEDIA = Path(os.getenv("MEDIA_DIR", "/media/deliveries"))
DEMO = os.getenv("DEMO") == "1"
SUPERVISOR_TOKEN = os.getenv("SUPERVISOR_TOKEN", "")
IS_HA_APP = bool(SUPERVISOR_TOKEN)
VERSION = "1.0.0"

DEFAULTS = {
    "timezone": "America/New_York", "home_street": "", "home_zip": "", "move_in_date": "",
    "notify_service": "", "announce_player": "", "announce_tts": "", "announce_presence": [], "person_entity": "",
    "porch_package_entity": "input_boolean.package_delivered",
    "frigate_url": "http://ccab4aaf-frigate:5000", "door_camera": "front_door", "driveway_camera": "driveway",
    "ollama_url": "", "ollama_model": "qwen3:8b", "log_level": "info",
}

def load():
    o = dict(DEFAULTS)
    p = DATA / "options.json"
    if p.exists():
        o.update({k: v for k, v in json.loads(p.read_text()).items() if v is not None})
    for k in DEFAULTS:
        if (e := os.getenv(k.upper())) is not None:
            o[k] = [x.strip() for x in e.split(",") if x.strip()] if isinstance(DEFAULTS[k], list) else e
    return o

OPT = load()
TZ = ZoneInfo(OPT["timezone"])
