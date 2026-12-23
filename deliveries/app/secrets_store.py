"""Credentials are encrypted at rest. The key lives beside the database with 0600 permissions, so this
protects copied databases and exports, not a fully compromised server."""
import json, os
from cryptography.fernet import Fernet
from .config import DATA

def _f():
    p = DATA / "secret.key"
    if not p.exists():
        DATA.mkdir(parents=True, exist_ok=True)
        fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as f: f.write(Fernet.generate_key())
    return Fernet(p.read_bytes())

def seal(obj): return _f().encrypt(json.dumps(obj).encode()).decode()
def unseal(tok): return json.loads(_f().decrypt(tok.encode()))
