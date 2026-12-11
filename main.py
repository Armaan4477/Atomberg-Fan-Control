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

from PyQt6.QtCore import Qt
from PyQt6.QtGui import QColor
from PyQt6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QFrame,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QSlider,
    QSpinBox,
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
TIMER_OPTIONS = [
    (0, "0 (Off)"),
    (1, "1 (1h)"),
    (2, "2 (2h)"),
    (3, "3 (3h)"),
    (4, "4 (6h)"),
]


class AtombergWindow(QMainWindow):
    def __init__(self, client: AtombergClient) -> None:
        super().__init__()
        self.client = client
        self.devices: list[Dict[str, Any]] = []
        self.selected_device: Optional[Dict[str, Any]] = None
        self.current_state: Dict[str, Any] = {}
        self.analytics_cache: Dict[str, Dict[str, Any]] = {}

        self.setWindowTitle("Atomberg Home Controller")
        self.resize(1020, 740)

        self._apply_styles()

        self.stack = QStackedWidget()
        self.setCentralWidget(self.stack)

        self.selection_page = self._build_selection_page()
        self.control_page = self._build_control_page()
        self.stack.addWidget(self.selection_page)
        self.stack.addWidget(self.control_page)

        self.status = QStatusBar()
        self.setStatusBar(self.status)
        self.status.showMessage("Loading your devices...")
        self.client.start_udp_listener()

        self.load_devices()

    def _apply_styles(self) -> None:
        self.setStyleSheet(
            """
            QMainWindow {
                background: #0b1220;
            }
            QWidget {
                color: #d6e1ff;
                font-family: "Avenir Next", "Helvetica Neue", "Segoe UI";
                font-size: 14px;
            }
            QLabel#title {
                font-size: 34px;
                font-weight: 700;
                color: #f1f5ff;
            }
            QLabel#subtitle {
                font-size: 15px;
                color: #98acd8;
            }
            QFrame#card {
                background: qlineargradient(x1:0, y1:0, x2:1, y2:1,
                    stop:0 #121b31, stop:1 #1b2846);
                border: 1px solid #2f4676;
                border-radius: 14px;
            }
            QListWidget {
                background: #111a2e;
                border: 1px solid #2f4676;
                border-radius: 10px;
                padding: 6px;
            }
            QListWidget::item {
                border-radius: 8px;
                padding: 10px;
                margin: 4px;
                background: #16213b;
            }
            QListWidget::item:selected {
                background: #2c4f94;
                color: #f5f8ff;
            }
            QPushButton {
                background: #28467f;
                color: #f5f8ff;
                border: 1px solid #3f63a8;
                border-radius: 10px;
                padding: 8px 14px;
                font-weight: 600;
            }
            QPushButton:hover {
                background: #365da7;
            }
            QPushButton:disabled {
                background: #1b2a48;
                color: #89a1d1;
                border-color: #314a79;
            }
            QPushButton#primary {
                background: #21a07a;
                border: 1px solid #35bb93;
            }
            QPushButton#primary:hover {
                background: #28bc90;
            }
            QPushButton#danger {
                background: #a73c52;
                border: 1px solid #c4576e;
            }
            QPushButton#danger:hover {
                background: #bd4f67;
            }
            QPushButton#ghost {
                background: #17233e;
                border: 1px solid #2f4676;
            }
            QGroupBox {
                border: 1px solid #2f4676;
                border-radius: 12px;
                margin-top: 12px;
                padding-top: 16px;
                background: #111a2f;
                font-weight: 600;
            }
            QGroupBox::title {
                left: 12px;
                padding: 0 6px;
                color: #9db3e0;
            }
            QComboBox, QSpinBox {
                background: #16213b;
                border: 1px solid #35558f;
                border-radius: 8px;
                padding: 6px;
                min-height: 20px;
            }
            QCheckBox {
                spacing: 8px;
                color: #b7c8ec;
            }
            QSlider::groove:horizontal {
                border: 1px solid #35558f;
                background: #182645;
                height: 8px;
                border-radius: 4px;
            }
            QSlider::handle:horizontal {
                background: #2ec59a;
                border: 1px solid #63d9b7;
                width: 20px;
                margin: -8px 0;
                border-radius: 10px;
            }
            QStatusBar {
                background: #0e1629;
                border-top: 1px solid #243657;
                color: #9eb2dc;
            }
            """
        )

    def _build_selection_page(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(28, 24, 28, 24)
        layout.setSpacing(16)

        title = QLabel("Choose A Device")
        title.setObjectName("title")
        subtitle = QLabel("Atomberg v2 devices are loaded on launch. Pick one to open live controls.")
        subtitle.setObjectName("subtitle")

        card = QFrame()
        card.setObjectName("card")
        card_layout = QVBoxLayout(card)
        card_layout.setContentsMargins(18, 18, 18, 18)
        card_layout.setSpacing(12)

        self.device_list = QListWidget()
        self.device_list.itemDoubleClicked.connect(self.open_selected_device)

        actions = QHBoxLayout()
        self.refresh_devices_btn = QPushButton("Refresh Devices")
        self.open_controls_btn = QPushButton("Open Controls")
        self.open_controls_btn.setObjectName("primary")
        self.open_controls_btn.setEnabled(False)

        actions.addWidget(self.refresh_devices_btn)
        actions.addStretch(1)
        actions.addWidget(self.open_controls_btn)

        card_layout.addWidget(self.device_list)
        card_layout.addLayout(actions)

        layout.addWidget(title)
        layout.addWidget(subtitle)
        layout.addWidget(card, 1)

        self.device_list.itemSelectionChanged.connect(self._on_device_selection_changed)
        self.refresh_devices_btn.clicked.connect(self.load_devices)
        self.open_controls_btn.clicked.connect(self.open_selected_device)

        return page

    def _build_control_page(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(28, 24, 28, 24)
        layout.setSpacing(14)

        head = QFrame()
        head.setObjectName("card")
        head_layout = QHBoxLayout(head)
        head_layout.setContentsMargins(16, 14, 16, 14)

        self.selected_device_label = QLabel("No device selected")
        self.selected_device_label.setObjectName("title")
        self.selected_device_label.setStyleSheet("font-size: 28px;")
        self.selected_device_state = QLabel("State unknown")
        self.selected_device_state.setObjectName("subtitle")
        self.analytics_label = QLabel("Usage: click 'Load Analytics' to fetch")
        self.analytics_label.setObjectName("subtitle")

        head_left = QVBoxLayout()
        head_left.addWidget(self.selected_device_label)
        head_left.addWidget(self.selected_device_state)
        head_left.addWidget(self.analytics_label)

        self.back_btn = QPushButton("Back To Devices")
        self.back_btn.setObjectName("ghost")
        self.refresh_state_btn = QPushButton("Refresh State")
        self.load_analytics_btn = QPushButton("Load Analytics")

        right_buttons = QVBoxLayout()
        right_buttons.addWidget(self.refresh_state_btn)
        right_buttons.addWidget(self.load_analytics_btn)
        right_buttons.addWidget(self.back_btn)

        head_layout.addLayout(head_left, 1)
        head_layout.addLayout(right_buttons)

        self.device_controls_stack = QStackedWidget()
        self.fan_panel = self._build_fan_panel()
        self.purifier_panel = self._build_purifier_panel()
        self.lock_panel = self._build_lock_panel()
        self.device_controls_stack.addWidget(self.fan_panel)
        self.device_controls_stack.addWidget(self.purifier_panel)
        self.device_controls_stack.addWidget(self.lock_panel)

        layout.addWidget(head)
        layout.addWidget(self.device_controls_stack)
        layout.addStretch(1)

        self.back_btn.clicked.connect(self.go_to_selection)
        self.refresh_state_btn.clicked.connect(self.refresh_selected_state)
        self.load_analytics_btn.clicked.connect(self.load_analytics)

        return page

    def _build_fan_panel(self) -> QWidget:
        panel = QWidget()
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(12)

        quick = QGroupBox("Quick Actions")
        quick_layout = QHBoxLayout(quick)
        self.power_btn = QPushButton("Turn Power ON")
        self.power_btn.setObjectName("primary")
        self.rev_btn = QPushButton("Reverse Mode: OFF")
        self.buzzer_btn = QPushButton("Buzzer: OFF")
        self.cloud_checkbox = QCheckBox("Use Cloud API (fallback when off LAN)")
        quick_layout.addWidget(self.power_btn)
        quick_layout.addWidget(self.rev_btn)
        quick_layout.addWidget(self.buzzer_btn)
        quick_layout.addStretch(1)
        quick_layout.addWidget(self.cloud_checkbox)

        speed_box = QGroupBox("Speed")
        speed_layout = QVBoxLayout(speed_box)
        speed_abs_row = QHBoxLayout()
        self.speed_slider = QSlider(Qt.Orientation.Horizontal)
        self.speed_slider.setMinimum(1)
        self.speed_slider.setMaximum(6)
        self.speed_slider.setValue(1)
        self.speed_value = QLabel("1")
        self.speed_apply_btn = QPushButton("Set Speed To 1")
        speed_abs_row.addWidget(self.speed_slider, 1)
        speed_abs_row.addWidget(self.speed_value)
        speed_abs_row.addWidget(self.speed_apply_btn)

        speed_rel_row = QHBoxLayout()
        self.speed_down_btn = QPushButton("-1")
        self.speed_up_btn = QPushButton("+1")
        self.speed_delta_combo = QComboBox()
        for delta in SPEED_DELTA_OPTIONS:
            label = f"+{delta}" if delta > 0 else str(delta)
            self.speed_delta_combo.addItem(label, delta)
        self.speed_delta_combo.setCurrentIndex(self.speed_delta_combo.findData(1))
        self.speed_delta_apply_btn = QPushButton("Apply Speed Delta")
        speed_rel_row.addWidget(QLabel("Relative:"))
        speed_rel_row.addWidget(self.speed_down_btn)
        speed_rel_row.addWidget(self.speed_up_btn)
        speed_rel_row.addSpacing(12)
        speed_rel_row.addWidget(QLabel("Delta:"))
        speed_rel_row.addWidget(self.speed_delta_combo)
        speed_rel_row.addWidget(self.speed_delta_apply_btn)
        speed_rel_row.addStretch(1)

        speed_layout.addLayout(speed_abs_row)
        speed_layout.addLayout(speed_rel_row)

        mode_box = QGroupBox("Modes")
        mode_layout = QHBoxLayout(mode_box)
        self.sleep_btn = QPushButton("Turn Sleep ON")
        self.led_btn = QPushButton("Turn LED ON")
        self.timer_combo = QComboBox()
        for value, label in TIMER_OPTIONS:
            self.timer_combo.addItem(label, value)
        self.timer_apply_btn = QPushButton("Set Timer (Current: 0h)")
        mode_layout.addWidget(self.sleep_btn)
        mode_layout.addWidget(self.led_btn)
        mode_layout.addWidget(self.timer_combo)
        mode_layout.addWidget(self.timer_apply_btn)

        self.light_box = QGroupBox("Light Brightness & Colour")
        light_layout = QGridLayout(self.light_box)
        self.brightness_slider = QSlider(Qt.Orientation.Horizontal)
        self.brightness_slider.setMinimum(10)
        self.brightness_slider.setMaximum(100)
        self.brightness_slider.setValue(50)
        self.brightness_value = QLabel("50%")
        self.brightness_apply_btn = QPushButton("Set Brightness To 50%")
        self.color_combo = QComboBox()
        self.color_combo.addItems(["warm", "cool", "daylight"])
        self.color_apply_btn = QPushButton("Set Colour")
        light_layout.addWidget(QLabel("Brightness:"), 0, 0)
        light_layout.addWidget(self.brightness_slider, 0, 1)
        light_layout.addWidget(self.brightness_value, 0, 2)
        light_layout.addWidget(self.brightness_apply_btn, 0, 3)
        light_layout.addWidget(QLabel("Light Colour:"), 1, 0)
        light_layout.addWidget(self.color_combo, 1, 1, 1, 2)
        light_layout.addWidget(self.color_apply_btn, 1, 3)

        layout.addWidget(quick)
        layout.addWidget(speed_box)
        layout.addWidget(mode_box)
        layout.addWidget(self.light_box)

        self.power_btn.clicked.connect(self.toggle_power)
        self.rev_btn.clicked.connect(self.toggle_reverse)
        self.buzzer_btn.clicked.connect(self.toggle_buzzer)
        self.speed_slider.valueChanged.connect(self._on_speed_slider_changed)
        self.speed_apply_btn.clicked.connect(
            lambda: self.send_command({"speed": int(self.speed_slider.value())})
        )
        self.speed_down_btn.clicked.connect(lambda: self.send_command({"speedDelta": -1}))
        self.speed_up_btn.clicked.connect(lambda: self.send_command({"speedDelta": 1}))
        self.speed_delta_apply_btn.clicked.connect(
            lambda: self.send_command({"speedDelta": int(self.speed_delta_combo.currentData())})
        )
        self.sleep_btn.clicked.connect(self.toggle_sleep)
        self.led_btn.clicked.connect(self.toggle_led)
        self.timer_apply_btn.clicked.connect(
            lambda: self.send_command({"timer": int(self.timer_combo.currentData())})
        )
        self.brightness_slider.valueChanged.connect(self._on_brightness_slider_changed)
        self.brightness_apply_btn.clicked.connect(
            lambda: self.send_command({"brightness": int(self.brightness_slider.value())})
        )
        self.color_apply_btn.clicked.connect(
            lambda: self.send_command({"light_mode": self.color_combo.currentText()})
        )

        return panel

    def _build_purifier_panel(self) -> QWidget:
        panel = QWidget()
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(12)

        telemetry_box = QGroupBox("Water Quality & Diagnostics")
        telemetry_layout = QVBoxLayout(telemetry_box)
        self.purifier_telemetry_label = QLabel("TDS & fault status unavailable")
        telemetry_layout.addWidget(self.purifier_telemetry_label)

        controls_box = QGroupBox("Purifier Controls (Cloud API)")
        controls_layout = QGridLayout(controls_box)

        self.purifier_mode_combo = QComboBox()
        for value, label in PURIFIER_MODES:
            self.purifier_mode_combo.addItem(label, value)
        self.purifier_mode_btn = QPushButton("Set Mode")

        self.purifier_fallback_combo = QComboBox()
        for value, label in PURIFIER_FALLBACK_MODES:
            self.purifier_fallback_combo.addItem(label, value)
        self.purifier_fallback_btn = QPushButton("Set Fallback")

        self.purifier_tds_spin = QSpinBox()
        self.purifier_tds_spin.setRange(100, 300)
        self.purifier_tds_spin.setValue(200)
        self.purifier_tds_btn = QPushButton("Set TDS Threshold")

        self.purifier_idle_btn = QPushButton("Turn Idle Sleep ON")

        controls_layout.addWidget(QLabel("Purification Mode:"), 0, 0)
        controls_layout.addWidget(self.purifier_mode_combo, 0, 1)
        controls_layout.addWidget(self.purifier_mode_btn, 0, 2)
        controls_layout.addWidget(QLabel("Fallback Mode:"), 1, 0)
        controls_layout.addWidget(self.purifier_fallback_combo, 1, 1)
        controls_layout.addWidget(self.purifier_fallback_btn, 1, 2)
        controls_layout.addWidget(QLabel("TDS Threshold (ppm):"), 2, 0)
        controls_layout.addWidget(self.purifier_tds_spin, 2, 1)
        controls_layout.addWidget(self.purifier_tds_btn, 2, 2)
        controls_layout.addWidget(self.purifier_idle_btn, 3, 0, 1, 3)

        layout.addWidget(telemetry_box)
        layout.addWidget(controls_box)

        self.purifier_mode_btn.clicked.connect(
            lambda: self.send_command({"mode": int(self.purifier_mode_combo.currentData())}, force_cloud=True)
        )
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
        layout.setSpacing(12)

        info_box = QGroupBox("Smart Lock Status (Read-Only)")
        info_layout = QVBoxLayout(info_box)
        self.lock_info_label = QLabel("Lock status unavailable")
        self.lock_info_label.setWordWrap(True)
        info_layout.addWidget(self.lock_info_label)

        pin_box = QGroupBox("Temporary Guest PIN")
        pin_layout = QHBoxLayout(pin_box)
        self.lock_hours_label = QLabel("Validity (hours):")
        self.lock_hours_spin = QSpinBox()
        self.lock_hours_spin.setRange(1, 24)
        self.lock_hours_spin.setValue(4)
        self.lock_pin_btn = QPushButton("Generate Guest PIN")
        self.lock_pin_btn.setObjectName("primary")
        self.lock_pin_result = QLabel("No PIN generated yet")
        pin_layout.addWidget(self.lock_hours_label)
        pin_layout.addWidget(self.lock_hours_spin)
        pin_layout.addWidget(self.lock_pin_btn)
        pin_layout.addWidget(self.lock_pin_result, 1)

        layout.addWidget(info_box)
        layout.addWidget(pin_box)

        self.lock_pin_btn.clicked.connect(self.generate_lock_pin)

        return panel

    def _on_speed_slider_changed(self, value: int) -> None:
        self.speed_value.setText(str(value))
        self.speed_apply_btn.setText(f"Set Speed To {value}")

    def _on_brightness_slider_changed(self, value: int) -> None:
        self.brightness_value.setText(f"{value}%")
        self.brightness_apply_btn.setText(f"Set Brightness To {value}%")

    def _set_button_variant(self, button: QPushButton, variant: str) -> None:
        button.setObjectName(variant)
        button.style().unpolish(button)
        button.style().polish(button)
        button.update()

    def _on_device_selection_changed(self) -> None:
        self.open_controls_btn.setEnabled(bool(self.device_list.selectedItems()))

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

    def _selected_device_type(self) -> str:
        if not self.selected_device:
            return "fan"
        dtype = self.selected_device.get("device_type")
        if isinstance(dtype, str) and dtype:
            return dtype
        series = str(self.selected_device.get("series", ""))
        if series.startswith("W"):
            return "water_purifier"
        if series == "G1" or series == "smart_lock_black":
            return "lock"
        return "fan"

    def _configure_controls_for_device(self) -> None:
        dtype = self._selected_device_type()
        if dtype == "water_purifier":
            self.device_controls_stack.setCurrentWidget(self.purifier_panel)
            self.load_analytics_btn.setEnabled(True)
            return
        if dtype == "lock":
            self.device_controls_stack.setCurrentWidget(self.lock_panel)
            is_sl1 = str((self.selected_device or {}).get("series", "")) == "smart_lock_black"
            self.lock_hours_label.setVisible(is_sl1)
            self.lock_hours_spin.setVisible(is_sl1)
            self.lock_pin_result.setText("No PIN generated yet")
            self.load_analytics_btn.setEnabled(False)
            self.analytics_label.setText("Usage: Analytics are not available for smart locks")
            return

        self.device_controls_stack.setCurrentWidget(self.fan_panel)
        self.load_analytics_btn.setEnabled(True)
        supported = self._supported_command_names()
        # Fallback to base commands if supported_commands was omitted.
        has_speed_delta = not supported or "speedDelta" in supported
        has_brightness = "brightness" in supported
        has_color = "light_mode" in supported
        self.speed_down_btn.setEnabled(has_speed_delta)
        self.speed_up_btn.setEnabled(has_speed_delta)
        self.speed_delta_combo.setEnabled(has_speed_delta)
        self.speed_delta_apply_btn.setEnabled(has_speed_delta)
        self.rev_btn.setVisible("rev_mode" in supported)
        self.buzzer_btn.setVisible("buzzer_status" in supported)
        self.light_box.setVisible(has_brightness or has_color)
        self.brightness_slider.setEnabled(has_brightness)
        self.brightness_apply_btn.setEnabled(has_brightness)
        self.color_combo.setEnabled(has_color)
        self.color_apply_btn.setEnabled(has_color)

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
        is_online = bool(state.get("is_online", False))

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

            self.selected_device_state.setText(
                f"Online: {'Yes' if is_online else 'No'}  |  Mode: {mode if mode is not None else '-'}"
            )
            self.purifier_telemetry_label.setText(
                f"Input TDS: {input_tds if input_tds is not None else '-'} ppm  |  "
                f"Tank TDS: {tank_tds if tank_tds is not None else '-'} ppm\n"
                f"Choking faults: {choke_ok}  |  System faults: {sys_ok}"
            )
            if mode is not None:
                idx = self.purifier_mode_combo.findData(int(mode))
                if idx >= 0:
                    self.purifier_mode_combo.setCurrentIndex(idx)
            if fallback is not None:
                idx = self.purifier_fallback_combo.findData(int(fallback))
                if idx >= 0:
                    self.purifier_fallback_combo.setCurrentIndex(idx)
            if isinstance(tds_threshold, (int, float)):
                self.purifier_tds_spin.setValue(max(100, min(300, int(tds_threshold))))
            self.purifier_idle_btn.setText("Turn Idle Sleep OFF" if idle_sleep else "Turn Idle Sleep ON")
            return

        if dtype == "lock":
            battery = state.get("battery")
            unlocks = state.get("n_unlocks")
            fw = state.get("esp_fw_version")
            settings = state.get("settings") if isinstance(state.get("settings"), dict) else {}
            self.selected_device_state.setText(
                f"Online: {'Yes' if is_online else 'No'}  |  "
                f"Battery: {f'{battery}%' if battery is not None else '-'}"
            )
            settings_parts = [f"{k}: {v}" for k, v in settings.items()]
            self.lock_info_label.setText(
                f"Unlocks: {unlocks if unlocks is not None else '-'}  |  "
                f"Firmware: {fw or '-'}\n"
                + ("Settings: " + ", ".join(settings_parts) if settings_parts else "No settings reported")
            )
            return

        power = bool(state.get("power", False))
        speed = int(state.get("last_recorded_speed", 1) or 1)
        sleep = bool(state.get("sleep_mode", False))
        led = bool(state.get("led", False))
        timer_hours = int(state.get("timer_hours", 0) or 0)
        brightness = state.get("last_recorded_brightness")
        color = state.get("last_recorded_color")
        rev_mode = bool(state.get("rev_mode", False))
        buzzer = bool(state.get("buzzer_status", False))

        summary = [
            f"Online: {'Yes' if is_online else 'No'}",
            f"Power: {'On' if power else 'Off'}",
            f"Speed: {speed}",
        ]
        if brightness is not None:
            summary.append(f"Brightness: {brightness}%")
        if color:
            summary.append(f"Colour: {color}")
        self.selected_device_state.setText("  |  ".join(summary))

        self.speed_slider.setValue(max(1, min(6, speed)))
        self.power_btn.setText("Turn Power OFF" if power else "Turn Power ON")
        self._set_button_variant(self.power_btn, "danger" if power else "primary")
        self.sleep_btn.setText("Turn Sleep OFF" if sleep else "Turn Sleep ON")
        self.led_btn.setText("Turn LED OFF" if led else "Turn LED ON")
        self.rev_btn.setText(f"Reverse Mode: {'ON' if rev_mode else 'OFF'}")
        self.buzzer_btn.setText(f"Buzzer: {'ON' if buzzer else 'OFF'}")

        timer_idx = self.timer_combo.findData(timer_hours if timer_hours in [0, 1, 2, 3, 4] else 0)
        if timer_idx >= 0:
            self.timer_combo.setCurrentIndex(timer_idx)
        timer_label = "6h" if timer_hours == 4 else f"{timer_hours}h"
        self.timer_apply_btn.setText(f"Set Timer (Current: {timer_label})")

        if isinstance(brightness, (int, float)):
            self.brightness_slider.setValue(max(10, min(100, int(brightness))))
        if isinstance(color, str):
            color_idx = self.color_combo.findText(color)
            if color_idx >= 0:
                self.color_combo.setCurrentIndex(color_idx)

    def _apply_analytics_label(self, row: Optional[Dict[str, Any]]) -> None:
        if not row:
            self.analytics_label.setText("Usage: No analytics reported for this device")
            return
        if "power_consumption" in row or "runtime" in row:
            kwh = row.get("power_consumption")
            hrs = row.get("runtime")
            kwh_txt = f"{kwh:.2f} kWh" if isinstance(kwh, (int, float)) else "N/A"
            hrs_txt = f"{hrs:.1f} h" if isinstance(hrs, (int, float)) else "N/A"
            self.analytics_label.setText(f"Usage: {kwh_txt}  |  Runtime: {hrs_txt}")
        elif "water_saved_liters" in row or "uv_runtime_hours" in row:
            liters = row.get("water_saved_liters")
            uv = row.get("uv_runtime_hours")
            liters_txt = f"{liters:.1f} L saved" if isinstance(liters, (int, float)) else "N/A"
            uv_txt = f"{uv:.1f} h UV" if isinstance(uv, (int, float)) else "N/A"
            self.analytics_label.setText(f"Usage: {liters_txt}  |  {uv_txt}")
        else:
            self.analytics_label.setText("Usage: No analytics fields reported")

    def _selected_device_id(self) -> str:
        if not self.selected_device or not self.selected_device.get("device_id"):
            raise RuntimeError("No device selected")
        return str(self.selected_device["device_id"])

    def _run_action(self, message: str, fn: Callable[[], Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        self.status.showMessage(message)
        QApplication.processEvents()
        try:
            result = fn()
            self.status.showMessage("Done", 3000)
            return result
        except Exception as exc:  # pylint: disable=broad-except
            self.status.showMessage("Request failed", 5000)
            QMessageBox.critical(self, "Request Failed", str(exc))
            return None

    def load_devices(self) -> None:
        result = self._run_action("Loading devices...", self.client.list_devices)
        if result is None:
            return

        message = result.get("message", {})
        devices = message.get("devices_list", []) if isinstance(message, dict) else []
        if not isinstance(devices, list):
            devices = []

        self.devices = [item for item in devices if isinstance(item, dict)]

        online_by_id: Dict[str, bool] = {}
        try:
            state_response = self.client.get_device_state("all")
            state_message = state_response.get("message", {})
            raw_state = state_message.get("device_state", []) if isinstance(state_message, dict) else []
            state_entries = raw_state if isinstance(raw_state, list) else [raw_state]
            for entry in state_entries:
                if isinstance(entry, dict):
                    device_id = entry.get("device_id")
                    if isinstance(device_id, str):
                        online_by_id[device_id] = bool(entry.get("is_online", False))
        except Exception:
            online_by_id = {}

        self.device_list.clear()

        for device in self.devices:
            name = device.get("name") or device.get("device_id") or "Unnamed Device"
            room = device.get("room") or "Unknown Room"
            series = device.get("series") or "?"
            dtype = device.get("device_type") or "device"
            device_id = device.get("device_id", "")
            is_online = online_by_id.get(device_id)
            if is_online is True:
                status_label = "ONLINE"
            elif is_online is False:
                status_label = "OFFLINE"
            else:
                status_label = "UNKNOWN"
            text = f"{name}  |  {room}  |  {dtype} ({series})  |  {status_label}"
            item = QListWidgetItem(text)
            item.setData(Qt.ItemDataRole.UserRole, device)
            if is_online is True:
                item.setForeground(QColor("#93ffd9"))
            elif is_online is False:
                item.setForeground(QColor("#ff9cb0"))
            self.device_list.addItem(item)

        self.open_controls_btn.setEnabled(self.device_list.count() > 0)
        if self.device_list.count() > 0:
            self.device_list.setCurrentRow(0)
        self.status.showMessage(f"Loaded {len(self.devices)} device(s)", 4000)

    def open_selected_device(self) -> None:
        item = self.device_list.currentItem()
        if item is None:
            QMessageBox.information(self, "Select Device", "Choose a device to continue.")
            return

        device = item.data(Qt.ItemDataRole.UserRole)
        if not isinstance(device, dict):
            QMessageBox.warning(self, "Selection Error", "Invalid device selection.")
            return

        self.selected_device = device
        device_name = device.get("name") or device.get("device_id") or "Unnamed Device"
        room = device.get("room") or "Unknown Room"
        series = device.get("series") or "?"
        self.selected_device_label.setText(f"{device_name} ({series})")
        self.selected_device_state.setText(f"{room} | Loading latest state...")
        self.analytics_label.setText("Usage: click 'Load Analytics' to fetch")
        self._configure_controls_for_device()

        cached_analytics = self.analytics_cache.get(str(device.get("device_id", "")))
        if cached_analytics:
            self._apply_analytics_label(cached_analytics)

        self.refresh_selected_state(switch_page=True)

    def refresh_selected_state(self, switch_page: bool = False) -> None:
        if not self.selected_device:
            return
        device_id = self._selected_device_id()
        result = self._run_action(
            "Fetching latest state...",
            lambda: self.client.get_device_state(device_id),
        )
        if result is None:
            return

        state = self._extract_device_state(result, device_id)
        self._apply_state_to_controls(state)
        local_ip = self.client.get_local_ip(device_id)
        if local_ip and self._selected_device_type() == "fan":
            self.status.showMessage(f"Local control ready: {local_ip}:{self.client._command_port}", 4000)
        if switch_page:
            self.stack.setCurrentWidget(self.control_page)

    def load_analytics(self) -> None:
        if not self.selected_device:
            return
        device_id = self._selected_device_id()
        result = self._run_action(
            "Fetching usage analytics...",
            lambda: self.client.get_device_analytics("all"),
        )
        if result is None:
            return
        rows = result.get("message", {}).get("device_state", [])
        if isinstance(rows, list):
            for row in rows:
                if isinstance(row, dict) and row.get("device_id"):
                    self.analytics_cache[str(row["device_id"])] = row
        self._apply_analytics_label(self.analytics_cache.get(device_id))

    def send_command(self, command: Dict[str, Any], force_cloud: bool = False) -> None:
        if not self.selected_device:
            return
        device_id = self._selected_device_id()
        use_cloud = force_cloud or self._selected_device_type() != "fan" or self.cloud_checkbox.isChecked()
        if use_cloud:
            result = self._run_action(
                "Sending Cloud API command...",
                lambda: self.client.send_command(device_id, command),
            )
        else:
            result = self._run_action(
                "Sending local UDP command...",
                lambda: self.client.send_local_command(device_id, command),
            )
        if result is None:
            return

        # Avoid extra API quota usage: update UI state optimistically.
        updated_state = dict(self.current_state)
        for key, value in command.items():
            if key == "power":
                updated_state["power"] = bool(value)
            elif key == "speed":
                updated_state["last_recorded_speed"] = int(value)
            elif key == "speedDelta":
                current_speed = int(updated_state.get("last_recorded_speed", 1) or 1)
                updated_state["last_recorded_speed"] = max(1, min(6, current_speed + int(value)))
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
        if updated_state:
            self._apply_state_to_controls(updated_state)
        target_ip = result.get("target_ip")
        if isinstance(target_ip, str):
            self.status.showMessage(f"Command sent locally to {target_ip}:{self.client._command_port}", 3500)
        elif use_cloud:
            self.status.showMessage("Cloud command accepted", 3500)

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
        result = self._run_action(
            "Generating guest PIN...",
            lambda: self.client.get_lock_dynamic_pin(device_id, start_time=start_time, end_time=end_time),
        )
        if result is None:
            return
        data = result.get("message", {}).get("data", {})
        if isinstance(data, dict) and data.get("otp"):
            otp = data.get("otp")
            start_ts = data.get("validStartTime")
            end_ts = data.get("validEndTime")
            self.lock_pin_result.setText(f"PIN: {otp} (valid {start_ts} -> {end_ts})")
        else:
            self.lock_pin_result.setText(json.dumps(result.get("message", {})))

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

    def go_to_selection(self) -> None:
        self.stack.setCurrentWidget(self.selection_page)
        self.status.showMessage("Choose another device", 2000)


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