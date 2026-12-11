from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import socket
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, Optional

from cryptography.fernet import Fernet
import requests

from PyQt6.QtCore import QSize, Qt, QThread, QTimer, pyqtSignal
from PyQt6.QtGui import QColor, QIcon
from PyQt6.QtWidgets import (
    QApplication,
    QButtonGroup,
    QComboBox,
    QFrame,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSlider,
    QSpinBox,
    QSplitter,
    QStackedWidget,
    QStatusBar,
    QVBoxLayout,
    QWidget,
)

def resource_path(relative_path):
    try:
        base_path = sys._MEIPASS
    except Exception:
        base_path = os.path.abspath(".")

    return os.path.join(base_path, relative_path)

def load_env(env_path: Path) -> Dict[str, str]:
    def _parse_key_values(raw_text: str) -> Dict[str, str]:
        # Accept both JSON and loose KEY=VALUE entries (with or without braces/commas).
        try:
            parsed = json.loads(raw_text)
            if isinstance(parsed, dict):
                return {str(k): str(v) for k, v in parsed.items()}
        except Exception:
            pass

        values: Dict[str, str] = {}
        pattern = re.compile(r"([A-Z0-9_]+)\s*=\s*([^,\n\r}]+)")
        for key, value in pattern.findall(raw_text):
            values[key.strip()] = value.strip()
        return values

    try:
        machine_id = os.name + sys.platform
        key_material = machine_id.encode() + b'hangman_secure_key'
        key_hash = hashlib.sha256(key_material).digest()
        key = base64.urlsafe_b64encode(key_hash[:32])

        encrypted_file_path = resource_path('encrypted_credentials.txt')
        if not os.path.exists(encrypted_file_path):
            raise FileNotFoundError(f"Credentials file not found: {encrypted_file_path}")
            
        with open(encrypted_file_path, 'rb') as f:
            encrypted_creds = f.read()
        
        cipher = Fernet(key)
        decrypted_data = cipher.decrypt(encrypted_creds)
        text = decrypted_data.decode("utf-8", errors="ignore")
        cred_data = _parse_key_values(text)
        if cred_data:
            return cred_data
    except Exception as e:
        print(f"Encrypted credentials unavailable, falling back to plain file: {str(e)}")

    try:
        if not env_path.exists():
            env_path = Path(__file__).with_name("credentials.json")
        text = env_path.read_text(encoding="utf-8")
        cred_data = _parse_key_values(text)
        if cred_data:
            return cred_data
    except Exception as e:
        print(f"Error loading fallback credentials: {str(e)}")

    return {}


DEFAULT_BASE_URL = "https://api.developer.atomberg-iot.com/v2"


def normalize_base_url(base_url: str) -> str:
    cleaned = (base_url or DEFAULT_BASE_URL).strip().rstrip("/")
    if cleaned in {
        "https://api.developer.atomberg-iot.com",
        "https://api.developer.atomberg-iot.com/v1",
    }:
        return DEFAULT_BASE_URL
    return cleaned


class AtombergClient:
    def __init__(self, api_key: str, refresh_token: str, base_url: str = DEFAULT_BASE_URL) -> None:
        self.api_key = api_key
        self.refresh_token = refresh_token
        self.base_url = normalize_base_url(base_url)
        self._access_token: Optional[str] = None
        self._token_lock = threading.Lock()
        self._beacon_map: Dict[str, Dict[str, Any]] = {}
        self._udp_states: Dict[str, Dict[str, Any]] = {}
        self._seen_message_ids: set[str] = set()
        self._beacon_lock = threading.Lock()
        self._listener_started = False
        self._listener_port = 5625
        self._command_port = 5600
        self._beacon_ttl_secs = 5

    @staticmethod
    def _normalize_device_id(value: str) -> str:
        return "".join(ch for ch in value.lower() if ch.isalnum())

    @staticmethod
    def _extract_jwt_expiry(token: str) -> Optional[int]:
        parts = token.split(".")
        if len(parts) < 2:
            return None
        try:
            payload_b64 = parts[1] + ("=" * (-len(parts[1]) % 4))
            claims = json.loads(base64.urlsafe_b64decode(payload_b64).decode("utf-8"))
            exp = claims.get("exp")
            return int(exp) if isinstance(exp, (int, float)) else None
        except Exception:
            return None

    def _token_cache_path(self) -> Path:
        digest = hashlib.sha256(f"{self.base_url}:{self.api_key}".encode("utf-8")).hexdigest()[:16]
        return Path.home() / ".cache" / "atomberg_control" / f"token_{digest}.json"

    def _load_cached_token(self) -> Optional[str]:
        cache_path = self._token_cache_path()
        try:
            if not cache_path.exists():
                return None
            data = json.loads(cache_path.read_text(encoding="utf-8"))
            token = data.get("access_token")
            expires_at = float(data.get("expires_at", 0))
            if isinstance(token, str) and token and expires_at > time.time() + 60:
                return token
        except Exception:
            return None
        return None

    def _save_cached_token(self, token: str) -> None:
        cache_path = self._token_cache_path()
        expires_at = self._extract_jwt_expiry(token) or int(time.time() + 23 * 3600)
        try:
            cache_path.parent.mkdir(parents=True, exist_ok=True)
            cache_path.write_text(
                json.dumps({"access_token": token, "expires_at": expires_at}),
                encoding="utf-8",
            )
            os.chmod(cache_path, 0o600)
        except Exception:
            pass

    def _clear_cached_token(self) -> None:
        self._access_token = None
        cache_path = self._token_cache_path()
        try:
            if cache_path.exists():
                cache_path.unlink()
        except Exception:
            pass

    @staticmethod
    def _decode_udp_state_string(device_id: str, state_string: str) -> Optional[Dict[str, Any]]:
        first_token = state_string.split(",", 1)[0].strip()
        try:
            value = int(first_token)
        except ValueError:
            return None

        cool = bool(value & 0x08)
        warm = bool(value & 0x8000)
        color: Optional[str] = None
        if cool and warm:
            color = "daylight"
        elif cool:
            color = "cool"
        elif warm:
            color = "warm"

        decoded: Dict[str, Any] = {
            "device_id": device_id,
            "power": bool(value & 0x10),
            "led": bool(value & 0x20),
            "sleep_mode": bool(value & 0x80),
            "last_recorded_speed": max(1, min(6, (value & 0x07) or 1)),
            "timer_hours": (value & 0x0F0000) >> 16,
            "timer_time_elapsed_mins": ((value & 0xFF000000) >> 24) * 4,
            "is_online": True,
            "ts_epoch_seconds": int(time.time()),
        }
        brightness = (value & 0x7F00) >> 8
        if brightness > 0:
            decoded["last_recorded_brightness"] = brightness
        if color:
            decoded["last_recorded_color"] = color
        return decoded

    def start_udp_listener(self) -> None:
        if self._listener_started:
            return
        self._listener_started = True
        thread = threading.Thread(target=self._udp_listener_loop, daemon=True)
        thread.start()

    def _udp_listener_loop(self) -> None:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind(("0.0.0.0", self._listener_port))
        except OSError:
            sock.close()
            return
        sock.settimeout(1.0)

        while True:
            try:
                data, addr = sock.recvfrom(4096)
                payload = data.decode(errors="ignore").strip()
                if len(payload) <= 15 and len(payload) >= 12:
                    # Atomberg v2 beacon packets are <= 15 chars: <12-char MAC><series>.
                    mac = self._normalize_device_id(payload[:12])
                    if mac:
                        with self._beacon_lock:
                            self._beacon_map[mac] = {
                                "ip": addr[0],
                                "last_seen": time.time(),
                            }
                elif len(payload) > 15:
                    # Fan UDP state broadcasts are hex-encoded JSON payloads on port 5625.
                    try:
                        raw_json = bytes.fromhex(payload).decode("utf-8")
                        packet = json.loads(raw_json)
                    except Exception:
                        packet = None
                    if isinstance(packet, dict):
                        raw_id = str(packet.get("device_id", ""))
                        mac = self._normalize_device_id(raw_id)
                        msg_id = str(packet.get("message_id", ""))
                        state_str = packet.get("state_string")
                        if mac:
                            with self._beacon_lock:
                                self._beacon_map[mac] = {
                                    "ip": addr[0],
                                    "last_seen": time.time(),
                                }
                                if isinstance(state_str, str) and (not msg_id or msg_id not in self._seen_message_ids):
                                    if msg_id:
                                        if len(self._seen_message_ids) > 512:
                                            self._seen_message_ids.clear()
                                        self._seen_message_ids.add(msg_id)
                                    decoded = self._decode_udp_state_string(raw_id, state_str)
                                    if decoded:
                                        self._udp_states[mac] = decoded
            except socket.timeout:
                pass
            except OSError:
                return

            now = time.time()
            with self._beacon_lock:
                stale = [
                    key
                    for key, info in self._beacon_map.items()
                    if now - float(info.get("last_seen", 0)) > self._beacon_ttl_secs
                ]
                for key in stale:
                    del self._beacon_map[key]

    def get_local_ip(self, device_id: str) -> Optional[str]:
        normalized = self._normalize_device_id(device_id)
        with self._beacon_lock:
            info = self._beacon_map.get(normalized)
            if not info:
                return None
            return str(info.get("ip"))

    def get_udp_state(self, device_id: str) -> Optional[Dict[str, Any]]:
        normalized = self._normalize_device_id(device_id)
        with self._beacon_lock:
            state = self._udp_states.get(normalized)
            return dict(state) if state else None

    def send_local_command(self, device_id: str, command: Dict[str, Any]) -> Dict[str, Any]:
        self.start_udp_listener()
        target_ip = self.get_local_ip(device_id)

        # Give beacon discovery a short window on first attempt.
        if target_ip is None:
            deadline = time.time() + 2.0
            while time.time() < deadline:
                time.sleep(0.1)
                target_ip = self.get_local_ip(device_id)
                if target_ip:
                    break

        if target_ip is None:
            raise RuntimeError(
                "Local fan IP not discovered yet. Ensure laptop and fan are on the same LAN "
                "and wait a few seconds for UDP beacons, or switch to Cloud control."
            )

        payload = json.dumps(command).encode("utf-8")
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.sendto(payload, (target_ip, self._command_port))
        finally:
            sock.close()

        return {
            "status": "Success",
            "message": "Command sent locally over UDP",
            "device_id": device_id,
            "target_ip": target_ip,
            "command": command,
        }

    def _send_http(
        self,
        method: str,
        path: str,
        *,
        bearer_token: str,
        query: Optional[Dict[str, str]] = None,
        payload: Optional[Dict[str, Any]] = None,
    ) -> requests.Response:
        url = f"{self.base_url}{path}"
        headers = {
            "x-api-key": self.api_key,
            "Authorization": f"Bearer {bearer_token}",
            "Accept": "application/json",
        }
        if payload is not None:
            headers["Content-Type"] = "application/json"

        try:
            return requests.request(
                method=method,
                url=url,
                headers=headers,
                params=query,
                json=payload,
                timeout=20,
            )
        except requests.RequestException as exc:
            raise RuntimeError(f"Network error: {exc}") from exc

    @staticmethod
    def _extract_error_message(response: requests.Response) -> str:
        try:
            body = response.json()
            if isinstance(body, dict) and body.get("message"):
                return str(body["message"])
        except ValueError:
            pass
        return response.text

    def _request(
        self,
        method: str,
        path: str,
        *,
        token: Optional[str] = None,
        query: Optional[Dict[str, str]] = None,
        payload: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        uses_access_token = token is None
        bearer = self.get_access_token() if uses_access_token else token
        response = self._send_http(
            method,
            path,
            bearer_token=bearer,
            query=query,
            payload=payload,
        )

        # Retry once if a cached 24h access token expired or was revoked.
        if response.status_code == 401 and uses_access_token:
            self._clear_cached_token()
            bearer = self.get_access_token(force_refresh=True)
            response = self._send_http(
                method,
                path,
                bearer_token=bearer,
                query=query,
                payload=payload,
            )

        if response.status_code >= 400:
            err_msg = self._extract_error_message(response)
            raise RuntimeError(f"HTTP {response.status_code}: {err_msg}")

        try:
            data = response.json()
        except ValueError:
            raise RuntimeError(f"Non-JSON response: {response.text}")

        if isinstance(data, dict) and data.get("status") == "Error":
            raise RuntimeError(str(data.get("message") or response.text))
        return data

    def get_access_token(self, force_refresh: bool = False) -> str:
        with self._token_lock:
            if not force_refresh:
                if self._access_token:
                    exp = self._extract_jwt_expiry(self._access_token)
                    if exp is None or exp > time.time() + 60:
                        return self._access_token
                    self._access_token = None

                cached = self._load_cached_token()
                if cached:
                    self._access_token = cached
                    return cached

            result = self._request(
                "GET",
                "/get_access_token",
                token=self.refresh_token,
            )
            token = (
                result.get("message", {}).get("access_token")
                if isinstance(result.get("message"), dict)
                else None
            )
            if not token:
                raise RuntimeError(f"Could not extract access token from response: {result}")
            self._access_token = token
            self._save_cached_token(token)
            return token

    def list_devices(self) -> Dict[str, Any]:
        return self._request(
            "GET",
            "/get_list_of_devices",
        )

    def get_device_state(self, device_id: str) -> Dict[str, Any]:
        return self._request(
            "GET",
            "/get_device_state",
            query={"device_id": device_id},
        )

    def get_device_analytics(self, device_id: str) -> Dict[str, Any]:
        return self._request(
            "GET",
            "/get_device_analytics",
            query={"device_id": device_id},
        )

    def send_command(self, device_id: str, command: Dict[str, Any]) -> Dict[str, Any]:
        return self._request(
            "POST",
            "/send_command",
            payload={"device_id": device_id, "command": command},
        )

    def send_smart_command(
        self,
        device_id: str,
        command: Dict[str, Any],
        *,
        transport: str = "auto",
        allow_udp: bool = True,
    ) -> Dict[str, Any]:
        """Route command over LAN UDP or Cloud API according to transport preference."""
        if not allow_udp or transport == "cloud":
            res = self.send_command(device_id, command)
            return {**res, "_transport": "cloud"}

        if transport == "lan":
            res = self.send_local_command(device_id, command)
            return {**res, "_transport": "lan"}

        # Auto: use instant LAN UDP if beacon IP is known, otherwise Cloud API.
        self.start_udp_listener()
        if self.get_local_ip(device_id):
            res = self.send_local_command(device_id, command)
            return {**res, "_transport": "lan"}

        res = self.send_command(device_id, command)
        return {**res, "_transport": "cloud"}

    def get_lock_dynamic_pin(
        self,
        device_id: str,
        start_time: Optional[int] = None,
        end_time: Optional[int] = None,
    ) -> Dict[str, Any]:
        body: Dict[str, Any] = {"device_id": device_id}
        if start_time is not None:
            body["start_time"] = int(start_time)
        if end_time is not None:
            body["end_time"] = int(end_time)
        return self._request(
            "POST",
            "/get_lock_dynamic_pin",
            payload=body,
        )


class ApiWorker(QThread):
    succeeded = pyqtSignal(object)
    failed = pyqtSignal(str)

    def __init__(self, fn: Callable[[], Any], parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._fn = fn

    def run(self) -> None:
        try:
            result = self._fn()
        except Exception as exc:  # pylint: disable=broad-except
            self.failed.emit(str(exc))
            return
        self.succeeded.emit(result)


PURIFIER_MODES = [
    (0, "0 - RO Only"),
    (1, "1 - Adaptive"),
    (2, "2 - TasteTune (50-100 ppm)"),
    (3, "3 - TasteTune (75-125 ppm)"),
    (4, "4 - TasteTune (100-150 ppm)"),
    (10, "10 - Vacay"),
]
PURIFIER_FALLBACK_MODES = [
    (0, "0 - RO Only"),
    (2, "2 - TasteTune (50-100 ppm)"),
    (3, "3 - TasteTune (75-125 ppm)"),
    (4, "4 - TasteTune (100-150 ppm)"),
]
SPEED_DELTA_OPTIONS = [-5, -4, -3, -2, -1, 1, 2, 3, 4, 5]
TRANSPORT_OPTIONS = [
    ("auto", "Auto (LAN -> Cloud)"),
    ("lan", "LAN UDP Only"),
    ("cloud", "Cloud API"),
]


class DeviceCardWidget(QWidget):
    """Compact two-line card rendered inside each sidebar device row."""

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)

        root = QVBoxLayout(self)
        root.setContentsMargins(12, 10, 12, 10)
        root.setSpacing(5)

        top = QHBoxLayout()
        top.setSpacing(6)
        self.name_label = QLabel()
        self.name_label.setStyleSheet(
            "font-size: 14px; font-weight: 600; color: #f1f5f9; background: transparent; padding: 1px 0px;"
        )
        self.lan_badge = QLabel("LAN")
        self.lan_badge.setStyleSheet(
            "font-size: 10px; font-weight: 700; color: #7dd3fc; background: #0f2d3f; "
            "border: 1px solid #1e5b7d; border-radius: 6px; padding: 1px 6px;"
        )
        self.status_dot = QLabel("●")
        self.status_dot.setStyleSheet("font-size: 11px; background: transparent;")
        top.addWidget(self.name_label, 1)
        top.addWidget(self.lan_badge)
        top.addWidget(self.status_dot)

        bottom = QHBoxLayout()
        bottom.setSpacing(6)
        self.meta_label = QLabel()
        self.meta_label.setStyleSheet("font-size: 12px; color: #7e92b5; background: transparent;")
        self.summary_label = QLabel()
        self.summary_label.setStyleSheet("font-size: 12px; font-weight: 600; color: #b7c6de; background: transparent;")
        bottom.addWidget(self.meta_label, 1)
        bottom.addWidget(self.summary_label)

        root.addLayout(top)
        root.addLayout(bottom)

    def update_content(
        self,
        *,
        name: str,
        room: str,
        series: str,
        summary: str,
        is_online: Optional[bool],
        has_lan: bool,
    ) -> None:
        self.name_label.setText(name)
        self.meta_label.setText(f"{room} · {series}")
        self.summary_label.setText(summary)
        self.lan_badge.setVisible(has_lan)
        if is_online is True:
            self.status_dot.setStyleSheet("font-size: 11px; color: #34d399; background: transparent;")
        elif is_online is False:
            self.status_dot.setStyleSheet("font-size: 11px; color: #fb7185; background: transparent;")
        else:
            self.status_dot.setStyleSheet("font-size: 11px; color: #64748b; background: transparent;")


class AtombergWindow(QMainWindow):
    def __init__(self, client: AtombergClient) -> None:
        super().__init__()
        self.client = client
        self.devices: list[Dict[str, Any]] = []
        self.filtered_devices: list[Dict[str, Any]] = []
        self.selected_device: Optional[Dict[str, Any]] = None
        self.current_state: Dict[str, Any] = {}
        self.states_by_id: Dict[str, Dict[str, Any]] = {}
        self.analytics_cache: Dict[str, Dict[str, Any]] = {}
        self._active_workers: set[ApiWorker] = set()
        self._last_generated_otp = ""

        self.setWindowTitle("Atomberg Home")
        self.resize(1120, 760)
        self.setMinimumSize(920, 640)

        self._apply_styles()
        self._build_ui()

        self.status = QStatusBar()
        self.setStatusBar(self.status)
        self.status.showMessage("Connecting to Atomberg v2...")

        self.client.start_udp_listener()
        self._udp_timer = QTimer(self)
        self._udp_timer.setInterval(1000)
        self._udp_timer.timeout.connect(self._sync_udp_live_state)
        self._udp_timer.start()

        self.load_devices()

    def _apply_styles(self) -> None:
        self.setStyleSheet(
            """
            QMainWindow {
                background: #0b0f17;
            }
            QWidget {
                color: #e2e8f0;
                font-family: "Avenir Next", "Helvetica Neue", "Segoe UI";
                font-size: 13px;
            }
            QWidget#workspaceBg, QStackedWidget {
                background: #0b0f17;
            }
            QLabel {
                background: transparent;
            }
            QSplitter::handle {
                background: #1b2436;
                width: 1px;
            }
            QFrame#sidebar {
                background: #0f1522;
                border-right: 1px solid #1d273b;
            }
            QFrame#card {
                background: #141c2d;
                border: 1px solid #222f49;
                border-radius: 14px;
            }
            QFrame#heroCard {
                background: qlineargradient(x1:0, y1:0, x2:1, y2:1,
                    stop:0 #182236, stop:1 #131b2c);
                border: 1px solid #293856;
                border-radius: 16px;
            }
            QFrame#errorBanner {
                background: #331724;
                border: 1px solid #8f3454;
                border-radius: 10px;
            }
            QLabel#heroTitle {
                font-size: 26px;
                font-weight: 700;
                color: #f8fafc;
            }
            QLabel#sectionTitle {
                font-size: 11px;
                font-weight: 700;
                letter-spacing: 0.08em;
                text-transform: uppercase;
                color: #7d91b5;
            }
            QLabel#muted {
                color: #8497b8;
                font-size: 13px;
            }
            QLabel#pill {
                background: #192338;
                border: 1px solid #283754;
                border-radius: 10px;
                padding: 4px 10px;
                font-size: 12px;
                font-weight: 600;
                color: #cbd5e1;
            }
            QLabel#pillOnline {
                background: #0e2c24;
                border: 1px solid #1a5c4a;
                border-radius: 10px;
                padding: 4px 10px;
                font-size: 12px;
                font-weight: 600;
                color: #6ee7b7;
            }
            QLabel#pillOffline {
                background: #2b1822;
                border: 1px solid #6b2b43;
                border-radius: 10px;
                padding: 4px 10px;
                font-size: 12px;
                font-weight: 600;
                color: #fda4af;
            }
            QLabel#pillLan {
                background: #0f2d3f;
                border: 1px solid #1d5d82;
                border-radius: 10px;
                padding: 4px 10px;
                font-size: 12px;
                font-weight: 600;
                color: #7dd3fc;
            }
            QLineEdit {
                background: #141c2d;
                border: 1px solid #25334f;
                border-radius: 10px;
                padding: 8px 12px;
                color: #f1f5f9;
            }
            QLineEdit:focus {
                border-color: #10b981;
            }
            QListWidget {
                background: transparent;
                border: none;
                outline: none;
            }
            QListWidget::item {
                background: #131b2b;
                border: 1px solid #1e2a42;
                border-radius: 12px;
                margin-bottom: 8px;
            }
            QListWidget::item:hover {
                background: #182338;
                border-color: #2d3f63;
            }
            QListWidget::item:selected {
                background: #182640;
                border: 1px solid #10b981;
            }
            QPushButton {
                background: #1b253b;
                color: #e2e8f0;
                border: 1px solid #2b3a59;
                border-radius: 10px;
                padding: 8px 14px;
                font-weight: 600;
            }
            QPushButton:hover {
                background: #23304d;
                border-color: #3d517a;
            }
            QPushButton:pressed {
                background: #161f33;
            }
            QPushButton:disabled {
                background: #111827;
                color: #556685;
                border-color: #1c2538;
            }
            QPushButton#primary {
                background: #0f9f73;
                border: 1px solid #1ec491;
                color: #ffffff;
            }
            QPushButton#primary:hover {
                background: #12b583;
            }
            QPushButton#powerOff {
                background: #1e283d;
                border: 1px solid #32415e;
                color: #cbd5e1;
            }
            QPushButton#powerOff:hover {
                background: #27344f;
                border-color: #465a82;
                color: #f8fafc;
            }
            QPushButton#danger {
                background: #9f2d49;
                border: 1px solid #c74666;
                color: #ffffff;
            }
            QPushButton#danger:hover {
                background: #b53656;
            }
            QPushButton#segment {
                background: #182136;
                border: 1px solid #273552;
                border-radius: 10px;
                padding: 10px 12px;
                font-size: 14px;
                font-weight: 700;
                min-width: 36px;
            }
            QPushButton#segment:hover {
                background: #212e4a;
                border-color: #3a4f7a;
            }
            QPushButton#segment:checked {
                background: #0f9f73;
                border-color: #2dd4a2;
                color: #ffffff;
            }
            QPushButton#deltaDown {
                background: #161e31;
                border: 1px solid #29334d;
                border-radius: 9px;
                padding: 7px 6px;
                font-size: 12px;
                font-weight: 700;
                color: #e99db2;
                min-width: 30px;
            }
            QPushButton#deltaDown:hover {
                background: #2a1b28;
                border-color: #b84b6b;
                color: #ffd8e2;
            }
            QPushButton#deltaUp {
                background: #161e31;
                border: 1px solid #243942;
                border-radius: 9px;
                padding: 7px 6px;
                font-size: 12px;
                font-weight: 700;
                color: #7de2c4;
                min-width: 30px;
            }
            QPushButton#deltaUp:hover {
                background: #122d2a;
                border-color: #10b981;
                color: #d6fff2;
            }
            QPushButton#toggleChip {
                background: #182136;
                border: 1px solid #273552;
                border-radius: 12px;
                padding: 12px 16px;
                font-size: 13px;
                font-weight: 600;
                text-align: left;
            }
            QPushButton#toggleChip:hover {
                background: #202c47;
                border-color: #3a4f7a;
            }
            QPushButton#toggleChip:checked {
                background: #10332b;
                border: 1px solid #10b981;
                color: #6ee7b7;
            }
            QPushButton#powerHero {
                border-radius: 12px;
                padding: 10px 20px;
                font-size: 14px;
                font-weight: 700;
                min-width: 130px;
            }
            QComboBox, QSpinBox {
                background: #182136;
                border: 1px solid #2a3958;
                border-radius: 10px;
                padding: 7px 12px;
                min-height: 20px;
                color: #e2e8f0;
            }
            QComboBox QAbstractItemView {
                background: #141c2d;
                border: 1px solid #2a3958;
                color: #e2e8f0;
                selection-background-color: #0f9f73;
                selection-color: #ffffff;
                outline: none;
            }
            QSlider::groove:horizontal {
                border: 1px solid #2a3958;
                background: #182136;
                height: 8px;
                border-radius: 4px;
            }
            QSlider::sub-page:horizontal {
                background: #0f9f73;
                border-radius: 4px;
            }
            QSlider::handle:horizontal {
                background: #34d399;
                border: 2px solid #0b0f17;
                width: 18px;
                height: 18px;
                margin: -6px 0;
                border-radius: 9px;
            }
            QScrollArea, QScrollArea > QWidget > QWidget {
                border: none;
                background: #0b0f17;
            }
            QScrollBar:vertical {
                background: #0b0f17;
                width: 8px;
                margin: 2px;
            }
            QScrollBar::handle:vertical {
                background: #24324d;
                border-radius: 4px;
                min-height: 24px;
            }
            QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {
                height: 0px;
            }
            QStatusBar {
                background: #090d14;
                border-top: 1px solid #1b2436;
                color: #8497b8;
            }
            """
        )

    def _build_ui(self) -> None:
        splitter = QSplitter(Qt.Orientation.Horizontal)
        splitter.setHandleWidth(1)
        self.setCentralWidget(splitter)

        # Left sidebar
        sidebar = QFrame()
        sidebar.setObjectName("sidebar")
        sidebar.setMinimumWidth(285)
        sidebar.setMaximumWidth(360)
        sb_layout = QVBoxLayout(sidebar)
        sb_layout.setContentsMargins(16, 18, 16, 16)
        sb_layout.setSpacing(12)

        brand_title = QLabel("Atomberg Home")
        brand_title.setStyleSheet("font-size: 20px; font-weight: 700; color: #f6f8ff;")
        brand_sub = QLabel("v2 API + Local LAN Control")
        brand_sub.setObjectName("muted")

        self.search_input = QLineEdit()
        self.search_input.setPlaceholderText("Search devices or rooms...")
        self.search_input.setClearButtonEnabled(True)

        sb_actions = QHBoxLayout()
        sb_actions.setSpacing(8)
        self.refresh_devices_btn = QPushButton("Refresh All")
        self.refresh_devices_btn.setObjectName("primary")
        self.load_analytics_btn = QPushButton("Load Usage")
        sb_actions.addWidget(self.refresh_devices_btn, 1)
        sb_actions.addWidget(self.load_analytics_btn)

        self.device_list = QListWidget()
        self.device_list.setSpacing(2)

        self.sidebar_footer = QLabel("Loading devices...")
        self.sidebar_footer.setObjectName("muted")
        self.sidebar_footer.setStyleSheet("font-size: 12px; color: #7e94c2;")

        sb_layout.addWidget(brand_title)
        sb_layout.addWidget(brand_sub)
        sb_layout.addWidget(self.search_input)
        sb_layout.addLayout(sb_actions)
        sb_layout.addWidget(self.device_list, 1)
        sb_layout.addWidget(self.sidebar_footer)

        # Right workspace
        right_container = QWidget()
        right_container.setObjectName("workspaceBg")
        right_outer = QVBoxLayout(right_container)
        right_outer.setContentsMargins(24, 20, 24, 18)
        right_outer.setSpacing(12)

        # Non-blocking inline error banner
        self.error_banner = QFrame()
        self.error_banner.setObjectName("errorBanner")
        self.error_banner.setVisible(False)
        banner_layout = QHBoxLayout(self.error_banner)
        banner_layout.setContentsMargins(14, 10, 10, 10)
        self.error_banner_label = QLabel()
        self.error_banner_label.setWordWrap(True)
        self.error_banner_label.setStyleSheet("color: #ffd4df; font-weight: 500;")
        dismiss_btn = QPushButton("Dismiss")
        dismiss_btn.clicked.connect(lambda: self.error_banner.setVisible(False))
        banner_layout.addWidget(self.error_banner_label, 1)
        banner_layout.addWidget(dismiss_btn)
        right_outer.addWidget(self.error_banner)

        scroll = QScrollArea()
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setWidgetResizable(True)
        scroll.viewport().setObjectName("workspaceBg")
        scroll_body = QWidget()
        scroll_body.setObjectName("workspaceBg")
        scroll_layout = QVBoxLayout(scroll_body)
        scroll_layout.setContentsMargins(0, 0, 6, 0)
        scroll_layout.setSpacing(16)
        scroll.setWidget(scroll_body)
        right_outer.addWidget(scroll, 1)

        # Workspace stack (empty vs active device)
        self.workspace_stack = QStackedWidget()
        scroll_layout.addWidget(self.workspace_stack)

        self.empty_page = self._build_empty_page()
        self.device_page = self._build_device_workspace()
        self.workspace_stack.addWidget(self.empty_page)
        self.workspace_stack.addWidget(self.device_page)

        splitter.addWidget(sidebar)
        splitter.addWidget(right_container)
        splitter.setStretchFactor(0, 0)
        splitter.setStretchFactor(1, 1)
        splitter.setSizes([310, 810])

        self.search_input.textChanged.connect(self._render_device_list)
        self.refresh_devices_btn.clicked.connect(self.load_devices)
        self.load_analytics_btn.clicked.connect(self.load_analytics)
        self.device_list.currentRowChanged.connect(self._on_device_row_changed)

    def _build_empty_page(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setAlignment(Qt.AlignmentFlag.AlignCenter)
        card = QFrame()
        card.setObjectName("card")
        card_layout = QVBoxLayout(card)
        card_layout.setContentsMargins(32, 32, 32, 32)
        card_layout.setSpacing(8)
        title = QLabel("Select a device")
        title.setStyleSheet("font-size: 20px; font-weight: 700;")
        title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        sub = QLabel("Pick any fan, water purifier, or smart lock from the sidebar to view live status and controls.")
        sub.setObjectName("muted")
        sub.setWordWrap(True)
        sub.setAlignment(Qt.AlignmentFlag.AlignCenter)
        card_layout.addWidget(title)
        card_layout.addWidget(sub)
        layout.addWidget(card)
        return page

    def _build_device_workspace(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(16)

        # Hero header card
        hero = QFrame()
        hero.setObjectName("heroCard")
        hero_layout = QVBoxLayout(hero)
        hero_layout.setContentsMargins(20, 18, 20, 18)
        hero_layout.setSpacing(12)

        top_row = QHBoxLayout()
        top_row.setSpacing(12)
        title_col = QVBoxLayout()
        title_col.setSpacing(4)
        self.selected_device_label = QLabel("No device selected")
        self.selected_device_label.setObjectName("heroTitle")
        self.selected_device_meta = QLabel("—")
        self.selected_device_meta.setObjectName("muted")
        title_col.addWidget(self.selected_device_label)
        title_col.addWidget(self.selected_device_meta)

        self.power_btn = QPushButton("Power: OFF")
        self.power_btn.setObjectName("powerHero")
        self.refresh_state_btn = QPushButton("Refresh")
        top_row.addLayout(title_col, 1)
        top_row.addWidget(self.refresh_state_btn)
        top_row.addWidget(self.power_btn)

        pills_row = QHBoxLayout()
        pills_row.setSpacing(8)
        self.online_pill = QLabel("Online")
        self.online_pill.setObjectName("pill")
        self.transport_pill = QLabel("Cloud API")
        self.transport_pill.setObjectName("pill")
        self.analytics_pill = QLabel("Usage: Not loaded")
        self.analytics_pill.setObjectName("pill")
        self.transport_combo = QComboBox()
        for key, label in TRANSPORT_OPTIONS:
            self.transport_combo.addItem(label, key)

        pills_row.addWidget(self.online_pill)
        pills_row.addWidget(self.transport_pill)
        pills_row.addWidget(self.analytics_pill)
        pills_row.addStretch(1)
        self.transport_label = QLabel("Route:")
        self.transport_label.setObjectName("muted")
        pills_row.addWidget(self.transport_label)
        pills_row.addWidget(self.transport_combo)

        hero_layout.addLayout(top_row)
        hero_layout.addLayout(pills_row)
        layout.addWidget(hero)

        # Device-specific control panels
        self.device_controls_stack = QStackedWidget()
        self.fan_panel = self._build_fan_panel()
        self.purifier_panel = self._build_purifier_panel()
        self.lock_panel = self._build_lock_panel()
        self.device_controls_stack.addWidget(self.fan_panel)
        self.device_controls_stack.addWidget(self.purifier_panel)
        self.device_controls_stack.addWidget(self.lock_panel)
        layout.addWidget(self.device_controls_stack)
        layout.addStretch(1)

        self.refresh_state_btn.clicked.connect(self.refresh_selected_state)
        self.power_btn.clicked.connect(self.toggle_power)
        self.transport_combo.currentIndexChanged.connect(self._update_transport_pill)

        return page

    @staticmethod
    def _make_card(title: str) -> tuple[QFrame, QVBoxLayout]:
        card = QFrame()
        card.setObjectName("card")
        layout = QVBoxLayout(card)
        layout.setContentsMargins(18, 16, 18, 18)
        layout.setSpacing(12)
        header = QLabel(title)
        header.setObjectName("sectionTitle")
        layout.addWidget(header)
        return card, layout

    def _build_fan_panel(self) -> QWidget:
        panel = QWidget()
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(14)

        # Speed card (one-click 1..6 segmented buttons + one-click relative speedDelta strip)
        speed_card, speed_layout = self._make_card("Fan Speed")
        speed_top = QHBoxLayout()
        speed_top.setSpacing(8)
        self.speed_group = QButtonGroup(self)
        self.speed_group.setExclusive(True)
        self.speed_buttons: dict[int, QPushButton] = {}
        for spd in range(1, 7):
            btn = QPushButton(str(spd))
            btn.setObjectName("segment")
            btn.setCheckable(True)
            btn.clicked.connect(lambda _checked=False, s=spd: self.send_command({"speed": s}))
            self.speed_group.addButton(btn, spd)
            self.speed_buttons[spd] = btn
            speed_top.addWidget(btn, 1)

        self.speed_readout = QLabel("Speed 1")
        self.speed_readout.setObjectName("pill")
        speed_top.addSpacing(6)
        speed_top.addWidget(self.speed_readout)

        self.speed_delta_container = QWidget()
        speed_delta_row = QHBoxLayout(self.speed_delta_container)
        speed_delta_row.setContentsMargins(0, 2, 0, 0)
        speed_delta_row.setSpacing(6)
        delta_hint = QLabel("Step:")
        delta_hint.setObjectName("muted")
        speed_delta_row.addWidget(delta_hint)

        self.speed_delta_buttons: dict[int, QPushButton] = {}
        for delta in SPEED_DELTA_OPTIONS:
            if delta == 1:
                sep = QLabel("·")
                sep.setObjectName("muted")
                sep.setAlignment(Qt.AlignmentFlag.AlignCenter)
                speed_delta_row.addWidget(sep)
            label = f"+{delta}" if delta > 0 else str(delta)
            btn = QPushButton(label)
            btn.setObjectName("deltaUp" if delta > 0 else "deltaDown")
            action = "Increase" if delta > 0 else "Decrease"
            btn.setToolTip(f"{action} speed by {abs(delta)} (speedDelta: {delta})")
            btn.clicked.connect(lambda _checked=False, d=delta: self.send_command({"speedDelta": d}))
            self.speed_delta_buttons[delta] = btn
            speed_delta_row.addWidget(btn, 1)

        speed_layout.addLayout(speed_top)
        speed_layout.addWidget(self.speed_delta_container)

        # Modes & Timer card
        modes_card, modes_layout = self._make_card("Modes & Timer")
        toggles_row = QHBoxLayout()
        toggles_row.setSpacing(10)
        self.sleep_btn = QPushButton("Sleep Mode: OFF")
        self.sleep_btn.setObjectName("toggleChip")
        self.sleep_btn.setCheckable(True)
        self.led_btn = QPushButton("LED Light: OFF")
        self.led_btn.setObjectName("toggleChip")
        self.led_btn.setCheckable(True)
        self.rev_btn = QPushButton("Reverse Mode: OFF")
        self.rev_btn.setObjectName("toggleChip")
        self.rev_btn.setCheckable(True)
        self.buzzer_btn = QPushButton("Buzzer: OFF")
        self.buzzer_btn.setObjectName("toggleChip")
        self.buzzer_btn.setCheckable(True)
        toggles_row.addWidget(self.sleep_btn, 1)
        toggles_row.addWidget(self.led_btn, 1)
        toggles_row.addWidget(self.rev_btn, 1)
        toggles_row.addWidget(self.buzzer_btn, 1)

        timer_row = QHBoxLayout()
        timer_row.setSpacing(8)
        timer_lbl = QLabel("Timer:")
        timer_lbl.setObjectName("muted")
        timer_row.addWidget(timer_lbl)
        self.timer_group = QButtonGroup(self)
        self.timer_group.setExclusive(True)
        self.timer_buttons: dict[int, QPushButton] = {}
        for slot, text in [(0, "Off"), (1, "1h"), (2, "2h"), (3, "3h"), (4, "6h")]:
            btn = QPushButton(text)
            btn.setObjectName("segment")
            btn.setCheckable(True)
            btn.clicked.connect(lambda _checked=False, v=slot: self.send_command({"timer": v}))
            self.timer_group.addButton(btn, slot)
            self.timer_buttons[slot] = btn
            timer_row.addWidget(btn, 1)

        modes_layout.addLayout(toggles_row)
        modes_layout.addLayout(timer_row)

        # Light Brightness & Colour card (shown only on supported series)
        self.light_card, light_layout = self._make_card("Light Brightness & Colour")
        bright_row = QHBoxLayout()
        bright_row.setSpacing(10)
        self.brightness_slider = QSlider(Qt.Orientation.Horizontal)
        self.brightness_slider.setRange(10, 100)
        self.brightness_slider.setValue(50)
        self.brightness_value = QLabel("50%")
        self.brightness_value.setMinimumWidth(42)
        bright_row.addWidget(QLabel("Brightness"))
        bright_row.addWidget(self.brightness_slider, 1)
        bright_row.addWidget(self.brightness_value)
        for preset in (25, 50, 75, 100):
            pbtn = QPushButton(f"{preset}%")
            pbtn.clicked.connect(lambda _checked=False, p=preset: self.send_command({"brightness": p}))
            bright_row.addWidget(pbtn)

        color_row = QHBoxLayout()
        color_row.setSpacing(8)
        color_lbl = QLabel("Colour:")
        color_lbl.setObjectName("muted")
        color_row.addWidget(color_lbl)
        self.color_group = QButtonGroup(self)
        self.color_group.setExclusive(True)
        self.color_buttons: dict[str, QPushButton] = {}
        for mode_val, label in [("warm", "Warm"), ("cool", "Cool"), ("daylight", "Daylight")]:
            btn = QPushButton(label)
            btn.setObjectName("segment")
            btn.setCheckable(True)
            btn.clicked.connect(lambda _checked=False, m=mode_val: self.send_command({"light_mode": m}))
            self.color_group.addButton(btn)
            self.color_buttons[mode_val] = btn
            color_row.addWidget(btn, 1)

        light_layout.addLayout(bright_row)
        light_layout.addLayout(color_row)

        layout.addWidget(speed_card)
        layout.addWidget(modes_card)
        layout.addWidget(self.light_card)

        self.sleep_btn.clicked.connect(self.toggle_sleep)
        self.led_btn.clicked.connect(self.toggle_led)
        self.rev_btn.clicked.connect(self.toggle_reverse)
        self.buzzer_btn.clicked.connect(self.toggle_buzzer)
        self.brightness_slider.valueChanged.connect(self._on_brightness_preview)
        self.brightness_slider.sliderReleased.connect(
            lambda: self.send_command({"brightness": int(self.brightness_slider.value())})
        )

        return panel

    def _build_purifier_panel(self) -> QWidget:
        panel = QWidget()
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(14)

        telemetry_card, telemetry_layout = self._make_card("Water Quality & Diagnostics")
        self.purifier_telemetry_label = QLabel("TDS & fault status unavailable")
        self.purifier_telemetry_label.setWordWrap(True)
        telemetry_layout.addWidget(self.purifier_telemetry_label)

        controls_card, controls_layout = self._make_card("Purification Controls (Cloud API)")
        mode_grid = QGridLayout()
        mode_grid.setSpacing(8)
        self.purifier_mode_group = QButtonGroup(self)
        self.purifier_mode_group.setExclusive(True)
        self.purifier_mode_buttons: dict[int, QPushButton] = {}
        for idx, (val, label) in enumerate(PURIFIER_MODES):
            short = label.split(" - ", 1)[1]
            btn = QPushButton(short)
            btn.setObjectName("segment")
            btn.setCheckable(True)
            btn.clicked.connect(lambda _checked=False, m=val: self.send_command({"mode": m}, force_cloud=True))
            self.purifier_mode_group.addButton(btn, val)
            self.purifier_mode_buttons[val] = btn
            mode_grid.addWidget(btn, idx // 3, idx % 3)

        extra_grid = QGridLayout()
        extra_grid.setSpacing(10)
        self.purifier_fallback_combo = QComboBox()
        for value, label in PURIFIER_FALLBACK_MODES:
            self.purifier_fallback_combo.addItem(label, value)
        self.purifier_fallback_btn = QPushButton("Set Fallback")
        self.purifier_tds_spin = QSpinBox()
        self.purifier_tds_spin.setRange(100, 300)
        self.purifier_tds_spin.setValue(200)
        self.purifier_tds_btn = QPushButton("Set TDS")
        self.purifier_idle_btn = QPushButton("Idle Sleep: OFF")
        self.purifier_idle_btn.setObjectName("toggleChip")
        self.purifier_idle_btn.setCheckable(True)

        extra_grid.addWidget(QLabel("Fallback Mode:"), 0, 0)
        extra_grid.addWidget(self.purifier_fallback_combo, 0, 1)
        extra_grid.addWidget(self.purifier_fallback_btn, 0, 2)
        extra_grid.addWidget(QLabel("TDS Threshold (ppm):"), 1, 0)
        extra_grid.addWidget(self.purifier_tds_spin, 1, 1)
        extra_grid.addWidget(self.purifier_tds_btn, 1, 2)
        extra_grid.addWidget(self.purifier_idle_btn, 2, 0, 1, 3)

        controls_layout.addLayout(mode_grid)
        controls_layout.addLayout(extra_grid)

        layout.addWidget(telemetry_card)
        layout.addWidget(controls_card)

        self.purifier_fallback_btn.clicked.connect(
            lambda: self.send_command({"fallback_mode": int(self.purifier_fallback_combo.currentData())}, force_cloud=True)
        )
        self.purifier_tds_btn.clicked.connect(
            lambda: self.send_command({"tds_threshold": int(self.purifier_tds_spin.value())}, force_cloud=True)
        )
        self.purifier_idle_btn.clicked.connect(self.toggle_purifier_idle_sleep)

        return panel

    def _build_lock_panel(self) -> QWidget:
        panel = QWidget()
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(14)

        info_card, info_layout = self._make_card("Smart Lock Status (Read-Only)")
        self.lock_info_label = QLabel("Lock status unavailable")
        self.lock_info_label.setWordWrap(True)
        info_layout.addWidget(self.lock_info_label)

        pin_card, pin_layout = self._make_card("Temporary Guest PIN")
        pin_row = QHBoxLayout()
        pin_row.setSpacing(10)
        self.lock_hours_label = QLabel("Validity (hours):")
        self.lock_hours_spin = QSpinBox()
        self.lock_hours_spin.setRange(1, 24)
        self.lock_hours_spin.setValue(4)
        self.lock_pin_btn = QPushButton("Generate Guest PIN")
        self.lock_pin_btn.setObjectName("primary")
        self.lock_copy_btn = QPushButton("Copy PIN")
        self.lock_copy_btn.setEnabled(False)
        pin_row.addWidget(self.lock_hours_label)
        pin_row.addWidget(self.lock_hours_spin)
        pin_row.addWidget(self.lock_pin_btn)
        pin_row.addWidget(self.lock_copy_btn)
        pin_row.addStretch(1)

        self.lock_pin_result = QLabel("No PIN generated yet")
        self.lock_pin_result.setStyleSheet("font-size: 16px; font-weight: 700; color: #7ef7d4;")
        pin_layout.addLayout(pin_row)
        pin_layout.addWidget(self.lock_pin_result)

        layout.addWidget(info_card)
        layout.addWidget(pin_card)

        self.lock_pin_btn.clicked.connect(self.generate_lock_pin)
        self.lock_copy_btn.clicked.connect(self._copy_lock_pin)

        return panel

    def _on_brightness_preview(self, value: int) -> None:
        self.brightness_value.setText(f"{value}%")

    def _show_error(self, message: str) -> None:
        self.error_banner_label.setText(message)
        self.error_banner.setVisible(True)
        self.status.showMessage("Request failed", 5000)

    def _clear_error(self) -> None:
        self.error_banner.setVisible(False)

    def _run_async(
        self,
        message: str,
        fn: Callable[[], Any],
        on_success: Callable[[Any], None],
        *,
        on_done: Optional[Callable[[], None]] = None,
    ) -> None:
        self.status.showMessage(message)
        worker = ApiWorker(fn, self)
        self._active_workers.add(worker)

        def _cleanup() -> None:
            self._active_workers.discard(worker)
            worker.deleteLater()
            if on_done:
                on_done()

        def _handle_ok(result: Any) -> None:
            self._clear_error()
            self.status.showMessage("Done", 2500)
            on_success(result)
            _cleanup()

        def _handle_err(err: str) -> None:
            self._show_error(err)
            _cleanup()

        worker.succeeded.connect(_handle_ok)
        worker.failed.connect(_handle_err)
        worker.start()

    def _supported_command_names(self) -> set[str]:
        if not self.selected_device:
            return set()
        raw = self.selected_device.get("supported_commands")
        if not isinstance(raw, list):
            return set()
        return {
            str(entry["command"])
            for entry in raw
            if isinstance(entry, dict) and entry.get("command")
        }

    def _device_type_for(self, device: Optional[Dict[str, Any]]) -> str:
        if not device:
            return "fan"
        dtype = device.get("device_type")
        if isinstance(dtype, str) and dtype:
            return dtype
        series = str(device.get("series", ""))
        if series.startswith("W"):
            return "water_purifier"
        if series in {"G1", "smart_lock_black"}:
            return "lock"
        return "fan"

    def _selected_device_type(self) -> str:
        return self._device_type_for(self.selected_device)

    def _selected_device_id(self) -> str:
        if not self.selected_device or not self.selected_device.get("device_id"):
            raise RuntimeError("No device selected")
        return str(self.selected_device["device_id"])

    def _summarize_device_state(self, device: Dict[str, Any], state: Dict[str, Any]) -> str:
        dtype = self._device_type_for(device)
        if not state:
            return "No state"
        if state.get("is_online") is False:
            return "Offline"
        if dtype == "water_purifier":
            tds = state.get("tank_tds")
            return f"TDS {tds} ppm" if tds is not None else f"Mode {state.get('mode', '-')}"
        if dtype == "lock":
            bat = state.get("battery")
            return f"Battery {bat}%" if bat is not None else "Lock"
        power = bool(state.get("power", False))
        speed = int(state.get("last_recorded_speed", 1) or 1)
        return f"On · Speed {speed}" if power else f"Off · Speed {speed}"

    def _render_device_list(self) -> None:
        query = self.search_input.text().strip().lower()
        selected_id = str(self.selected_device.get("device_id", "")) if self.selected_device else ""

        self.device_list.blockSignals(True)
        self.device_list.clear()
        self.filtered_devices = []
        row_to_select = -1

        for device in self.devices:
            name = str(device.get("name") or device.get("device_id") or "Unnamed Device")
            room = str(device.get("room") or "Unknown Room")
            series = str(device.get("series") or "?")
            dev_id = str(device.get("device_id") or "")
            haystack = f"{name} {room} {series} {dev_id}".lower()
            if query and query not in haystack:
                continue

            self.filtered_devices.append(device)
            state = self.states_by_id.get(dev_id, {})
            is_online = state.get("is_online") if isinstance(state.get("is_online"), bool) else None
            has_lan = bool(self.client.get_local_ip(dev_id)) if self._device_type_for(device) == "fan" else False

            item = QListWidgetItem()
            item.setData(Qt.ItemDataRole.UserRole, device)
            card = DeviceCardWidget()
            card.update_content(
                name=name,
                room=room,
                series=series,
                summary=self._summarize_device_state(device, state),
                is_online=is_online,
                has_lan=has_lan,
            )
            item.setSizeHint(card.sizeHint().expandedTo(QSize(0, 64)))
            self.device_list.addItem(item)
            self.device_list.setItemWidget(item, card)

            if dev_id == selected_id:
                row_to_select = self.device_list.count() - 1

        if row_to_select < 0 and self.device_list.count() > 0:
            row_to_select = 0

        if row_to_select >= 0:
            self.device_list.setCurrentRow(row_to_select)
        self.device_list.blockSignals(False)

        if row_to_select >= 0:
            self._on_device_row_changed(row_to_select)
        else:
            self.selected_device = None
            self.workspace_stack.setCurrentWidget(self.empty_page)

        lan_count = sum(
            1
            for d in self.devices
            if self._device_type_for(d) == "fan" and self.client.get_local_ip(str(d.get("device_id", "")))
        )
        self.sidebar_footer.setText(f"{len(self.devices)} device(s) · {lan_count} LAN ready")

    def _refresh_sidebar_cards_in_place(self) -> None:
        lan_count = 0
        for row in range(self.device_list.count()):
            item = self.device_list.item(row)
            device = item.data(Qt.ItemDataRole.UserRole) if item else None
            card = self.device_list.itemWidget(item) if item else None
            if not isinstance(device, dict) or not isinstance(card, DeviceCardWidget):
                continue
            dev_id = str(device.get("device_id", ""))
            state = self.states_by_id.get(dev_id, {})
            is_online = state.get("is_online") if isinstance(state.get("is_online"), bool) else None
            has_lan = bool(self.client.get_local_ip(dev_id)) if self._device_type_for(device) == "fan" else False
            if has_lan:
                lan_count += 1
            card.update_content(
                name=str(device.get("name") or dev_id or "Unnamed Device"),
                room=str(device.get("room") or "Unknown Room"),
                series=str(device.get("series") or "?"),
                summary=self._summarize_device_state(device, state),
                is_online=is_online,
                has_lan=has_lan,
            )
        self.sidebar_footer.setText(f"{len(self.devices)} device(s) · {lan_count} LAN ready")

    def _on_device_row_changed(self, row: int) -> None:
        if row < 0 or row >= self.device_list.count():
            self.selected_device = None
            self.workspace_stack.setCurrentWidget(self.empty_page)
            return
        item = self.device_list.item(row)
        device = item.data(Qt.ItemDataRole.UserRole) if item else None
        if not isinstance(device, dict):
            return

        self.selected_device = device
        dev_id = str(device.get("device_id", ""))
        name = str(device.get("name") or dev_id or "Unnamed Device")
        room = str(device.get("room") or "Unknown Room")
        model = str(device.get("model") or "").strip()
        series = str(device.get("series") or "?")
        meta_parts = [room]
        if model:
            meta_parts.append(model)
        meta_parts.append(f"Series {series}")
        meta_parts.append(dev_id)

        self.selected_device_label.setText(name)
        self.selected_device_meta.setText("  ·  ".join(meta_parts))
        self._configure_controls_for_device()

        cached_state = self.states_by_id.get(dev_id)
        if cached_state:
            self._apply_state_to_controls(cached_state)
        else:
            self._apply_state_to_controls({})

        self._apply_analytics_pill(self.analytics_cache.get(dev_id))
        self._update_transport_pill()
        self.workspace_stack.setCurrentWidget(self.device_page)

    def open_selected_device(self) -> None:
        self._on_device_row_changed(self.device_list.currentRow())

    def _configure_controls_for_device(self) -> None:
        dtype = self._selected_device_type()
        if dtype == "water_purifier":
            self.power_btn.setVisible(False)
            self.transport_label.setVisible(False)
            self.transport_combo.setVisible(False)
            self.device_controls_stack.setCurrentWidget(self.purifier_panel)
            return
        if dtype == "lock":
            self.power_btn.setVisible(False)
            self.transport_label.setVisible(False)
            self.transport_combo.setVisible(False)
            self.device_controls_stack.setCurrentWidget(self.lock_panel)
            is_sl1 = str((self.selected_device or {}).get("series", "")) == "smart_lock_black"
            self.lock_hours_label.setVisible(is_sl1)
            self.lock_hours_spin.setVisible(is_sl1)
            self.lock_pin_result.setText("No PIN generated yet")
            self.lock_copy_btn.setEnabled(False)
            self._last_generated_otp = ""
            return

        self.power_btn.setVisible(True)
        self.transport_label.setVisible(True)
        self.transport_combo.setVisible(True)
        self.device_controls_stack.setCurrentWidget(self.fan_panel)

        supported = self._supported_command_names()
        has_speed_delta = not supported or "speedDelta" in supported
        has_brightness = "brightness" in supported
        has_color = "light_mode" in supported

        self.speed_delta_container.setVisible(has_speed_delta)
        self.rev_btn.setVisible("rev_mode" in supported)
        self.buzzer_btn.setVisible("buzzer_status" in supported)
        self.light_card.setVisible(has_brightness or has_color)
        self.brightness_slider.setEnabled(has_brightness)
        for btn in self.color_buttons.values():
            btn.setEnabled(has_color)

    def _update_transport_pill(self) -> None:
        if not self.selected_device:
            return
        dtype = self._selected_device_type()
        if dtype != "fan":
            self.transport_pill.setText("Cloud API")
            self.transport_pill.setObjectName("pill")
            self._repolish(self.transport_pill)
            return

        dev_id = str(self.selected_device.get("device_id", ""))
        local_ip = self.client.get_local_ip(dev_id)
        mode = str(self.transport_combo.currentData() or "auto")
        if mode == "cloud":
            self.transport_pill.setText("Cloud API")
            self.transport_pill.setObjectName("pill")
        elif local_ip:
            self.transport_pill.setText(f"LAN · {local_ip}")
            self.transport_pill.setObjectName("pillLan")
        elif mode == "lan":
            self.transport_pill.setText("LAN · Waiting for beacon")
            self.transport_pill.setObjectName("pillOffline")
        else:
            self.transport_pill.setText("Cloud fallback (no LAN beacon)")
            self.transport_pill.setObjectName("pill")
        self._repolish(self.transport_pill)

    @staticmethod
    def _repolish(widget: QWidget) -> None:
        widget.style().unpolish(widget)
        widget.style().polish(widget)
        widget.update()

    def _extract_device_state(self, response: Dict[str, Any], device_id: str) -> Dict[str, Any]:
        message = response.get("message")
        if not isinstance(message, dict):
            raise RuntimeError("Unexpected state response format")
        device_state = message.get("device_state")
        if isinstance(device_state, list):
            for item in device_state:
                if isinstance(item, dict) and item.get("device_id") == device_id:
                    return item
            if device_state and isinstance(device_state[0], dict):
                return device_state[0]
        if isinstance(device_state, dict):
            return device_state
        raise RuntimeError("Device state not found")

    def _apply_state_to_controls(self, state: Dict[str, Any]) -> None:
        self.current_state = dict(state)
        dtype = self._selected_device_type()
        is_online = state.get("is_online")

        if is_online is True:
            self.online_pill.setText("● Online")
            self.online_pill.setObjectName("pillOnline")
        elif is_online is False:
            self.online_pill.setText("● Offline")
            self.online_pill.setObjectName("pillOffline")
        else:
            self.online_pill.setText("● Unknown")
            self.online_pill.setObjectName("pill")
        self._repolish(self.online_pill)

        if dtype == "water_purifier":
            mode = state.get("mode")
            fallback = state.get("fallback_mode")
            idle_sleep = int(state.get("idle_sleep", 0) or 0)
            tds_threshold = state.get("tds_threshold")
            input_tds = state.get("input_tds")
            tank_tds = state.get("tank_tds")
            choke = state.get("choking_faults") or {}
            sys_fault = state.get("system_faults") or {}
            choke_ok = "Healthy" if choke.get("healthy", True) else ", ".join(choke.get("codes", []))
            sys_ok = "Healthy" if sys_fault.get("healthy", True) else ", ".join(sys_fault.get("codes", []))

            self.purifier_telemetry_label.setText(
                f"Input TDS: {input_tds if input_tds is not None else '-'} ppm   ·   "
                f"Tank TDS: {tank_tds if tank_tds is not None else '-'} ppm\n"
                f"Choking: {choke_ok}   ·   System: {sys_ok}"
            )
            if mode is not None and int(mode) in self.purifier_mode_buttons:
                self.purifier_mode_buttons[int(mode)].setChecked(True)
            if fallback is not None:
                idx = self.purifier_fallback_combo.findData(int(fallback))
                if idx >= 0:
                    self.purifier_fallback_combo.setCurrentIndex(idx)
            if isinstance(tds_threshold, (int, float)):
                self.purifier_tds_spin.setValue(max(100, min(300, int(tds_threshold))))
            self.purifier_idle_btn.setChecked(bool(idle_sleep))
            self.purifier_idle_btn.setText(f"Idle Sleep: {'ON' if idle_sleep else 'OFF'}")
            return

        if dtype == "lock":
            battery = state.get("battery")
            unlocks = state.get("n_unlocks")
            fw = state.get("esp_fw_version")
            settings = state.get("settings") if isinstance(state.get("settings"), dict) else {}
            settings_parts = [f"{k}: {v}" for k, v in settings.items()]
            self.lock_info_label.setText(
                f"Battery: {f'{battery}%' if battery is not None else '-'}   ·   "
                f"Total Unlocks: {unlocks if unlocks is not None else '-'}   ·   "
                f"Firmware: {fw or '-'}\n"
                + ("Settings: " + ", ".join(settings_parts) if settings_parts else "No settings reported")
            )
            return

        power = bool(state.get("power", False))
        speed = max(1, min(6, int(state.get("last_recorded_speed", 1) or 1)))
        sleep = bool(state.get("sleep_mode", False))
        led = bool(state.get("led", False))
        timer_hours = int(state.get("timer_hours", 0) or 0)
        brightness = state.get("last_recorded_brightness")
        color = state.get("last_recorded_color")
        rev_mode = bool(state.get("rev_mode", False))
        buzzer = bool(state.get("buzzer_status", False))

        self.power_btn.setText("Power: ON" if power else "Power: OFF")
        self.power_btn.setObjectName("primary" if power else "powerOff")
        self._repolish(self.power_btn)

        if speed in self.speed_buttons:
            self.speed_buttons[speed].setChecked(True)
        self.speed_readout.setText(f"Speed {speed}")

        self.sleep_btn.setChecked(sleep)
        self.sleep_btn.setText(f"Sleep Mode: {'ON' if sleep else 'OFF'}")
        self.led_btn.setChecked(led)
        self.led_btn.setText(f"LED Light: {'ON' if led else 'OFF'}")
        self.rev_btn.setChecked(rev_mode)
        self.rev_btn.setText(f"Reverse Mode: {'ON' if rev_mode else 'OFF'}")
        self.buzzer_btn.setChecked(buzzer)
        self.buzzer_btn.setText(f"Buzzer: {'ON' if buzzer else 'OFF'}")

        timer_slot = timer_hours if timer_hours in self.timer_buttons else 0
        self.timer_buttons[timer_slot].setChecked(True)

        if isinstance(brightness, (int, float)):
            b_val = max(10, min(100, int(brightness)))
            self.brightness_slider.setValue(b_val)
            self.brightness_value.setText(f"{b_val}%")

        if isinstance(color, str) and color in self.color_buttons:
            self.color_buttons[color].setChecked(True)

    def _apply_analytics_pill(self, row: Optional[Dict[str, Any]]) -> None:
        if self._selected_device_type() == "lock":
            self.analytics_pill.setText("No lock analytics")
            return
        if not row:
            self.analytics_pill.setText("Usage: Click 'Load Usage'")
            return
        if "power_consumption" in row or "runtime" in row:
            kwh = row.get("power_consumption")
            hrs = row.get("runtime")
            kwh_txt = f"{kwh:.1f} kWh" if isinstance(kwh, (int, float)) else "-"
            hrs_txt = f"{hrs:,.0f}h" if isinstance(hrs, (int, float)) else "-"
            self.analytics_pill.setText(f"{kwh_txt} · {hrs_txt}")
        elif "water_saved_liters" in row or "uv_runtime_hours" in row:
            liters = row.get("water_saved_liters")
            uv = row.get("uv_runtime_hours")
            l_txt = f"{liters:.0f}L saved" if isinstance(liters, (int, float)) else "-"
            uv_txt = f"{uv:.0f}h UV" if isinstance(uv, (int, float)) else "-"
            self.analytics_pill.setText(f"{l_txt} · {uv_txt}")
        else:
            self.analytics_pill.setText("Usage: N/A")

    def load_devices(self) -> None:
        self.refresh_devices_btn.setEnabled(False)

        def _fetch_all() -> tuple[list[Dict[str, Any]], Dict[str, Dict[str, Any]]]:
            dev_res = self.client.list_devices()
            raw_list = dev_res.get("message", {}).get("devices_list", [])
            devices = [d for d in raw_list if isinstance(d, dict)] if isinstance(raw_list, list) else []

            states: Dict[str, Dict[str, Any]] = {}
            try:
                st_res = self.client.get_device_state("all")
                raw_states = st_res.get("message", {}).get("device_state", [])
                entries = raw_states if isinstance(raw_states, list) else [raw_states]
                for entry in entries:
                    if isinstance(entry, dict) and isinstance(entry.get("device_id"), str):
                        states[entry["device_id"]] = entry
            except Exception:
                pass
            return devices, states

        def _on_ok(payload: tuple[list[Dict[str, Any]], Dict[str, Dict[str, Any]]]) -> None:
            devices, states = payload
            self.devices = devices
            self.states_by_id.update(states)
            self._render_device_list()
            self.status.showMessage(f"Loaded {len(self.devices)} device(s)", 3500)

        self._run_async(
            "Refreshing devices & states...",
            _fetch_all,
            _on_ok,
            on_done=lambda: self.refresh_devices_btn.setEnabled(True),
        )

    def refresh_selected_state(self) -> None:
        if not self.selected_device:
            return
        device_id = self._selected_device_id()

        def _on_ok(result: Dict[str, Any]) -> None:
            state = self._extract_device_state(result, device_id)
            self.states_by_id[device_id] = state
            if self.selected_device and self.selected_device.get("device_id") == device_id:
                self._apply_state_to_controls(state)
            self._refresh_sidebar_cards_in_place()

        self._run_async(
            "Fetching latest state...",
            lambda: self.client.get_device_state(device_id),
            _on_ok,
        )

    def load_analytics(self) -> None:
        self.load_analytics_btn.setEnabled(False)

        def _on_ok(result: Dict[str, Any]) -> None:
            rows = result.get("message", {}).get("device_state", [])
            if isinstance(rows, list):
                for row in rows:
                    if isinstance(row, dict) and row.get("device_id"):
                        self.analytics_cache[str(row["device_id"])] = row
            if self.selected_device:
                self._apply_analytics_pill(
                    self.analytics_cache.get(str(self.selected_device.get("device_id", "")))
                )
            self.status.showMessage("Usage analytics loaded", 3500)

        self._run_async(
            "Fetching usage analytics...",
            lambda: self.client.get_device_analytics("all"),
            _on_ok,
            on_done=lambda: self.load_analytics_btn.setEnabled(True),
        )

    def _sync_udp_live_state(self) -> None:
        """Sync live LAN availability and UDP state broadcasts into the UI."""
        changed_state = False
        for device in self.devices:
            if self._device_type_for(device) != "fan":
                continue
            dev_id = str(device.get("device_id", ""))
            udp_state = self.client.get_udp_state(dev_id)
            if udp_state:
                existing = self.states_by_id.get(dev_id, {})
                if int(udp_state.get("ts_epoch_seconds", 0)) > int(existing.get("ts_epoch_seconds", 0)):
                    merged = {**existing, **udp_state}
                    self.states_by_id[dev_id] = merged
                    changed_state = True
                    if self.selected_device and self.selected_device.get("device_id") == dev_id:
                        self._apply_state_to_controls(merged)

        self._refresh_sidebar_cards_in_place()
        if self.selected_device:
            self._update_transport_pill()
        if changed_state:
            self.status.showMessage("Live state synced from LAN UDP", 2000)

    def send_command(self, command: Dict[str, Any], force_cloud: bool = False) -> None:
        if not self.selected_device:
            return
        device_id = self._selected_device_id()
        allow_udp = not force_cloud and self._selected_device_type() == "fan"
        transport = "cloud" if not allow_udp else str(self.transport_combo.currentData() or "auto")

        # Apply optimistic state immediately for snappy UX.
        base_state = dict(self.states_by_id.get(device_id) or self.current_state)
        updated_state = dict(base_state)
        for key, value in command.items():
            if key == "power":
                updated_state["power"] = bool(value)
            elif key == "speed":
                updated_state["last_recorded_speed"] = int(value)
            elif key == "speedDelta":
                cur = int(updated_state.get("last_recorded_speed", 1) or 1)
                updated_state["last_recorded_speed"] = max(1, min(6, cur + int(value)))
            elif key == "sleep":
                updated_state["sleep_mode"] = bool(value)
            elif key == "led":
                updated_state["led"] = bool(value)
            elif key == "timer":
                updated_state["timer_hours"] = int(value)
            elif key == "brightness":
                updated_state["last_recorded_brightness"] = int(value)
            elif key == "light_mode":
                updated_state["last_recorded_color"] = str(value)
            elif key == "rev_mode":
                updated_state["rev_mode"] = bool(value)
            elif key == "buzzer_status":
                updated_state["buzzer_status"] = bool(value)
            elif key in {"mode", "fallback_mode", "idle_sleep", "tds_threshold"}:
                updated_state[key] = int(value)
        updated_state["ts_epoch_seconds"] = int(time.time())

        self.states_by_id[device_id] = updated_state
        self._apply_state_to_controls(updated_state)
        self._refresh_sidebar_cards_in_place()

        def _on_ok(result: Dict[str, Any]) -> None:
            via = result.get("_transport", transport)
            target_ip = result.get("target_ip")
            if via == "lan" and isinstance(target_ip, str):
                self.status.showMessage(f"Sent via LAN UDP ({target_ip})", 3000)
            else:
                self.status.showMessage("Sent via Cloud API", 3000)

        self._run_async(
            "Sending command...",
            lambda: self.client.send_smart_command(
                device_id,
                command,
                transport=transport,
                allow_udp=allow_udp,
            ),
            _on_ok,
        )

    def generate_lock_pin(self) -> None:
        if not self.selected_device:
            return
        device_id = self._selected_device_id()
        series = str(self.selected_device.get("series", ""))
        start_time: Optional[int] = None
        end_time: Optional[int] = None
        if series == "smart_lock_black":
            start_time = int(time.time())
            end_time = start_time + int(self.lock_hours_spin.value()) * 3600

        def _on_ok(result: Dict[str, Any]) -> None:
            data = result.get("message", {}).get("data", {})
            if isinstance(data, dict) and data.get("otp"):
                otp = str(data.get("otp"))
                start_ts = data.get("validStartTime")
                end_ts = data.get("validEndTime")
                self._last_generated_otp = otp
                self.lock_copy_btn.setEnabled(True)
                self.lock_pin_result.setText(f"PIN: {otp}   (valid {start_ts} -> {end_ts})")
            else:
                self.lock_pin_result.setText(json.dumps(result.get("message", {})))

        self._run_async(
            "Generating guest PIN...",
            lambda: self.client.get_lock_dynamic_pin(device_id, start_time=start_time, end_time=end_time),
            _on_ok,
        )

    def _copy_lock_pin(self) -> None:
        if not self._last_generated_otp:
            return
        clipboard = QApplication.clipboard()
        if clipboard is not None:
            clipboard.setText(self._last_generated_otp)
            self.status.showMessage("Guest PIN copied to clipboard", 2500)

    def toggle_sleep(self) -> None:
        enabled = not bool(self.current_state.get("sleep_mode", False))
        self.send_command({"sleep": enabled})

    def toggle_led(self) -> None:
        enabled = not bool(self.current_state.get("led", False))
        self.send_command({"led": enabled})

    def toggle_power(self) -> None:
        enabled = not bool(self.current_state.get("power", False))
        self.send_command({"power": enabled})

    def toggle_reverse(self) -> None:
        enabled = not bool(self.current_state.get("rev_mode", False))
        self.send_command({"rev_mode": enabled})

    def toggle_buzzer(self) -> None:
        enabled = not bool(self.current_state.get("buzzer_status", False))
        self.send_command({"buzzer_status": enabled})

    def toggle_purifier_idle_sleep(self) -> None:
        enabled = 0 if int(self.current_state.get("idle_sleep", 0) or 0) else 1
        self.send_command({"idle_sleep": enabled}, force_cloud=True)

    def closeEvent(self, event: Any) -> None:
        self._udp_timer.stop()
        for worker in list(self._active_workers):
            worker.wait(1000)
        super().closeEvent(event)


def build_client() -> AtombergClient:
    env = load_env(Path(__file__).with_name(".env"))
    api_key = env.get("ATOMBERG_API_KEY", "")
    refresh_token = env.get("ATOMBERG_REFRESH_TOKEN", "")
    base_url = env.get("ATOMBERG_BASE_URL", DEFAULT_BASE_URL)

    if not api_key or not refresh_token:
        raise RuntimeError("ATOMBERG_API_KEY and ATOMBERG_REFRESH_TOKEN must be set in .env or credentials.json")

    return AtombergClient(api_key=api_key, refresh_token=refresh_token, base_url=base_url)


def build_cli_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Atomberg device controller (v2 API + local UDP)")
    parser.add_argument(
        "--cloud",
        action="store_true",
        default=False,
        help="Send control commands via Atomberg Cloud API instead of local UDP",
    )
    sub = parser.add_subparsers(dest="cmd")

    cloud_parent = argparse.ArgumentParser(add_help=False)
    cloud_parent.add_argument(
        "--cloud",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Send command via Cloud API instead of local UDP",
    )

    sub.add_parser("gui", help="Launch the desktop GUI")
    sub.add_parser("devices", help="List devices in your account")

    state = sub.add_parser("state", help="Get state for one device or all")
    state.add_argument("device_id", help="Device ID or 'all'")

    analytics = sub.add_parser("analytics", help="Get usage analytics for one device or all")
    analytics.add_argument("device_id", help="Device ID or 'all'")

    on = sub.add_parser("on", parents=[cloud_parent], help="Turn fan on")
    on.add_argument("device_id", help="Device ID")

    off = sub.add_parser("off", parents=[cloud_parent], help="Turn fan off")
    off.add_argument("device_id", help="Device ID")

    speed = sub.add_parser("speed", parents=[cloud_parent], help="Set speed (1-6)")
    speed.add_argument("device_id", help="Device ID")
    speed.add_argument("value", type=int, choices=[1, 2, 3, 4, 5, 6], help="Speed")

    speed_delta = sub.add_parser(
        "speed-delta",
        aliases=["speedDelta"],
        parents=[cloud_parent],
        help="Change speed relatively (-5..-1 or 1..5)",
    )
    speed_delta.add_argument("device_id", help="Device ID")
    speed_delta.add_argument(
        "delta",
        type=int,
        choices=SPEED_DELTA_OPTIONS,
        help="Relative speed delta (-5..-1, 1..5)",
    )

    sleep = sub.add_parser("sleep", parents=[cloud_parent], help="Enable/disable sleep mode")
    sleep.add_argument("device_id", help="Device ID")
    sleep.add_argument("mode", choices=["on", "off"], help="Sleep mode")

    timer = sub.add_parser("timer", parents=[cloud_parent], help="Set timer: 0(off),1,2,3,4(=6hrs)")
    timer.add_argument("device_id", help="Device ID")
    timer.add_argument("value", type=int, choices=[0, 1, 2, 3, 4], help="Timer slot")

    led = sub.add_parser("led", parents=[cloud_parent], help="Set LED on/off")
    led.add_argument("device_id", help="Device ID")
    led.add_argument("mode", choices=["on", "off"], help="LED mode")

    brightness = sub.add_parser("brightness", parents=[cloud_parent], help="Set fan light brightness (10-100)")
    brightness.add_argument("device_id", help="Device ID")
    brightness.add_argument("value", type=int, choices=range(10, 101), metavar="10-100", help="Brightness percentage")

    color = sub.add_parser("color", parents=[cloud_parent], help="Set fan light colour mode")
    color.add_argument("device_id", help="Device ID")
    color.add_argument("mode", choices=["warm", "cool", "daylight"], help="Light colour")

    pin = sub.add_parser("pin", help="Generate temporary guest PIN for a smart lock")
    pin.add_argument("device_id", help="Lock Device ID")
    pin.add_argument("--start", type=int, default=None, help="Start UTC epoch seconds (Azhero/SL1)")
    pin.add_argument("--end", type=int, default=None, help="End UTC epoch seconds (Azhero/SL1)")
    pin.add_argument("--hours", type=int, default=None, help="Validity duration in hours from now (Azhero/SL1)")

    raw = sub.add_parser("raw", parents=[cloud_parent], help="Send raw command JSON")
    raw.add_argument("device_id", help="Device ID")
    raw.add_argument(
        "command_json",
        help="JSON object like '{\"speed\":5}' or '{\"power\":true}'",
    )

    return parser


def run_cli(args: argparse.Namespace, client: AtombergClient) -> int:
    use_cloud = bool(getattr(args, "cloud", False))

    def _dispatch(device_id: str, command: Dict[str, Any]) -> Dict[str, Any]:
        if use_cloud:
            return client.send_command(device_id, command)
        return client.send_local_command(device_id, command)

    if args.cmd == "devices":
        out = client.list_devices()
    elif args.cmd == "state":
        out = client.get_device_state(args.device_id)
    elif args.cmd == "analytics":
        out = client.get_device_analytics(args.device_id)
    elif args.cmd == "pin":
        start_time = args.start
        end_time = args.end
        if args.hours is not None and start_time is None and end_time is None:
            start_time = int(time.time())
            end_time = start_time + args.hours * 3600
        out = client.get_lock_dynamic_pin(args.device_id, start_time=start_time, end_time=end_time)
    elif args.cmd == "on":
        out = _dispatch(args.device_id, {"power": True})
    elif args.cmd == "off":
        out = _dispatch(args.device_id, {"power": False})
    elif args.cmd == "speed":
        out = _dispatch(args.device_id, {"speed": args.value})
    elif args.cmd in {"speed-delta", "speedDelta"}:
        out = _dispatch(args.device_id, {"speedDelta": args.delta})
    elif args.cmd == "sleep":
        out = _dispatch(args.device_id, {"sleep": args.mode == "on"})
    elif args.cmd == "timer":
        out = _dispatch(args.device_id, {"timer": args.value})
    elif args.cmd == "led":
        out = _dispatch(args.device_id, {"led": args.mode == "on"})
    elif args.cmd == "brightness":
        out = _dispatch(args.device_id, {"brightness": args.value})
    elif args.cmd == "color":
        out = _dispatch(args.device_id, {"light_mode": args.mode})
    elif args.cmd == "raw":
        try:
            command_payload = json.loads(args.command_json)
        except json.JSONDecodeError as exc:
            raise RuntimeError(f"Invalid JSON for raw command: {exc}") from exc
        if not isinstance(command_payload, dict):
            raise RuntimeError("Raw command JSON must be an object")
        out = _dispatch(args.device_id, command_payload)
    else:
        raise RuntimeError(f"Unknown command: {args.cmd}")

    print(json.dumps(out, indent=2))
    return 0


def run_gui(client: AtombergClient) -> int:
    app = QApplication(sys.argv)
    icon_file = resource_path("icon.png")
    if os.path.exists(icon_file):
        app.setWindowIcon(QIcon(icon_file))
    window = AtombergWindow(client)
    window.show()
    return app.exec()


def main() -> int:
    parser = build_cli_parser()
    args = parser.parse_args()
    client = build_client()

    if args.cmd is None or args.cmd == "gui":
        return run_gui(client)

    return run_cli(args, client)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:  # pylint: disable=broad-except
        print(f"Error: {exc}", file=sys.stderr)
        raise SystemExit(1)