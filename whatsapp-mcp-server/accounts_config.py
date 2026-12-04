"""Registry of linked WhatsApp accounts (one bridge process per number).

Shared by the MCP server and the `wa-accounts` CLI. Standard library only.

accounts.json (repo root) looks like:
    {
      "default": "main",
      "accounts": [
        {"name": "main", "store": "store", "port": 8080},
        {"name": "work", "port": 8081}
      ]
    }
Only "name" is required; everything else gets a sensible default.

"mode" (top level or per account):
  "on-demand" (default) - the bridge is started when a tool needs that number and
                          exits after "idle_minutes" (default 10) without use.
  "always"              - the bridge runs all the time as a background service.
"""
import fcntl
import json
import os
import re
import socket
import sys
import sqlite3
import subprocess
import time
import urllib.request
from dataclasses import dataclass
from typing import List, Optional, Tuple

REPO_DIR = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
BRIDGE_DIR = os.path.join(REPO_DIR, "whatsapp-bridge")
BRIDGE_BIN = os.path.join(BRIDGE_DIR, "whatsapp-bridge")
CONFIG_PATH = os.environ.get("WHATSAPP_ACCOUNTS_FILE", os.path.join(REPO_DIR, "accounts.json"))
BASE_PORT = 8080
SERVICE_PREFIX = "com.whatsapp-mcp.bridge"
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")


@dataclass
class Account:
    name: str
    store: str
    port: int
    service_label: str
    log_file: str
    mode: str = "on-demand"
    idle_minutes: int = 10

    @property
    def store_path(self) -> str:
        return os.path.join(BRIDGE_DIR, self.store)  # absolute store wins

    @property
    def messages_db(self) -> str:
        return os.path.join(self.store_path, "messages.db")

    @property
    def api_url(self) -> str:
        return f"http://127.0.0.1:{self.port}/api"

    @property
    def qr_page(self) -> str:
        return os.path.join(self.store_path, "qr.html")

    def linked_device(self) -> Optional[Tuple[str, str]]:
        """(jid, push_name) of the linked phone, or None if not linked yet."""
        db = os.path.join(self.store_path, "whatsapp.db")
        if not os.path.exists(db):
            return None
        try:
            conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
            try:
                row = conn.execute("SELECT jid, push_name FROM whatsmeow_device LIMIT 1").fetchone()
            finally:
                conn.close()
        except sqlite3.Error:
            return None
        return (row[0], row[1] or "") if row else None

    def phone(self) -> Optional[str]:
        dev = self.linked_device()
        return dev[0].split("@")[0].split(":")[0] if dev else None

    def bridge_online(self) -> bool:
        try:
            with socket.create_connection(("127.0.0.1", self.port), timeout=0.3):
                return True
        except OSError:
            return False

    def status(self) -> dict:
        dev = self.linked_device()
        return {
            "account": self.name,
            "phone": dev[0].split("@")[0].split(":")[0] if dev else None,
            "display_name": dev[1] if dev else None,
            "linked": dev is not None,
            "bridge_online": self.bridge_online(),
            "mode": self.mode,
            "port": self.port,
        }

    def bridge_args(self) -> List[str]:
        args = [BRIDGE_BIN, "-store", self.store, "-port", str(self.port)]
        if self.mode == "on-demand" and self.idle_minutes > 0:
            args += ["-idle-timeout", f"{self.idle_minutes}m"]
        return args

    def bridge_status(self) -> Optional[dict]:
        """The running bridge's /api/status (also resets its idle timer), or None."""
        try:
            with urllib.request.urlopen(self.api_url + "/status", timeout=1) as r:
                return json.load(r)
        except Exception:
            return None

    def ensure_running(self, timeout: float = 45) -> None:
        """Start this account's bridge if needed and wait until it's connected and caught up."""
        if self.linked_device() is None:
            raise RuntimeError(f"WhatsApp account '{self.name}' is not linked to a phone yet. "
                               f"Run: ./wa-accounts qr {self.name}")
        st = self.bridge_status()
        if st and st.get("offline_sync_done"):
            return
        os.makedirs(self.store_path, exist_ok=True)
        # Lock so concurrent tool calls don't start the same bridge twice
        with open(os.path.join(self.store_path, "bridge.lock"), "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            if not self.bridge_online():
                self._start()
            deadline = time.time() + timeout
            up_since = None
            while time.time() < deadline:
                st = self.bridge_status()
                if st:
                    up_since = up_since or time.time()
                    # Ready once queued offline messages are in (or a few seconds after coming up)
                    if st.get("offline_sync_done") or time.time() - up_since > 8:
                        return
                time.sleep(0.5)
        raise RuntimeError(f"The bridge for WhatsApp account '{self.name}' did not come up "
                           f"within {int(timeout)}s. Check its log: {self.log_file}")

    def _start(self) -> None:
        if self.mode == "always" and sys.platform == "darwin":
            r = subprocess.run(["launchctl", "kickstart", f"gui/{os.getuid()}/{self.service_label}"],
                               capture_output=True)
            if r.returncode == 0:
                return
        if not os.path.exists(BRIDGE_BIN):
            raise RuntimeError(f"Bridge binary not found at {BRIDGE_BIN}. Build it: cd whatsapp-bridge && go build")
        os.makedirs(os.path.dirname(self.log_file), exist_ok=True)
        with open(self.log_file, "a") as log:
            subprocess.Popen(self.bridge_args(), cwd=BRIDGE_DIR, stdin=subprocess.DEVNULL,
                             stdout=log, stderr=log, start_new_session=True)


def _account_from(entry: dict, defaults: Optional[dict] = None) -> Account:
    defaults = defaults or {}
    name = entry["name"]
    return Account(
        name=name,
        store=entry.get("store", f"store-{name}"),
        port=int(entry.get("port", BASE_PORT)),
        service_label=entry.get("service_label", f"{SERVICE_PREFIX}.{name}"),
        log_file=os.path.expanduser(entry.get("log_file", f"~/Library/Logs/whatsapp-bridge-{name}.log")),
        mode=entry.get("mode", defaults.get("mode", "on-demand")),
        idle_minutes=int(entry.get("idle_minutes", defaults.get("idle_minutes", 10))),
    )


# Used when there is no accounts.json: the original single-account setup.
LEGACY_ENTRY = {
    "name": "main",
    "store": "store",
    "port": BASE_PORT,
    "service_label": SERVICE_PREFIX,
    "log_file": "~/Library/Logs/whatsapp-bridge.log",
}


def load_config() -> dict:
    if not os.path.exists(CONFIG_PATH):
        return {"default": "main", "accounts": [dict(LEGACY_ENTRY)]}
    with open(CONFIG_PATH) as f:
        data = json.load(f)
    data.setdefault("accounts", [])
    return data


def save_config(data: dict) -> None:
    tmp = CONFIG_PATH + ".tmp"
    with open(tmp, "w") as f:
        json.dump(data, f, indent=2)
        f.write("\n")
    os.replace(tmp, CONFIG_PATH)


def list_accounts() -> List[Account]:
    data = load_config()
    return [_account_from(e, data) for e in data["accounts"]]


def resolve_account(ref: Optional[str] = None) -> Account:
    """Find an account by name, phone number, or WhatsApp display name.

    With no ref, returns the default account.
    """
    data = load_config()
    accounts = [_account_from(e, data) for e in data["accounts"]]
    if not accounts:
        raise ValueError("No WhatsApp accounts configured. Run: ./wa-accounts add <name>")
    if not ref:
        default = data.get("default")
        return next((a for a in accounts if a.name == default), accounts[0])

    wanted = ref.strip().lower()
    digits = re.sub(r"\D", "", ref)
    for a in accounts:
        if a.name.lower() == wanted:
            return a
    for a in accounts:
        dev = a.linked_device()
        if not dev:
            continue
        phone = dev[0].split("@")[0].split(":")[0]
        if (digits and len(digits) >= 6 and phone.endswith(digits)) or dev[1].lower() == wanted:
            return a
    names = ", ".join(a.name for a in accounts)
    raise ValueError(f"Unknown WhatsApp account '{ref}'. Available: {names} (see list_accounts)")
