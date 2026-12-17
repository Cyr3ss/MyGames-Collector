import os
import sys
import io
import time
import socket
import random
import shutil
import threading
import subprocess
import urllib.request
import webbrowser
import json
import datetime
from pathlib import Path
from typing import Dict, Any, List, Optional

import re
import yaml
import requests
import uvicorn
from fastapi import FastAPI, BackgroundTasks, HTTPException
from fastapi.staticfiles import StaticFiles
from fastapi.responses import JSONResponse, FileResponse
from pydantic import BaseModel
from playwright.sync_api import sync_playwright, BrowserContext, Page

import winreg
import pystray
from PIL import Image, ImageDraw

# =====================================================================
#                      BASE SETUP & PATHS
# =====================================================================

# Resolve base directory (handles running both from source and inside PyInstaller .exe)
if getattr(sys, 'frozen', False):
    BASE_DIR = Path(sys.executable).resolve().parent
    BUNDLE_DIR = Path(sys._MEIPASS)
else:
    BASE_DIR = Path(__file__).resolve().parent
    BUNDLE_DIR = BASE_DIR

CONFIG_PATH = BASE_DIR / "config.yaml"
SESSIONS_DIR = BASE_DIR / "sessions"
LOGS_DIR = BASE_DIR / "logs"
HISTORY_PATH = BASE_DIR / "history.json"
LAST_CHECKS_PATH = BASE_DIR / "last_checks.json"
UI_DIR = BUNDLE_DIR / "ui" if (BUNDLE_DIR / "ui").exists() else BASE_DIR / "ui"

SESSIONS_DIR.mkdir(parents=True, exist_ok=True)
LOGS_DIR.mkdir(parents=True, exist_ok=True)

# Enforce UTF-8 standard output and error on Windows
if sys.platform == "win32":
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    elif hasattr(sys.stdout, "buffer"):
        sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")

    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")
    elif hasattr(sys.stderr, "buffer"):
        sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding="utf-8", errors="replace")


def set_low_process_priority():
    """Set process priority to BELOW_NORMAL_PRIORITY_CLASS on Windows so games/apps (e.g. osu!) have full priority."""
    if sys.platform == "win32":
        try:
            import ctypes
            k32 = ctypes.windll.kernel32
            pid = os.getpid()
            handle = k32.OpenProcess(0x0200 | 0x0400, False, pid)
            if handle:
                k32.SetPriorityClass(handle, 0x4000)  # BELOW_NORMAL_PRIORITY_CLASS
                k32.CloseHandle(handle)
        except Exception:
            pass

set_low_process_priority()


# =====================================================================
#                      WINDOWS AUTOSTART REGISTRY
# =====================================================================

AUTOSTART_REG_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
AUTOSTART_APP_NAME = "WR_Rewards_Toolkit"

def get_windows_autostart() -> bool:
    """Checks whether the application is set to start with Windows in HKCU\\...\\Run."""
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, AUTOSTART_REG_KEY, 0, winreg.KEY_READ) as key:
            val, _ = winreg.QueryValueEx(key, AUTOSTART_APP_NAME)
            return bool(val)
    except OSError:
        return False

def set_windows_autostart(enable: bool) -> bool:
    """Enables or disables Windows autostart without requiring administrator rights."""
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, AUTOSTART_REG_KEY, 0, winreg.KEY_SET_VALUE) as key:
            if enable:
                if getattr(sys, 'frozen', False):
                    # Running as compiled standalone AutoCollect.exe
                    exe_path = Path(sys.executable).resolve()
                    cmd_str = f'"{exe_path}" --minimized'
                else:
                    # Running from source / Python / VBS
                    base_dir = Path(__file__).resolve().parent
                    dist_exe = base_dir / "dist" / "AutoCollect" / "AutoCollect.exe"
                    vbs_path = base_dir / "WR_Toolkit.vbs"
                    if dist_exe.exists():
                        cmd_str = f'"{dist_exe.resolve()}" --minimized'
                    elif vbs_path.exists():
                        cmd_str = f'wscript.exe "{vbs_path.resolve()}"'
                    else:
                        venv_pythonw = base_dir / ".venv" / "Scripts" / "pythonw.exe"
                        pythonw_exe = str(venv_pythonw) if venv_pythonw.exists() else sys.executable.replace("python.exe", "pythonw.exe")
                        cmd_str = f'"{pythonw_exe}" "{base_dir / "app.py"}" --minimized'

                winreg.SetValueEx(key, AUTOSTART_APP_NAME, 0, winreg.REG_SZ, cmd_str)
                add_log("INFO", f"Windows autostart registered: {cmd_str}")
            else:
                try:
                    winreg.DeleteValue(key, AUTOSTART_APP_NAME)
                    add_log("INFO", "Windows autostart entry removed.")
                except FileNotFoundError:
                    pass
            return True
    except Exception as e:
        add_log("ERROR", f"Failed to set Windows autostart: {e}")
        return False


# =====================================================================
#                      LOGGING & IN-MEMORY CONSOLE
# =====================================================================

LOG_BUFFER: List[Dict[str, Any]] = []
LOG_BASE_INDEX: int = 0
LOG_LOCK = threading.Lock()
FILE_LOCK = threading.RLock()
COLLECTION_LOCK = threading.Lock()

def add_log(level: str, message: str):
    """Print log to stdout and append to in-memory buffer for GUI."""
    global LOG_BASE_INDEX
    t_str = time.strftime("%H:%M:%S")
    lvl = level.upper()
    print(f"[{t_str}] {lvl:<7} | {message}")
    with LOG_LOCK:
        LOG_BUFFER.append({"time": t_str, "level": lvl, "message": message})
        if len(LOG_BUFFER) > 500:
            LOG_BUFFER.pop(0)
            LOG_BASE_INDEX += 1


# =====================================================================
#                      CONFIGURATION
# =====================================================================

DEFAULT_CONFIG = {
    "app": {
        "headless": True,
        "daemon_enabled": False,
        "action_delay_ms": 1500,
        "screenshot_on_error": True,
        "check_interval_hours": 12,
        "minimize_to_tray": True,
        "start_minimized": False
    },
    "notifications": {
        "telegram": {"enabled": False, "bot_token": "", "chat_id": ""},
        "discord": {"enabled": False, "webhook_url": ""}
    },
    "games": {
        "war_robots": {
            "enabled": True,
            "player_id": "",
            "platform": "crossplay",
            "market_url": "https://shop.warrobots.com/"
        }
    }
}

def _atomic_write_text(path: Path, content: str):
    """Atomically writes text to disk using a temp file + os.replace to prevent corruption."""
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    with open(tmp_path, "w", encoding="utf-8") as f:
        f.write(content)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp_path, path)

def load_config() -> Dict[str, Any]:
    with FILE_LOCK:
        if not CONFIG_PATH.exists():
            cfg_copy = json.loads(json.dumps(DEFAULT_CONFIG))
            _atomic_write_text(CONFIG_PATH, yaml.dump(cfg_copy, allow_unicode=True, default_flow_style=False, sort_keys=False))
            return cfg_copy

        try:
            with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                cfg = yaml.safe_load(f) or {}
        except Exception as e:
            add_log("WARNING", f"Could not parse config.yaml ({e}), using defaults.")
            cfg = {}

        # Guard against missing configuration sections without mutating DEFAULT_CONFIG
        for k, v in DEFAULT_CONFIG.items():
            if k not in cfg or not isinstance(cfg[k], type(v)):
                cfg[k] = json.loads(json.dumps(v))
            elif isinstance(v, dict):
                for sub_k, sub_v in v.items():
                    if sub_k not in cfg[k]:
                        cfg[k][sub_k] = json.loads(json.dumps(sub_v))
        return cfg

def save_config(cfg: Dict[str, Any]):
    with FILE_LOCK:
        _atomic_write_text(CONFIG_PATH, yaml.dump(cfg, allow_unicode=True, default_flow_style=False, sort_keys=False))


# =====================================================================
#                      HISTORY PERSISTENCE & AUDIT LOGS
# =====================================================================

def load_history() -> List[Dict[str, Any]]:
    with FILE_LOCK:
        if not HISTORY_PATH.exists():
            return []
        try:
            with open(HISTORY_PATH, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return []

def save_history_entry(entry: Dict[str, Any]):
    with FILE_LOCK:
        history = load_history()
        history.insert(0, entry)
        history = history[:100]  # Keep the last 100 entries
        try:
            _atomic_write_text(HISTORY_PATH, json.dumps(history, ensure_ascii=False, indent=2))
        except Exception as e:
            add_log("DEBUG", f"Could not save history: {e}")

def load_last_checks() -> Dict[str, Any]:
    with FILE_LOCK:
        if not LAST_CHECKS_PATH.exists():
            return {}
        try:
            with open(LAST_CHECKS_PATH, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {}

def parse_cooldown_text(text: str) -> Optional[int]:
    """Parses live countdown strings like '21h 47m', '45m', '0M 0S', '1d 2h' into seconds.
    For minute-truncated strings (no seconds shown), rounds up by +60s to avoid waking up early.
    """
    if not text:
        return None
    text = text.lower().strip()
    d_match = re.search(r'(\d+)\s*d', text)
    h_match = re.search(r'(\d+)\s*h', text)
    m_match = re.search(r'(\d+)\s*m', text)
    s_match = re.search(r'(\d+)\s*s', text)

    if not (d_match or h_match or m_match or s_match):
        return None

    days = int(d_match.group(1)) if d_match else 0
    hours = int(h_match.group(1)) if h_match else 0
    mins = int(m_match.group(1)) if m_match else 0
    secs = int(s_match.group(1)) if s_match else 0

    total = days * 86400 + hours * 3600 + mins * 60 + secs
    if total == 0:
        return 0
    if s_match is None:
        total += 60
    return total

def compute_next_wr_reset_unix(now_unix: Optional[int] = None) -> int:
    """Computes the next official War Robots Web Shop daily reset timestamp (21:00:00 UTC)."""
    base_ts = int(now_unix if now_unix is not None else time.time())
    now_utc = datetime.datetime.fromtimestamp(base_ts, tz=datetime.timezone.utc)
    reset_dt = now_utc.replace(hour=21, minute=0, second=0, microsecond=0)
    if reset_dt.timestamp() <= base_ts + 60:
        reset_dt += datetime.timedelta(days=1)
    return int(reset_dt.timestamp())

def save_last_check(game: str, status_type: str, message: str, items: list = None, exact_seconds_left: int = None, timer_str: str = None):
    with FILE_LOCK:
        checks = load_last_checks()
        existing = checks.get(game, {})
        now_unix = int(time.time())

        # If an active, unexpired cooldown already exists, don't overwrite it with an error
        if status_type == "error":
            existing_reset = existing.get("next_reset_unix")
            if not existing_reset and existing.get("status_type") in ("collected", "already_claimed") and existing.get("exact_seconds_left"):
                existing_reset = existing.get("unix_timestamp", 0) + existing.get("exact_seconds_left", 0)
            if existing_reset and existing_reset > now_unix:
                add_log("DEBUG", f"Preserving active cooldown for {game} instead of overwriting with error.")
                return

            checks[game] = {
                "status_type": status_type,
                "timestamp": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "unix_timestamp": now_unix,
                "message": message,
                "items": items or [],
                "exact_seconds_left": None,
                "next_reset_unix": None,
                "timer_str": None
            }
        else:
            if exact_seconds_left is not None and exact_seconds_left > 0:
                final_exact_sec = int(exact_seconds_left)
                next_reset_unix = now_unix + final_exact_sec
            elif exact_seconds_left == 0:
                # Website showed 0M 0S right on the reset boundary -> short 30s retry
                final_exact_sec = 30
                next_reset_unix = now_unix + 30
            else:
                if status_type in ("collected", "already_claimed"):
                    next_reset_unix = compute_next_wr_reset_unix(now_unix)
                    final_exact_sec = max(60, next_reset_unix - now_unix)
                else:
                    final_exact_sec = None
                    next_reset_unix = None

            checks[game] = {
                "status_type": status_type,
                "timestamp": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "unix_timestamp": now_unix,
                "message": message,
                "items": items or [],
                "exact_seconds_left": final_exact_sec,
                "next_reset_unix": next_reset_unix,
                "timer_str": timer_str
            }

        try:
            _atomic_write_text(LAST_CHECKS_PATH, json.dumps(checks, ensure_ascii=False, indent=2))
        except Exception as e:
            add_log("DEBUG", f"Could not save last checks: {e}")

CLAIMS_LOG_PATH = LOGS_DIR / "claims.log"
CLAIMS_JSONL_PATH = LOGS_DIR / "claims.jsonl"

def log_claim_event(game: str, pilot_id: str, status_type: str, item_name: str, message: str, trigger_source: str = "manual"):
    """Appends claim events with timestamps to logs/claims.log and claims.jsonl for reset timing analysis."""
    now = datetime.datetime.now()
    now_str = now.strftime("%Y-%m-%d %H:%M:%S")
    unix_ts = int(time.time())

    line = f"[{now_str} | unix:{unix_ts}] [{status_type.upper()}] [{game}] Pilot: {pilot_id} | Item: {item_name} | Trigger: {trigger_source} | Message: {message}\n"
    try:
        with open(CLAIMS_LOG_PATH, "a", encoding="utf-8") as f:
            f.write(line)
    except Exception as e:
        add_log("DEBUG", f"Could not write to claims.log: {e}")

    try:
        entry = {
            "timestamp": now_str,
            "unix_timestamp": unix_ts,
            "game": game,
            "pilot_id": pilot_id,
            "status_type": status_type,
            "item_name": item_name,
            "trigger_source": trigger_source,
            "message": message
        }
        with open(CLAIMS_JSONL_PATH, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except Exception as e:
        add_log("DEBUG", f"Could not write to claims.jsonl: {e}")


# =====================================================================
#                      DYNAMIC BROWSER FINDER
# =====================================================================

def find_browser_for_app_window() -> Optional[str]:
    """Dynamic 4-level Chromium-based browser discovery without hardcoded paths."""
    # 1. Windows Registry (Chrome, Edge, Brave)
    if sys.platform == "win32":
        try:
            for exe_name in ["chrome.exe", "msedge.exe", "brave.exe"]:
                for root in [winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE]:
                    key_path = rf"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\{exe_name}"
                    try:
                        with winreg.OpenKey(root, key_path) as k:
                            val, _ = winreg.QueryValueEx(k, "")
                            if val and os.path.exists(val):
                                return str(Path(val).resolve())
                    except Exception:
                        pass
        except Exception:
            pass

    # 2. System PATH
    for cmd in ["chrome", "msedge", "brave", "chromium"]:
        p = shutil.which(cmd)
        if p and os.path.exists(p):
            return str(Path(p).resolve())

    # 3. Playwright Chromium executable
    try:
        with sync_playwright() as p:
            exe = p.chromium.executable_path
            if exe and os.path.exists(exe):
                return str(Path(exe).resolve())
    except Exception:
        pass

    # 4. File system globbing fallback
    base_dirs = [
        os.environ.get("LOCALAPPDATA", ""),
        os.environ.get("PROGRAMFILES", "C:\\Program Files"),
        os.environ.get("PROGRAMFILES(X86)", "C:\\Program Files (x86)")
    ]
    for b in base_dirs:
        if b and os.path.exists(b):
            for match in Path(b).glob("**/chrome.exe"):
                if match.is_file():
                    return str(match.resolve())
            for match in Path(b).glob("**/msedge.exe"):
                if match.is_file():
                    return str(match.resolve())

    return None


# =====================================================================
#                      BROWSER MANAGER (STEALTH & SESSION)
# =====================================================================

class BrowserManager:
    def __init__(self, headless: bool = True, session_name: str = "mygames_main"):
        self.headless = headless
        self.session_name = session_name
        self.state_file = SESSIONS_DIR / f"{session_name}_state.json"
        self._playwright = None
        self.browser = None
        self.context: Optional[BrowserContext] = None

    def __enter__(self):
        try:
            self.start()
            return self
        except Exception:
            self.close()
            raise

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.close()

    def start(self) -> BrowserContext:
        self._playwright = sync_playwright().start()

        args = [
            "--disable-blink-features=AutomationControlled",
            "--no-default-browser-check",
            "--disable-infobars",
            "--disable-background-timer-throttling",
            "--disable-backgrounding-occluded-windows",
            "--disable-renderer-backgrounding",
            "--window-size=1366,768"
        ]

        browser_exe = find_browser_for_app_window()
        launch_kwargs = {
            "headless": self.headless,
            "args": args
        }
        if browser_exe and os.path.exists(browser_exe):
            launch_kwargs["executable_path"] = browser_exe

        try:
            self.browser = self._playwright.chromium.launch(**launch_kwargs)
        except Exception as e:
            # Fallback to Playwright's bundled Chromium if custom browser executable fails
            if "executable_path" in launch_kwargs:
                del launch_kwargs["executable_path"]
                self.browser = self._playwright.chromium.launch(**launch_kwargs)
            else:
                raise e

        context_kwargs = {
            "viewport": {"width": 1366, "height": 768},
            "locale": "ru-RU",
            "timezone_id": "Europe/Moscow",
            "user_agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
        }
        if self.state_file.exists():
            try:
                context_kwargs["storage_state"] = str(self.state_file)
            except Exception:
                pass

        self.context = self.browser.new_context(**context_kwargs)
        self.context.add_init_script("Object.defineProperty(navigator, 'webdriver', {get: () => undefined});")
        return self.context

    def new_page(self) -> Page:
        if not self.context:
            raise RuntimeError("Browser is not running.")
        return self.context.pages[0] if self.context.pages else self.context.new_page()

    def close(self):
        # Save storage state (cookies, tokens) cleanly without ProcessSingleton lock files
        if self.context:
            try:
                self.context.storage_state(path=str(self.state_file))
            except Exception:
                pass
            try:
                self.context.close()
            except Exception:
                pass
            finally:
                self.context = None

        if self.browser:
            try:
                self.browser.close()
            except Exception:
                pass
            finally:
                self.browser = None

        if self._playwright:
            try:
                self._playwright.stop()
            except Exception:
                pass
            finally:
                self._playwright = None


# =====================================================================
#                      NOTIFIER (TELEGRAM / DISCORD)
# =====================================================================

class Notifier:
    def __init__(self, config: Dict[str, Any]):
        self.cfg = config.get("notifications", {})

    def send(self, message: str):
        tg = self.cfg.get("telegram", {})
        if tg.get("enabled") and tg.get("bot_token") and tg.get("chat_id"):
            self._send_telegram(tg["bot_token"], tg["chat_id"], message)

        dc = self.cfg.get("discord", {})
        if dc.get("enabled") and dc.get("webhook_url"):
            self._send_discord(dc["webhook_url"], message)

    def _send_telegram(self, token: str, chat_id: str, text: str):
        url = f"https://api.telegram.org/bot{token}/sendMessage"
        payload = {"chat_id": chat_id, "text": text, "parse_mode": "HTML"}
        try:
            requests.post(url, json=payload, timeout=8)
        except Exception as e:
            add_log("DEBUG", f"Telegram error: {e}")

    def _send_discord(self, webhook_url: str, text: str):
        clean_text = text.replace("<b>", "**").replace("</b>", "**").replace("<i>", "*").replace("</i>", "*")
        payload = {"content": clean_text}
        try:
            requests.post(webhook_url, json=payload, timeout=8)
        except Exception as e:
            add_log("DEBUG", f"Discord error: {e}")


# =====================================================================
#                      WAR ROBOTS COLLECTOR
# =====================================================================

class WarRobotsCollector:
    def __init__(self, game_cfg: Dict[str, Any], app_cfg: Dict[str, Any]):
        self.name = "War Robots"
        self.player_id = game_cfg.get("player_id", "").strip()
        self.platform = game_cfg.get("platform", "crossplay").lower()
        self.delay = app_cfg.get("action_delay_ms", 1500) / 1000.0
        self.screenshot_on_error = app_cfg.get("screenshot_on_error", True)
        self.shop_url = game_cfg.get("market_url", "https://shop.warrobots.com/")
        if not self.shop_url or not self.shop_url.startswith("http"):
            self.shop_url = "https://shop.warrobots.com/"

    def _save_error_screenshot(self, page: Page, tag: str = "error"):
        """Saves a debug screenshot on error and prunes old screenshots beyond 20 files."""
        if not self.screenshot_on_error:
            return
        try:
            shots_dir = LOGS_DIR / "screenshots"
            shots_dir.mkdir(parents=True, exist_ok=True)
            shot_path = shots_dir / f"{tag}_{datetime.datetime.now().strftime('%Y%m%d_%H%M%S')}.png"
            page.screenshot(path=str(shot_path))
            add_log("DEBUG", f"[{self.name}] Error screenshot saved: {shot_path}")
            pngs = sorted(shots_dir.glob("*.png"), key=lambda p: p.stat().st_mtime)
            for old in pngs[:-20]:
                try:
                    old.unlink(missing_ok=True)
                except Exception:
                    pass
        except Exception:
            pass

    def _wait_for_shop_ready(self, page: Page, timeout_ms: int = 15000):
        """Waits for War Robots Web Shop SPA elements to mount instead of a blind sleep."""
        try:
            page.wait_for_selector(
                '.shop-free-daily-gift__cta, .shop-account-chip, .shop-account-chip__no-account',
                timeout=timeout_ms
            )
        except Exception:
            pass
        time.sleep(1.5)

    def _dismiss_overlays(self, page: Page):
        try:
            accept_btn = page.query_selector('.cmpboxbtnyes, button:has-text("Accept all"), button:has-text("Принять все")')
            if accept_btn and accept_btn.is_visible():
                accept_btn.click()
                time.sleep(0.8)
        except Exception:
            pass

        try:
            page.evaluate("""() => {
                document.querySelector('#cmpbox')?.remove();
                document.querySelector('.cmpstyleroot')?.remove();
                document.querySelector('.styles_vpnDisclaimer__s6IdF')?.remove();
                document.querySelectorAll('.cookie-banner, [class*="cookie"]').forEach(e => e.remove());
            }""")
        except Exception:
            pass

    def _ensure_logged_in(self, page: Page):
        """Ensures the player ID is set in the official shop."""
        self._dismiss_overlays(page)

        account_chip = page.query_selector('.shop-account-chip, .shop-account-chip__trigger')
        chip_text = (account_chip.inner_text() or "").strip() if account_chip else ""

        if not account_chip or "ENTER YOUR GAME ID" in chip_text.upper():
            id_btn = page.query_selector('.shop-account-chip__no-account, button:has-text("ENTER YOUR GAME ID"), [class*="no-account"]')
            if id_btn and id_btn.is_visible():
                add_log("INFO", f"[{self.name}] Entering Game ID: {self.player_id}...")
                id_btn.click()
                time.sleep(1.5)

                inp = page.query_selector('input[placeholder*="account ID"], input[placeholder*="game account"], input[placeholder*="ID"]')
                if inp and inp.is_visible():
                    inp.fill(self.player_id)
                    time.sleep(0.5)
                    cont = page.query_selector('button:has-text("CONTINUE"), button:has-text("Continue"), button:has-text("Продолжить")')
                    if cont and cont.is_visible():
                        cont.click()
                        linked = False
                        for _ in range(16):
                            time.sleep(0.5)
                            chip = page.query_selector('.shop-account-chip, .shop-account-chip__trigger')
                            c_txt = (chip.inner_text() or "").strip().upper() if chip else ""
                            if chip and c_txt and "ENTER YOUR GAME ID" not in c_txt:
                                linked = True
                                break
                        if linked:
                            add_log("SUCCESS", f"[{self.name}] Player account linked successfully!")
                        else:
                            add_log("WARNING", f"[{self.name}] Could not confirm Player ID link within timeout.")

    def _read_countdown_timer(self, page: Page) -> tuple[str, Optional[int]]:
        """Reads the live countdown timer from the War Robots Web Shop DOM."""
        for sel in ['.shop-free-daily-gift__next-timer', '.shop-countdown-badge__label', '.shop-countdown-badge']:
            try:
                el = page.query_selector(sel)
                if el:
                    txt = (el.inner_text() or "").strip()
                    parsed = parse_cooldown_text(txt)
                    if parsed is not None:
                        return txt, parsed
            except Exception:
                pass

        try:
            cta = page.query_selector('.shop-free-daily-gift__cta')
            if cta:
                txt = (cta.inner_text() or "").strip()
                m = re.search(r'(\d+\s*[dhms](?:\s*\d+\s*[dhms])*)', txt, re.I)
                if m:
                    timer_txt = m.group(1).strip()
                    parsed = parse_cooldown_text(timer_txt)
                    if parsed is not None:
                        return timer_txt, parsed
        except Exception:
            pass

        return "", None

    def _is_claim_btn_disabled(self, claim_btn, timer_text: str) -> bool:
        """Checks whether the daily gift claim button is disabled / on cooldown."""
        if not claim_btn:
            return False
        btn_text = (claim_btn.inner_text() or "").lower()
        return (
            not claim_btn.is_enabled()
            or claim_btn.get_attribute("disabled") is not None
            or "disabled" in (claim_btn.get_attribute("class") or "").lower()
            or claim_btn.get_attribute("aria-disabled") == "true"
            or (timer_text != "" and "next reward" in btn_text)
        )

    def _read_post_claim_timer(self, page: Page) -> tuple[str, Optional[int]]:
        """Dismisses any open modal and reads the fresh post-claim cooldown timer from the shop."""
        try:
            close_btn = page.query_selector('.ui-close-button, button:has-text("DONE"), button:has-text("CLOSE"), button:has-text("OK"), button:has-text("Готово")')
            if close_btn and close_btn.is_visible():
                close_btn.click()
            else:
                page.keyboard.press("Escape")
        except Exception:
            pass

        time.sleep(1.5)
        timer_text, exact_sec = self._read_countdown_timer(page)
        if exact_sec is None:
            try:
                page.goto(self.shop_url, wait_until="domcontentloaded", timeout=30000)
                self._wait_for_shop_ready(page)
                self._ensure_logged_in(page)
                timer_text, exact_sec = self._read_countdown_timer(page)
            except Exception:
                pass
        return timer_text, exact_sec

    def collect(self, page: Page) -> Dict[str, Any]:
        result = {"game": self.name, "success": False, "items_collected": [], "message": ""}
        if not self.player_id:
            msg = "Pilot ID not specified! Please enter your ID in War Robots card."
            add_log("WARNING", f"[{self.name}] {msg}")
            result["message"] = msg
            return result

        add_log("INFO", f"[{self.name}] Navigating to War Robots Web Shop: {self.shop_url}")
        try:
            page.goto(self.shop_url, wait_until="domcontentloaded", timeout=45000)
            self._wait_for_shop_ready(page)
            self._ensure_logged_in(page)

            # Check Free Daily Gift section
            claim_btn = page.query_selector('.shop-free-daily-gift__cta, button:has-text("CLAIM")')

            if not claim_btn:
                free_btns = page.query_selector_all('button:has-text("CLAIM"), button:has-text("Free"), button:has-text("Бесплатно")')
                if free_btns:
                    claim_btn = free_btns[0]

            if not claim_btn or not claim_btn.is_visible():
                shop_loaded = bool(page.query_selector('.shop-account-chip, .shop-account-chip__no-account')) or ("war robots" in (page.title() or "").lower())
                if not shop_loaded:
                    self._save_error_screenshot(page, "shop_not_loaded")
                    result["success"] = False
                    result["status_type"] = "error"
                    result["message"] = "Shop page did not finish loading daily gift section. Will retry."
                    add_log("WARNING", f"[{self.name}] {result['message']}")
                    return result
                result["success"] = True
                result["status_type"] = "no_rewards"
                result["message"] = "No free daily gift available at this time."
                add_log("INFO", f"[{self.name}] {result['message']}")
                return result

            # Determine item name from gift section
            item_name = "Common Data Pad (Silver)"
            try:
                title_el = page.query_selector('.shop-free-daily-gift__item-title, .shop-free-daily-gift strong, [class*="daily-gift"] h3, [class*="daily-gift"] [class*="title"]')
                if title_el and title_el.inner_text().strip():
                    item_name = title_el.inner_text().strip()
            except Exception:
                pass

            # Check official website live countdown timer
            timer_text, exact_sec = self._read_countdown_timer(page)
            is_disabled = self._is_claim_btn_disabled(claim_btn, timer_text)

            # Handle 0M 0S boundary cleanly: wait 5s and refresh once
            if is_disabled and exact_sec == 0:
                add_log("INFO", f"[{self.name}] Timer at 0M 0S, waiting 5s and refreshing...")
                time.sleep(5.0)
                page.goto(self.shop_url, wait_until="domcontentloaded", timeout=30000)
                self._wait_for_shop_ready(page)
                self._ensure_logged_in(page)
                claim_btn = page.query_selector('.shop-free-daily-gift__cta, button:has-text("CLAIM")')
                timer_text, exact_sec = self._read_countdown_timer(page)
                is_disabled = self._is_claim_btn_disabled(claim_btn, timer_text)
                if is_disabled:
                    result["success"] = True
                    result["status_type"] = "already_claimed"
                    result["exact_seconds_left"] = exact_sec if (exact_sec and exact_sec > 0) else 30
                    result["timer_str"] = timer_text
                    result["message"] = f"Daily free gift has already been claimed for today (Next in {timer_text or '30s'})."
                    add_log("INFO", f"[{self.name}] {result['message']}")
                    return result

            if is_disabled:
                result["success"] = True
                result["status_type"] = "already_claimed"
                result["exact_seconds_left"] = exact_sec
                result["timer_str"] = timer_text
                result["message"] = f"Daily free gift has already been claimed for today (Next in {timer_text or 'next reset'})."
                add_log("INFO", f"[{self.name}] {result['message']}")
                return result

            add_log("INFO", f"[{self.name}] Found Free Daily Gift: '{item_name}'. Claiming...")
            try:
                claim_btn.scroll_into_view_if_needed()
                time.sleep(0.5)
                claim_btn.click(timeout=5000)
                time.sleep(2.0)
            except Exception as click_err:
                cur_timer, cur_sec = self._read_countdown_timer(page)
                if self._is_claim_btn_disabled(claim_btn, cur_timer) or (cur_sec is not None and cur_sec > 0):
                    result["success"] = True
                    result["status_type"] = "already_claimed"
                    result["exact_seconds_left"] = cur_sec
                    result["timer_str"] = cur_timer
                    result["message"] = f"Daily free gift has already been claimed for today (Next in {cur_timer or 'next reset'})."
                    add_log("INFO", f"[{self.name}] {result['message']}")
                    return result
                raise click_err

            # Modal confirmation step
            modal_btn = page.query_selector('.product-info-step__buy, [role="dialog"] button:has-text("CLAIM"), button:has-text("CLAIM").ui-button-primary--large')
            if modal_btn and modal_btn.is_visible():
                if not modal_btn.is_enabled() or modal_btn.get_attribute("disabled") is not None:
                    cur_timer, cur_sec = self._read_post_claim_timer(page)
                    if cur_sec is not None or self._is_claim_btn_disabled(page.query_selector('.shop-free-daily-gift__cta'), cur_timer):
                        result["success"] = True
                        result["status_type"] = "already_claimed"
                        result["exact_seconds_left"] = cur_sec
                        result["timer_str"] = cur_timer
                        result["message"] = f"Daily free gift has already been claimed for today (Next in {cur_timer or 'next reset'})."
                        add_log("INFO", f"[{self.name}] {result['message']}")
                        return result
                    self._save_error_screenshot(page, "modal_disabled")
                    result["success"] = False
                    result["status_type"] = "error"
                    result["message"] = "Confirmation button disabled unexpectedly while gift appears available."
                    add_log("WARNING", f"[{self.name}] {result['message']}")
                    return result
                try:
                    modal_btn.click(timeout=5000)
                    # Poll for confirmation response up to 8s
                    text_after = ""
                    for _ in range(16):
                        time.sleep(0.5)
                        text_after = page.inner_text('body').lower()
                        if (
                            "thank you for your purchase" in text_after
                            or "has been sent to your in-game account" in text_after
                            or "успешно" in text_after
                            or "purchase limit exceeded" in text_after
                            or "limit exceeded" in text_after
                        ):
                            break
                except Exception as modal_err:
                    cur_timer, cur_sec = self._read_post_claim_timer(page)
                    if cur_sec is not None and cur_sec > 0:
                        result["success"] = True
                        result["status_type"] = "already_claimed"
                        result["exact_seconds_left"] = cur_sec
                        result["timer_str"] = cur_timer
                        result["message"] = f"Daily free gift has already been claimed for today (Next in {cur_timer})."
                        add_log("INFO", f"[{self.name}] {result['message']}")
                        return result
                    raise modal_err
            else:
                text_after = page.inner_text('body').lower()

            # Check purchase modal response
            if "thank you for your purchase" in text_after or "has been sent to your in-game account" in text_after or "успешно" in text_after:
                result["success"] = True
                result["status_type"] = "collected"
                result["items_collected"].append(item_name)
                result["message"] = f"Successfully claimed: {item_name}!"
                add_log("SUCCESS", f"[{self.name}] {result['message']}")
                post_timer_text, post_exact_sec = self._read_post_claim_timer(page)
                result["exact_seconds_left"] = post_exact_sec
                result["timer_str"] = post_timer_text or None
                if post_timer_text:
                    add_log("INFO", f"[{self.name}] Next reward timer from shop: {post_timer_text}")
            elif "purchase limit exceeded" in text_after or "limit exceeded" in text_after or "something went wrong" in text_after:
                post_timer_text, post_exact_sec = self._read_post_claim_timer(page)
                result["success"] = True
                result["status_type"] = "already_claimed"
                result["exact_seconds_left"] = post_exact_sec
                result["timer_str"] = post_timer_text or None
                result["message"] = f"Daily free gift has already been claimed for today (Next in {post_timer_text or 'next reset'})."
                add_log("INFO", f"[{self.name}] {result['message']}")
            else:
                # Verify actual store state after reloading instead of blindly assuming already_claimed
                try:
                    close_btn = page.query_selector('.ui-close-button, button:has-text("DONE"), button:has-text("CLOSE")')
                    if close_btn and close_btn.is_visible():
                        close_btn.click()
                except Exception:
                    pass
                page.goto(self.shop_url, wait_until="domcontentloaded", timeout=30000)
                self._wait_for_shop_ready(page)
                self._ensure_logged_in(page)
                recheck_btn = page.query_selector('.shop-free-daily-gift__cta, button:has-text("CLAIM")')
                post_timer_text, post_exact_sec = self._read_countdown_timer(page)
                if self._is_claim_btn_disabled(recheck_btn, post_timer_text) or (post_exact_sec is not None and post_exact_sec > 0):
                    result["success"] = True
                    result["status_type"] = "already_claimed"
                    result["exact_seconds_left"] = post_exact_sec
                    result["timer_str"] = post_timer_text
                    result["message"] = f"Daily free gift has already been claimed for today (Next in {post_timer_text or 'next reset'})."
                    add_log("INFO", f"[{self.name}] {result['message']}")
                else:
                    self._save_error_screenshot(page, "unconfirmed_claim")
                    result["success"] = False
                    result["status_type"] = "error"
                    result["message"] = "Claim confirmation not received and gift is still available. Will retry."
                    add_log("WARNING", f"[{self.name}] {result['message']}")

        except Exception as e:
            self._save_error_screenshot(page, "exception")
            result["success"] = False
            result["status_type"] = "error"
            result["message"] = f"Collection error: {e}"
            add_log("ERROR", f"[{self.name}] {result['message']}")

        return result


# =====================================================================
#                      FASTAPI WEB SERVER
# =====================================================================

app = FastAPI(title="WR Rewards Toolkit")

STATE = {
    "is_running": False,
    "current_action": "idle",
    "stop_login": False,
    "last_result": None,
    "last_run_summary_ru": None,
    "last_run_summary_en": None,
    "last_run_status": None
}

def init_last_run_state():
    checks = load_last_checks()
    today_str = datetime.datetime.now().strftime("%Y-%m-%d")

    # Check if War Robots was collected today in history
    claimed_in_history = False
    latest_history_ts = ""
    for h in load_history():
        if h.get("game") == "War Robots" and h.get("status") == "success":
            ts = h.get("timestamp") or ""
            if not latest_history_ts:
                latest_history_ts = ts
            if ts.startswith(today_str):
                claimed_in_history = True
                break

    if checks:
        latest_ts = ""
        latest_check = None
        for c in checks.values():
            ts = c.get("timestamp", "")
            if ts > latest_ts:
                latest_ts = ts
                latest_check = c
        if latest_ts and latest_check:
            try:
                t_obj = datetime.datetime.strptime(latest_ts, "%Y-%m-%d %H:%M:%S")
                time_str = t_obj.strftime("%H:%M")
                st = latest_check.get("status_type", "")
                if st == "error" and not claimed_in_history:
                    STATE["last_run_summary_ru"] = f"ПОСЛЕДНИЙ СБОР: {time_str} (ОШИБКА ⚠️)"
                    STATE["last_run_summary_en"] = f"LAST RUN: {time_str} (ERROR ⚠️)"
                    STATE["last_run_status"] = "error"
                elif st == "collected" or claimed_in_history:
                    STATE["last_run_summary_ru"] = f"ПОСЛЕДНИЙ СБОР: {time_str} (СОБРАНО ✓)"
                    STATE["last_run_summary_en"] = f"LAST RUN: {time_str} (COLLECTED ✓)"
                    STATE["last_run_status"] = "success"
                elif st == "no_rewards":
                    STATE["last_run_summary_ru"] = f"ПОСЛЕДНИЙ СБОР: {time_str} (НЕТ НАГРАД В МАГАЗИНЕ)"
                    STATE["last_run_summary_en"] = f"LAST RUN: {time_str} (NO REWARDS IN STORE)"
                    STATE["last_run_status"] = "idle"
                else:
                    STATE["last_run_summary_ru"] = f"ПОСЛЕДНИЙ СБОР: {time_str} (НАГРАДЫ УЖЕ ЗАБРАНЫ ✓)"
                    STATE["last_run_summary_en"] = f"LAST RUN: {time_str} (ALL REWARDS CLAIMED ✓)"
                    STATE["last_run_status"] = "success"
                return
            except Exception:
                pass

    # Fallback: populate summary from latest history entry when last_checks.json is missing
    if latest_history_ts:
        try:
            fmt = "%Y-%m-%d %H:%M:%S" if len(latest_history_ts) > 16 else "%Y-%m-%d %H:%M"
            t_obj = datetime.datetime.strptime(latest_history_ts, fmt)
            time_str = t_obj.strftime("%H:%M")
            STATE["last_run_summary_ru"] = f"ПОСЛЕДНИЙ СБОР: {time_str} (СОБРАНО ✓)"
            STATE["last_run_summary_en"] = f"LAST RUN: {time_str} (COLLECTED ✓)"
            STATE["last_run_status"] = "success"
        except Exception:
            pass

init_last_run_state()

class ConfigModel(BaseModel):
    app: Dict[str, Any]
    notifications: Dict[str, Any]
    games: Dict[str, Any]

@app.get("/api/config")
def api_get_config():
    return load_config()

@app.post("/api/config")
def api_save_config(new_config: ConfigModel):
    try:
        save_config(new_config.model_dump())
        add_log("INFO", "Configuration saved.")
        return {"status": "ok", "message": "Settings saved!"}
    except Exception as e:
        return JSONResponse(status_code=500, content={"message": f"Save error: {e}"})

@app.get("/api/system/settings")
def api_get_system_settings():
    cfg = load_config()
    app_cfg = cfg.get("app", {})
    return {
        "autostart_windows": get_windows_autostart(),
        "minimize_to_tray": app_cfg.get("minimize_to_tray", True),
        "start_minimized": app_cfg.get("start_minimized", False)
    }

class SystemSettingsModel(BaseModel):
    autostart_windows: Optional[bool] = None
    minimize_to_tray: Optional[bool] = None
    start_minimized: Optional[bool] = None

@app.post("/api/system/settings")
def api_save_system_settings(settings: SystemSettingsModel):
    cfg = load_config()
    if settings.autostart_windows is not None:
        set_windows_autostart(settings.autostart_windows)
    if settings.minimize_to_tray is not None:
        cfg["app"]["minimize_to_tray"] = settings.minimize_to_tray
    if settings.start_minimized is not None:
        cfg["app"]["start_minimized"] = settings.start_minimized
    save_config(cfg)
    return {"status": "ok", "message": "System settings saved successfully!"}

@app.get("/api/status")
def api_get_status():
    cfg = load_config()
    daemon_enabled = cfg.get("app", {}).get("daemon_enabled", False)
    
    # Calculate next collection time based on actual reward cooldown
    cooldowns = api_get_cooldowns()
    wr_cd = cooldowns.get("war_robots", {})
    wr_sec_left = wr_cd.get("seconds_left", 0)

    now = time.time()
    last_run = STATE.get("last_daemon_run", 0)

    if daemon_enabled:
        if wr_sec_left > 0:
            next_run_in = wr_sec_left
        elif wr_cd.get("claimed", False):
            interval_sec = max(1, int(cfg.get("app", {}).get("check_interval_hours", 12))) * 3600
            next_run_in = max(0, int(interval_sec - (now - last_run))) if last_run > 0 else 0
        else:
            # Overdue / ready right now!
            next_run_in = 0
    else:
        next_run_in = 0

    return {
        "is_running": STATE["is_running"],
        "current_action": STATE["current_action"],
        "last_result": STATE["last_result"],
        "last_run_summary_ru": STATE["last_run_summary_ru"],
        "last_run_summary_en": STATE["last_run_summary_en"],
        "last_run_status": STATE["last_run_status"],
        "has_session": True,
        "daemon_enabled": daemon_enabled,
        "next_daemon_run_in": next_run_in,
        "wr_cooldown": wr_cd
    }

@app.post("/api/daemon/toggle")
def api_daemon_toggle(enabled: Optional[bool] = None):
    cfg = load_config()
    current = cfg.get("app", {}).get("daemon_enabled", False)
    new_val = bool(enabled) if enabled is not None else (not current)
    cfg["app"]["daemon_enabled"] = new_val
    save_config(cfg)
    status_str = "включен" if new_val else "выключен"
    add_log("INFO", f"Фоновый демон сбора наград {status_str}.")
    return {"status": "ok", "daemon_enabled": new_val}

@app.get("/api/logs")
def api_get_logs(after: int = 0):
    with LOG_LOCK:
        rel = max(0, after - LOG_BASE_INDEX)
        logs_slice = LOG_BUFFER[rel:]
        return {"logs": logs_slice, "total": LOG_BASE_INDEX + len(LOG_BUFFER)}

@app.post("/api/logs/clear")
def api_clear_logs():
    global LOG_BASE_INDEX
    with LOG_LOCK:
        LOG_BUFFER.clear()
        LOG_BASE_INDEX = 0
    return {"status": "ok"}

@app.get("/api/history")
def api_get_history():
    return load_history()

@app.post("/api/history/clear")
def api_clear_history():
    try:
        with FILE_LOCK:
            _atomic_write_text(HISTORY_PATH, "[]")
        return {"status": "ok", "message": "History cleared"}
    except Exception as e:
        return JSONResponse(status_code=500, content={"message": f"Clear history error: {e}"})

@app.get("/api/rewards/cooldowns")
def api_get_cooldowns():
    checks = load_last_checks()
    now_unix = int(time.time())

    wr_check = checks.get("War Robots", {})
    wr_status_type = wr_check.get("status_type", "")
    img_url = "https://market.my.games/s3/media/2026/10/22/9b21a096c25aaa56c9bdfad9106e7c86.png"

    # If the last check was an error and there is no active unexpired reset timestamp -> ready now
    if wr_status_type == "error" and not ((wr_check.get("next_reset_unix") or 0) > now_unix):
        return {
            "war_robots": {
                "status": "ready",
                "claimed": False,
                "seconds_left": 0,
                "title": "Daily Free Gift (Data Pad / Resources)",
                "image_url": img_url
            }
        }

    # Priority 1: Explicit next_reset_unix
    next_reset_unix = wr_check.get("next_reset_unix")
    if next_reset_unix is not None and next_reset_unix > 0:
        remaining = max(0, int(next_reset_unix - now_unix))
        if remaining > 0:
            return {
                "war_robots": {
                    "status": wr_status_type if wr_status_type in ("collected", "already_claimed", "no_rewards") else "already_claimed",
                    "claimed": True,
                    "seconds_left": remaining,
                    "title": "Daily Free Gift (Data Pad / Resources)",
                    "image_url": img_url
                }
            }
        return {
            "war_robots": {
                "status": "ready",
                "claimed": False,
                "seconds_left": 0,
                "title": "Daily Free Gift (Data Pad / Resources)",
                "image_url": img_url
            }
        }

    # Priority 2: Legacy entries without next_reset_unix
    exact_sec = wr_check.get("exact_seconds_left")
    unix_ts = wr_check.get("unix_timestamp", 0)
    if wr_status_type in ("collected", "already_claimed") and exact_sec is not None and unix_ts > 0:
        remaining = max(0, int(unix_ts + exact_sec - now_unix))
        return {
            "war_robots": {
                "status": wr_status_type if remaining > 0 else "ready",
                "claimed": remaining > 0,
                "seconds_left": remaining,
                "title": "Daily Free Gift (Data Pad / Resources)",
                "image_url": img_url
            }
        }

    # Priority 3: Fallback from last_claim_dt / history.json aligned to 21:00 UTC reset
    last_ts_str = wr_check.get("timestamp", "")
    last_claim_dt = None
    effective_status = wr_status_type
    if last_ts_str and wr_status_type in ("collected", "already_claimed"):
        try:
            last_claim_dt = datetime.datetime.strptime(last_ts_str, "%Y-%m-%d %H:%M:%S")
        except Exception:
            pass

    for h in load_history():
        if h.get("game") == "War Robots" and h.get("status") == "success":
            h_ts_str = h.get("timestamp", "")
            if h_ts_str:
                try:
                    fmt = "%Y-%m-%d %H:%M:%S" if len(h_ts_str) > 16 else "%Y-%m-%d %H:%M"
                    h_dt = datetime.datetime.strptime(h_ts_str, fmt)
                    if last_claim_dt is None or h_dt > last_claim_dt:
                        last_claim_dt = h_dt
                        effective_status = "collected"
                except Exception:
                    pass
            break

    if last_claim_dt and effective_status in ("collected", "already_claimed"):
        next_reset = compute_next_wr_reset_unix(int(last_claim_dt.timestamp()))
        if now_unix < next_reset:
            return {
                "war_robots": {
                    "status": effective_status,
                    "claimed": True,
                    "seconds_left": int(next_reset - now_unix),
                    "title": "Daily Free Gift (Data Pad / Resources)",
                    "image_url": img_url
                }
            }

    return {
        "war_robots": {
            "status": "ready",
            "claimed": False,
            "seconds_left": 0,
            "title": "Daily Free Gift (Data Pad / Resources)",
            "image_url": img_url
        }
    }

# Stub backward-compatible session check
@app.get("/api/session/check")
def api_session_check():
    return {"authenticated": True, "reason": "War Robots uses direct Pilot ID"}

@app.post("/api/session/logout")
def api_session_logout():
    return {"status": "ok", "message": "Ready"}

def _run_collection_task(target: str = "all", force_head: bool = False, trigger_source: str = "manual"):
    STATE["is_running"] = True
    STATE["current_action"] = f"Collecting rewards ({target})"
    add_log("INFO", f"=== STARTING REWARD COLLECTION ({target}) ===")

    try:
        config = load_config()
        headless = not force_head if force_head else config["app"].get("headless", True)
        notifier = Notifier(config)
        results = []

        with BrowserManager(headless=headless, session_name="mygames_main") as bm:
            page = bm.new_page()

            if target in ("all", "war_robots"):
                wr_cfg = config.get("games", {}).get("war_robots", {})
                if wr_cfg.get("enabled"):
                    r = WarRobotsCollector(wr_cfg, config.get("app", {})).collect(page)
                    results.append(r)

        # Save history for each collected reward
        now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M")
        for r in results:
            if r.get("success") and r.get("items_collected"):
                for itm in r["items_collected"]:
                    save_history_entry({
                        "id": int(time.time() * 1000),
                        "timestamp": now_str,
                        "game": r["game"],
                        "item_name": itm if isinstance(itm, str) else itm.get("name", "Reward"),
                        "image_url": "https://market.my.games/s3/media/2026/10/22/9b21a096c25aaa56c9bdfad9106e7c86.png",
                        "status": "success",
                        "message": r["message"]
                    })

        # Save last checks for each game and log exact timestamps for analysis
        pilot_id = config.get("games", {}).get("war_robots", {}).get("player_id", "")
        for r in results:
            st = r.get("status_type", "collected" if r.get("items_collected") else ("already_claimed" if r.get("success") else "error"))
            save_last_check(
                game=r["game"],
                status_type=st,
                message=r.get("message", ""),
                items=r.get("items_collected", []),
                exact_seconds_left=r.get("exact_seconds_left"),
                timer_str=r.get("timer_str")
            )
            items_str = ", ".join(r.get("items_collected", [])) if r.get("items_collected") else "None"
            log_claim_event(
                game=r["game"],
                pilot_id=pilot_id,
                status_type=st,
                item_name=items_str,
                message=r.get("message", ""),
                trigger_source=trigger_source
            )

        # Update last run summary for the status pill
        total_collected = sum(len(r.get("items_collected", [])) for r in results)
        any_errors = any(not r.get("success", False) for r in results)
        now_time = datetime.datetime.now().strftime("%H:%M")

        if any_errors:
            STATE["last_run_summary_ru"] = f"ПОСЛЕДНИЙ СБОР: {now_time} (ОШИБКА ⚠️)"
            STATE["last_run_summary_en"] = f"LAST RUN: {now_time} (ERROR ⚠️)"
            STATE["last_run_status"] = "error"
        elif total_collected > 0:
            STATE["last_run_summary_ru"] = f"ПОСЛЕДНИЙ СБОР: {now_time} (СОБРАНО: {total_collected} ✓)"
            STATE["last_run_summary_en"] = f"LAST RUN: {now_time} (COLLECTED: {total_collected} ✓)"
            STATE["last_run_status"] = "success"
        else:
            all_no_rewards = all(r.get("status_type") == "no_rewards" for r in results)
            if all_no_rewards:
                STATE["last_run_summary_ru"] = f"ПОСЛЕДНИЙ СБОР: {now_time} (НЕТ НАГРАД В МАГАЗИНЕ)"
                STATE["last_run_summary_en"] = f"LAST RUN: {now_time} (NO REWARDS IN STORE)"
                STATE["last_run_status"] = "idle"
            else:
                STATE["last_run_summary_ru"] = f"ПОСЛЕДНИЙ СБОР: {now_time} (НАГРАДЫ УЖЕ ЗАБРАНЫ ✓)"
                STATE["last_run_summary_en"] = f"LAST RUN: {now_time} (ALL REWARDS CLAIMED ✓)"
                STATE["last_run_status"] = "success"

        # Send notification report
        lines = ["<b>🎁 WR Rewards Toolkit: Report</b>\n"]
        for r in results:
            icon = "✅" if r["success"] else "❌"
            lines.append(f"{icon} <b>{r['game']}</b>: {r['message']}")
            for itm in r.get("items_collected", []):
                lines.append(f"   • {itm}")
        notifier.send("\n".join(lines))
        STATE["last_result"] = results
        STATE["last_daemon_run"] = time.time()
        
        if any_errors:
            add_log("WARNING", "Проверка завершена: возникла ошибка при обращении к магазину.")
        elif total_collected > 0:
            add_log("SUCCESS", f"Сбор наград завершён! Получено предметов: {total_collected}")
        elif any(r.get("status_type") == "no_rewards" for r in results):
            add_log("INFO", "Проверка завершена: в официальном магазине сейчас нет доступных бесплатных подарков.")
        else:
            add_log("INFO", "Проверка завершена: подарки уже были собраны за этот период.")
    except Exception as e:
        now_time = datetime.datetime.now().strftime("%H:%M")
        STATE["last_run_summary_ru"] = f"ПОСЛЕДНИЙ СБОР: {now_time} (ОШИБКА ⚠️)"
        STATE["last_run_summary_en"] = f"LAST RUN: {now_time} (ERROR ⚠️)"
        STATE["last_run_status"] = "error"
        save_last_check("War Robots", "error", f"Critical error during collection: {e}")
        add_log("ERROR", f"Critical error during collection: {e}")
    finally:
        STATE["last_daemon_run"] = time.time()
        STATE["is_running"] = False
        STATE["current_action"] = "idle"

def run_collection_isolated(target: str = "all", force_head: bool = False, trigger_source: str = "manual") -> Optional[threading.Thread]:
    """Runs collection task in a fresh OS thread with clean asyncio state and mutex protection."""
    if not COLLECTION_LOCK.acquire(blocking=False):
        return None

    STATE["is_running"] = True
    STATE["current_action"] = f"Collecting rewards ({target})"

    def runner():
        try:
            try:
                import asyncio
                asyncio.set_event_loop(None)
            except Exception:
                pass
            _run_collection_task(target=target, force_head=force_head, trigger_source=trigger_source)
        finally:
            STATE["is_running"] = False
            STATE["current_action"] = "idle"
            COLLECTION_LOCK.release()

    t = threading.Thread(target=runner, daemon=True)
    t.start()
    return t

@app.post("/api/action/collect")
def api_action_collect(target: str = "all", force_head: bool = False):
    t = run_collection_isolated(target=target, force_head=force_head, trigger_source="gui")
    if t is None:
        return JSONResponse(status_code=400, content={"message": "Operation already in progress!"})
    return {"status": "started", "message": "Reward collection started!"}

@app.post("/api/action/test-notify")
def api_test_notify():
    Notifier(load_config()).send("🔔 <b>WR Rewards Toolkit</b>: Test notification received!")
    add_log("INFO", "Test notification sent.")
    return {"status": "ok", "message": "Test notification sent!"}

def check_is_overdue(cfg: Dict[str, Any]) -> bool:
    """Checks whether War Robots has uncollected rewards that are overdue."""
    try:
        cd = api_get_cooldowns()
        games_cfg = cfg.get("games", {})

        # War Robots check: overdue if enabled and not claimed today or cooldown reached 0
        if games_cfg.get("war_robots", {}).get("enabled", True):
            wr = cd.get("war_robots", {})
            if not wr.get("claimed", False):
                return True
            if wr.get("seconds_left", 0) <= 0:
                return True

        return False
    except Exception as e:
        add_log("DEBUG", f"Error checking overdue state: {e}")
        return False

COOLDOWN_SAFETY_MARGIN_SEC = 5  # 5-second buffer after cooldown ends to guarantee store server reset

def daemon_worker():
    """Background scheduler running with Below Normal CPU priority.
    Trusts the game website timer completely. Zero network polling or browser launches
    during cooldown. Collects rewards exactly when the cooldown timer expires (+5s buffer).
    """
    set_low_process_priority()
    last_heartbeat = time.time()

    # Initial check after full reboot / application start
    time.sleep(5)
    try:
        cfg = load_config()
        if cfg.get("app", {}).get("daemon_enabled", False):
            if check_is_overdue(cfg):
                add_log("INFO", "[Daemon] Старт приложения: таймер наград уже истек. Запуск сбора...")
                t = run_collection_isolated(target="all", force_head=False, trigger_source="daemon_startup")
                if t:
                    t.join()
            else:
                cd = api_get_cooldowns()
                sec_left = cd.get("war_robots", {}).get("seconds_left", 0)
                h = sec_left // 3600
                m = (sec_left % 3600) // 60
                s = sec_left % 60
                time_str = f"{h}h {m}m {s}s" if h > 0 else f"{m}m {s}s"
                add_log("INFO", f"[Daemon] Старт приложения: награды на откате (еще {time_str}). Фоновое ожидание без лишних проверок.")
    except Exception as e:
        add_log("DEBUG", f"Daemon startup check exception: {e}")

    while True:
        try:
            # Low-overhead sleep: 15-second slices to gracefully handle PC sleep/wake and shutdown
            # ZERO network requests, ZERO browser calls during this sleep!
            time.sleep(15)
            now = time.time()
            gap = now - last_heartbeat
            last_heartbeat = now

            cfg = load_config()
            daemon_enabled = cfg.get("app", {}).get("daemon_enabled", False)
            if not daemon_enabled or STATE["is_running"]:
                continue
            if not cfg.get("games", {}).get("war_robots", {}).get("enabled", True):
                continue

            cd = api_get_cooldowns()
            wr = cd.get("war_robots", {})
            if wr.get("claimed", False) and wr.get("seconds_left", 0) > 0:
                # Active cooldown: zero work, zero network
                continue

            last_run = STATE.get("last_daemon_run", 0)
            is_wake_up = gap > 180

            checks = load_last_checks()
            wr_check = checks.get("War Robots", {})
            wr_status = wr_check.get("status_type", "")
            exact_sec = wr_check.get("exact_seconds_left")
            unix_ts = wr_check.get("unix_timestamp", 0)

            reset_ts = None
            if wr_status != "error":
                if wr_check.get("next_reset_unix"):
                    reset_ts = wr_check.get("next_reset_unix")
                elif exact_sec is not None and unix_ts > 0:
                    reset_ts = unix_ts + exact_sec

            should_collect = False
            trigger_reason = ""

            if wr_status == "error":
                if now - last_run >= 300:
                    should_collect = True
                    trigger_reason = "daemon_error_retry"
            elif wr_status == "no_rewards":
                interval_sec = max(1, int(cfg.get("app", {}).get("check_interval_hours", 12))) * 3600
                if is_wake_up or (now - last_run >= interval_sec):
                    should_collect = True
                    trigger_reason = "daemon_interval"
            elif reset_ts:
                target_time = reset_ts + COOLDOWN_SAFETY_MARGIN_SEC
                if now >= target_time and (now - last_run >= 25):
                    should_collect = True
                    trigger_reason = "daemon_cooldown_expired"
            else:
                # Overdue without explicit reset_ts (e.g. last_checks.json missing and history reset just passed)
                if last_run == 0 or (now - last_run >= 300):
                    should_collect = True
                    trigger_reason = "daemon_wakeup" if is_wake_up else "daemon_cooldown_expired"

            if should_collect:
                add_log("INFO", f"[Daemon] Таймер отката наград истек (+{COOLDOWN_SAFETY_MARGIN_SEC}с запас для надежности). Запуск сбора...")
                t = run_collection_isolated(target="all", force_head=False, trigger_source=trigger_reason)
                if t:
                    t.join()

        except Exception as e:
            add_log("DEBUG", f"Daemon scheduler loop exception: {e}")

# Mount UI static assets
if UI_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(UI_DIR)), name="static")

    @app.get("/")
    def index():
        return FileResponse(str(UI_DIR / "index.html"))


# =====================================================================
#                      LAUNCHER, SYSTEM TRAY & WINDOW LIFECYCLE
# =====================================================================

def find_free_port(start_port: int = 18234) -> int:
    for port in range(start_port, start_port + 100):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            if s.connect_ex(("127.0.0.1", port)) != 0:
                return port
    return start_port

def wait_for_server(url: str, timeout: float = 15.0) -> bool:
    start_time = time.time()
    while time.time() - start_time < timeout:
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "HealthCheck"})
            with urllib.request.urlopen(req, timeout=1.0) as resp:
                if resp.status == 200:
                    return True
        except Exception:
            time.sleep(0.25)
    return False

def open_app_window(app_url: str) -> Optional[subprocess.Popen]:
    """Launches the app window using an installed Chromium browser or system default browser."""
    browser_exe = find_browser_for_app_window()
    gui_profile = SESSIONS_DIR / "gui_window_profile"
    gui_profile.mkdir(parents=True, exist_ok=True)

    if browser_exe and os.path.exists(browser_exe):
        cmd = [
            browser_exe,
            f"--app={app_url}",
            "--window-size=1160,780",
            f"--user-data-dir={gui_profile}",
            "--disable-plugins",
            "--no-first-run",
            "--disable-default-apps"
        ]
        try:
            return subprocess.Popen(cmd)
        except Exception:
            webbrowser.open(app_url)
            return None
    else:
        webbrowser.open(app_url)
        return None

TRAY_MANAGER_REF: Optional["TrayManager"] = None

@app.post("/api/window/show")
def api_window_show():
    if TRAY_MANAGER_REF:
        threading.Thread(target=TRAY_MANAGER_REF.show_window, daemon=True).start()
    return {"status": "ok"}

class TrayManager:
    """Manages the Windows notification area (System Tray) icon and context menu."""
    def __init__(self, app_url: str):
        self.app_url = app_url
        self.gui_process: Optional[subprocess.Popen] = None
        self.icon: Optional[pystray.Icon] = None
        self.first_minimize_notified = False

    def get_icon_image(self) -> Image.Image:
        for icon_path in [
            UI_DIR / "assets" / "icon.ico",
            UI_DIR / "assets" / "icon.png",
            BASE_DIR / "ui" / "assets" / "icon.ico",
            BASE_DIR / "ui" / "assets" / "icon.png",
        ]:
            if icon_path.exists():
                try:
                    return Image.open(icon_path)
                except Exception:
                    pass
        # Dynamic fallback
        img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
        draw = ImageDraw.Draw(img)
        draw.rounded_rectangle([2, 2, 62, 62], radius=14, fill="#1e1e1e", outline="#0078d4", width=2)
        draw.polygon([(32, 12), (50, 22), (50, 42), (32, 52), (14, 42), (14, 22)], fill="#262626", outline="#0078d4", width=2)
        draw.polygon([(34, 18), (22, 33), (30, 33), (28, 46), (42, 30), (34, 30)], fill="#4cc2ff")
        return img

    def show_window(self, icon=None, item=None):
        if self.gui_process and self.gui_process.poll() is None:
            return
        self.gui_process = open_app_window(self.app_url)

    def claim_now(self, icon=None, item=None):
        t = run_collection_isolated(target="war_robots", force_head=False, trigger_source="tray")
        if t is None:
            if self.icon:
                try:
                    self.icon.notify("Сбор уже выполняется...", "WR Rewards Toolkit")
                except Exception:
                    pass
            return
        add_log("INFO", "[Tray] Запуск сбора наград по команде из трея...")
        if self.icon:
            try:
                self.icon.notify("Запущен фоновый сбор наград War Robots...", "WR Rewards Toolkit")
            except Exception:
                pass

    def exit_app(self, icon=None, item=None):
        add_log("INFO", "[Tray] Завершение работы приложения...")
        if self.gui_process and self.gui_process.poll() is None:
            try:
                self.gui_process.terminate()
            except Exception:
                pass
        if self.icon:
            try:
                self.icon.stop()
            except Exception:
                pass
        os._exit(0)

    def setup_and_run(self):
        img = self.get_icon_image()
        menu = pystray.Menu(
            pystray.MenuItem("⚡ WR Rewards Toolkit", self.show_window, default=True),
            pystray.MenuItem("🎁 Забрать награду сейчас", self.claim_now),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("✕ Выход", self.exit_app)
        )
        self.icon = pystray.Icon("WR_Rewards_Toolkit", img, "WR Rewards Toolkit", menu)
        self.icon.run_detached()

def run_daemon_service():
    """Runs pure background daemon scheduler without launching any GUI window."""
    set_low_process_priority()
    add_log("INFO", "Starting WR Rewards Toolkit in Silent Daemon Mode (No GUI)...")
    port = find_free_port()
    server_cfg = uvicorn.Config(app=app, host="127.0.0.1", port=port, log_level="warning")
    server = uvicorn.Server(server_cfg)
    threading.Thread(target=server.run, daemon=True).start()
    daemon_worker()

def start_gui(start_minimized: bool = False):
    set_low_process_priority()
    port = find_free_port()
    app_url = f"http://127.0.0.1:{port}"

    add_log("INFO", f"Starting UI server on {app_url}...")
    server_cfg = uvicorn.Config(app=app, host="127.0.0.1", port=port, log_level="warning")
    server = uvicorn.Server(server_cfg)
    threading.Thread(target=server.run, daemon=True).start()
    threading.Thread(target=daemon_worker, daemon=True).start()

    if not wait_for_server(app_url, timeout=12.0):
        print("[!] Error: UI Server failed to start in time.")
        return

    cfg = load_config()
    app_cfg = cfg.get("app", {})
    should_minimize = start_minimized or app_cfg.get("start_minimized", False)

    global TRAY_MANAGER_REF
    tray_mgr = TrayManager(app_url)
    TRAY_MANAGER_REF = tray_mgr
    tray_mgr.setup_and_run()

    if not should_minimize:
        tray_mgr.show_window()

    # Main thread handles window lifecycle and minimize-to-tray logic
    while True:
        time.sleep(0.8)
        if tray_mgr.gui_process is not None:
            if tray_mgr.gui_process.poll() is not None:
                # Browser window was closed by user
                tray_mgr.gui_process = None
                current_cfg = load_config()
                min_to_tray = current_cfg.get("app", {}).get("minimize_to_tray", True)
                if not min_to_tray:
                    add_log("INFO", "Window closed and minimize_to_tray is disabled. Exiting...")
                    tray_mgr.exit_app()
                    break
                else:
                    add_log("INFO", "Window closed. Application continues running silently in system tray.")
                    if not tray_mgr.first_minimize_notified and tray_mgr.icon:
                        tray_mgr.first_minimize_notified = True
                        try:
                            tray_mgr.icon.notify("Приложение свёрнуто в системный трей.", "WR Rewards Toolkit")
                        except Exception:
                            pass

_SINGLE_INSTANCE_MUTEX = None

def ensure_single_instance() -> bool:
    """Ensures only one instance of the app runs at a time using a named Windows Mutex."""
    global _SINGLE_INSTANCE_MUTEX
    if sys.platform == "win32":
        try:
            import ctypes
            kernel32 = ctypes.windll.kernel32
            mutex_name = "Global\\WR_Rewards_Toolkit_Singleton_Mutex"
            _SINGLE_INSTANCE_MUTEX = kernel32.CreateMutexW(None, False, mutex_name)
            last_error = kernel32.GetLastError()
            ERROR_ALREADY_EXISTS = 183
            if last_error == ERROR_ALREADY_EXISTS:
                return False
            return True
        except Exception:
            return True
    return True

def main():
    import argparse
    parser = argparse.ArgumentParser(description="WR Rewards Toolkit")
    parser.add_argument("--run", choices=["all", "war_robots"], nargs="?", const="all", help="CLI: Claim rewards")
    parser.add_argument("--head", action="store_true", help="CLI: Run with visible browser window")
    parser.add_argument("--daemon", action="store_true", help="Run background scheduler service without GUI")
    parser.add_argument("--minimized", action="store_true", help="Start directly minimized to system tray")
    args = parser.parse_args()

    if args.run:
        _run_collection_task(args.run, force_head=args.head, trigger_source="cli")
        return

    # Guard: prevent running multiple background instances at the same time
    if not ensure_single_instance():
        print("[!] Another instance of WR Rewards Toolkit is already running. Focusing existing window...")
        for port in [18234, 18235, 18236]:
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/status", timeout=1.0) as resp:
                    if resp.status == 200:
                        if not args.minimized:
                            try:
                                req = urllib.request.Request(f"http://127.0.0.1:{port}/api/window/show", method="POST")
                                urllib.request.urlopen(req, timeout=1.0)
                            except Exception:
                                webbrowser.open(f"http://127.0.0.1:{port}")
                        sys.exit(0)
            except Exception:
                pass
        sys.exit(0)

    if args.daemon:
        run_daemon_service()
    else:
        start_gui(start_minimized=args.minimized)

if __name__ == "__main__":
    main()
