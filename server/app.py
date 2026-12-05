#!/usr/bin/env python3
"""
Music Assistant Widgets — Dual-Mode Home Assistant Add-on & Standalone Docker Server.
100% Python Standard Library (zero external pip dependencies required).

Features:
- Auto-discovers all iCUE widgets (e.g. MA-Roon, MA-*) in the repository root.
- Parses <meta name="x-icue-property"> and <script id="x-icue-groups"> directly from each
  widget's index.html so every widget's Settings UI is generated automatically from a
  single source of truth.
- Injects a lightweight platform bridge (__ma_platform/bridge.js) when serving a widget over
  HTTP so window.<property> and icueEvents work seamlessly in any browser, wall tablet, or
  Home Assistant Ingress iframe without modifying the widget's iCUE source files.
- Supports Global Connection Defaults (enter Music Assistant URL & Token once) + Per-Screen
  Profiles (e.g., ?profile=office, ?profile=kitchen) so different displays can run different
  widgets or speaker targets from a single container.
- Integrates with Home Assistant Supervisor/Core WebSocket API to pin/unpin individual
  widgets or screen profiles directly to the Home Assistant Sidebar.
"""

import base64
import html
import json
import logging
import mimetypes
import os
import re
import secrets
import socket
import ssl
import struct
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, unquote, urlparse

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
logger = logging.getLogger("ma_widgets_server")

_ICON_PNG_CACHE: Dict[int, bytes] = {}


def get_app_icon_png(size: int = 192) -> bytes:
    """Generate a sleek purple/magenta vinyl-disc PNG icon using pure Python stdlib."""
    if size in _ICON_PNG_CACHE:
        return _ICON_PNG_CACHE[size]
    rows = bytearray()
    cx = (size - 1) / 2.0
    cy = (size - 1) / 2.0
    outer_r = size * 0.42
    inner_r = size * 0.14
    hole_r = size * 0.045
    for y in range(size):
        rows.append(0)  # PNG filter type 0 (None)
        dy = y - cy
        for x in range(size):
            dx = x - cx
            dist = (dx * dx + dy * dy) ** 0.5
            if dist <= hole_r:
                rows.extend((18, 9, 28, 255))
            elif dist <= inner_r:
                rows.extend((217, 70, 239, 255))
            elif dist <= outer_r:
                ring = int(dist / max(1.0, size * 0.03)) % 2
                if ring == 0:
                    rows.extend((88, 28, 135, 255))
                else:
                    rows.extend((126, 34, 206, 255))
            else:
                rows.extend((18, 9, 28, 255))

    def _chunk(tag: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(tag + data) & 0xFFFFFFFF
        return struct.pack("!I", len(data)) + tag + data + struct.pack("!I", crc)

    ihdr = struct.pack("!IIBBBBB", size, size, 8, 6, 0, 0, 0)
    png = (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", ihdr)
        + _chunk(b"IDAT", zlib.compress(bytes(rows), 6))
        + _chunk(b"IEND", b"")
    )
    _ICON_PNG_CACHE[size] = png
    return png

ROOT_DIR = Path(os.environ.get("MA_WIDGETS_ROOT", Path(__file__).resolve().parent.parent))
DATA_DIR = Path(os.environ.get("MA_WIDGETS_DATA", ROOT_DIR / ".data"))
UPLOADS_DIR = DATA_DIR / "uploads"
CONFIG_FILE = DATA_DIR / "ma_widgets_config.json"
HA_OPTIONS_FILE = Path("/data/options.json")
PORT = int(os.environ.get("PORT", "8096"))

META_TAG_RE = re.compile(r"<meta\s+[^>]*name=[\"']x-icue-property[\"'][^>]*>", re.IGNORECASE)
ATTR_RE = re.compile(r"([a-zA-Z0-9_-]+)\s*=\s*(?:\"([^\"]*)\"|'([^']*)')")
GROUPS_SCRIPT_RE = re.compile(
    r"<script[^>]*id=[\"']x-icue-groups[\"'][^>]*>(.*?)</script>",
    re.IGNORECASE | re.DOTALL,
)
TR_WRAP_RE = re.compile(r"^tr\(\s*['\"](.*)['\"]\s*\)$", re.DOTALL)


def strip_tr(val: str) -> str:
    """Unwrap iCUE tr('...') localization wrappers and surrounding backticks/quotes."""
    if not isinstance(val, str):
        return ""
    s = val.strip()
    m = TR_WRAP_RE.match(s)
    if m:
        s = m.group(1)
    if len(s) >= 2 and (
        (s[0] == "'" and s[-1] == "'")
        or (s[0] == '"' and s[-1] == '"')
        or (s[0] == "`" and s[-1] == "`")
    ):
        s = s[1:-1]
    return s.replace("\\n", "\n")


def parse_default_literal(raw_default: Optional[str], prop_type: str) -> Any:
    """Convert iCUE data-default literal string into native Python value."""
    if raw_default is None:
        if prop_type == "switch":
            return False
        if prop_type == "slider":
            return 0
        return ""
    s = strip_tr(raw_default.strip())
    if prop_type == "switch":
        return s.lower() == "true"
    if prop_type == "slider":
        try:
            return float(s) if "." in s else int(s)
        except ValueError:
            return 0
    return s


def parse_widget_schema(widget_dir: Path) -> Dict[str, Any]:
    """Parse manifest.json, translation.json, and x-icue-property tags from index.html."""
    manifest_path = widget_dir / "manifest.json"
    index_path = widget_dir / "index.html"
    translation_path = widget_dir / "translation.json"

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    html_text = index_path.read_text(encoding="utf-8")

    translations: Dict[str, str] = {}
    if translation_path.exists():
        try:
            tr_data = json.loads(translation_path.read_text(encoding="utf-8"))
            translations = tr_data.get("en", {}).get("translation", {})
        except Exception as exc:
            logger.warning("Failed to parse translation.json in %s: %s", widget_dir.name, exc)

    def translate(label: str) -> str:
        clean = strip_tr(label)
        return translations.get(clean, clean)

    properties: Dict[str, Dict[str, Any]] = {}
    prop_order: List[str] = []

    for match in META_TAG_RE.finditer(html_text):
        tag = match.group(0)
        attrs: Dict[str, str] = {}
        for attr_match in ATTR_RE.finditer(tag):
            key = attr_match.group(1).lower()
            val = attr_match.group(2) if attr_match.group(2) is not None else attr_match.group(3)
            attrs[key] = html.unescape(val or "")

        prop_name = attrs.get("content", "").strip()
        if not prop_name:
            continue

        prop_type = attrs.get("data-type", "textfield").strip().lower()
        label = translate(attrs.get("data-label", prop_name))
        default_val = parse_default_literal(attrs.get("data-default"), prop_type)

        prop_info: Dict[str, Any] = {
            "name": prop_name,
            "label": label,
            "type": prop_type,
            "default": default_val,
        }
        if prop_type == "slider":
            try:
                prop_info["min"] = float(attrs.get("data-min", "0"))
                prop_info["max"] = float(attrs.get("data-max", "100"))
                prop_info["step"] = float(attrs.get("data-step", "1"))
            except ValueError:
                prop_info["min"], prop_info["max"], prop_info["step"] = 0, 100, 1
            prop_info["unit"] = strip_tr(attrs.get("data-unit-label", ""))
        elif prop_type in ("combobox", "tab-buttons"):
            raw_values = attrs.get("data-values", "")
            prop_info["options"] = [
                strip_tr(x)
                for pair in re.findall(r"'([^']*)'|\"([^\"]*)\"", raw_values)
                for x in pair
                if x
            ]

        properties[prop_name] = prop_info
        prop_order.append(prop_name)

    groups: List[Dict[str, Any]] = []
    grouped_props = set()
    groups_match = GROUPS_SCRIPT_RE.search(html_text)
    if groups_match:
        try:
            raw_groups = json.loads(groups_match.group(1))
            if isinstance(raw_groups, list):
                for grp in raw_groups:
                    grp_props = [p for p in grp.get("properties", []) if p in properties]
                    grouped_props.update(grp_props)
                    groups.append(
                        {
                            "title": translate(grp.get("title", "Settings")),
                            "description": strip_tr(grp.get("description", "")),
                            "properties": grp_props,
                        }
                    )
        except Exception as exc:
            logger.warning("Failed to parse x-icue-groups in %s: %s", widget_dir.name, exc)

    ungrouped = [p for p in prop_order if p not in grouped_props]
    if ungrouped:
        groups.append(
            {
                "title": "Other Settings",
                "description": "",
                "properties": ungrouped,
            }
        )

    return {
        "folder": widget_dir.name,
        "id": manifest.get("id", widget_dir.name),
        "name": manifest.get("name", widget_dir.name),
        "author": manifest.get("author", "rxritalin"),
        "version": manifest.get("version", "1.0.0"),
        "description": manifest.get("description", ""),
        "preview_icon": f"/{widget_dir.name}/{manifest.get('preview_icon', 'resources/icon.svg').lstrip('/')}",
        "properties": properties,
        "groups": groups,
    }


def discover_widgets() -> Dict[str, Dict[str, Any]]:
    """Scan ROOT_DIR for valid iCUE widget folders containing manifest.json + index.html."""
    widgets: Dict[str, Dict[str, Any]] = {}
    if not ROOT_DIR.exists():
        return widgets

    for item in sorted(ROOT_DIR.iterdir(), key=lambda p: p.name.lower()):
        if not item.is_dir() or item.name.startswith(".") or item.name in ("server", "assets", "ma-widgets-addon", "node_modules"):
            continue
        if (item / "manifest.json").is_file() and (item / "index.html").is_file():
            try:
                schema = parse_widget_schema(item)
                widgets[item.name] = schema
            except Exception as exc:
                logger.error("Error loading widget %s: %s", item.name, exc)
    return widgets


PLATFORM_LAYOUT_DEFAULTS: Dict[str, Any] = {
    "_layoutAspect": "auto",       # "auto" | "32:9" | "16:10" | "16:9" | "3:2" | "4:3" | "custom"
    "_layoutCustomWidth": 1920,
    "_layoutCustomHeight": 1080,
    "_layoutCanvasFit": "fill",    # "fill" | "frame" | "exact"
    "_layoutDensity": "standard",  # "compact" | "standard" | "tenfoot"
    "_layoutScale": 100,           # 50..150 (%)
}


class ConfigStore:
    """Manages persistent global settings, per-screen widget profiles, and HA sidebar pins."""

    def __init__(self) -> None:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        UPLOADS_DIR.mkdir(parents=True, exist_ok=True)
        self.data: Dict[str, Any] = {
            "schemaVersion": 2,
            "global": {
                "localServerUrl": "",
                "remoteId": "",
                "accessToken": "",
                "targetSpeaker": "",
                "defaultIngressTarget": "launcher",
                "externalBaseUrl": "",
            },
            "profiles": {},
            "haPins": {},
        }
        self.load()
        self.sync_ha_addon_options()

    def load(self) -> None:
        if CONFIG_FILE.exists():
            try:
                loaded = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    self.data["schemaVersion"] = loaded.get("schemaVersion", 1)
                    if isinstance(loaded.get("global"), dict):
                        self.data["global"].update(loaded["global"])
                    if isinstance(loaded.get("profiles"), dict):
                        self.data["profiles"] = loaded["profiles"]
                    if isinstance(loaded.get("haPins"), dict):
                        self.data["haPins"] = loaded["haPins"]
            except Exception as exc:
                logger.warning("Failed to load %s: %s", CONFIG_FILE, exc)

    def save(self) -> None:
        try:
            CONFIG_FILE.write_text(json.dumps(self.data, indent=2), encoding="utf-8")
        except Exception as exc:
            logger.error("Failed to save %s: %s", CONFIG_FILE, exc)

    def sync_ha_addon_options(self) -> None:
        """If running inside Home Assistant Supervisor, seed empty global defaults from /data/options.json."""
        if not HA_OPTIONS_FILE.exists():
            return
        try:
            opts = json.loads(HA_OPTIONS_FILE.read_text(encoding="utf-8"))
            changed = False
            mapping = {
                "local_server_url": "localServerUrl",
                "remote_id": "remoteId",
                "access_token": "accessToken",
                "default_speaker": "targetSpeaker",
                "default_ingress_target": "defaultIngressTarget",
                "external_base_url": "externalBaseUrl",
            }
            for ha_key, global_key in mapping.items():
                val = str(opts.get(ha_key, "") or "").strip()
                if val and not self.data["global"].get(global_key):
                    self.data["global"][global_key] = val
                    changed = True
            if changed:
                self.save()
        except Exception as exc:
            logger.warning("Failed to read HA options.json: %s", exc)

    def ensure_widget_profiles(self, widgets: Dict[str, Dict[str, Any]]) -> None:
        changed = False
        needs_v2_migration = self.data.get("schemaVersion", 1) < 2
        for folder, schema in widgets.items():
            if folder not in self.data["profiles"] or not isinstance(self.data["profiles"][folder], dict):
                self.data["profiles"][folder] = {}
                changed = True
            if "default" not in self.data["profiles"][folder]:
                defaults = dict(PLATFORM_LAYOUT_DEFAULTS)
                defaults.update({k: v["default"] for k, v in schema["properties"].items()})
                self.data["profiles"][folder]["default"] = {
                    "id": "default",
                    "name": "Default Profile",
                    "values": defaults,
                }
                changed = True
            if needs_v2_migration:
                for prof_obj in self.data["profiles"][folder].values():
                    vals = prof_obj.get("values")
                    if isinstance(vals, dict):
                        if vals.get("bgBrightness") in (None, 0, 100):
                            vals["bgBrightness"] = schema["properties"].get("bgBrightness", {}).get("default", 80)
                            changed = True
                        if vals.get("transparency") in (None, 0, 100):
                            vals["transparency"] = schema["properties"].get("transparency", {}).get("default", 40)
                            changed = True
        if needs_v2_migration:
            self.data["schemaVersion"] = 2
            changed = True
        if changed:
            self.save()

    def get_effective_values(self, widget_schema: Dict[str, Any], profile_id: str) -> Dict[str, Any]:
        folder = widget_schema["folder"]
        self.ensure_widget_profiles({folder: widget_schema})
        widget_profiles = self.data["profiles"].get(folder, {})
        prof = widget_profiles.get(profile_id) or widget_profiles.get("default") or {}
        saved_vals = prof.get("values", {})

        effective: Dict[str, Any] = {}
        for k, d_val in PLATFORM_LAYOUT_DEFAULTS.items():
            val = saved_vals.get(k, d_val)
            effective[k] = d_val if (val is None or val == "") else val

        for prop_name, prop_meta in widget_schema["properties"].items():
            val = saved_vals.get(prop_name, prop_meta["default"])
            if prop_name == "bgBrightness" and (val is None or val == "" or val == 0):
                val = prop_meta["default"]
            if prop_name == "transparency" and (val is None or val == ""):
                val = prop_meta["default"]
            if prop_name in ("localServerUrl", "remoteId", "accessToken", "targetSpeaker") and not val:
                global_val = self.data["global"].get(prop_name, "")
                if global_val:
                    val = global_val
            effective[prop_name] = val
        return effective


STORE = ConfigStore()


# =====================================================================
# Minimal RFC 6455 WebSocket Client for Home Assistant Supervisor API
# =====================================================================
def _ws_send_json(sock: socket.socket, obj: Dict[str, Any]) -> None:
    payload = json.dumps(obj).encode("utf-8")
    mask_key = os.urandom(4)
    header = bytearray([0x81])  # FIN + text frame
    length = len(payload)
    if length < 126:
        header.append(0x80 | length)
    elif length < 65536:
        header.append(0x80 | 126)
        header.extend(struct.pack("!H", length))
    else:
        header.append(0x80 | 127)
        header.extend(struct.pack("!Q", length))
    header.extend(mask_key)
    masked = bytearray(b ^ mask_key[i % 4] for i, b in enumerate(payload))
    sock.sendall(header + masked)


def _ws_recv_exact(sock: socket.socket, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise ConnectionError("WebSocket closed unexpectedly")
        buf.extend(chunk)
    return bytes(buf)


def _ws_recv_json(sock: socket.socket) -> Dict[str, Any]:
    while True:
        b1, b2 = _ws_recv_exact(sock, 2)
        opcode = b1 & 0x0F
        masked = bool(b2 & 0x80)
        length = b2 & 0x7F
        if length == 126:
            length = struct.unpack("!H", _ws_recv_exact(sock, 2))[0]
        elif length == 127:
            length = struct.unpack("!Q", _ws_recv_exact(sock, 8))[0]
        mask_key = _ws_recv_exact(sock, 4) if masked else b""
        data = _ws_recv_exact(sock, length)
        if masked:
            data = bytes(b ^ mask_key[i % 4] for i, b in enumerate(data))
        if opcode == 0x8:
            raise ConnectionError("WebSocket closed by server")
        if opcode == 0x9:  # Ping -> Pong
            continue
        if opcode == 0x1:
            return json.loads(data.decode("utf-8"))


def ha_ws_call_sync(commands: List[Dict[str, Any]]) -> List[Any]:
    """Execute commands against Home Assistant Core WebSocket API using SUPERVISOR_TOKEN."""
    token = os.environ.get("SUPERVISOR_TOKEN") or os.environ.get("HASSIO_TOKEN") or os.environ.get("HA_TOKEN")
    ws_url = os.environ.get("HA_WS_URL", "ws://supervisor/core/websocket")
    if not token:
        raise RuntimeError(
            "Home Assistant Supervisor token not detected. When running inside Home Assistant OS/Supervised, "
            "this works automatically. For standalone Docker, you can either set HA_WS_URL and HA_TOKEN "
            "environment variables, or add the URL in Home Assistant under Settings -> Dashboards -> Add Dashboard -> Webpage."
        )

    parsed = urlparse(ws_url)
    use_ssl = parsed.scheme == "wss"
    host = parsed.hostname or "supervisor"
    port = parsed.port or (443 if use_ssl else 80)
    path = parsed.path or "/core/websocket"

    raw_sock = socket.create_connection((host, port), timeout=10)
    sock: socket.socket = (
        ssl.create_default_context().wrap_socket(raw_sock, server_hostname=host) if use_ssl else raw_sock
    )
    try:
        ws_key = base64.b64encode(os.urandom(16)).decode("ascii")
        handshake = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host}:{port}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {ws_key}\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n"
        )
        sock.sendall(handshake.encode("ascii"))
        resp = b""
        while b"\r\n\r\n" not in resp:
            chunk = sock.recv(1024)
            if not chunk:
                raise RuntimeError("Failed WebSocket handshake with Home Assistant")
            resp += chunk

        greeting = _ws_recv_json(sock)
        if greeting.get("type") != "auth_required":
            raise RuntimeError(f"Unexpected HA WS greeting: {greeting}")
        _ws_send_json(sock, {"type": "auth", "access_token": token})
        auth_res = _ws_recv_json(sock)
        if auth_res.get("type") != "auth_ok":
            raise RuntimeError(f"Home Assistant WS auth failed: {auth_res}")

        results: List[Any] = []
        msg_id = 1
        for cmd in commands:
            payload = dict(cmd)
            payload["id"] = msg_id
            _ws_send_json(sock, payload)
            while True:
                msg = _ws_recv_json(sock)
                if msg.get("id") == msg_id:
                    if not msg.get("success", False):
                        raise RuntimeError(msg.get("error", {}).get("message", "HA command failed"))
                    results.append(msg.get("result"))
                    break
            msg_id += 1
        return results
    finally:
        try:
            sock.close()
        except Exception:
            pass


# =====================================================================
# Client-Side Platform Bridge (/__ma_platform/bridge.js)
# =====================================================================
BRIDGE_JS_TEMPLATE = r"""
(function() {
  if (window.__maPlatformBridgeLoaded) return;
  window.__maPlatformBridgeLoaded = true;

  const INITIAL_STATE = __INITIAL_STATE_JSON__;
  const widgetFolder = INITIAL_STATE.widget.folder;
  let activeProfileId = INITIAL_STATE.profileId || 'default';
  let widgetSchema = INITIAL_STATE.widget;
  let profilesMap = INITIAL_STATE.profiles || {};
  let globalConfig = INITIAL_STATE.global || {};
  let effectiveValues = Object.assign({}, INITIAL_STATE.effectiveValues || {});

  // 1. Seed window.<propertyName> BEFORE widget body scripts execute
  function applyValuesToWindow(values) {
    Object.keys(values).forEach(function(k) {
      window[k] = values[k];
    });
  }
  applyValuesToWindow(effectiveValues);

  // Polyfill iCUE's MediaViewer for standard browsers (supports both images and .mp4/.webm videos)
  if (typeof window.MediaViewer === 'undefined') {
    window.MediaViewer = function(opts) {
      this.container = opts && opts.container;
      this.onMediaLoaded = opts && opts.onMediaLoaded;
      this.onMediaError = opts && opts.onMediaError;
    };
    window.MediaViewer.prototype.clear = function() {
      if (!this.container) return;
      this.container.innerHTML = '';
      this.container.style.backgroundImage = '';
    };
    window.MediaViewer.prototype.loadMedia = function(config) {
      if (!this.container) return;
      const rawPath = (config && typeof config === 'object') ? (config.path || config.pathToAsset || '') : String(config || '');
      if (!rawPath) {
        this.clear();
        if (this.onMediaError) this.onMediaError(new Error('Empty media path'));
        return;
      }
      this.clear();
      this.container.style.visibility = 'visible';
      const isVideo = /\.(mp4|webm|ogg)(\?.*)?$/i.test(rawPath);
      if (isVideo) {
        const vid = document.createElement('video');
        vid.src = rawPath;
        vid.autoplay = true;
        vid.loop = true;
        vid.muted = true;
        vid.playsInline = true;
        vid.style.cssText = 'width:100%;height:100%;object-fit:cover;display:block;';
        vid.onloadeddata = () => { if (this.onMediaLoaded) this.onMediaLoaded(); };
        vid.onerror = (e) => { if (this.onMediaError) this.onMediaError(e); };
        this.container.appendChild(vid);
      } else {
        const img = document.createElement('img');
        img.src = rawPath;
        img.style.cssText = 'width:100%;height:100%;object-fit:cover;display:block;';
        img.onload = () => { if (this.onMediaLoaded) this.onMediaLoaded(); };
        img.onerror = (e) => { if (this.onMediaError) this.onMediaError(e); };
        this.container.appendChild(img);
      }
    };
  }

  // Clean up <title>tr('...')</title> for standard web browsers
  function cleanDocumentTitle() {
    if (document.title && document.title.indexOf("tr(") !== -1) {
      const m = document.title.match(/tr\(\s*['"](.*)['"]\s*\)/);
      if (m && m[1]) {
        const profileSuffix = activeProfileId !== 'default' && profilesMap[activeProfileId]
          ? ' — ' + profilesMap[activeProfileId].name
          : '';
        document.title = m[1] + profileSuffix;
      }
    }
  }
  cleanDocumentTitle();
  document.addEventListener('DOMContentLoaded', cleanDocumentTitle);

  function notifyWidgetUpdated() {
    try {
      if (typeof window.icueEvents === 'object' && window.icueEvents) {
        if (typeof window.icueEvents.onDataUpdated === 'function') {
          window.icueEvents.onDataUpdated();
        }
      } else if (typeof window.onIcueDataUpdated === 'function') {
        window.onIcueDataUpdated();
      }
    } catch (err) {
      console.warn('[MA Platform Bridge] Error notifying widget:', err);
    }
  }

  function getPlatformBasePath() {
    const path = window.location.pathname;
    const idx = path.indexOf('/' + widgetFolder);
    if (idx !== -1) {
      return path.slice(0, idx) || '';
    }
    return '';
  }

  async function apiCall(endpoint, method, body) {
    const base = getPlatformBasePath();
    const res = await fetch(base + '/__ma_platform/api/' + endpoint, {
      method: method || 'GET',
      headers: body ? { 'Content-Type': 'application/json' } : undefined,
      body: body ? JSON.stringify(body) : undefined
    });
    const data = await res.json();
    if (!res.ok || data.error) {
      throw new Error(data.error || ('HTTP ' + res.status));
    }
    return data;
  }

  let lastResolvedLayoutSummary = '';
  let isDispatchingSyntheticResize = false;
  let lastCanvasSizeKey = '';

  function getLayoutConfig() {
    const aspect = String(effectiveValues._layoutAspect || 'auto');
    const customW = Math.max(240, Math.min(7680, Number(effectiveValues._layoutCustomWidth) || 1920));
    const customH = Math.max(240, Math.min(4320, Number(effectiveValues._layoutCustomHeight) || 1080));
    const fit = String(effectiveValues._layoutCanvasFit || 'fill');
    const density = String(effectiveValues._layoutDensity || 'standard');
    const scale = Math.max(50, Math.min(150, Number(effectiveValues._layoutScale) || 100));
    return { aspect, customW, customH, fit, density, scale };
  }

  function applyPlatformLayout() {
    if (isDispatchingSyntheticResize) return;
    const cfg = getLayoutConfig();
    const winW = Math.max(240, window.innerWidth || 1280);
    const winH = Math.max(240, window.innerHeight || 720);

    const presetDims = {
      '32:9': [2560, 720],
      '16:10': [1920, 1200],
      '16:9': [1920, 1080],
      '3:2': [1800, 1200],
      '4:3': [1600, 1200],
      'custom': [cfg.customW, cfg.customH]
    };

    let targetRatio = winW / winH;
    let refW = winW;
    let refH = winH;
    if (presetDims[cfg.aspect]) {
      refW = presetDims[cfg.aspect][0];
      refH = presetDims[cfg.aspect][1];
      targetRatio = refW / refH;
    }

    let canvasW = winW;
    let canvasH = winH;
    if (cfg.fit === 'frame' && cfg.aspect !== 'auto') {
      if ((winW / winH) > targetRatio) {
        canvasH = winH;
        canvasW = Math.max(240, Math.round(winH * targetRatio));
      } else {
        canvasW = winW;
        canvasH = Math.max(240, Math.round(winW / targetRatio));
      }
    } else if (cfg.fit === 'exact' && cfg.aspect !== 'auto') {
      const downscale = Math.min(1, winW / refW, winH / refH);
      canvasW = Math.max(240, Math.round(refW * downscale));
      canvasH = Math.max(240, Math.round(refH * downscale));
    }

    const effectiveRatio = (cfg.aspect === 'auto') ? (canvasW / canvasH) : targetRatio;

    let layoutMode = 'widescreen-16-9';
    let layoutLabel = '16:9 Widescreen';
    let subAspect = '16:9';

    if (cfg.aspect === '32:9' || ( (cfg.aspect === 'auto' || cfg.aspect === 'custom') && effectiveRatio >= 2.35 )) {
      layoutMode = 'ultrawide';
      layoutLabel = '32:9 Ultrawide';
      subAspect = '32:9';
    } else if (cfg.aspect === '16:9' || ( (cfg.aspect === 'auto' || cfg.aspect === 'custom') && effectiveRatio >= 1.68 )) {
      layoutMode = 'widescreen-16-9';
      layoutLabel = '16:9 Widescreen';
      subAspect = '16:9';
    } else if (cfg.aspect === '16:10' || ( (cfg.aspect === 'auto' || cfg.aspect === 'custom') && effectiveRatio >= 1.55 )) {
      layoutMode = 'widescreen-16-10';
      layoutLabel = '16:10 Widescreen';
      subAspect = '16:10';
    } else if (cfg.aspect === '3:2' || ( (cfg.aspect === 'auto' || cfg.aspect === 'custom') && effectiveRatio >= 1.41 )) {
      layoutMode = 'split-tb';
      layoutLabel = '3:2 Top/Bottom Split';
      subAspect = '3:2';
    } else if (cfg.aspect === '4:3' || ( (cfg.aspect === 'auto' || cfg.aspect === 'custom') && effectiveRatio >= 1.05 )) {
      layoutMode = 'split-tb';
      layoutLabel = '4:3 Top/Bottom Split';
      subAspect = '4:3';
    } else {
      layoutMode = 'portrait';
      layoutLabel = 'Portrait Stack';
      subAspect = 'portrait';
    }

    // Damped High-DPI / 4K Display Density Curve
    const shortSide = Math.min(canvasW, canvasH);
    const longSide = Math.max(canvasW, canvasH);
    let dampedShort = shortSide;
    let densityMult = 0.95;

    if (cfg.density === 'compact') {
      dampedShort = shortSide > 760 ? (760 + (shortSide - 760) * 0.18) : shortSide;
      densityMult = 0.72;
    } else if (cfg.density === 'tenfoot') {
      dampedShort = shortSide > 800 ? (800 + (shortSide - 800) * 0.78) : shortSide;
      densityMult = 1.24;
    } else {
      // standard (Tablet / Touch Panel)
      dampedShort = shortSide > 800 ? (800 + (shortSide - 800) * 0.40) : shortSide;
      densityMult = 0.94;
    }

    const baseFromShort = dampedShort * 0.01;
    const baseFromLong = longSide * (layoutMode === 'ultrawide' ? 0.0045 : 0.0072);
    let unit = Math.min(baseFromShort, Math.max(baseFromShort * 0.82, baseFromLong)) * densityMult * (cfg.scale / 100);

    // Safety ceiling so transport controls never overflow smaller containers
    const maxSafeUnit = Math.min(canvasH / 40, canvasW / (layoutMode === 'split-tb' || layoutMode === 'portrait' ? 54 : 82));
    unit = Math.max(3.6, Math.min(unit, maxSafeUnit));

    // Anchor Album Art / Flip Card size structurally to layout & canvas geometry (independent of Compact text density)
    let cardSize = 320;
    let heroMult = 6.4;
    let artistMult = 3.9;
    let albumMult = 2.8;

    if (layoutMode === 'ultrawide') {
      const maxH = canvasH - Math.max(44, unit * 9.5);
      cardSize = Math.min(canvasH * 0.87, maxH, canvasW * 0.35);
      heroMult = 7.0;
      artistMult = 4.3;
      albumMult = 3.0;
    } else if (layoutMode === 'widescreen-16-9') {
      const maxH = canvasH - Math.max(60, unit * 13);
      cardSize = Math.min(canvasH * 0.75, maxH, canvasW * 0.42);
      heroMult = 6.2;
      artistMult = 3.8;
      albumMult = 2.75;
    } else if (layoutMode === 'widescreen-16-10') {
      const maxH = canvasH - Math.max(64, unit * 14);
      cardSize = Math.min(canvasH * 0.69, maxH, canvasW * 0.41);
      heroMult = 6.0;
      artistMult = 3.7;
      albumMult = 2.7;
    } else if (layoutMode === 'split-tb') {
      // Reserve top header + full-width bottom progress/transport footer so card never collides
      const bottomReserve = Math.max(125, unit * 34.5);
      const availTopH = Math.max(150, canvasH - bottomReserve);
      const widthFrac = subAspect === '4:3' ? 0.45 : 0.43;
      cardSize = Math.min(availTopH, canvasW * widthFrac);
      heroMult = 5.6;
      artistMult = 3.5;
      albumMult = 2.55;
    } else {
      // portrait
      const availH = Math.max(140, canvasH - unit * 52);
      cardSize = Math.min(availH, canvasW * 0.78);
      heroMult = 5.6;
      artistMult = 3.5;
      albumMult = 2.55;
    }

    cardSize = Math.max(140, Math.round(cardSize));
    const powerBtnSize = Math.round(Math.min(cardSize * 0.76, Math.min(canvasW, canvasH) * 0.48));
    const navWidth = Math.round(unit * 26);

    const docEl = document.documentElement;
    docEl.setAttribute('data-ma-layout', layoutMode);
    docEl.setAttribute('data-ma-aspect', subAspect);
    docEl.setAttribute('data-ma-density', cfg.density);
    const isFramed = (cfg.fit === 'frame' || cfg.fit === 'exact') && cfg.aspect !== 'auto';
    docEl.setAttribute('data-ma-fit', isFramed ? 'framed' : 'fill');

    docEl.style.setProperty('--layout-unit', unit.toFixed(3) + 'px');
    docEl.style.setProperty('--card-size', cardSize + 'px');
    docEl.style.setProperty('--power-btn-size', powerBtnSize + 'px');
    docEl.style.setProperty('--nav-width', navWidth + 'px');
    docEl.style.setProperty('--font-hero', (unit * heroMult).toFixed(2) + 'px');
    docEl.style.setProperty('--font-artist', (unit * artistMult).toFixed(2) + 'px');
    docEl.style.setProperty('--font-album', (unit * albumMult).toFixed(2) + 'px');
    docEl.style.setProperty('--ma-canvas-w', canvasW + 'px');
    docEl.style.setProperty('--ma-canvas-h', canvasH + 'px');

    const densityNames = { compact: 'Compact PC', standard: 'Standard', tenfoot: '10-Foot TV' };
    lastResolvedLayoutSummary = layoutLabel + ' • ' + (densityNames[cfg.density] || cfg.density) + ' (' + cfg.scale + '%) • ' + canvasW + '×' + canvasH;
    const summaryEl = document.getElementById('ma-plat-layout-summary');
    if (summaryEl) {
      summaryEl.textContent = 'Active: ' + lastResolvedLayoutSummary;
    }

    const sizeKey = canvasW + 'x' + canvasH + ':' + layoutMode;
    if (sizeKey !== lastCanvasSizeKey) {
      lastCanvasSizeKey = sizeKey;
      requestAnimationFrame(function() {
        isDispatchingSyntheticResize = true;
        try {
          window.dispatchEvent(new Event('resize'));
        } finally {
          isDispatchingSyntheticResize = false;
        }
      });
    }
  }

  applyPlatformLayout();
  window.addEventListener('resize', applyPlatformLayout);

  function mountPlatformUI() {
    if (document.getElementById('ma-platform-root')) return;

    const style = document.createElement('style');
    style.textContent = `
      html, body {
        background-color: var(--bg-color, #12091c) !important;
      }

      /* Framed / Exact Resolution Preview Canvas Mode */
      html[data-ma-fit="framed"] body {
        display: flex !important;
        align-items: center !important;
        justify-content: center !important;
        background-color: #06030a !important;
      }
      html[data-ma-fit="framed"] .widget-root {
        width: var(--ma-canvas-w) !important;
        height: var(--ma-canvas-h) !important;
        flex: 0 0 auto !important;
        transform: translateZ(0);
        border-radius: 12px;
        box-shadow: 0 24px 80px rgba(0, 0, 0, 0.88), 0 0 0 1px rgba(255, 255, 255, 0.14);
      }

      /* Shared bottom clearance so bottom-right Volume button never collides with Settings pill */
      html[data-ma-layout] .player-screen {
        padding-bottom: max(calc(var(--layout-unit) * 3.8), 46px) !important;
      }

      /* Ensure native borderless inline slide-out push menu on all landscape layouts (32:9, 16:9, 16:10, 3:2, 4:3) */
      html[data-ma-layout="ultrawide"] .left-nav-drawer,
      html[data-ma-layout="widescreen-16-9"] .left-nav-drawer,
      html[data-ma-layout="widescreen-16-10"] .left-nav-drawer,
      html[data-ma-layout="split-tb"] .left-nav-drawer {
        position: relative !important;
        top: auto !important;
        left: auto !important;
        z-index: auto !important;
        background: transparent !important;
        backdrop-filter: none !important;
        -webkit-backdrop-filter: none !important;
        border: none !important;
        border-radius: 0 !important;
        box-shadow: none !important;
        overflow-x: hidden !important;
        overflow-y: hidden !important;
        scrollbar-width: none !important;
      }
      html[data-ma-layout="ultrawide"] .player-screen.nav-open .left-nav-drawer,
      html[data-ma-layout="widescreen-16-9"] .player-screen.nav-open .left-nav-drawer,
      html[data-ma-layout="widescreen-16-10"] .player-screen.nav-open .left-nav-drawer,
      html[data-ma-layout="split-tb"] .player-screen.nav-open .left-nav-drawer {
        overflow-y: auto !important;
      }

      /* -------------------------------------------------------------------
         1. ULTRAWIDE 32:9 LAYOUT (Xeneon Edge)
         ------------------------------------------------------------------- */
      html[data-ma-layout="ultrawide"] .player-screen {
        display: flex !important;
        flex-direction: row !important;
        align-items: center !important;
        justify-content: flex-start !important;
        padding-top: var(--space-md) !important;
        padding-left: var(--space-lg) !important;
        padding-right: var(--space-lg) !important;
        gap: var(--space-lg) !important;
      }
      html[data-ma-layout="ultrawide"] .left-nav-drawer {
        width: 0 !important;
        padding: calc(var(--layout-unit) * 5) 0 0 0 !important;
      }
      html[data-ma-layout="ultrawide"] .player-screen.nav-open .left-nav-drawer {
        width: var(--nav-width) !important;
        opacity: 1 !important;
      }
      html[data-ma-layout="ultrawide"] .player-details-column {
        height: 100% !important;
        width: auto !important;
        flex: 1 1 0 !important;
      }
      html[data-ma-layout="ultrawide"] .track-metadata-block {
        align-items: flex-start !important;
        text-align: left !important;
      }
      html[data-ma-layout="ultrawide"] .track-quick-actions {
        justify-content: flex-start !important;
      }
      html[data-ma-layout="ultrawide"] .lyrics-stage {
        position: absolute !important;
        display: flex !important;
      }

      /* -------------------------------------------------------------------
         2. WIDESCREEN 16:9 & 16:10 LAYOUTS
         ------------------------------------------------------------------- */
      html[data-ma-layout="widescreen-16-9"] .standby-default-bg,
      html[data-ma-layout="widescreen-16-10"] .standby-default-bg {
        background-position: 60% center !important;
      }
      html[data-ma-layout="widescreen-16-9"] .standby-power-zone,
      html[data-ma-layout="widescreen-16-10"] .standby-power-zone {
        left: 27% !important;
        top: 50% !important;
      }
      html[data-ma-layout="widescreen-16-9"] .player-screen,
      html[data-ma-layout="widescreen-16-10"] .player-screen {
        display: flex !important;
        flex-direction: row !important;
        align-items: center !important;
        justify-content: flex-start !important;
        padding-top: calc(var(--layout-unit) * 3.8) !important;
        padding-left: var(--space-lg) !important;
        padding-right: calc(var(--layout-unit) * 5.2) !important;
        gap: 0 !important;
      }
      html[data-ma-layout="widescreen-16-9"] .left-nav-drawer,
      html[data-ma-layout="widescreen-16-10"] .left-nav-drawer {
        width: 0 !important;
        margin-right: 0 !important;
        padding: calc(var(--layout-unit) * 5) 0 0 0 !important;
        transition: width 0.38s cubic-bezier(0.22, 1, 0.36, 1), margin-right 0.38s cubic-bezier(0.22, 1, 0.36, 1), opacity 0.28s ease !important;
      }
      html[data-ma-layout="widescreen-16-9"] .player-screen.nav-open .left-nav-drawer,
      html[data-ma-layout="widescreen-16-10"] .player-screen.nav-open .left-nav-drawer {
        width: var(--nav-width) !important;
        margin-right: calc(var(--layout-unit) * 3.8) !important;
        opacity: 1 !important;
      }
      html[data-ma-layout="widescreen-16-9"] .media-card-column,
      html[data-ma-layout="widescreen-16-10"] .media-card-column {
        margin-left: calc(var(--layout-unit) * 3.2) !important;
        margin-right: calc(var(--layout-unit) * 5.0) !important;
        transition: margin-left 0.38s cubic-bezier(0.22, 1, 0.36, 1) !important;
      }
      html[data-ma-layout="widescreen-16-9"] .player-screen.nav-open .media-card-column,
      html[data-ma-layout="widescreen-16-10"] .player-screen.nav-open .media-card-column {
        margin-left: 0 !important;
      }
      html[data-ma-layout="widescreen-16-9"] .player-details-column,
      html[data-ma-layout="widescreen-16-10"] .player-details-column {
        flex: 1 1 0 !important;
        width: auto !important;
        min-width: 0 !important;
        height: min(100%, max(var(--card-size), 76%)) !important;
        padding: calc(var(--layout-unit) * 1.0) calc(var(--layout-unit) * 1.5) !important;
        justify-content: space-between !important;
        gap: calc(var(--layout-unit) * 1.6) !important;
      }
      html[data-ma-layout="widescreen-16-9"] .track-metadata-block,
      html[data-ma-layout="widescreen-16-10"] .track-metadata-block {
        padding-right: calc(var(--layout-unit) * 2.0) !important;
        align-items: flex-start !important;
        text-align: left !important;
      }
      html[data-ma-layout="widescreen-16-9"] .track-quick-actions,
      html[data-ma-layout="widescreen-16-10"] .track-quick-actions {
        justify-content: flex-start !important;
      }
      html[data-ma-layout="widescreen-16-9"] .track-title,
      html[data-ma-layout="widescreen-16-10"] .track-title,
      html[data-ma-layout="split-tb"] .track-title {
        white-space: normal !important;
        display: -webkit-box !important;
        -webkit-line-clamp: 2 !important;
        -webkit-box-orient: vertical !important;
      }
      html[data-ma-layout="widescreen-16-9"] .lyrics-stage,
      html[data-ma-layout="widescreen-16-10"] .lyrics-stage {
        position: relative !important;
        inset: auto !important;
        top: auto !important;
        bottom: auto !important;
        left: auto !important;
        right: auto !important;
        flex: 1 1 auto !important;
        min-height: 0 !important;
        width: 100% !important;
        display: flex !important;
      }

      /* -------------------------------------------------------------------
         3. 4:3 & 3:2 TOP / BOTTOM SPLIT LAYOUT (split-tb)
            Top: [Inline Slide-Out Nav] | [Album Art / Flip Card] | [Metadata + 5-Line Lyrics]
            Bottom: [Full-Width Seek Bar + 7-Button Transport Footer]
         ------------------------------------------------------------------- */
      html[data-ma-layout="split-tb"] .standby-default-bg {
        background-position: 63% center !important;
      }
      html[data-ma-layout="split-tb"] .standby-power-zone {
        left: 29% !important;
        top: 50% !important;
      }
      html[data-ma-layout="split-tb"] .player-screen {
        display: grid !important;
        grid-template-columns: auto auto minmax(0, 1fr) !important;
        grid-template-rows: auto minmax(0, 1fr) auto !important;
        align-items: stretch !important;
        column-gap: 0 !important;
        row-gap: calc(var(--layout-unit) * 1.8) !important;
        padding-top: calc(var(--layout-unit) * 8.6) !important;
        padding-left: calc(var(--layout-unit) * 4.0) !important;
        padding-right: calc(var(--layout-unit) * 4.4) !important;
      }
      html[data-ma-layout="split-tb"] .left-nav-drawer {
        grid-column: 1 !important;
        grid-row: 1 / 3 !important;
        align-self: center !important;
        max-height: 100% !important;
        width: 0 !important;
        margin-right: 0 !important;
        padding: 0 !important;
        gap: calc(var(--layout-unit) * 1.15) !important;
        transition: width 0.38s cubic-bezier(0.22, 1, 0.36, 1), margin-right 0.38s cubic-bezier(0.22, 1, 0.36, 1), opacity 0.28s ease !important;
      }
      html[data-ma-layout="split-tb"] .left-nav-drawer .nav-item-btn {
        padding: calc(var(--layout-unit) * 1.35) calc(var(--layout-unit) * 2.0) !important;
      }
      html[data-ma-layout="split-tb"] .player-screen.nav-open .left-nav-drawer {
        width: var(--nav-width) !important;
        margin-right: calc(var(--layout-unit) * 3.2) !important;
        opacity: 1 !important;
      }
      html[data-ma-layout="split-tb"] .media-card-column {
        grid-column: 2 !important;
        grid-row: 1 / 3 !important;
        align-self: center !important;
        margin-left: 0 !important;
        margin-right: calc(var(--layout-unit) * 4.2) !important;
      }
      html[data-ma-layout="split-tb"] .player-details-column {
        display: contents !important;
      }
      html[data-ma-layout="split-tb"] .track-metadata-block {
        grid-column: 3 !important;
        grid-row: 1 !important;
        align-self: start !important;
        align-items: flex-start !important;
        text-align: left !important;
        padding-top: calc(var(--layout-unit) * 0.8) !important;
        padding-right: calc(var(--layout-unit) * 1.5) !important;
      }
      html[data-ma-layout="split-tb"] .track-quick-actions {
        justify-content: flex-start !important;
      }
      html[data-ma-layout="split-tb"] .lyrics-stage {
        grid-column: 3 !important;
        grid-row: 2 !important;
        position: relative !important;
        inset: auto !important;
        top: auto !important;
        bottom: auto !important;
        left: auto !important;
        right: auto !important;
        width: 100% !important;
        min-height: 0 !important;
        align-self: center !important;
        display: flex !important;
        z-index: auto !important;
        isolation: auto !important;
      }
      html[data-ma-layout="split-tb"] .lyric-line {
        font-size: calc(var(--font-artist) * 1.02) !important;
        min-height: calc(var(--layout-unit) * 4.8) !important;
      }
      html[data-ma-layout="split-tb"] .player-bottom-controls {
        grid-column: 1 / -1 !important;
        grid-row: 3 !important;
        width: 100% !important;
        padding: calc(var(--layout-unit) * 0.6) calc(var(--layout-unit) * 0.8) 0 !important;
        gap: calc(var(--layout-unit) * 1.8) !important;
      }
      html[data-ma-layout="split-tb"] .volume-popup-pill {
        right: calc(var(--layout-unit) * 5.2) !important;
        top: auto !important;
        bottom: max(calc(var(--layout-unit) * 18.5), 140px) !important;
        height: min(44vh, calc(var(--layout-unit) * 38)) !important;
      }

      /* -------------------------------------------------------------------
         4. PORTRAIT STACK LAYOUT (Custom W < H or Vertical Mobile)
         ------------------------------------------------------------------- */
      html[data-ma-layout="portrait"] .left-nav-drawer {
        position: absolute !important;
        top: calc(var(--layout-unit) * 9.8) !important;
        left: var(--space-md) !important;
        z-index: 29 !important;
        background: rgba(16, 11, 26, 0.94) !important;
        backdrop-filter: blur(20px) !important;
        -webkit-backdrop-filter: blur(20px) !important;
        border: 1px solid rgba(255, 255, 255, 0.16) !important;
        border-radius: var(--radius-card) !important;
        padding: 0 !important;
        pointer-events: none !important;
      }
      html[data-ma-layout="portrait"] .player-screen.nav-open .left-nav-drawer {
        width: var(--nav-width) !important;
        padding: var(--space-sm) !important;
        opacity: 1 !important;
        pointer-events: auto !important;
      }
      html[data-ma-layout="portrait"] .standby-power-zone {
        left: 50% !important;
        top: 42% !important;
      }
      html[data-ma-layout="portrait"] .standby-custom-logo {
        right: 50% !important;
        top: 78% !important;
        transform: translate(50%, -50%) !important;
      }
      html[data-ma-layout="portrait"] .player-screen {
        display: flex !important;
        flex-direction: column !important;
        align-items: center !important;
        justify-content: space-between !important;
        padding-top: calc(var(--layout-unit) * 9.5) !important;
        padding-left: var(--space-md) !important;
        padding-right: var(--space-md) !important;
        gap: var(--space-sm) !important;
      }
      html[data-ma-layout="portrait"] .media-card-column {
        margin-left: 0 !important;
      }
      html[data-ma-layout="portrait"] .player-details-column {
        width: 100% !important;
        flex: 1 1 auto !important;
        padding: 0 var(--space-xs) !important;
        justify-content: space-between !important;
        gap: var(--space-sm) !important;
      }
      html[data-ma-layout="portrait"] .track-metadata-block {
        align-items: center !important;
        text-align: center !important;
        padding-right: 0 !important;
      }
      html[data-ma-layout="portrait"] .track-quick-actions {
        justify-content: center !important;
      }
      html[data-ma-layout="portrait"] .lyrics-stage {
        position: relative !important;
        inset: auto !important;
        top: auto !important;
        bottom: auto !important;
        left: auto !important;
        right: auto !important;
        width: 100% !important;
        flex: 1 1 auto !important;
        display: none !important;
      }
      html[data-ma-layout="portrait"] .lyrics-stage.is-open {
        display: flex !important;
      }

      /* -------------------------------------------------------------------
         5. 3-STAGE MILKDROP FOCUS MODE (mini & fullscreen) ACROSS ALL LAYOUTS
         ------------------------------------------------------------------- */
      /* Anchor album art card's top-left corner so scaling shrinks from bottom-right up to top-left */
      html[data-ma-layout="ultrawide"] .media-card-column,
      html[data-ma-layout="widescreen-16-9"] .media-card-column,
      html[data-ma-layout="widescreen-16-10"] .media-card-column,
      html[data-ma-layout="split-tb"] .media-card-column {
        height: var(--card-size) !important;
        align-items: flex-start !important;
        justify-content: flex-start !important;
      }
      html[data-ma-layout="portrait"] .media-card-column {
        width: var(--card-size) !important;
        height: var(--card-size) !important;
        align-items: flex-start !important;
        justify-content: flex-start !important;
      }
      html[data-ma-layout="split-tb"] .widget-root.milkdrop-focus-mini .track-metadata-block,
      html[data-ma-layout="split-tb"] .widget-root.milkdrop-focus-mini .lyrics-stage {
        opacity: 0.35 !important;
      }
      html[data-ma-layout="split-tb"] .widget-root.milkdrop-focus-full .track-metadata-block {
        opacity: 0 !important;
        pointer-events: none !important;
      }
      html[data-ma-layout] .widget-root.milkdrop-focus-full .lyrics-stage {
        position: fixed !important;
        left: 50% !important;
        top: 50% !important;
        right: auto !important;
        bottom: auto !important;
        width: 84vw !important;
        max-width: 1500px !important;
        flex: 0 0 auto !important;
        transform: translate(-50%, calc(-50% + 28px)) !important;
        opacity: 0 !important;
        pointer-events: none !important;
        z-index: 20 !important;
        display: flex !important;
      }
      html[data-ma-layout] .widget-root.milkdrop-focus-full .lyrics-stage.is-open {
        transform: translate(-50%, -50%) !important;
        opacity: 1 !important;
        pointer-events: auto !important;
      }
      html[data-ma-fit="framed"] .widget-root.milkdrop-focus-full .lyrics-stage {
        width: calc(var(--ma-canvas-w) * 0.84) !important;
        max-width: calc(var(--ma-canvas-w) * 0.88) !important;
      }
      html[data-ma-fit="framed"] .milkdrop-menu-card,
      html[data-ma-fit="framed"] .modal-card {
        max-height: calc(var(--ma-canvas-h) * 0.88) !important;
        max-width: calc(var(--ma-canvas-w) * 0.90) !important;
      }
      html[data-ma-fit="framed"] #speaker-modal-list {
        min-height: 0 !important;
        max-height: calc(var(--ma-canvas-h) * 0.54) !important;
      }
      html[data-ma-fit="framed"] #milkdrop-preset-list {
        min-height: 0 !important;
        max-height: calc(var(--ma-canvas-h) * 0.44) !important;
      }

      /* -------------------------------------------------------------------
         6. SIMPLE VISUALIZER UI & BACKGROUND ART OVERRIDE
         ------------------------------------------------------------------- */
      .widget-root.milkdrop-focus-full.simple-viz-active .ambient-art-layer {
        filter: blur(5px) saturate(1.2);
      }
      .widget-root.simple-hide-bg-art .ambient-art-layer,
      .widget-root.simple-hide-bg-art .ambient-scrim,
      .widget-root.simple-hide-bg-art .milkdrop-tint {
        opacity: 0 !important;
      }
      .widget-root.simple-hide-bg-art .main-glass {
        background-color: var(--simple-bg-color, #0e0816) !important;
      }
      .simple-effect-grid {
        display: grid;
        grid-template-columns: repeat(4, minmax(0, 1fr));
        gap: 6px;
        width: 100%;
      }
      .simple-effect-btn {
        padding: 7px 4px;
        border-radius: 8px;
        border: 1px solid rgba(255, 255, 255, 0.28);
        background: transparent;
        color: var(--menu-text-color, #f8fafc);
        font-size: max(11px, calc(var(--layout-unit) * 1.9));
        font-weight: 600;
        cursor: pointer;
        text-align: center;
        white-space: nowrap;
        overflow: hidden;
        text-overflow: ellipsis;
        transition: background 0.16s ease, border-color 0.16s ease, color 0.16s ease;
      }
      .simple-effect-btn:hover {
        background: rgba(255, 255, 255, 0.1);
      }
      .simple-effect-btn.is-selected {
        background: var(--active-accent, #c084fc);
        border-color: var(--active-accent, #c084fc);
        color: #0e0816;
        font-weight: 700;
      }
      .simple-random-row {
        display: flex;
        align-items: center;
        justify-content: space-between;
        gap: 8px;
        padding: 2px 0;
      }
      .simple-random-label {
        font-size: max(11px, calc(var(--layout-unit) * 1.9));
        color: var(--menu-text-color, #f8fafc);
        opacity: 0.86;
        font-weight: 600;
      }
      .simple-opts-panel {
        display: flex;
        flex-direction: column;
        gap: 9px;
        padding-top: 6px;
        border-top: 1px solid rgba(255, 255, 255, 0.1);
      }
      .simple-opt-row {
        display: flex;
        align-items: center;
        justify-content: space-between;
        gap: 8px;
        flex-wrap: wrap;
      }
      .simple-opt-label {
        font-size: max(11px, calc(var(--layout-unit) * 1.85));
        color: var(--menu-text-color, #f8fafc);
        opacity: 0.85;
        font-weight: 600;
      }
      .simple-opt-pills {
        display: flex;
        flex-wrap: wrap;
        gap: 4px;
        justify-content: flex-end;
      }
      .simple-opt-pill {
        padding: 4px 8px;
        border-radius: 6px;
        border: 1px solid rgba(255, 255, 255, 0.24);
        background: transparent;
        color: var(--menu-text-color, #f8fafc);
        font-size: max(10px, calc(var(--layout-unit) * 1.65));
        font-weight: 600;
        cursor: pointer;
        transition: background 0.14s ease, border-color 0.14s ease, color 0.14s ease;
      }
      .simple-opt-pill.is-selected {
        background: var(--active-accent, #c084fc);
        border-color: var(--active-accent, #c084fc);
        color: #0e0816;
        font-weight: 700;
      }
      .simple-color-input {
        width: 28px;
        height: 24px;
        padding: 0;
        border: 1px solid rgba(255, 255, 255, 0.32);
        border-radius: 6px;
        background: transparent;
        cursor: pointer;
      }

      #ma-platform-root {
        position: fixed;
        z-index: 9000;
        bottom: 14px;
        right: 14px;
        font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif;
        color: #f8fafc;
        user-select: none;
        pointer-events: none;
      }
      .ma-plat-pill {
        pointer-events: auto;
        display: flex;
        align-items: center;
        gap: 6px;
        padding: 6px 12px;
        border-radius: 999px;
        background: rgba(15, 10, 25, 0.78);
        border: 1px solid rgba(255, 255, 255, 0.16);
        backdrop-filter: blur(14px);
        -webkit-backdrop-filter: blur(14px);
        box-shadow: 0 8px 24px rgba(0, 0, 0, 0.45);
        cursor: pointer;
        transition: opacity 0.35s ease, transform 0.25s ease, background 0.2s ease;
        opacity: 0.88;
        font-size: 12px;
        font-weight: 600;
        letter-spacing: 0.02em;
        color: #f8fafc;
      }
      .ma-plat-pill.is-idle {
        opacity: 0.16;
      }
      .ma-plat-pill.is-drawer-open {
        opacity: 0 !important;
        pointer-events: none !important;
        transform: translateY(6px);
      }
      .ma-plat-pill:hover, .ma-plat-pill:focus-within {
        opacity: 1 !important;
        background: rgba(24, 16, 40, 0.92);
        transform: translateY(-1px);
      }
      .ma-plat-pill svg {
        width: 15px;
        height: 15px;
        fill: currentColor;
      }
      .ma-plat-badge {
        padding: 2px 7px;
        border-radius: 999px;
        background: rgba(192, 132, 252, 0.22);
        color: #e9d5ff;
        font-size: 11px;
      }
      .ma-plat-backdrop {
        position: fixed;
        inset: 0;
        background: rgba(6, 4, 12, 0.62);
        backdrop-filter: blur(6px);
        -webkit-backdrop-filter: blur(6px);
        opacity: 0;
        pointer-events: none;
        transition: opacity 0.25s ease;
        z-index: 99998;
      }
      .ma-plat-backdrop.is-open {
        opacity: 1;
        pointer-events: auto;
      }
      .ma-plat-drawer {
        position: fixed;
        top: 0;
        right: 0;
        bottom: 0;
        width: min(460px, 92vw);
        background: rgba(16, 12, 26, 0.97);
        border-left: 1px solid rgba(255, 255, 255, 0.14);
        box-shadow: -16px 0 48px rgba(0, 0, 0, 0.65);
        transform: translateX(104%);
        transition: transform 0.28s cubic-bezier(0.22, 1, 0.36, 1);
        z-index: 99999;
        display: flex;
        flex-direction: column;
        pointer-events: auto;
        color: #f1f5f9;
        font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif;
      }
      .ma-plat-drawer.is-open {
        transform: translateX(0);
      }
      .ma-plat-header {
        display: flex;
        align-items: center;
        justify-content: space-between;
        padding: 16px 20px;
        border-bottom: 1px solid rgba(255, 255, 255, 0.1);
      }
      .ma-plat-title {
        font-size: 16px;
        font-weight: 700;
        display: flex;
        align-items: center;
        gap: 8px;
      }
      .ma-plat-actions {
        display: flex;
        align-items: center;
        gap: 8px;
      }
      .ma-plat-btn {
        background: rgba(255, 255, 255, 0.08);
        border: 1px solid rgba(255, 255, 255, 0.14);
        color: #f8fafc;
        padding: 6px 12px;
        border-radius: 8px;
        font-size: 12px;
        font-weight: 600;
        cursor: pointer;
        text-decoration: none;
        display: inline-flex;
        align-items: center;
        gap: 5px;
      }
      .ma-plat-btn:hover {
        background: rgba(255, 255, 255, 0.15);
      }
      .ma-plat-btn.is-primary {
        background: #9333ea;
        border-color: #a855f7;
      }
      .ma-plat-btn.is-primary:hover {
        background: #a855f7;
      }
      .ma-plat-body {
        flex: 1 1 auto;
        overflow-y: auto;
        padding: 16px 20px 28px;
        display: flex;
        flex-direction: column;
        gap: 18px;
      }
      .ma-plat-group {
        background: rgba(255, 255, 255, 0.04);
        border: 1px solid rgba(255, 255, 255, 0.08);
        border-radius: 12px;
        padding: 14px 16px;
        display: flex;
        flex-direction: column;
        gap: 12px;
      }
      .ma-plat-group-title {
        font-size: 13px;
        font-weight: 700;
        text-transform: uppercase;
        letter-spacing: 0.06em;
        color: #c084fc;
      }
      .ma-plat-group-desc {
        font-size: 11.5px;
        line-height: 1.45;
        color: rgba(241, 245, 249, 0.65);
        white-space: pre-line;
        background: rgba(0, 0, 0, 0.25);
        padding: 8px 10px;
        border-radius: 8px;
      }
      .ma-plat-field {
        display: flex;
        flex-direction: column;
        gap: 5px;
      }
      .ma-plat-field.is-row {
        flex-direction: row;
        align-items: center;
        justify-content: space-between;
      }
      .ma-plat-label {
        font-size: 13px;
        font-weight: 500;
        color: #e2e8f0;
        display: flex;
        justify-content: space-between;
        align-items: center;
      }
      .ma-plat-input, .ma-plat-select {
        width: 100%;
        box-sizing: border-box;
        background: rgba(0, 0, 0, 0.35);
        border: 1px solid rgba(255, 255, 255, 0.16);
        border-radius: 8px;
        padding: 8px 10px;
        color: #fff;
        font-size: 13px;
      }
      .ma-plat-color-row {
        display: flex;
        align-items: center;
        gap: 8px;
      }
      .ma-plat-color {
        width: 36px;
        height: 32px;
        border: none;
        border-radius: 6px;
        background: transparent;
        cursor: pointer;
      }
      .ma-plat-slider {
        width: 100%;
        accent-color: #c084fc;
      }
      .ma-plat-switch {
        width: 40px;
        height: 22px;
        accent-color: #c084fc;
        cursor: pointer;
      }
      .ma-plat-media-row {
        display: flex;
        gap: 6px;
      }
      .ma-plat-status {
        font-size: 12px;
        color: #4ade80;
        min-height: 16px;
      }
    `;
    document.body.appendChild(style);
    applyPlatformLayout();

    const root = document.createElement('div');
    root.id = 'ma-platform-root';

    const pill = document.createElement('button');
    pill.className = 'ma-plat-pill';
    pill.title = 'Open Widget & Profile Settings';
    pill.innerHTML = `
      <svg viewBox="0 0 24 24"><path d="M19.14 12.94c.04-.3.06-.61.06-.94 0-.32-.02-.64-.07-.94l2.03-1.58a.49.49 0 0 0 .12-.61l-1.92-3.32a.49.49 0 0 0-.59-.22l-2.39.96c-.5-.38-1.03-.7-1.62-.94l-.36-2.54a.484.484 0 0 0-.48-.41h-3.84c-.24 0-.43.17-.47.41l-.36 2.54c-.59.24-1.13.57-1.62.94l-2.39-.96a.49.49 0 0 0-.59.22L2.74 8.87c-.12.21-.08.47.12.61l2.03 1.58c-.05.3-.07.62-.07.94s.02.64.07.94l-2.03 1.58a.49.49 0 0 0-.12.61l1.92 3.32c.12.22.37.29.59.22l2.39-.96c.5.38 1.03.7 1.62.94l.36 2.54c.05.24.24.41.48.41h3.84c.24 0 .44-.17.47-.41l.36-2.54c.59-.24 1.13-.56 1.62-.94l2.39.96c.22.08.47 0 .59-.22l1.92-3.32c.12-.22.07-.47-.12-.61l-2.01-1.58zM12 15.6c-1.98 0-3.6-1.62-3.6-3.6s1.62-3.6 3.6-3.6 3.6 1.62 3.6 3.6-1.62 3.6-3.6 3.6z"/></svg>
      <span>${widgetSchema.name}</span>
      <span class="ma-plat-badge" id="ma-plat-pill-profile">${(profilesMap[activeProfileId] && profilesMap[activeProfileId].name) || activeProfileId}</span>
    `;

    const backdrop = document.createElement('div');
    backdrop.className = 'ma-plat-backdrop';

    const drawer = document.createElement('div');
    drawer.className = 'ma-plat-drawer';

    const base = getPlatformBasePath();
    const launcherHref = (base || '') + '/?launcher=1';

    drawer.innerHTML = `
      <div class="ma-plat-header">
        <div class="ma-plat-title">
          <span>${widgetSchema.name} Settings</span>
        </div>
        <div class="ma-plat-actions">
          <button class="ma-plat-btn" id="ma-plat-fullscreen" title="Toggle Fullscreen Mode">⛶ Fullscreen</button>
          <button class="ma-plat-btn is-primary" id="ma-plat-install-pwa" style="display:none;" title="Install as Standalone Web App">Install App</button>
          <a class="ma-plat-btn" href="${launcherHref}" title="Open All Widgets & HA Sidebar Launcher">All Widgets</a>
          <button class="ma-plat-btn" id="ma-plat-close">Close</button>
        </div>
      </div>
      <div class="ma-plat-body" id="ma-plat-body"></div>
    `;

    document.body.appendChild(backdrop);
    document.body.appendChild(drawer);
    root.appendChild(pill);
    document.body.appendChild(root);

    // Unified 3-stage cover-art card gestures & hamburger menu behavior for HA plugin
    (function setupPlatformCardAndMenuGestures() {
      const frontFace = document.querySelector('.flip-face-front');
      const flipCard = document.getElementById('flip-card');
      const widgetRoot = document.querySelector('.widget-root');
      const hamburgerBtn = document.getElementById('hamburger-btn');
      const playerScreen = document.getElementById('player-screen');
      if (!frontFace || !widgetRoot) return;

      let tapId = null;
      let startX = 0;
      let startY = 0;
      let swiped = false;
      let hFlipping = false;
      let hFlipDeg = 0;
      let hFlipReachedEdge = false;
      let hFlipCardRect = null;
      let hFlipLoaded = false;
      let lastTapTime = 0;
      let lastTapX = 0;
      let lastTapY = 0;
      let singleTapTimer = null;

      function completeLeftFlipToStandard() {
        if (!flipCard) return;
        flipCard.style.transition = 'transform 0.28s cubic-bezier(0.22, 1, 0.36, 1)';
        flipCard.style.transform = 'rotateY(-180deg)';
        setTimeout(function() {
          flipCard.style.transition = 'none';
          flipCard.style.transform = '';
          if (typeof window.setCardFlipped === 'function') window.setCardFlipped(true);
          void flipCard.offsetWidth;
          flipCard.style.transition = '';
        }, 290);
      }

      frontFace.addEventListener('pointerdown', function(evt) {
        if (flipCard && flipCard.classList.contains('is-flipped')) return;
        if (widgetRoot.classList.contains('milkdrop-focus-full')) return;
        if (evt.button !== undefined && evt.button !== 0 && evt.pointerType === 'mouse') return;
        // Take full ownership of frontFace pointer lifecycle so MA-Roon's listener never holds a stale pointerId
        evt.stopImmediatePropagation();
        tapId = evt.pointerId;
        startX = evt.clientX;
        startY = evt.clientY;
        swiped = false;
        hFlipping = false;
        hFlipDeg = 0;
        hFlipReachedEdge = false;
        hFlipCardRect = frontFace.getBoundingClientRect();
        hFlipLoaded = false;
        try { frontFace.setPointerCapture(evt.pointerId); } catch (e) {}
      }, { capture: true });

      frontFace.addEventListener('pointermove', function(evt) {
        evt.stopImmediatePropagation();
        if (tapId === null || evt.pointerId !== tapId) return;
        if (evt.pointerType === 'mouse' && (evt.buttons & 1) === 0) {
          if (hFlipping && flipCard) {
            flipCard.style.transition = '';
            flipCard.style.transform = '';
          }
          tapId = null;
          hFlipping = false;
          return;
        }
        if (flipCard && flipCard.classList.contains('is-flipped')) return;
        if (widgetRoot.classList.contains('milkdrop-focus-full')) return;

        const dx = evt.clientX - startX;
        const dy = evt.clientY - startY;
        const isMini = widgetRoot.classList.contains('milkdrop-focus-mini');

        if (hFlipping) {
          const halfW = Math.max(60, (hFlipCardRect ? hFlipCardRect.width : 300) * 0.5);
          const progress = Math.min(1, Math.abs(dx) / halfW);
          if (hFlipCardRect && Math.abs(dx) >= 24 && (evt.clientX <= hFlipCardRect.left + 8 || evt.clientX >= hFlipCardRect.right - 8)) {
            hFlipReachedEdge = true;
          }
          const clampedProgress = hFlipReachedEdge ? 1 : progress;
          hFlipDeg = (dx < 0 ? -1 : 1) * 180 * clampedProgress;
          if (flipCard) {
            flipCard.style.transform = 'rotateY(' + hFlipDeg.toFixed(1) + 'deg)';
          }
          return;
        }

        if (swiped) return;

        // Horizontal swipe on large card = 1:1 interactive flip to last known menu (without expanding left menu)
        if (!isMini && Math.abs(dx) >= 10 && Math.abs(dx) > Math.abs(dy)) {
          hFlipping = true;
          swiped = true;
          if (singleTapTimer) { clearTimeout(singleTapTimer); singleTapTimer = null; }
          lastTapTime = 0;
          if (flipCard) {
            flipCard.style.transition = 'none';
          }
          if (!hFlipLoaded) {
            hFlipLoaded = true;
            if (typeof window.loadActiveLibraryCategory === 'function') window.loadActiveLibraryCategory();
          }
          const halfW = Math.max(60, (hFlipCardRect ? hFlipCardRect.width : 300) * 0.5);
          const progress = Math.min(1, Math.abs(dx) / halfW);
          hFlipDeg = (dx < 0 ? -1 : 1) * 180 * progress;
          if (flipCard) {
            flipCard.style.transform = 'rotateY(' + hFlipDeg.toFixed(1) + 'deg)';
          }
          return;
        }

        const upThreshold = isMini ? -22 : -36;
        const downThreshold = 24;

        if (Math.abs(dy) > Math.abs(dx)) {
          if (dy <= upThreshold) {
            swiped = true;
            if (singleTapTimer) { clearTimeout(singleTapTimer); singleTapTimer = null; }
            lastTapTime = 0;
            if (typeof window.setMilkdropFocusMode === 'function') {
              window.setMilkdropFocusMode(isMini ? 'fullscreen' : 'mini');
            }
          } else if (dy >= downThreshold && isMini) {
            swiped = true;
            if (singleTapTimer) { clearTimeout(singleTapTimer); singleTapTimer = null; }
            lastTapTime = 0;
            if (typeof window.setMilkdropFocusMode === 'function') {
              window.setMilkdropFocusMode('normal');
            }
          }
        }
      }, { capture: true });

      frontFace.addEventListener('pointerup', function(evt) {
        evt.stopImmediatePropagation();
        if (tapId === null || evt.pointerId !== tapId) return;
        tapId = null;
        try { frontFace.releasePointerCapture(evt.pointerId); } catch (e) {}

        if (hFlipping) {
          hFlipping = false;
          const shouldFlip = hFlipReachedEdge || Math.abs(hFlipDeg) >= 90;
          if (flipCard) {
            if (shouldFlip) {
              if (hFlipDeg < 0) {
                completeLeftFlipToStandard();
              } else {
                flipCard.style.transition = '';
                flipCard.style.transform = '';
                if (typeof window.setCardFlipped === 'function') window.setCardFlipped(true);
              }
            } else {
              flipCard.style.transition = '';
              flipCard.style.transform = '';
            }
          }
          return;
        }

        if (swiped) return;
        if (flipCard && flipCard.classList.contains('is-flipped')) return;
        if (widgetRoot.classList.contains('milkdrop-focus-full')) return;
        if (Math.hypot(evt.clientX - startX, evt.clientY - startY) > 16) return;

        const now = Date.now();
        const isMini = widgetRoot.classList.contains('milkdrop-focus-mini');
        if (now - lastTapTime <= 260 && Math.hypot(evt.clientX - lastTapX, evt.clientY - lastTapY) <= 45) {
          if (singleTapTimer) {
            clearTimeout(singleTapTimer);
            singleTapTimer = null;
          }
          lastTapTime = 0;
          if (typeof window.setMilkdropFocusMode === 'function') {
            window.setMilkdropFocusMode(isMini ? 'fullscreen' : 'mini');
          }
        } else {
          lastTapTime = now;
          lastTapX = evt.clientX;
          lastTapY = evt.clientY;
          if (singleTapTimer) clearTimeout(singleTapTimer);
          singleTapTimer = setTimeout(function() {
            singleTapTimer = null;
            lastTapTime = 0;
            if (isMini) {
              // Single tap small card = grow card
              if (typeof window.setMilkdropFocusMode === 'function') {
                window.setMilkdropFocusMode('normal');
              }
            } else {
              // Single tap large card = flip to last menu item without expanding left menu
              if (typeof window.setCardFlipped === 'function') window.setCardFlipped(true);
              if (typeof window.loadActiveLibraryCategory === 'function') window.loadActiveLibraryCategory();
            }
          }, 260);
        }
      }, { capture: true });

      frontFace.addEventListener('pointercancel', function(evt) {
        evt.stopImmediatePropagation();
        if (hFlipping && flipCard) {
          flipCard.style.transition = '';
          flipCard.style.transform = '';
        }
        tapId = null;
        swiped = false;
        hFlipping = false;
      }, { capture: true });

      frontFace.addEventListener('lostpointercapture', function() {
        if (hFlipping && flipCard) {
          flipCard.style.transition = '';
          flipCard.style.transform = '';
        }
        tapId = null;
        swiped = false;
        hFlipping = false;
      }, { capture: true });

      // Mouse wheel over unflipped card: wheel up = shrink (like swipe up), wheel down = grow (like swipe down)
      let lastWheelAt = 0;
      frontFace.addEventListener('wheel', function(evt) {
        if (flipCard && flipCard.classList.contains('is-flipped')) return;
        if (widgetRoot.classList.contains('milkdrop-focus-full')) return;
        if (Math.abs(evt.deltaY) <= Math.abs(evt.deltaX) || Math.abs(evt.deltaY) < 4) return;
        evt.preventDefault();
        const now = Date.now();
        if (now - lastWheelAt < 260) return;
        lastWheelAt = now;
        const isMini = widgetRoot.classList.contains('milkdrop-focus-mini');
        if (evt.deltaY < 0) {
          if (typeof window.setMilkdropFocusMode === 'function') {
            window.setMilkdropFocusMode(isMini ? 'fullscreen' : 'mini');
          }
        } else if (isMini) {
          if (typeof window.setMilkdropFocusMode === 'function') {
            window.setMilkdropFocusMode('normal');
          }
        }
      }, { passive: false });

      // Touch slide down in fullscreen mode = grow card one step to small (mini)
      let fsSwipeId = null;
      let fsSwipeX = 0;
      let fsSwipeY = 0;
      widgetRoot.addEventListener('pointerdown', function(evt) {
        if (!widgetRoot.classList.contains('milkdrop-focus-full')) return;
        if (evt.button !== undefined && evt.button !== 0 && evt.pointerType === 'mouse') return;
        if (document.querySelector('.modal-backdrop.is-open')) return;
        fsSwipeId = evt.pointerId;
        fsSwipeX = evt.clientX;
        fsSwipeY = evt.clientY;
      }, { capture: true });

      widgetRoot.addEventListener('pointerup', function(evt) {
        if (fsSwipeId === null || evt.pointerId !== fsSwipeId) return;
        fsSwipeId = null;
        if (!widgetRoot.classList.contains('milkdrop-focus-full')) return;
        const dx = evt.clientX - fsSwipeX;
        const dy = evt.clientY - fsSwipeY;
        if (dy >= 36 && Math.abs(dy) > Math.abs(dx)) {
          if (typeof window.setMilkdropFocusMode === 'function') {
            window.setMilkdropFocusMode('mini');
          }
        }
      }, { capture: true });

      // Hamburger menu button behavior by card state
      if (hamburgerBtn) {
        hamburgerBtn.addEventListener('click', function(evt) {
          evt.stopImmediatePropagation();
          if (widgetRoot.classList.contains('milkdrop-focus-full')) {
            // Card hidden + tap menu = grow card to large, do not flip card, do not show left menu
            if (typeof window.setMilkdropFocusMode === 'function') window.setMilkdropFocusMode('normal');
            if (typeof window.setCardFlipped === 'function') window.setCardFlipped(false);
            if (typeof window.setNavOpen === 'function') window.setNavOpen(false);
            return;
          }
          if (widgetRoot.classList.contains('milkdrop-focus-mini')) {
            // Card small + tap menu = grow card, flip to last known menu, and expand left menu
            if (typeof window.setMilkdropFocusMode === 'function') window.setMilkdropFocusMode('normal');
            if (typeof window.setNavOpen === 'function') window.setNavOpen(true);
            if (!flipCard || !flipCard.classList.contains('is-flipped')) {
              if (typeof window.setCardFlipped === 'function') window.setCardFlipped(true);
              if (typeof window.loadActiveLibraryCategory === 'function') window.loadActiveLibraryCategory();
            }
            return;
          }
          // Card large + tap menu = toggle left menu; when expanding, also flip card to last known menu
          const isNavOpen = playerScreen && playerScreen.classList.contains('nav-open');
          if (!isNavOpen) {
            if (typeof window.setNavOpen === 'function') window.setNavOpen(true);
            if (!flipCard || !flipCard.classList.contains('is-flipped')) {
              if (typeof window.setCardFlipped === 'function') window.setCardFlipped(true);
              if (typeof window.loadActiveLibraryCategory === 'function') window.loadActiveLibraryCategory();
            }
          } else {
            if (typeof window.setNavOpen === 'function') window.setNavOpen(false);
          }
        }, { capture: true });
      }
    })();

    // Shared 3-tier Audio Feed (Sendspin + /milkdrop_visualizer WS Relay + Procedural Fallback)
    // with true 3-band IIR frequency separation (Bass <180Hz, Mid 180Hz-2.2kHz, Treble >2.2kHz) + 36-band Goertzel Spectrum
    if (!window.__maSharedAudioFeed) window.__maSharedAudioFeed = (function() {
      const N = 1024;
      const wM = new Uint8Array(N);
      const wL = new Uint8Array(N);
      const wR = new Uint8Array(N);
      let relayWs = null;
      let relayUrl = '';
      let relayFrames = [];
      let relayOffsetUs = null;
      let lastRelayAt = 0;
      let pingTimer = null;
      let clockSamples = [];

      // Precompute 36 log-spaced Goertzel coefficients (assuming ~44.1kHz-48kHz, 4x downsampled to 256 pts -> fs_eff ~11500Hz)
      const BINS = 36;
      const DS_STEP = 4;
      const DS_N = N / DS_STEP; // 256
      const FS_EFF = 11500;
      const coeffs = new Float32Array(BINS);
      for (let b = 0; b < BINS; b++) {
        const freq = 55 * Math.pow(5200 / 55, b / (BINS - 1));
        const omega = (2 * Math.PI * freq) / FS_EFF;
        coeffs[b] = 2 * Math.cos(omega);
      }

      function nowUs() { return Math.round(performance.now() * 1000); }

      function parseBin(buf) {
        if (!(buf instanceof ArrayBuffer) || buf.byteLength < 10) return null;
        const view = new DataView(buf);
        const ftype = view.getUint8(0);
        if (ftype !== 22 || buf.byteLength < 9 + N) return null;
        let ts = 0;
        try { ts = Number(view.getBigInt64(1, false)); }
        catch (e) { ts = view.getInt32(1, false) * 4294967296 + view.getUint32(5, false); }
        return { timestampUs: ts, samples: new Uint8Array(buf, 9, N) };
      }

      function closeRelay() {
        if (pingTimer) { clearInterval(pingTimer); pingTimer = null; }
        relayUrl = '';
        relayFrames = [];
        clockSamples = [];
        relayOffsetUs = null;
        lastRelayAt = 0;
        if (relayWs) {
          try {
            if (relayWs.readyState === 1) relayWs.send(JSON.stringify({ type: 'client/goodbye', payload: { reason: 'user_request' } }));
            relayWs.onclose = null; relayWs.onerror = null; relayWs.onmessage = null;
            relayWs.close();
          } catch (e) {}
          relayWs = null;
        }
      }

      function syncRelay(active) {
        if (!active || (typeof state !== 'undefined' && (state.isStandby || state.connectionStatus !== 'connected'))) {
          if (relayWs || relayUrl) closeRelay();
          return;
        }
        const rawHttp = (typeof maClient !== 'undefined' && maClient && (maClient.baseHttpUrl || maClient.reportedServerUrl))
          || (typeof state !== 'undefined' && state.cachedSettings && state.cachedSettings.localServerUrl)
          || (typeof getIcueProperty === 'function' ? getIcueProperty('localServerUrl') : '')
          || '';
        const pid = (typeof state !== 'undefined' && state.selectedPlayerId) ? state.selectedPlayerId : '';
        if (!rawHttp || !pid || pid.indexOf('demo_speaker_') === 0) {
          if (relayWs || relayUrl) closeRelay();
          return;
        }
        const wsBase = String(rawHttp).trim().replace(/^http/i, 'ws').replace(/\/ws\/?$/, '').replace(/\/+$/, '');
        const desired = wsBase + '/milkdrop_visualizer?player=' + encodeURIComponent(pid);
        if (desired === relayUrl && relayWs && (relayWs.readyState === 0 || relayWs.readyState === 1)) return;
        closeRelay();
        relayUrl = desired;
        try {
          const ws = new WebSocket(desired);
          ws.binaryType = 'arraybuffer';
          relayWs = ws;
          const startTimeSync = function() {
            if (pingTimer) clearInterval(pingTimer);
            let burst = 0;
            const sendPing = function() {
              if (ws.readyState === 1) {
                try { ws.send(JSON.stringify({ type: 'client/time', payload: { client_transmitted: nowUs() } })); } catch (e) {}
              }
            };
            sendPing();
            pingTimer = setInterval(function() {
              sendPing();
              burst++;
              if (burst >= 8 && pingTimer) {
                clearInterval(pingTimer);
                pingTimer = setInterval(sendPing, 5000);
              }
            }, 250);
          };
          ws.onopen = function() {
            const tok = (typeof maClient !== 'undefined' && maClient && maClient.activeToken)
              || (typeof state !== 'undefined' && state.sessionToken)
              || (typeof getIcueProperty === 'function' ? getIcueProperty('accessToken') : '') || '';
            if (tok) { try { ws.send(JSON.stringify({ type: 'auth', token: tok })); } catch (e) {} }
            startTimeSync();
          };
          ws.onmessage = function(evt) {
            if (typeof evt.data === 'string') {
              try {
                const msg = JSON.parse(evt.data);
                if (msg.type === 'auth_ok') {
                  startTimeSync();
                } else if (msg.type === 'server/time' && msg.payload) {
                  const t0 = Number(msg.payload.client_transmitted), t1 = Number(msg.payload.server_received), t2 = Number(msg.payload.server_transmitted), t3 = nowUs();
                  const delay = (t3 - t0) - (t2 - t1), off = ((t1 - t0) + (t2 - t3)) / 2;
                  if (Number.isFinite(delay) && Number.isFinite(off)) {
                    clockSamples.push({ delay: delay, off: off });
                    if (clockSamples.length > 8) clockSamples.shift();
                    let best = clockSamples[0];
                    for (let i = 1; i < clockSamples.length; i++) if (clockSamples[i].delay < best.delay) best = clockSamples[i];
                    relayOffsetUs = Math.round(best.off);
                  }
                } else if (msg.type === 'stream/clear' || msg.type === 'stream/end') {
                  relayFrames = [];
                }
              } catch (e) {}
              return;
            }
            const p = parseBin(evt.data);
            if (p) {
              relayFrames.push(p);
              if (relayFrames.length > 90) relayFrames.shift();
              lastRelayAt = performance.now();
            }
          };
          ws.onclose = function() { if (relayWs === ws) { relayWs = null; relayUrl = ''; } };
          ws.onerror = function() {};
        } catch (e) {}
      }

      function fillProcedural(nowMs) {
        const t = nowMs * 0.001;
        const beat = Math.pow(Math.max(0, 1 - ((t * 2.05) % 1) * 3.1), 2.2);
        const swell = 0.52 + 0.48 * Math.sin(t * 0.48);
        for (let i = 0; i < N; i++) {
          const n = i / N;
          const b = Math.sin(n * Math.PI * 6 + t * 11.0) * (36 * beat + 14 * swell);
          const mL = Math.sin(n * Math.PI * 24 + t * 21.0) * (20 * swell + 12 * beat);
          const mR = Math.cos(n * Math.PI * 28 - t * 18.0) * (20 * swell + 12 * beat);
          const tr = Math.sin(n * Math.PI * 76 + t * 55.0) * (9 * beat + 5);
          wL[i] = Math.max(0, Math.min(255, Math.round(128 + b + mL + tr)));
          wR[i] = Math.max(0, Math.min(255, Math.round(128 + b * 0.95 + mR - tr * 0.6)));
          wM[i] = Math.round((wL[i] + wR[i]) * 0.5);
        }
      }

      function sample(nowMs, reactMult, outBars, outPeaks) {
        const hasSendspin = typeof sendspinController !== 'undefined' && sendspinController.sampleLiveWaveform(wM, wL, wR);
        if (!hasSendspin) {
          syncRelay(true);
          const hasRelay = (nowMs - lastRelayAt <= 450) && relayFrames.length > 0;
          if (hasRelay) {
            let chosen = relayFrames[relayFrames.length - 1].samples;
            if (relayOffsetUs !== null) {
              const sNow = nowUs() + relayOffsetUs;
              while (relayFrames.length > 1 && relayFrames[0].timestampUs < sNow - 150000) relayFrames.shift();
              chosen = relayFrames[0].samples;
              for (let i = 0; i < relayFrames.length; i++) {
                if (relayFrames[i].timestampUs <= sNow + 25000) chosen = relayFrames[i].samples;
                else break;
              }
            }
            wM.set(chosen);
            wL.set(chosen);
            wR.set(chosen);
          } else {
            fillProcedural(nowMs);
          }
        } else {
          syncRelay(false);
        }

        // True 3-band IIR separation (Bass <180Hz, Mid 180Hz-2.2kHz, Treble >2.2kHz)
        let lp1 = 0, lp2 = 0, bSq = 0, mSq = 0, tSq = 0;
        for (let i = 0; i < N; i++) {
          const x = (wM[i] - 128) / 128;
          lp1 = lp1 * 0.92 + x * 0.08;
          const hp1 = x - lp1;
          lp2 = lp2 * 0.72 + hp1 * 0.28;
          const tr = hp1 - lp2;
          bSq += lp1 * lp1;
          mSq += lp2 * lp2;
          tSq += tr * tr;
        }
        const bass = Math.min(1.5, Math.sqrt(bSq / N) * 3.8 * reactMult);
        const mid = Math.min(1.5, Math.sqrt(mSq / N) * 4.2 * reactMult);
        const treb = Math.min(1.5, Math.sqrt(tSq / N) * 5.0 * reactMult);

        if (outBars) {
          for (let b = 0; b < BINS; b++) {
            const c = coeffs[b];
            let q0 = 0, q1 = 0, q2 = 0;
            for (let i = 0; i < N; i += DS_STEP) {
              const x = (wM[i] - 128) / 128;
              q0 = c * q1 - q2 + x;
              q2 = q1;
              q1 = q0;
            }
            const mag = Math.sqrt(Math.max(0, q1 * q1 + q2 * q2 - q1 * q2 * c)) / (DS_N * 0.32);
            const val = Math.min(1, mag * reactMult);
            outBars[b] = outBars[b] * 0.68 + val * 0.32;
            if (outPeaks) {
              if (outBars[b] > outPeaks[b]) outPeaks[b] = outBars[b];
              else outPeaks[b] = Math.max(0, outPeaks[b] - 0.012);
            }
          }
        }
        return { waveM: wM, waveL: wL, waveR: wR, bass: bass, mid: mid, treb: treb };
      }

      return { sample: sample, stop: function() { syncRelay(false); } };
    })();

    // Lightweight Canvas 2D "Simple" Visualizer (Echo Show 5/8 & low-GPU friendly alternative to MilkDrop)
    (function setupSimpleVisualizer() {
      if (document.getElementById('simple-viz-enabled-switch')) return;
      const modal = document.getElementById('milkdrop-modal');
      const mdSwitch = document.getElementById('milkdrop-enabled-switch');
      const mdRow = mdSwitch ? mdSwitch.closest('.milkdrop-menu-row') : null;
      const mdStack = document.querySelector('#milkdrop-layer .milkdrop-stack');
      const mdCanvas = document.getElementById('milkdrop-canvas');
      const layerEl = document.getElementById('milkdrop-layer');
      const presetSection = document.getElementById('milkdrop-preset-section');
      const presetHeader = document.getElementById('milkdrop-preset-header');
      const presetList = document.getElementById('milkdrop-preset-list');
      const showingLabel = document.getElementById('milkdrop-showing-label');
      const starBtn = document.getElementById('milkdrop-star-btn');
      const chevron = document.getElementById('milkdrop-chevron');
      if (!modal || !mdSwitch || !mdRow || !mdStack || !mdCanvas || !layerEl) return;

      // 1. Rename "Enabled" -> "Enable Milkdrop" and add "Enable Simple" toggle row right below it
      const mdLabel = mdRow.querySelector('.milkdrop-menu-label');
      if (mdLabel) mdLabel.textContent = 'Enable Milkdrop';

      const simpleRow = document.createElement('div');
      simpleRow.className = 'milkdrop-menu-row';
      simpleRow.id = 'simple-viz-row';
      simpleRow.innerHTML = `
        <svg id="simple-viz-icon" class="milkdrop-menu-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
          <path d="M2 12h3l2-5 3 10 3-14 3 12 2-3h4"></path>
        </svg>
        <span class="milkdrop-menu-label">Enable Simple</span>
        <button id="simple-viz-enabled-switch" class="milkdrop-switch" type="button" role="switch" aria-checked="false" aria-label="Toggle Simple Visualizer">
          <span class="milkdrop-switch-thumb"></span>
        </button>
      `;
      mdRow.insertAdjacentElement('afterend', simpleRow);
      const simpleSwitch = document.getElementById('simple-viz-enabled-switch');

      // 2. Create sibling Canvas 2D element inside #milkdrop-layer .milkdrop-stack
      const simpleCanvas = document.createElement('canvas');
      simpleCanvas.id = 'simple-viz-canvas';
      simpleCanvas.className = 'milkdrop-canvas';
      simpleCanvas.style.display = 'none';
      mdStack.appendChild(simpleCanvas);

      const SIMPLE_STORAGE_KEY = 'ma_simple_viz_v1:' + widgetFolder + ':' + activeProfileId;
      const SIMPLE_EFFECTS = [
        { id: 'aura', shortName: 'Aura', name: 'Ambient Aura' },
        { id: 'spectrum', shortName: 'Bars', name: 'Spectrum Bars' },
        { id: 'waveform', shortName: 'Wave', name: 'Stereo Waveform' },
        { id: 'radial', shortName: 'Pulse', name: 'Radial Pulse' }
      ];

      function supportsWebGL2() {
        try {
          const c = document.createElement('canvas');
          return Boolean(window.WebGL2RenderingContext && c.getContext('webgl2'));
        } catch (e) {
          return false;
        }
      }

      let simplePrefs = {
        enabled: false,
        mode: 'fixed',
        effect: 'spectrum',
        expanded: true,
        reactivity: '1',
        showBgArt: true,
        bgColor: '#0e0816',
        // Spectrum Bars options
        spectrumLayout: 'bottom', // 'bottom' | 'mirrored'
        spectrumStyle: 'pills',   // 'solid' | 'squares' | 'rectangles' | 'dots' | 'pills'
        spectrumColor: 'reactive',// 'reactive' | 'custom' | 'rainbow' | 'neon'
        spectrumCustomColor: '#c084fc',
        // Ambient Aura options
        auraStyle: 'blobs',       // 'blobs' | 'aurora'
        auraSpeed: 'normal',      // 'slow' | 'normal' | 'fast'
        auraColor: 'reactive',    // 'reactive' | 'custom' | 'rainbow'
        auraCustomColor: '#c084fc',
        // Stereo Waveform options
        waveLayout: 'dual',       // 'dual' | 'overlay' | 'bottom'
        waveStyle: 'line',        // 'line' | 'filled' | 'neon'
        waveColor: 'reactive',    // 'reactive' | 'custom' | 'rainbow' | 'neon'
        waveCustomColor: '#c084fc',
        // Radial Pulse options
        radialStyle: 'rays',      // 'rays' | 'rings' | 'dots'
        radialDensity: 'med',     // 'low' | 'med' | 'high'
        radialColor: 'reactive',  // 'reactive' | 'custom' | 'rainbow' | 'neon'
        radialCustomColor: '#c084fc'
      };

      try {
        const raw = localStorage.getItem(SIMPLE_STORAGE_KEY);
        if (raw) {
          const parsed = JSON.parse(raw);
          if (parsed && typeof parsed === 'object') {
            Object.keys(simplePrefs).forEach(function(k) {
              if (k in parsed && typeof parsed[k] === typeof simplePrefs[k]) {
                simplePrefs[k] = parsed[k];
              }
            });
            if (!SIMPLE_EFFECTS.some(function(e) { return e.id === simplePrefs.effect; })) {
              simplePrefs.effect = 'spectrum';
            }
          }
        } else if (!supportsWebGL2()) {
          // Automatic low-GPU fallback for Echo Show / older WebViews without WebGL2
          simplePrefs.enabled = true;
          simplePrefs.mode = 'random';
        }
      } catch (e) {}

      function saveSimplePrefs() {
        try { localStorage.setItem(SIMPLE_STORAGE_KEY, JSON.stringify(simplePrefs)); } catch (e) {}
      }

      function isMilkdropOn() {
        return mdSwitch.classList.contains('is-on');
      }

      // Enforce mutual exclusion on boot if Simple defaulted ON while MilkDrop was ON
      if (simplePrefs.enabled && isMilkdropOn() && typeof milkdropController !== 'undefined') {
        milkdropController.toggleEnabled();
      }

      let activeEffectId = simplePrefs.effect || 'spectrum';
      let lastCycleAt = performance.now();
      let lastTrackKey = '';
      let rafId = null;
      let lastDrawAt = 0;
      const TARGET_FRAME_MS = 32; // ~30fps cap for cool/smooth Echo Show performance

      const N_SAMPLES = 1024;
      const waveM = new Uint8Array(N_SAMPLES);
      const waveL = new Uint8Array(N_SAMPLES);
      const waveR = new Uint8Array(N_SAMPLES);
      const bars = new Float32Array(36);
      const peaks = new Float32Array(36);
      let smoothBass = 0;
      let smoothMid = 0;
      let smoothTreb = 0;
      let simpleCtx = null;

      function parseCssColorToRgb(colorStr) {
        const s = String(colorStr || '').trim();
        if (!s) return null;
        if (s[0] === '#') {
          const clean = s.slice(1);
          if (clean.length === 3) {
            return [
              parseInt(clean[0] + clean[0], 16) || 0,
              parseInt(clean[1] + clean[1], 16) || 0,
              parseInt(clean[2] + clean[2], 16) || 0
            ];
          }
          if (clean.length >= 6) {
            return [
              parseInt(clean.slice(0, 2), 16) || 0,
              parseInt(clean.slice(2, 4), 16) || 0,
              parseInt(clean.slice(4, 6), 16) || 0
            ];
          }
        }
        const m = s.match(/rgba?\(\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)/i);
        if (m) return [parseInt(m[1], 10), parseInt(m[2], 10), parseInt(m[3], 10)];
        return null;
      }

      function rgbLuminance(rgb) {
        return (0.299 * rgb[0] + 0.587 * rgb[1] + 0.114 * rgb[2]) / 255;
      }

      function hslToRgb(h, s, l) {
        const c = (1 - Math.abs(2 * l - 1)) * s;
        const x = c * (1 - Math.abs(((h / 60) % 2) - 1));
        const m = l - c * 0.5;
        let r = 0, g = 0, b = 0;
        if (h < 60) { r = c; g = x; }
        else if (h < 120) { r = x; g = c; }
        else if (h < 180) { g = c; b = x; }
        else if (h < 240) { g = x; b = c; }
        else if (h < 300) { r = x; b = c; }
        else { r = c; b = x; }
        return [Math.round((r + m) * 255), Math.round((g + m) * 255), Math.round((b + m) * 255)];
      }

      function getReactivePalette() {
        const rootStyle = document.documentElement.style;
        const accentRgb = parseCssColorToRgb(rootStyle.getPropertyValue('--active-accent')) || [192, 132, 252];
        const bgRgb = simplePrefs.showBgArt
          ? (parseCssColorToRgb(rootStyle.getPropertyValue('--bg-color')) || [18, 9, 28])
          : (parseCssColorToRgb(simplePrefs.bgColor) || [14, 8, 22]);
        const bgLum = rgbLuminance(bgRgb);

        // Dark on light/white background; bright/white-shifted on dark/black background
        let primary;
        if (bgLum > 0.58) {
          primary = [
            Math.max(12, Math.round(accentRgb[0] * 0.35)),
            Math.max(10, Math.round(accentRgb[1] * 0.35)),
            Math.max(18, Math.round(accentRgb[2] * 0.35))
          ];
        } else if (bgLum < 0.12) {
          primary = [
            Math.min(255, Math.round(accentRgb[0] * 0.55 + 255 * 0.45)),
            Math.min(255, Math.round(accentRgb[1] * 0.55 + 255 * 0.45)),
            Math.min(255, Math.round(accentRgb[2] * 0.55 + 255 * 0.45))
          ];
        } else {
          primary = accentRgb;
        }
        const secondary = [
          Math.min(255, Math.round(primary[2] * 0.85 + 25)),
          Math.min(255, Math.round(primary[0] * 0.72 + 35)),
          Math.min(255, Math.round(primary[1] * 0.90 + 45))
        ];
        return { primary: primary, secondary: secondary };
      }

      function getColorForBar(colorMode, customHex, idx, total, t, reactivePal) {
        if (colorMode === 'rainbow' || colorMode === 'neon') {
          const hue = ((idx / Math.max(1, total)) * 320 + t * 55) % 360;
          return hslToRgb(hue, 0.92, colorMode === 'neon' ? 0.62 : 0.56);
        }
        if (colorMode === 'custom') {
          return parseCssColorToRgb(customHex) || [192, 132, 252];
        }
        return idx % 2 === 0 ? reactivePal.primary : reactivePal.secondary;
      }

      function fillProceduralWave(nowMs) {
        const t = nowMs * 0.001;
        const beat = Math.pow(Math.max(0, 1 - ((t * 2.05) % 1) * 3.1), 2.2);
        const swell = 0.52 + 0.48 * Math.sin(t * 0.48);
        for (let i = 0; i < N_SAMPLES; i++) {
          const n = i / N_SAMPLES;
          const b = Math.sin(n * Math.PI * 6 + t * 11.0) * (36 * beat + 14 * swell);
          const mL = Math.sin(n * Math.PI * 24 + t * 21.0) * (20 * swell + 12 * beat);
          const mR = Math.cos(n * Math.PI * 28 - t * 18.0) * (20 * swell + 12 * beat);
          const tr = Math.sin(n * Math.PI * 76 + t * 55.0) * (9 * beat + 5);
          waveL[i] = Math.max(0, Math.min(255, Math.round(128 + b + mL + tr)));
          waveR[i] = Math.max(0, Math.min(255, Math.round(128 + b * 0.95 + mR - tr * 0.6)));
          waveM[i] = Math.round((waveL[i] + waveR[i]) * 0.5);
        }
      }

      function analyzeWaveform() {
        let bassAcc = 0, midAcc = 0, trebAcc = 0;
        const binCount = bars.length;
        const step = Math.floor(N_SAMPLES / binCount);
        const reactMult = Math.max(1, parseFloat(simplePrefs.reactivity) || 1);
        for (let b = 0; b < binCount; b++) {
          let sum = 0;
          let maxDelta = 0;
          const base = b * step;
          for (let j = 0; j < step; j++) {
            const v = Math.abs(waveM[base + j] - 128) / 128;
            const d = j > 0 ? Math.abs(waveM[base + j] - waveM[base + j - 1]) / 128 : 0;
            sum += v;
            if (d > maxDelta) maxDelta = d;
          }
          const rawEnergy = Math.min(1, ((sum / step) * 2.4 + maxDelta * 0.65) * reactMult);
          bars[b] = bars[b] * 0.72 + rawEnergy * 0.28;
          if (bars[b] > peaks[b]) peaks[b] = bars[b];
          else peaks[b] = Math.max(0, peaks[b] - 0.012);

          if (b < 8) bassAcc += bars[b];
          else if (b < 22) midAcc += bars[b];
          else trebAcc += bars[b];
        }
        smoothBass = smoothBass * 0.75 + (bassAcc / 8) * 0.25;
        smoothMid = smoothMid * 0.75 + (midAcc / 14) * 0.25;
        smoothTreb = smoothTreb * 0.75 + (trebAcc / (binCount - 22)) * 0.25;
      }

      function getProgressBaselineMetrics(w, h) {
        const rail = document.querySelector('#progress-hitbox .progress-rail');
        const widgetRoot = document.querySelector('.widget-root');
        const isFullscreenFocus = widgetRoot && widgetRoot.classList.contains('milkdrop-focus-full');
        if (rail && !isFullscreenFocus) {
          const cRect = simpleCanvas.getBoundingClientRect();
          const rRect = rail.getBoundingClientRect();
          if (cRect.width > 10 && cRect.height > 10 && rRect.width > 20) {
            const startX = ((rRect.left - cRect.left) / cRect.width) * w;
            const width = (rRect.width / cRect.width) * w;
            const baseY = ((rRect.top - cRect.top) / cRect.height) * h;
            return { startX: startX, width: width, baseY: baseY };
          }
        }
        return { startX: w * 0.06, width: w * 0.88, baseY: h * 0.90 };
      }

      function pickNextSimpleEffect(forceDifferent) {
        if (simplePrefs.mode === 'fixed') {
          activeEffectId = simplePrefs.effect || 'spectrum';
          return;
        }
        const pool = SIMPLE_EFFECTS.map(function(e) { return e.id; });
        let next = pool[Math.floor(Math.random() * pool.length)];
        if (forceDifferent && pool.length > 1 && next === activeEffectId) {
          next = pool[(pool.indexOf(activeEffectId) + 1) % pool.length];
        }
        activeEffectId = next;
        lastCycleAt = performance.now();
        renderSimpleHeaderOnly();
      }

      function drawAura(ctx, w, h, t, pal) {
        const speedMult = simplePrefs.auraSpeed === 'slow' ? 0.5 : (simplePrefs.auraSpeed === 'fast' ? 1.75 : 1.0);
        const st = t * speedMult;
        const cMode = simplePrefs.auraColor;
        const c1 = cMode === 'rainbow' ? hslToRgb((st * 32) % 360, 0.85, 0.56) : (cMode === 'custom' ? (parseCssColorToRgb(simplePrefs.auraCustomColor) || pal.primary) : pal.primary);
        const c2 = cMode === 'rainbow' ? hslToRgb((st * 32 + 120) % 360, 0.85, 0.56) : (cMode === 'custom' ? c1 : pal.secondary);
        const c3 = cMode === 'rainbow' ? hslToRgb((st * 32 + 240) % 360, 0.85, 0.56) : c1;

        if (simplePrefs.auraStyle === 'aurora') {
          const bands = [
            { y: 0.35 + Math.sin(st * 0.4) * 0.12, hFrac: 0.34 + smoothBass * 0.18, col: c1 },
            { y: 0.55 + Math.cos(st * 0.35) * 0.12, hFrac: 0.30 + smoothMid * 0.16, col: c2 }
          ];
          ctx.globalCompositeOperation = 'lighter';
          for (let i = 0; i < bands.length; i++) {
            const b = bands[i];
            const cy = b.y * h;
            const bandH = h * b.hFrac;
            const g = ctx.createLinearGradient(0, cy - bandH, 0, cy + bandH);
            g.addColorStop(0, 'rgba(' + b.col[0] + ',' + b.col[1] + ',' + b.col[2] + ',0)');
            g.addColorStop(0.5, 'rgba(' + b.col[0] + ',' + b.col[1] + ',' + b.col[2] + ',0.44)');
            g.addColorStop(1, 'rgba(' + b.col[0] + ',' + b.col[1] + ',' + b.col[2] + ',0)');
            ctx.fillStyle = g;
            ctx.fillRect(0, cy - bandH, w, bandH * 2);
          }
          ctx.globalCompositeOperation = 'source-over';
          return;
        }

        const blobs = [
          { x: 0.28 + Math.sin(st * 0.41) * 0.16, y: 0.38 + Math.cos(st * 0.33) * 0.16, r: 0.42 + smoothBass * 0.22, c: c1, a: 0.46 + smoothBass * 0.26 },
          { x: 0.72 + Math.cos(st * 0.37) * 0.15, y: 0.58 + Math.sin(st * 0.45) * 0.16, r: 0.40 + smoothMid * 0.20, c: c2, a: 0.42 + smoothMid * 0.24 },
          { x: 0.50 + Math.sin(st * 0.52 + 1.5) * 0.20, y: 0.48 + Math.cos(st * 0.29) * 0.18, r: 0.34 + smoothTreb * 0.18, c: c3, a: 0.30 + smoothTreb * 0.22 }
        ];
        ctx.globalCompositeOperation = 'lighter';
        for (let i = 0; i < blobs.length; i++) {
          const b = blobs[i];
          const cx = b.x * w;
          const cy = b.y * h;
          const rad = Math.min(w, h) * b.r;
          const g = ctx.createRadialGradient(cx, cy, 0, cx, cy, rad);
          g.addColorStop(0, 'rgba(' + b.c[0] + ',' + b.c[1] + ',' + b.c[2] + ',' + Math.min(0.85, b.a).toFixed(3) + ')');
          g.addColorStop(1, 'rgba(' + b.c[0] + ',' + b.c[1] + ',' + b.c[2] + ',0)');
          ctx.fillStyle = g;
          ctx.beginPath();
          ctx.arc(cx, cy, rad, 0, Math.PI * 2);
          ctx.fill();
        }
        ctx.globalCompositeOperation = 'source-over';
      }

      function drawSpectrum(ctx, w, h, t, pal) {
        const count = bars.length;
        const isBottom = simplePrefs.spectrumLayout === 'bottom';
        const style = simplePrefs.spectrumStyle || 'pills';
        const cMode = simplePrefs.spectrumColor || 'reactive';
        const isNeon = cMode === 'neon';

        const metrics = isBottom ? getProgressBaselineMetrics(w, h) : { startX: w * 0.06, width: w * 0.88, baseY: h * 0.50 };
        const startX = metrics.startX;
        const slotW = metrics.width / count;
        const barW = Math.max(3, slotW * 0.62);
        const maxBarH = isBottom ? Math.max(40, metrics.baseY * 0.42) : h * 0.36;
        const cy = metrics.baseY;

        for (let i = 0; i < count; i++) {
          const val = Math.max(0.04, bars[i]);
          const bh = val * maxBarH;
          const x = startX + i * slotW + (slotW - barW) * 0.5;
          const col = getColorForBar(cMode, simplePrefs.spectrumCustomColor, i, count, t, pal);
          const colStr = 'rgb(' + col[0] + ',' + col[1] + ',' + col[2] + ')';
          const glowStr = 'rgba(' + col[0] + ',' + col[1] + ',' + col[2] + ',0.28)';

          const yTop = isBottom ? (cy - bh) : (cy - bh);
          const totalH = isBottom ? bh : (bh * 2);

          if (style === 'solid' || style === 'pills') {
            const rad = style === 'pills' ? Math.min(barW * 0.5, totalH * 0.5) : 0;
            if (isNeon) {
              // Fast 2-pass neon halo (zero shadowBlur for Echo Show GPU speed)
              ctx.fillStyle = glowStr;
              ctx.beginPath();
              ctx.roundRect(x - 2, yTop - 2, barW + 4, totalH + 4, rad + 2);
              ctx.fill();
            }
            ctx.fillStyle = colStr;
            ctx.beginPath();
            ctx.roundRect(x, yTop, barW, totalH, rad);
            ctx.fill();
            if (isNeon) {
              ctx.strokeStyle = 'rgba(255,255,255,0.72)';
              ctx.lineWidth = 1.2;
              ctx.stroke();
            }
          } else if (style === 'dots') {
            const r = Math.max(1.8, barW * 0.42);
            const stepY = r * 2.6;
            const steps = Math.max(1, Math.floor(bh / stepY));
            for (let s = 0; s < steps; s++) {
              const dotYUp = cy - s * stepY - r;
              if (isNeon) {
                ctx.fillStyle = glowStr;
                ctx.beginPath();
                ctx.arc(x + barW * 0.5, dotYUp, r + 2, 0, Math.PI * 2);
                ctx.fill();
              }
              ctx.fillStyle = colStr;
              ctx.beginPath();
              ctx.arc(x + barW * 0.5, dotYUp, r, 0, Math.PI * 2);
              ctx.fill();
              if (!isBottom && s > 0) {
                const dotYDn = cy + s * stepY + r;
                ctx.beginPath();
                ctx.arc(x + barW * 0.5, dotYDn, r, 0, Math.PI * 2);
                ctx.fill();
              }
            }
          } else {
            // squares or rectangles
            const segH = style === 'squares' ? barW : Math.max(3, barW * 0.45);
            const gapY = Math.max(2, segH * 0.35);
            const stepY = segH + gapY;
            const steps = Math.max(1, Math.floor(bh / stepY));
            for (let s = 0; s < steps; s++) {
              const segYUp = cy - (s + 1) * stepY + gapY;
              if (isNeon) {
                ctx.fillStyle = glowStr;
                ctx.fillRect(x - 1.5, segYUp - 1.5, barW + 3, segH + 3);
              }
              ctx.fillStyle = colStr;
              ctx.fillRect(x, segYUp, barW, segH);
              if (!isBottom) {
                const segYDn = cy + s * stepY;
                ctx.fillRect(x, segYDn, barW, segH);
              }
            }
          }
        }
      }

      function drawWaveform(ctx, w, h, t, pal) {
        const layout = simplePrefs.waveLayout || 'dual';
        const style = simplePrefs.waveStyle || 'line';
        const cMode = simplePrefs.waveColor || 'reactive';
        const isNeon = style === 'neon' || cMode === 'neon';
        const customRgb = parseCssColorToRgb(simplePrefs.waveCustomColor) || pal.primary;
        const c1 = cMode === 'rainbow' || cMode === 'neon' ? hslToRgb((t * 48) % 360, 0.9, 0.6) : (cMode === 'custom' ? customRgb : pal.primary);
        const c2 = cMode === 'rainbow' || cMode === 'neon' ? hslToRgb((t * 48 + 160) % 360, 0.9, 0.6) : (cMode === 'custom' ? customRgb : pal.secondary);

        let baseM = null;
        if (layout === 'bottom') baseM = getProgressBaselineMetrics(w, h);

        const channels = layout === 'dual'
          ? [{ data: waveL, yOff: h * 0.44, amp: h * 0.24, col: c1, lw: 3.0 }, { data: waveR, yOff: h * 0.56, amp: h * 0.24, col: c2, lw: 2.6 }]
          : (layout === 'bottom'
            ? [{ data: waveM, yOff: baseM.baseY, amp: Math.max(36, baseM.baseY * 0.28), col: c1, lw: 2.8, startX: baseM.startX, width: baseM.width, clampUp: true }]
            : [{ data: waveL, yOff: h * 0.50, amp: h * 0.26, col: c1, lw: 3.0 }, { data: waveR, yOff: h * 0.50, amp: h * 0.26, col: c2, lw: 2.4 }]);

        const pts = 72;
        const step = Math.floor(N_SAMPLES / pts);

        for (let c = 0; c < channels.length; c++) {
          const ch = channels[c];
          const sx = ch.startX !== undefined ? ch.startX : 0;
          const sw = ch.width !== undefined ? ch.width : w;
          ctx.beginPath();
          for (let i = 0; i <= pts; i++) {
            const idx = Math.min(N_SAMPLES - 1, i * step);
            let v = (ch.data[idx] - 128) / 128;
            if (ch.clampUp) v = -Math.abs(v);
            const x = sx + (i / pts) * sw;
            const y = ch.yOff + v * ch.amp;
            if (i === 0) ctx.moveTo(x, y);
            else {
              const prevIdx = Math.min(N_SAMPLES - 1, (i - 1) * step);
              let pv = (ch.data[prevIdx] - 128) / 128;
              if (ch.clampUp) pv = -Math.abs(pv);
              const px = sx + ((i - 1) / pts) * sw;
              const py = ch.yOff + pv * ch.amp;
              ctx.quadraticCurveTo(px, py, (px + x) * 0.5, (py + y) * 0.5);
            }
          }
          if (style === 'filled') {
            ctx.lineTo(sx + sw, ch.yOff);
            ctx.lineTo(sx, ch.yOff);
            ctx.closePath();
            ctx.fillStyle = 'rgba(' + ch.col[0] + ',' + ch.col[1] + ',' + ch.col[2] + ',0.32)';
            ctx.fill();
          }
          if (isNeon) {
            ctx.strokeStyle = 'rgba(' + ch.col[0] + ',' + ch.col[1] + ',' + ch.col[2] + ',0.30)';
            ctx.lineWidth = ch.lw * 3.4;
            ctx.stroke();
          }
          ctx.strokeStyle = 'rgba(' + ch.col[0] + ',' + ch.col[1] + ',' + ch.col[2] + ',0.94)';
          ctx.lineWidth = ch.lw;
          ctx.stroke();
        }
      }

      function drawRadial(ctx, w, h, t, pal) {
        const cx = w * 0.5;
        const cy = h * 0.5;
        const baseR = Math.min(w, h) * (0.19 + smoothBass * 0.07);
        const count = simplePrefs.radialDensity === 'low' ? 24 : (simplePrefs.radialDensity === 'high' ? 72 : 48);
        const style = simplePrefs.radialStyle || 'rays';
        const cMode = simplePrefs.radialColor || 'reactive';
        const isNeon = cMode === 'neon';

        const pCol = getColorForBar(cMode, simplePrefs.radialCustomColor, 0, count, t, pal);
        const glow = ctx.createRadialGradient(cx, cy, baseR * 0.2, cx, cy, baseR * 2.0);
        glow.addColorStop(0, 'rgba(' + pCol[0] + ',' + pCol[1] + ',' + pCol[2] + ',' + (0.24 + smoothBass * 0.28).toFixed(3) + ')');
        glow.addColorStop(1, 'rgba(' + pCol[0] + ',' + pCol[1] + ',' + pCol[2] + ',0)');
        ctx.fillStyle = glow;
        ctx.beginPath();
        ctx.arc(cx, cy, baseR * 2.0, 0, Math.PI * 2);
        ctx.fill();

        if (style === 'rings') {
          for (let r = 0; r < 4; r++) {
            const rad = baseR * (0.55 + r * 0.42 + (r === 0 ? smoothBass : (r === 1 ? smoothMid : smoothTreb)) * 0.35);
            const col = getColorForBar(cMode, simplePrefs.radialCustomColor, r * 8, 32, t, pal);
            if (isNeon) {
              ctx.strokeStyle = 'rgba(' + col[0] + ',' + col[1] + ',' + col[2] + ',0.28)';
              ctx.lineWidth = 7;
              ctx.beginPath();
              ctx.arc(cx, cy, rad, 0, Math.PI * 2);
              ctx.stroke();
            }
            ctx.strokeStyle = 'rgba(' + col[0] + ',' + col[1] + ',' + col[2] + ',0.9)';
            ctx.lineWidth = 2.5;
            ctx.beginPath();
            ctx.arc(cx, cy, rad, 0, Math.PI * 2);
            ctx.stroke();
          }
          return;
        }

        ctx.lineCap = 'round';
        const lw = Math.max(2, Math.min(w, h) * 0.008);
        for (let i = 0; i < count; i++) {
          const ang = (i / count) * Math.PI * 2 + t * 0.25;
          const bIdx = Math.floor((i / count) * bars.length);
          const len = baseR * (0.14 + bars[bIdx] * 0.92);
          const col = getColorForBar(cMode, simplePrefs.radialCustomColor, i, count, t, pal);
          const x1 = cx + Math.cos(ang) * baseR;
          const y1 = cy + Math.sin(ang) * baseR;
          const x2 = cx + Math.cos(ang) * (baseR + len);
          const y2 = cy + Math.sin(ang) * (baseR + len);
          if (style === 'dots') {
            if (isNeon) {
              ctx.fillStyle = 'rgba(' + col[0] + ',' + col[1] + ',' + col[2] + ',0.30)';
              ctx.beginPath();
              ctx.arc(x2, y2, lw * 1.4, 0, Math.PI * 2);
              ctx.fill();
            }
            ctx.fillStyle = 'rgba(' + col[0] + ',' + col[1] + ',' + col[2] + ',0.92)';
            ctx.beginPath();
            ctx.arc(x2, y2, lw * 0.85, 0, Math.PI * 2);
            ctx.fill();
          } else {
            if (isNeon) {
              ctx.strokeStyle = 'rgba(' + col[0] + ',' + col[1] + ',' + col[2] + ',0.28)';
              ctx.lineWidth = lw * 2.4;
              ctx.beginPath();
              ctx.moveTo(x1, y1);
              ctx.lineTo(x2, y2);
              ctx.stroke();
            }
            ctx.strokeStyle = 'rgba(' + col[0] + ',' + col[1] + ',' + col[2] + ',0.90)';
            ctx.lineWidth = lw;
            ctx.beginPath();
            ctx.moveTo(x1, y1);
            ctx.lineTo(x2, y2);
            ctx.stroke();
          }
        }
      }

      function applySimpleBgArtVisibility() {
        const widgetRoot = document.querySelector('.widget-root');
        if (!widgetRoot) return;
        const hideBg = Boolean(simplePrefs.enabled && !simplePrefs.showBgArt);
        widgetRoot.classList.toggle('simple-hide-bg-art', hideBg);
        widgetRoot.classList.toggle('simple-viz-active', Boolean(simplePrefs.enabled));
        document.documentElement.style.setProperty('--simple-bg-color', simplePrefs.bgColor || '#0e0816');
        const tintEl = document.getElementById('milkdrop-tint');
        if (tintEl && simplePrefs.enabled) {
          tintEl.style.backgroundColor = 'transparent';
        }
        if (simplePrefs.enabled) {
          simpleCanvas.style.filter = mdCanvas.style.filter || '';
          simpleCanvas.style.transform = mdCanvas.style.transform || '';
        }
      }

      function renderSimpleFrame(now) {
        rafId = null;
        if (!simplePrefs.enabled || (typeof state !== 'undefined' && state.isStandby) || document.hidden) return;
        const snap = typeof getCurrentPlaybackSnapshot === 'function' ? getCurrentPlaybackSnapshot() : null;
        if (!snap || !snap.isPlaying) {
          layerEl.classList.remove('is-active');
          return;
        }

        if (now - lastDrawAt < TARGET_FRAME_MS) {
          rafId = requestAnimationFrame(renderSimpleFrame);
          return;
        }
        lastDrawAt = now;

        if (simplePrefs.mode === 'random' && now - lastCycleAt > 25000) {
          pickNextSimpleEffect(true);
        }

        const rectW = simpleCanvas.clientWidth || window.innerWidth || 800;
        const rectH = simpleCanvas.clientHeight || window.innerHeight || 480;
        const targetW = Math.max(240, Math.round(rectW * 0.60));
        const targetH = Math.max(140, Math.round(rectH * 0.60));
        if (simpleCanvas.width !== targetW || simpleCanvas.height !== targetH) {
          simpleCanvas.width = targetW;
          simpleCanvas.height = targetH;
        }
        if (!simpleCtx) simpleCtx = simpleCanvas.getContext('2d');
        if (!simpleCtx) return;

        const reactMult = Math.max(1, parseFloat(simplePrefs.reactivity) || 1);
        const feed = window.__maSharedAudioFeed.sample(now, reactMult, bars, peaks);
        waveM.set(feed.waveM);
        waveL.set(feed.waveL);
        waveR.set(feed.waveR);
        smoothBass = smoothBass * 0.65 + feed.bass * 0.35;
        smoothMid = smoothMid * 0.65 + feed.mid * 0.35;
        smoothTreb = smoothTreb * 0.65 + feed.treb * 0.35;

        simpleCtx.clearRect(0, 0, targetW, targetH);
        const pal = getReactivePalette();
        const t = now * 0.001;

        if (activeEffectId === 'spectrum') drawSpectrum(simpleCtx, targetW, targetH, t, pal);
        else if (activeEffectId === 'waveform') drawWaveform(simpleCtx, targetW, targetH, t, pal);
        else if (activeEffectId === 'radial') drawRadial(simpleCtx, targetW, targetH, t, pal);
        else drawAura(simpleCtx, targetW, targetH, t, pal);

        rafId = requestAnimationFrame(renderSimpleFrame);
      }

      function startSimpleLoop() {
        if (rafId === null) {
          rafId = requestAnimationFrame(renderSimpleFrame);
        }
      }

      function stopSimpleLoop() {
        if (rafId !== null) {
          cancelAnimationFrame(rafId);
          rafId = null;
        }
      }

      function getEffectDisplayName(id) {
        const found = SIMPLE_EFFECTS.find(function(e) { return e.id === id; });
        return found ? found.name : 'Spectrum Bars';
      }

      function renderSimpleHeaderOnly() {
        if (!simplePrefs.enabled || !showingLabel) return;
        const name = getEffectDisplayName(activeEffectId);
        showingLabel.textContent = simplePrefs.mode === 'random' ? ('\u27f3 ' + name) : name;
      }

      function buildPillsRow(label, prefKey, options) {
        const cur = simplePrefs[prefKey];
        let html = '<div class="simple-opt-row"><span class="simple-opt-label">' + label + '</span><div class="simple-opt-pills">';
        options.forEach(function(opt) {
          html += '<button type="button" class="simple-opt-pill' + (cur === opt.val ? ' is-selected' : '') + '" data-opt-key="' + prefKey + '" data-opt-val="' + opt.val + '">' + opt.label + '</button>';
        });
        html += '</div></div>';
        return html;
      }

      function syncSimpleUI() {
        simpleSwitch.classList.toggle('is-on', simplePrefs.enabled);
        simpleSwitch.setAttribute('aria-checked', String(simplePrefs.enabled));
        mdCanvas.style.display = simplePrefs.enabled ? 'none' : '';
        simpleCanvas.style.display = simplePrefs.enabled ? 'block' : 'none';
        applySimpleBgArtVisibility();

        if (!simplePrefs.enabled) {
          if (starBtn) starBtn.style.display = '';
          return;
        }

        if (presetSection) presetSection.style.display = 'flex';
        if (starBtn) starBtn.style.display = 'none';
        if (chevron) chevron.classList.toggle('is-open', Boolean(simplePrefs.expanded));
        if (presetList) presetList.style.display = simplePrefs.expanded ? 'flex' : 'none';
        renderSimpleHeaderOnly();

        if (!presetList) return;
        const selectedCardId = simplePrefs.mode === 'random' ? activeEffectId : simplePrefs.effect;
        let html = '<div class="simple-random-row">' +
          '<span class="simple-random-label">Random Cycle</span>' +
          '<button type="button" class="milkdrop-switch' + (simplePrefs.mode === 'random' ? ' is-on' : '') + '" id="simple-random-switch" role="switch" aria-checked="' + (simplePrefs.mode === 'random') + '">' +
          '<span class="milkdrop-switch-thumb"></span></button></div>';

        html += '<div class="simple-effect-grid">';
        SIMPLE_EFFECTS.forEach(function(eff) {
          const isSel = selectedCardId === eff.id;
          html += '<button type="button" class="simple-effect-btn' + (isSel ? ' is-selected' : '') + '" data-simple-val="' + eff.id + '" title="' + eff.name + '">' + eff.shortName + '</button>';
        });
        html += '</div>';

        html += '<div class="simple-opts-panel">';
        if (selectedCardId === 'spectrum') {
          html += buildPillsRow('Layout', 'spectrumLayout', [{ val: 'bottom', label: 'Bottom' }, { val: 'mirrored', label: 'Mirrored' }]);
          html += buildPillsRow('Style', 'spectrumStyle', [
            { val: 'solid', label: 'Solid' },
            { val: 'squares', label: 'Squares' },
            { val: 'rectangles', label: 'Rects' },
            { val: 'dots', label: 'Dots' },
            { val: 'pills', label: 'Pills' }
          ]);
          html += buildPillsRow('Color', 'spectrumColor', [
            { val: 'reactive', label: 'Reactive' },
            { val: 'rainbow', label: 'Rainbow' },
            { val: 'neon', label: 'Neon' },
            { val: 'custom', label: 'Custom' }
          ]);
          if (simplePrefs.spectrumColor === 'custom') {
            html += '<div class="simple-opt-row"><span class="simple-opt-label">Custom Color</span><input type="color" class="simple-color-input" data-color-key="spectrumCustomColor" value="' + simplePrefs.spectrumCustomColor + '" /></div>';
          }
        } else if (selectedCardId === 'aura') {
          html += buildPillsRow('Style', 'auraStyle', [{ val: 'blobs', label: 'Soft Blobs' }, { val: 'aurora', label: 'Aurora' }]);
          html += buildPillsRow('Speed', 'auraSpeed', [{ val: 'slow', label: 'Slow' }, { val: 'normal', label: 'Normal' }, { val: 'fast', label: 'Fast' }]);
          html += buildPillsRow('Color', 'auraColor', [{ val: 'reactive', label: 'Reactive' }, { val: 'rainbow', label: 'Rainbow' }, { val: 'custom', label: 'Custom' }]);
          if (simplePrefs.auraColor === 'custom') {
            html += '<div class="simple-opt-row"><span class="simple-opt-label">Custom Color</span><input type="color" class="simple-color-input" data-color-key="auraCustomColor" value="' + simplePrefs.auraCustomColor + '" /></div>';
          }
        } else if (selectedCardId === 'waveform') {
          html += buildPillsRow('Layout', 'waveLayout', [{ val: 'dual', label: 'Dual L/R' }, { val: 'overlay', label: 'Overlay' }, { val: 'bottom', label: 'Bottom' }]);
          html += buildPillsRow('Style', 'waveStyle', [{ val: 'line', label: 'Line' }, { val: 'filled', label: 'Filled' }, { val: 'neon', label: 'Neon' }]);
          html += buildPillsRow('Color', 'waveColor', [{ val: 'reactive', label: 'Reactive' }, { val: 'rainbow', label: 'Rainbow' }, { val: 'neon', label: 'Neon' }, { val: 'custom', label: 'Custom' }]);
          if (simplePrefs.waveColor === 'custom') {
            html += '<div class="simple-opt-row"><span class="simple-opt-label">Custom Color</span><input type="color" class="simple-color-input" data-color-key="waveCustomColor" value="' + simplePrefs.waveCustomColor + '" /></div>';
          }
        } else if (selectedCardId === 'radial') {
          html += buildPillsRow('Style', 'radialStyle', [{ val: 'rays', label: 'Rays' }, { val: 'rings', label: 'Rings' }, { val: 'dots', label: 'Dots' }]);
          html += buildPillsRow('Density', 'radialDensity', [{ val: 'low', label: 'Low' }, { val: 'med', label: 'Med' }, { val: 'high', label: 'High' }]);
          html += buildPillsRow('Color', 'radialColor', [{ val: 'reactive', label: 'Reactive' }, { val: 'rainbow', label: 'Rainbow' }, { val: 'neon', label: 'Neon' }, { val: 'custom', label: 'Custom' }]);
          if (simplePrefs.radialColor === 'custom') {
            html += '<div class="simple-opt-row"><span class="simple-opt-label">Custom Color</span><input type="color" class="simple-color-input" data-color-key="radialCustomColor" value="' + simplePrefs.radialCustomColor + '" /></div>';
          }
        }

        html += buildPillsRow('Reactivity', 'reactivity', [
          { val: '1', label: '1x' },
          { val: '1.5', label: '1.5x' },
          { val: '2', label: '2x' },
          { val: '3', label: '3x' }
        ]);
        html += '<div class="simple-opt-row">' +
          '<span class="simple-opt-label">Background Art</span>' +
          '<button type="button" class="milkdrop-switch' + (simplePrefs.showBgArt ? ' is-on' : '') + '" id="simple-bg-art-switch" role="switch" aria-checked="' + simplePrefs.showBgArt + '">' +
          '<span class="milkdrop-switch-thumb"></span></button></div>';
        if (!simplePrefs.showBgArt) {
          html += '<div class="simple-opt-row"><span class="simple-opt-label">Background Color</span><input type="color" class="simple-color-input" data-color-key="bgColor" value="' + simplePrefs.bgColor + '" /></div>';
        }
        html += '</div>';

        presetList.innerHTML = html;
      }

      function syncSimplePlayback(snap) {
        syncSimpleUI();
        if (!simplePrefs.enabled) {
          stopSimpleLoop();
          return;
        }
        const currentSnap = snap || (typeof getCurrentPlaybackSnapshot === 'function' ? getCurrentPlaybackSnapshot() : null);
        const isPlaying = Boolean(currentSnap && currentSnap.isPlaying) && !(typeof state !== 'undefined' && state.isStandby);
        if (currentSnap && currentSnap.trackKey && currentSnap.trackKey !== lastTrackKey) {
          const hadPrev = Boolean(lastTrackKey);
          lastTrackKey = currentSnap.trackKey;
          if (hadPrev && isPlaying && simplePrefs.mode === 'random') {
            pickNextSimpleEffect(true);
          }
        }
        if (isPlaying) {
          layerEl.classList.add('is-active');
          startSimpleLoop();
        } else {
          layerEl.classList.remove('is-active');
          stopSimpleLoop();
        }
      }

      // Wrap milkdropController.sync, openModal, and slider setters so Simple stays visible & synced
      if (typeof milkdropController !== 'undefined') {
        const origSync = milkdropController.sync;
        milkdropController.sync = function(snap) {
          origSync(snap);
          if (simplePrefs.enabled) {
            syncSimplePlayback(snap);
          } else {
            simpleCanvas.style.display = 'none';
            mdCanvas.style.display = '';
            if (starBtn) starBtn.style.display = '';
            applySimpleBgArtVisibility();
          }
        };
        const origOpen = milkdropController.openModal;
        milkdropController.openModal = function() {
          origOpen();
          syncSimpleUI();
        };
        ['setBlur', 'setOpacity', 'setBrightness'].forEach(function(fnName) {
          if (typeof milkdropController[fnName] === 'function') {
            const origFn = milkdropController[fnName];
            milkdropController[fnName] = function(val, commit) {
              origFn(val, commit);
              if (simplePrefs.enabled) {
                if (presetSection) presetSection.style.display = 'flex';
                applySimpleBgArtVisibility();
              }
            };
          }
        });
      }

      // Mutual exclusion: Enable Milkdrop <-> Enable Kaleidosync <-> Enable Simple
      window.__maDisableSimpleViz = function() {
        if (!simplePrefs.enabled) return;
        simplePrefs.enabled = false;
        saveSimplePrefs();
        stopSimpleLoop();
        simpleSwitch.classList.remove('is-on');
        simpleSwitch.setAttribute('aria-checked', 'false');
        simpleCanvas.style.display = 'none';
        applySimpleBgArtVisibility();
      };

      mdSwitch.addEventListener('click', function() {
        setTimeout(function() {
          if (isMilkdropOn()) {
            if (typeof window.__maDisableSimpleViz === 'function') window.__maDisableSimpleViz();
            if (typeof window.__maDisableKaleidoViz === 'function') window.__maDisableKaleidoViz();
          }
          syncSimplePlayback();
        }, 0);
      });

      simpleSwitch.addEventListener('click', function() {
        simplePrefs.enabled = !simplePrefs.enabled;
        if (simplePrefs.enabled) {
          if (isMilkdropOn() && typeof milkdropController !== 'undefined') {
            milkdropController.toggleEnabled();
          }
          if (typeof window.__maDisableKaleidoViz === 'function') {
            window.__maDisableKaleidoViz();
          }
        }
        saveSimplePrefs();
        if (!simplePrefs.enabled && typeof milkdropController !== 'undefined') {
          milkdropController.openModal();
          milkdropController.sync();
        } else {
          syncSimplePlayback();
        }
      });

      if (presetHeader) {
        presetHeader.addEventListener('click', function(evt) {
          if (!simplePrefs.enabled) return;
          if (evt.target && evt.target.closest && evt.target.closest('#milkdrop-star-btn')) return;
          evt.stopImmediatePropagation();
          simplePrefs.expanded = !simplePrefs.expanded;
          saveSimplePrefs();
          syncSimpleUI();
        }, { capture: true });
      }

      if (presetList) {
        presetList.addEventListener('click', function(evt) {
          if (!simplePrefs.enabled) return;
          const randBtn = evt.target && evt.target.closest ? evt.target.closest('#simple-random-switch') : null;
          if (randBtn) {
            evt.stopImmediatePropagation();
            simplePrefs.mode = simplePrefs.mode === 'random' ? 'fixed' : 'random';
            if (simplePrefs.mode === 'random') pickNextSimpleEffect(true);
            else activeEffectId = simplePrefs.effect;
            saveSimplePrefs();
            syncSimpleUI();
            return;
          }
          const bgArtBtn = evt.target && evt.target.closest ? evt.target.closest('#simple-bg-art-switch') : null;
          if (bgArtBtn) {
            evt.stopImmediatePropagation();
            simplePrefs.showBgArt = !simplePrefs.showBgArt;
            saveSimplePrefs();
            syncSimpleUI();
            return;
          }
          const effBtn = evt.target && evt.target.closest ? evt.target.closest('.simple-effect-btn[data-simple-val]') : null;
          if (effBtn) {
            evt.stopImmediatePropagation();
            const val = effBtn.getAttribute('data-simple-val');
            simplePrefs.mode = 'fixed';
            simplePrefs.effect = val;
            activeEffectId = val;
            saveSimplePrefs();
            syncSimpleUI();
            return;
          }
          const pillBtn = evt.target && evt.target.closest ? evt.target.closest('.simple-opt-pill[data-opt-key]') : null;
          if (pillBtn) {
            evt.stopImmediatePropagation();
            const k = pillBtn.getAttribute('data-opt-key');
            const v = pillBtn.getAttribute('data-opt-val');
            if (k && v) {
              simplePrefs[k] = v;
              saveSimplePrefs();
              syncSimpleUI();
            }
          }
        }, { capture: true });

        presetList.addEventListener('input', function(evt) {
          if (!simplePrefs.enabled) return;
          const cIn = evt.target && evt.target.closest ? evt.target.closest('.simple-color-input[data-color-key]') : null;
          if (!cIn) return;
          const k = cIn.getAttribute('data-color-key');
          if (k) {
            simplePrefs[k] = cIn.value;
            saveSimplePrefs();
            applySimpleBgArtVisibility();
          }
        });
      }

      document.addEventListener('visibilitychange', function() {
        if (simplePrefs.enabled) syncSimplePlayback();
      });

      syncSimplePlayback();
    })();

    // Lightweight WebGL1 "Kaleidosync" Visualizer (inspired by 5ht.space/sketches, Echo Show 5/8 friendly)
    (function setupKaleidoVisualizer() {
      if (document.getElementById('kaleido-enabled-switch')) return;
      const modal = document.getElementById('milkdrop-modal');
      const mdSwitch = document.getElementById('milkdrop-enabled-switch');
      const mdRow = mdSwitch ? mdSwitch.closest('.milkdrop-menu-row') : null;
      const mdStack = document.querySelector('#milkdrop-layer .milkdrop-stack');
      const mdCanvas = document.getElementById('milkdrop-canvas');
      const layerEl = document.getElementById('milkdrop-layer');
      const presetSection = document.getElementById('milkdrop-preset-section');
      const presetHeader = document.getElementById('milkdrop-preset-header');
      const presetList = document.getElementById('milkdrop-preset-list');
      const showingLabel = document.getElementById('milkdrop-showing-label');
      const starBtn = document.getElementById('milkdrop-star-btn');
      const chevron = document.getElementById('milkdrop-chevron');
      if (!modal || !mdSwitch || !mdRow || !mdStack || !mdCanvas || !layerEl) return;

      // Insert "Enable Kaleidosync" row right below "Enable Milkdrop"
      const kaleidoRow = document.createElement('div');
      kaleidoRow.className = 'milkdrop-menu-row';
      kaleidoRow.id = 'kaleido-viz-row';
      kaleidoRow.innerHTML = `
        <svg id="kaleido-viz-icon" class="milkdrop-menu-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
          <polygon points="12 2 19 7 22 15 16 21 8 21 2 15 5 7 12 2"></polygon>
          <circle cx="12" cy="12" r="3"></circle>
        </svg>
        <span class="milkdrop-menu-label">Enable Kaleidosync</span>
        <button id="kaleido-enabled-switch" class="milkdrop-switch" type="button" role="switch" aria-checked="false" aria-label="Toggle Kaleidosync Visualizer">
          <span class="milkdrop-switch-thumb"></span>
        </button>
      `;
      mdRow.insertAdjacentElement('afterend', kaleidoRow);
      const kaleidoSwitch = document.getElementById('kaleido-enabled-switch');

      // Create dedicated WebGL1 canvas inside #milkdrop-layer .milkdrop-stack
      const kaleidoCanvas = document.createElement('canvas');
      kaleidoCanvas.id = 'kaleido-canvas';
      kaleidoCanvas.className = 'milkdrop-canvas';
      kaleidoCanvas.style.display = 'none';
      mdStack.appendChild(kaleidoCanvas);

      const KALEIDO_STORAGE_KEY = 'ma_kaleido_viz_v1:' + widgetFolder + ':' + activeProfileId;
      const RANDOM_KALEIDO_VAL = '__random_kaleido__';
      const KALEIDO_SKETCHES = [
        { id: 'kaleidoscope', name: 'Kaleidoscope', idx: 0 },
        { id: 'wavesync', name: 'Wavesync', idx: 1 },
        { id: 'tunnel', name: 'Neon Tunnel', idx: 2 },
        { id: 'prism', name: 'Prism Mandala', idx: 3 },
        { id: 'plasma', name: 'Plasma Drift', idx: 4 },
        { id: 'fractal', name: 'Fractal Bloom', idx: 5 },
        { id: 'starfield', name: 'Starfield Warp', idx: 6 },
        { id: 'hex', name: 'Hex Lattice', idx: 7 },
        { id: 'silk', name: 'Liquid Silk', idx: 8 },
        { id: 'moire', name: 'Moire Interference', idx: 9 },
        { id: 'orbs', name: 'Kaleido Tangent Orbs', idx: 10 },
        { id: 'pinwheel', name: 'Spinning Pinwheel Orbs', idx: 11 },
        { id: 'quadmirror', name: 'Quad Mirror Tangent', idx: 12 },
        { id: 'spiralorbs', name: 'Spiral Vortex Orbs', idx: 13 },
        { id: 'inversionweb', name: 'Inversion Orb Web', idx: 14 },
        { id: 'rippleorbs', name: 'Ripple Orbit Balls', idx: 15 },
        { id: 'swirlkaleido', name: 'Swirl Kaleido Orbs', idx: 16 },
        { id: 'tangentcurtain', name: 'Drifting Tangent Curtain', idx: 17 },
        { id: 'originweb', name: 'Harmonic Origin Web', idx: 18 },
        { id: 'amberlattice', name: 'Amber Lattice Invert', idx: 19 },
        { id: 'cosripple', name: 'Cosine Ripple Field', idx: 20 },
        { id: 'mirrorbutterfly', name: 'Mirror Butterfly Orbs', idx: 21 },
        { id: 'cascaderibbon', name: 'Cascade Ribbon Orbs', idx: 22 },
        { id: 'sineshells', name: 'Pulsing Sine Shells', idx: 23 },
        { id: 'invstarburst', name: 'Inverted Starburst', idx: 24 },
        { id: 'streakmesh', name: 'Tangent Streak Mesh', idx: 25 },
        { id: 'radialaxis', name: 'Radial Axis Kaleido', idx: 26 },
        { id: 'mirrorgrid', name: 'Mirror Grid Cells', idx: 27 },
        { id: 'huegrid', name: 'Hue-Shift Grid Warp', idx: 28 },
        { id: 'woventhreads', name: 'Woven Cosine Threads', idx: 29 },
        { id: 'dottedlattice', name: 'Dotted Pulse Lattice', idx: 30 },
        { id: 'mirrorarches', name: 'Inverted Mirror Arches', idx: 31 },
        { id: 'axisbeads', name: 'Oscillating Axis Beads', idx: 32 },
        { id: 'tancosorbs', name: 'Tan-Cos Prism Orbs', idx: 33 },
        { id: 'diaggrid', name: 'Diagonal Grid Vortex', idx: 34 },
        { id: 'logtunnel', name: 'Log-Polar Cosine Tunnel', idx: 35 },
        { id: 'granulargrid', name: 'Granular Wave Grid', idx: 36 },
        { id: 'invlogaura', name: 'Inverted Log Aura', idx: 37 },
        { id: 'simplexhaze', name: 'Simplex Haze Waves', idx: 38 },
        { id: 'normquad', name: 'Normalized Quad Orbs', idx: 39 },
        { id: 'prismjets', name: 'Sweeping Prism Jets', idx: 40 },
        { id: 'kifsfold', name: 'KIFS Fractal Fold', idx: 41 },
        { id: 'invneonring', name: 'Inverted Neon Ring', idx: 42 },
        { id: 'digitalabyss', name: 'Digital Abyss 3D', idx: 43 },
        { id: 'logwavefold', name: 'Logarithmic Wave Fold', idx: 44 },
        { id: 'diagcascade', name: 'Diagonal Wave Cascade', idx: 45 },
        { id: 'invlogvortex', name: 'Inverted Log Vortex', idx: 46 },
        { id: 'dotwarpkaleido', name: 'Dot-Warp Kaleido Rings', idx: 47 },
        { id: 'logcellular', name: 'Log Cellular Bloom', idx: 48 },
        { id: 'ringcascade', name: 'Concentric Ring Cascade', idx: 49 },
        { id: 'tanwaveprism', name: 'Tangent Wave Prism', idx: 50 },
        { id: 'stretchedflare', name: 'Stretched Flare Orbs', idx: 51 },
        { id: 'mirrorinversion', name: 'Mirror Inversion Bloom', idx: 52 },
        { id: 'highharmonic', name: 'High-Harmonic Lattice', idx: 53 },
        { id: 'doubletanneon', name: 'Double Tangent Neon', idx: 54 }
      ];

      function isWeakGpuDevice() {
        try {
          const c = document.createElement('canvas');
          const hasGl2 = Boolean(window.WebGL2RenderingContext && c.getContext('webgl2'));
          const ua = navigator.userAgent || '';
          return !hasGl2 || /Silk|Echo|AFT/i.test(ua);
        } catch (e) {
          return true;
        }
      }

      let kPrefs = {
        enabled: false,
        mode: 'random',
        sketch: 'kaleidoscope',
        expanded: true,
        quality: isWeakGpuDevice() ? 'low' : 'med', // 'low' (0.35x) | 'med' (0.55x) | 'high' (0.85x)
        fps: '30',          // '30' | '60'
        reactivity: '1',    // '1' | '1.5' | '2' | '3'
        colorMode: 'spectrum' // 'spectrum' | 'reactive'
      };

      try {
        const raw = localStorage.getItem(KALEIDO_STORAGE_KEY);
        if (raw) {
          const parsed = JSON.parse(raw);
          if (parsed && typeof parsed === 'object') {
            Object.keys(kPrefs).forEach(function(k) {
              if (k in parsed && typeof parsed[k] === typeof kPrefs[k]) kPrefs[k] = parsed[k];
            });
            if (!KALEIDO_SKETCHES.some(function(s) { return s.id === kPrefs.sketch; })) {
              kPrefs.sketch = 'kaleidoscope';
            }
          }
        }
      } catch (e) {}

      function saveKPrefs() {
        try { localStorage.setItem(KALEIDO_STORAGE_KEY, JSON.stringify(kPrefs)); } catch (e) {}
      }

      function isMilkdropOn() {
        return mdSwitch.classList.contains('is-on');
      }

      if (kPrefs.enabled) {
        if (isMilkdropOn() && typeof milkdropController !== 'undefined') milkdropController.toggleEnabled();
        if (typeof window.__maDisableSimpleViz === 'function') window.__maDisableSimpleViz();
      }

      let activeSketchId = kPrefs.sketch || 'kaleidoscope';
      let lastCycleAt = performance.now();
      let lastTrackKey = '';
      let rafId = null;
      let lastDrawAt = 0;

      const N_SAMPLES = 1024;
      const waveM = new Uint8Array(N_SAMPLES);
      const waveL = new Uint8Array(N_SAMPLES);
      const waveR = new Uint8Array(N_SAMPLES);
      let sBass = 0, sMid = 0, sTreb = 0;
      let gl = null, glProg = null, glPosBuf = null, glFailed = false;
      let uLoc = {};

      const VERT_SRC = [
        'attribute vec2 aPos;',
        'void main() { gl_Position = vec4(aPos, 0.0, 1.0); }'
      ].join('\n');

      const FRAG_SRC = [
        'precision mediump float;',
        'uniform vec2 uRes;',
        'uniform float uTime;',
        'uniform float uBass;',
        'uniform float uMid;',
        'uniform float uTreb;',
        'uniform vec3 uCol1;',
        'uniform vec3 uCol2;',
        'uniform float uMode;',
        'uniform float uSpec;',
        'vec3 pal(float t) {',
        '  vec3 spec = 0.5 + 0.5 * cos(6.28318 * (t + vec3(0.0, 0.33, 0.67)));',
        '  vec3 react = mix(uCol1, uCol2, 0.5 + 0.5 * sin(t * 6.28318));',
        '  return mix(react, spec, uSpec);',
        '}',
        'mat2 k_rot(float a) { float c = cos(a), s = sin(a); return mat2(c, -s, s, c); }',
        'vec2 k_kale(vec2 uv, float sides) { float a = atan(uv.y, uv.x), r = length(uv), seg = 6.28318 / sides; a = abs(mod(a, seg) - seg * 0.5); return vec2(cos(a), sin(a)) * r; }',
        'vec2 k_hash(vec2 p) { p = vec2(dot(p, vec2(127.1, 311.7)), dot(p, vec2(269.5, 183.3))); return -1.0 + 2.0 * fract(sin(p) * 43758.5453); }',
        'float k_noise(vec2 p) { vec2 i = floor(p), f = fract(p), u = f * f * (3.0 - 2.0 * f); return mix(mix(dot(k_hash(i), f), dot(k_hash(i + vec2(1.0, 0.0)), f - vec2(1.0, 0.0)), u.x), mix(dot(k_hash(i + vec2(0.0, 1.0)), f - vec2(0.0, 1.0)), dot(k_hash(i + vec2(1.0, 1.0)), f - vec2(1.0, 1.0)), u.x), u.y); }',
        'float k_fbm(vec2 p) { float d = 0.5 * k_noise(p); p *= k_rot(0.6); d += 0.3 * k_noise(p * 2.02); p *= k_rot(0.6); d += 0.2 * k_noise(p * 4.03); return d; }',
        'void main() {',
        '  vec2 uv = (gl_FragCoord.xy - 0.5 * uRes) / min(uRes.x, uRes.y);',
        '  float r = length(uv);',
        '  float a = atan(uv.y, uv.x);',
        '  vec3 col = vec3(0.0);',
        '  if (uMode < 0.5) {',
        '    float segs = 6.0;',
        '    float ka = abs(mod(a + uTime * 0.18, 6.28318 / segs) - 3.14159 / segs);',
        '    vec2 p = vec2(cos(ka), sin(ka)) * (r * (1.4 - uBass * 0.35));',
        '    float v = sin(p.x * 8.0 + uTime * 1.4) + cos(p.y * 8.0 - uTime * 1.1) + sin((p.x + p.y) * 6.0 + uBass * 4.0);',
        '    float rings = smoothstep(0.15, 0.95, abs(sin(r * 10.0 - uTime * 2.0 - uMid * 2.5)));',
        '    col = pal(v * 0.18 + r * 0.4 + uTime * 0.08) * (0.45 + 0.55 * rings) * (0.65 + uBass * 0.7);',
        '  } else if (uMode < 1.5) {',
        '    float w1 = sin(uv.x * 7.0 + uTime * 1.8 + sin(uv.y * 4.0 + uTime) * (1.2 + uBass));',
        '    float w2 = cos(uv.y * 6.0 - uTime * 1.3 + sin(uv.x * 5.0 - uTime * 0.8) * (1.1 + uMid));',
        '    float band = abs(w1 + w2) * 0.5;',
        '    float glow = 0.08 / max(0.05, abs(uv.y - 0.25 * sin(uv.x * 4.0 + uTime * 2.0) * (0.6 + uBass)));',
        '    col = pal(band * 0.45 + uv.x * 0.25 + uTime * 0.07) * (0.45 + band * 0.5) + pal(uTime * 0.15) * glow * (0.35 + uTreb);',
        '  } else if (uMode < 2.5) {',
        '    float z = 0.35 / max(0.06, r) + uTime * (1.4 + uBass * 1.6);',
        '    float tw = a * 3.0 + sin(z * 0.8) * (0.8 + uMid);',
        '    float grid = abs(sin(z * 2.2)) * abs(cos(tw * 2.0));',
        '    col = pal(z * 0.12 + a / 6.28318) * pow(grid, 0.55) * (0.55 + uBass * 0.85) * smoothstep(0.02, 0.35, r);',
        '  } else if (uMode < 3.5) {',
        '    float segs = 8.0;',
        '    float ka = abs(mod(a - uTime * 0.12, 6.28318 / segs) - 3.14159 / segs);',
        '    vec2 p = vec2(cos(ka), sin(ka)) * r;',
        '    float facet = abs(sin(p.x * 12.0 + uMid * 3.0) * cos(p.y * 12.0 - uTime * 1.2));',
        '    float halo = smoothstep(0.85, 0.05, abs(r - (0.38 + uBass * 0.14)));',
        '    col = pal(facet * 0.6 + r * 0.35 + uTime * 0.06) * (0.4 + facet * 0.75) + pal(uTreb * 0.5 + 0.2) * halo * 0.45;',
        '  } else if (uMode < 4.5) {',
        '    float v1 = sin(uv.x * 3.8 + uTime * 0.9);',
        '    float v2 = sin(uv.y * 3.6 - uTime * 0.8);',
        '    float v3 = sin((uv.x + uv.y) * 3.2 + uTime * 1.1 + uBass * 2.0);',
        '    float v4 = sin(r * 6.0 - uTime * 1.5 - uMid * 2.0);',
        '    float v = (v1 + v2 + v3 + v4) * 0.25;',
        '    col = pal(v * 0.65 + uTime * 0.05) * (0.58 + 0.42 * sin(v * 3.14159 + uTreb * 2.0)) * (0.75 + uBass * 0.45);',
        '  } else if (uMode < 5.5) {',
        '    vec2 z = uv * (1.45 - uBass * 0.28); float acc = 0.0;',
        '    for (int i = 0; i < 4; i++) { z = abs(z) / max(0.18, dot(z, z)) - vec2(0.75 + 0.12 * sin(uTime * 0.5), 0.65 + 0.12 * cos(uTime * 0.4)); acc += exp(-3.0 * abs(length(z) - 0.5)); }',
        '    col = pal(acc * 0.22 + r * 0.3 + uTime * 0.06) * (0.35 + acc * 0.35) * (0.7 + uBass * 0.5);',
        '  } else if (uMode < 6.5) {',
        '    float sp = 0.22 / max(0.05, r) + uTime * (2.2 + uBass * 2.2);',
        '    float rays = pow(abs(sin(a * 18.0 + sin(sp * 0.6) * 1.2)), 6.0);',
        '    float streak = abs(sin(sp * 3.0)) * rays;',
        '    col = pal(sp * 0.08 + a / 6.28318) * (streak * (0.8 + uTreb) + 0.15 * smoothstep(0.6, 0.0, r) * uBass);',
        '  } else if (uMode < 7.5) {',
        '    vec2 p = uv * (6.5 + uBass * 1.5); vec2 h = vec2(1.0, 1.73205); vec2 a1 = mod(p, h) - h * 0.5; vec2 b1 = mod(p - h * 0.5, h) - h * 0.5;',
        '    vec2 gv = dot(a1, a1) < dot(b1, b1) ? a1 : b1; float d = max(abs(gv.x), dot(abs(gv), normalize(h)));',
        '    float edge = smoothstep(0.36, 0.48, d); float wave = 0.5 + 0.5 * sin(length(p) * 1.2 - uTime * 2.5 - uMid * 3.0);',
        '    col = pal(wave * 0.5 + uTime * 0.08) * (edge * (0.65 + uTreb * 0.7) + 0.25 * wave * (0.6 + uBass));',
        '  } else if (uMode < 8.5) {',
        '    vec2 p = uv * 2.4;',
        '    for (int i = 1; i < 4; i++) { float fi = float(i); p += vec2(0.35 / fi * sin(fi * p.y + uTime * 0.8 + uBass), 0.35 / fi * cos(fi * p.x - uTime * 0.7 + uMid)); }',
        '    float sheen = 0.5 + 0.5 * sin(p.x * 3.0 + p.y * 2.0 + uTreb * 2.0);',
        '    col = pal(sheen * 0.6 + p.x * 0.15 + uTime * 0.05) * (0.45 + 0.55 * pow(sheen, 1.4)) * (0.7 + uBass * 0.45);',
        '  } else if (uMode < 9.5) {',
        '    vec2 c1 = vec2(0.35 * cos(uTime * 0.7), 0.35 * sin(uTime * 0.5));',
        '    float w1 = sin(length(uv - c1) * (22.0 + uBass * 10.0) - uTime * 3.0);',
        '    float w2 = sin(length(uv + c1) * (22.0 + uMid * 10.0) - uTime * 2.6);',
        '    float m = abs(w1 * w2);',
        '    col = pal(m * 0.5 + r * 0.3 + uTime * 0.07) * (0.35 + 0.75 * pow(m, 0.8)) * (0.7 + uTreb * 0.5);',
        '  } else if (uMode < 10.5) {',
        '    float st = uTime * 1.4;',
        '    vec2 p = uv * 1.35;',
        '    p *= k_rot(st / 15.0);',
        '    p = k_kale(p, 6.0);',
        '    p *= k_rot(st / 5.0);',
        '    float vol = max(0.18, 0.28 + uBass * 0.75 + uMid * 0.25);',
        '    float oSize = pow(vol, 0.5) * 0.045;',
        '    for (float i = 0.0; i < 16.0; i += 1.0) {',
        '      p.x += 0.14 * sin(2.4 * p.y - st);',
        '      p.y -= 0.14 * cos(2.4 * p.x + st);',
        '      float t = i * 3.14159 / 16.0 * 2.0;',
        '      vec2 pos = vec2(0.45 * tan(t + st / 10.0), 0.45 * cos(t - st / 10.0));',
        '      vec3 oc = mix(mix(uCol1, uCol2, mod(i, 2.0)), cos(vec3(-2.0, 0.0, -1.0) * 2.0944 + 3.14159 * (i / 8.0)) * 0.5 + 0.5, uSpec);',
        '      float d = max(0.012, length(p - pos));',
        '      col += oc * pow(oSize / d, 1.45);',
        '    }',
        '  } else if (uMode < 11.5) {',
        '    float st = uTime * 0.55;',
        '    vec2 p = uv * 1.35;',
        '    p *= k_rot(-st / 4.0);',
        '    p = k_kale(p, 6.0);',
        '    p *= k_rot(st / 2.75);',
        '    float vol = max(0.16, 0.25 + uBass * 0.75 + uMid * 0.25);',
        '    float bSize = pow(vol, 0.5) * 0.032;',
        '    for (float i = 0.0; i < 15.0; i += 1.0) {',
        '      p *= k_rot(-st * 0.157);',
        '      float t = i * 3.14159 / 15.0 * 3.0;',
        '      vec2 pos = vec2(0.42 * sin(2.0 * t - st), 0.42 * cos(1.4 * t - st / 1.7));',
        '      float denom = sin(3.14159 * sin(p.x * 1.6 - st * 0.5));',
        '      pos /= sign(denom) * max(0.28, abs(denom));',
        '      vec3 oc = mix(mix(uCol1, uCol2, mod(i, 2.0)), cos(vec3(0.0, 1.0, -1.0) * 2.0944 + 3.14159 * (5.0 + i / 5.0)) * 0.5 + 0.5, uSpec);',
        '      col += oc * (bSize / max(0.015, length(p - pos * 0.9)));',
        '    }',
        '    col = pow(max(col, 0.0), vec3(1.35));',
        '  } else if (uMode < 12.5) {',
        '    float st = uTime * 1.35;',
        '    vec2 p = uv * 1.2;',
        '    p *= abs(p);',
        '    p *= k_rot(r * 1.8 + st / 50.0);',
        '    float vol = max(0.16, 0.24 + uBass * 0.75 + uTreb * 0.25);',
        '    float oSize = vol * 0.042;',
        '    for (float i = 0.0; i < 16.0; i += 1.0) {',
        '      p.x += 0.11 * sin(p.y * 2.2 + st * 0.7) + 0.06 * cos(p.y * 1.4 - st * 0.5);',
        '      p.y -= 0.11 * cos(p.x * 2.2 + st * 0.7) - 0.06 * sin(p.x * 1.4 - st * 0.5);',
        '      float t = i * 3.14159 / 16.0 * 2.0;',
        '      vec2 pos = vec2(0.42 * tan(t - st / 6.0), 0.42 * sin(t + st / 8.0));',
        '      vec3 oc = mix(mix(uCol1, uCol2, mod(i, 2.0)), 1.0 - (cos(vec3(-2.0, 0.0, -1.0) * 2.0944 + 3.14159 * (i / 8.0)) * 0.5 + 0.5), uSpec);',
        '      col += pow(oc * (oSize / max(0.014, length(p + pos))), vec3(1.35));',
        '    }',
        '  } else if (uMode < 13.5) {',
        '    float st = uTime * 1.25;',
        '    vec2 p = uv * 1.25;',
        '    p *= k_rot(r * 2.2 + st / 50.0);',
        '    p = k_kale(p, 5.0);',
        '    p *= k_rot(st / 10.0);',
        '    float vol = max(0.16, 0.24 + uBass * 0.75 + uMid * 0.25);',
        '    float oSize = pow(vol, 0.8) * 0.04;',
        '    for (float i = 0.0; i < 16.0; i += 1.0) {',
        '      p.x += 0.10 * sin(p.y * 2.4 + st * 0.8) + 0.05 * cos(p.y * 1.3 - st * 0.5);',
        '      p.y -= 0.10 * cos(p.x * 2.4 + st * 0.8) - 0.05 * sin(p.x * 1.3 - st * 0.5);',
        '      float t = i * 3.14159 / 16.0 * 2.0;',
        '      vec2 pos = vec2(0.44 * cos(t - st / 11.0), 0.44 * sin(t + st / 11.0));',
        '      vec3 oc = mix(mix(uCol1, uCol2, mod(i, 2.0)), 1.0 - (cos(vec3(-2.0, 0.0, -1.0) * 2.0944 + 3.14159 * (i / 8.0)) * 0.5 + 0.5), uSpec);',
        '      col += pow(oc * (oSize / max(0.014, length(p + pos))), vec3(1.35));',
        '    }',
        '  } else if (uMode < 14.5) {',
        '    float st = uTime * 1.85;',
        '    vec2 p = uv * 1.2;',
        '    vec2 warped = p / max(0.14, dot(p, p));',
        '    p = mix(p, warped, 0.5 + 0.5 * sin(uTime * 0.35 + uBass * 0.6));',
        '    p *= k_rot(st / 10.0);',
        '    float vol = max(0.16, 0.24 + uBass * 0.75 + uTreb * 0.25);',
        '    float oSize = pow(vol, 0.79) * 0.042;',
        '    for (float i = 0.0; i < 16.0; i += 1.0) {',
        '      p.x += 0.10 * sin((i + 1.0) * p.y * 0.55 - st * 0.5);',
        '      p.y += 0.10 * cos((i + 1.0) * p.x * 0.55 + st * 0.5);',
        '      float t = i * 3.14159 / 16.0 * 20.0;',
        '      vec2 pos = vec2(0.42 * sin(t), 0.42 * cos(t));',
        '      vec3 oc = mix(mix(uCol1, uCol2, mod(i, 2.0)), cos(vec3(-2.0, 0.0, -1.0) * 2.0944 + 3.14159 * (i / 8.0)) * 0.5 + 0.5, uSpec);',
        '      col += pow(oc * (oSize / max(0.015, length(p + pos))), vec3(1.35));',
        '    }',
        '  } else if (uMode < 15.5) {',
        '    float st = uTime * 1.35;',
        '    vec2 p = uv * 1.25;',
        '    float lr = max(0.06, length(p));',
        '    p = normalize(p + sin(abs(20.0 / lr * p) - st * 0.5) * 0.35) * lr;',
        '    p += dot(sin(p + st * 0.6), cos(p + st * 0.6)) * 0.22;',
        '    p *= k_rot(st / 15.0);',
        '    float vol = max(0.16, 0.24 + uBass * 0.75 + uMid * 0.25);',
        '    float bSize = pow(vol, 0.8) * 0.036;',
        '    for (int i = 0; i < 16; i++) {',
        '      float fi = float(i);',
        '      p.y += 0.08 * sin(p.y * 1.8 + st * 0.5) * sin(p.x - st);',
        '      p.x -= 0.08 * sin(p.x * 1.8 - st * 0.2) * sin(p.x / 1.1 + st);',
        '      float t = fi * 3.14159 / 16.0 * 6.0;',
        '      vec2 pos = vec2(-0.36 * tan(t * 0.6), 0.36 * sin(t * 0.6));',
        '      vec3 oc = mix(mix(uCol1, uCol2, mod(fi, 2.0)), cos(vec3(0.0, 1.0, -1.0) * 2.0944 + 3.14159 * (st / 10.0 + fi / 5.0)) * 0.5 + 0.5, uSpec);',
        '      col += oc * (bSize / max(0.016, length(p - pos * 0.9)));',
        '    }',
        '    col = pow(max(col, 0.0), vec3(1.3));',
        '  } else if (uMode < 16.5) {',
        '    float st = uTime * 1.3;',
        '    vec2 p = uv * 1.25;',
        '    p *= k_rot(r * 2.0 + st / 20.0);',
        '    p = k_kale(p, 5.0);',
        '    float vol = max(0.16, 0.24 + uBass * 0.75 + uMid * 0.25);',
        '    float oSize = vol * 0.04;',
        '    for (float i = 0.0; i < 16.0; i += 1.0) {',
        '      p.x += 0.10 * sin(p.y * 2.2 + st * 0.8) + 0.05 * cos(p.y * 1.3 - st);',
        '      p.y -= 0.10 * cos(p.x * 2.2 + st * 0.8) - 0.05 * sin(p.x * 1.3 - st * 0.6);',
        '      float t = i * 3.14159 / 16.0 * 2.0;',
        '      vec2 pos = vec2(0.42 * tan(t - st / 11.0), 0.42 * sin(t + st / 11.0));',
        '      vec3 oc = mix(mix(uCol1, uCol2, mod(i, 2.0)), 1.0 - (cos(vec3(-2.0, 0.0, -1.0) * 2.0944 + 3.14159 * (i / 8.0)) * 0.5 + 0.5), uSpec);',
        '      col += pow(oc * (oSize / max(0.015, length(p + pos))), vec3(1.35));',
        '    }',
        '  } else if (uMode < 17.5) {',
        '    float st = uTime * 1.25;',
        '    vec2 p = uv * 1.15;',
        '    p *= k_rot(st / 40.0);',
        '    float vol = max(0.16, 0.24 + uBass * 0.75 + uTreb * 0.25);',
        '    float oSize = pow(vol, 0.8) * 0.042;',
        '    for (float i = 0.0; i < 16.0; i += 1.0) {',
        '      p.x += 0.11 * sin(p.y * 2.1 + st * 0.7) + 0.06 * cos(p.y * 1.2 - st * 0.25);',
        '      p.y -= 0.11 * cos(p.x * 2.1 - st * 0.7) - 0.06 * sin(p.x * 1.2 - st * 0.15);',
        '      float t = i * 3.14159 / 16.0 * 2.0;',
        '      vec2 pos = vec2(0.42 * tan(t - st / 4.0), 0.42 * sin(t + st / 4.0));',
        '      vec3 oc = mix(mix(uCol1, uCol2, mod(i, 2.0)), 1.0 - (cos(vec3(-2.0, 0.0, -1.0) * 2.0944 + 3.14159 * (i / 8.0)) * 0.5 + 0.5), uSpec);',
        '      col += pow(oc * (oSize / max(0.015, length(p + pos))), vec3(1.35));',
        '    }',
        '  } else if (uMode < 18.5) {',
        '    float st = uTime * 1.3;',
        '    vec2 p = uv * 1.2;',
        '    p *= k_rot(st / 20.0);',
        '    float vol = max(0.16, 0.24 + uBass * 0.75 + uMid * 0.25);',
        '    float oSize = vol * 0.036;',
        '    for (float i = 0.0; i < 16.0; i += 1.0) {',
        '      p.x += 0.12 * sin((i + 1.0) * p.y * 0.65 - st);',
        '      p.y += 0.12 * cos((i + 1.0) * p.x * 0.65 + st);',
        '      vec3 oc = mix(mix(uCol1, uCol2, mod(i, 2.0)), cos(st * 0.5 + vec3(-2.0, 0.0, -1.0) * 2.0944 + 3.14159 * (i / 16.0)) * 0.5 + 0.5, uSpec);',
        '      col += pow(oc * (oSize / max(0.015, length(p))), vec3(1.35));',
        '    }',
        '  } else if (uMode < 19.5) {',
        '    float st = uTime * 1.1;',
        '    vec2 p = uv * 1.6;',
        '    p *= k_rot(1.0 + st / 35.0);',
        '    vec2 target = vec2(0.65);',
        '    float denom = abs(tan(sin(2.4 * p.x - st) * cos(2.4 * p.y - st)));',
        '    target /= max(0.22, denom);',
        '    float vol = max(0.18, 0.25 + uBass * 0.75 + uTreb * 0.25);',
        '    float bSize = pow(1.0 / vol, -0.6) * 0.16;',
        '    vec3 oc = mix(mix(uCol1, uCol2, 0.5 + 0.5 * sin(p.x * 2.0)), cos(vec3(0.0, 2.0, 0.0) * 2.0944 + 3.14159 * (uTime / 3.23 + p.x * 1.2)) * 0.5 + 0.5, uSpec);',
        '    float amp = length(vec2(sin(p.x), cos(p.y - cos(p.y + p.x))));',
        '    col = amp * bSize / max(0.04, length(p - target * 0.9)) * oc;',
        '    col = pow(max(vec3(1.25) - col, 0.0), vec3(1.4));',
        '    col.b *= 0.42;',
        '  } else if (uMode < 20.5) {',
        '    float st = uTime * 1.35;',
        '    vec2 p = uv * 1.25;',
        '    p *= k_rot(st / 20.0);',
        '    float dp = dot(p, p);',
        '    p -= cos(0.0005 * dp) * sin(0.01 * dp + st / 12.0) * 0.25;',
        '    float vol = max(0.16, 0.24 + uBass * 0.75 + uMid * 0.25);',
        '    float oSize = pow(vol, 0.7) * 0.036;',
        '    for (float i = 0.0; i < 18.0; i += 1.0) {',
        '      p.x -= 0.10 * cos((i + 1.0) * p.y * 0.6 - st);',
        '      p.y += 0.10 * cos((i + 1.0) * p.x * 0.6 - st / 2.5);',
        '      float t = i * 3.14159 / 18.0 * 2.0;',
        '      vec2 pos = vec2(0.42 * tan(t - st * 0.5), 0.42 * cos(t - st / 6.0));',
        '      vec3 oc = mix(mix(uCol1, uCol2, mod(i, 2.0)), cos(p.x * 0.2 + p.y * 0.05 * st + vec3(-2.0, 0.0, -1.0) * 2.0944 + 3.14159 * (i / 9.0)) * 0.5 + 0.5, uSpec);',
        '      col += pow(oc * (oSize / max(0.015, length(p + pos))), vec3(1.35));',
        '    }',
        '  } else if (uMode < 21.5) {',
        '    float st = uTime * 0.85;',
        '    vec2 p = uv * 1.25;',
        '    p.x = abs(p.x);',
        '    p = p * cos(0.001 * dot(p, p) - st / 5.0);',
        '    float vol = max(0.16, 0.24 + uBass * 0.75 + uTreb * 0.25);',
        '    float oSize = vol * 0.038;',
        '    for (float i = 0.0; i < 16.0; i += 1.0) {',
        '      p.y -= 0.09 * cos((i + 1.0) * p.y * 0.65 - st);',
        '      p.x += 0.09 * cos((i + 1.0) * p.y * 0.65 - st / 1.5);',
        '      float t = i * 3.14159 / 16.0;',
        '      vec2 pos = vec2(0.46 * tan(t + st / 11.0) * sin(t - st) * cos(t + st / 2.1), 0.46 * cos(t - st / 2.2) * cos(t - st) * tan(t + st / 3.0));',
        '      vec3 oc = mix(mix(uCol1, uCol2, mod(i, 2.0)), cos(vec3(-2.0, 0.0, -1.0) * 2.0944 + 3.14159 * (i / 8.0)) * 0.5 + 0.5, uSpec);',
        '      col += pow(oc * (oSize / max(0.015, length(p + pos))), vec3(1.35));',
        '    }',
        '  } else if (uMode < 22.5) {',
        '    float st = uTime * 1.25;',
        '    vec2 p = uv * 1.25;',
        '    float vol = max(0.16, 0.24 + uBass * 0.75 + uMid * 0.25);',
        '    float oSize = vol * 0.04;',
        '    for (float i = 0.0; i < 16.0; i += 1.0) {',
        '      p.y -= 0.09 * cos((i + 1.0) * p.y * 0.65 - st);',
        '      p.x += 0.09 * cos((i + 1.0) * p.y * 0.65 - st / 1.5);',
        '      float t = i * 3.14159 / 16.0;',
        '      vec2 pos = vec2(0.42 * tan(t + st * 0.5), 0.42 * cos(t - st / 2.2) * sin(t - st / 3.0));',
        '      vec3 oc = mix(mix(uCol1, uCol2, mod(i, 2.0)), cos(vec3(-2.0, 0.0, -1.0) * 2.0944 + 3.14159 * (i / 8.0)) * 0.5 + 0.5, uSpec);',
        '      col += pow(oc * (oSize / max(0.015, length(p + pos))), vec3(1.35));',
        '    }',
        '  } else if (uMode < 23.5) {',
        '    float st = uTime * 0.8;',
        '    vec2 p = uv * 1.25;',
        '    p = normalize(p) / max(0.18, length(p));',
        '    float dist = length(p);',
        '    p *= k_rot(st * 0.5);',
        '    p = sin(st + p);',
        '    p *= sin(dot(p, p) - st * 1.25);',
        '    p *= k_rot(1.2 * dist + st / 1.7);',
        '    float vol = max(0.16, 0.24 + uBass * 0.75 + uMid * 0.25);',
        '    float bSize = 2.2 / max(0.4, dist) * pow(vol, 0.9) * 0.028;',
        '    vec3 lastCol = uCol1;',
        '    for (float i = 0.0; i < 16.0; i += 1.0) {',
        '      float t = st / 7.0 + i * 3.14159 / 16.0;',
        '      vec2 pos = vec2(0.42 * tan(t), 0.42 * sin(t));',
        '      vec3 oc = mix(mix(uCol1, uCol2, mod(i, 2.0)), cos(vec3(0.0, 1.0, -1.0) * 2.0944 + 3.14159 * (st * 0.5 + i / 5.0)) * 0.5 + 0.5, uSpec);',
        '      lastCol = oc;',
        '      col += oc * (bSize / max(0.02, length(p + pos)));',
        '    }',
        '    col = pow(dist, 0.6) * pow(max(col, 0.0), vec3(1.3)) + 0.18 * lastCol;',
        '  } else if (uMode < 24.5) {',
        '    float st = uTime * 0.65;',
        '    vec2 p = uv * 1.3;',
        '    p /= max(0.14, dot(p, p));',
        '    float dist = length(p);',
        '    p *= k_rot(st / 3.0);',
        '    float vol = max(0.16, 0.24 + uBass * 0.75 + uTreb * 0.25);',
        '    float bSize = vol * 0.038;',
        '    vec3 lastCol = uCol2;',
        '    for (int i = 5; i < 20; i++) {',
        '      float fi = float(i), t = fi * 3.14159 / 20.0;',
        '      vec2 pos = 0.38 * vec2(tan(t - st * 0.5), sin(t + st * 0.25));',
        '      pos += 0.28 * tan(st + fi - 3.14159) * sin(t - st);',
        '      vec3 oc = mix(mix(uCol1, uCol2, mod(fi, 2.0)), cos(vec3(0.0, 1.0, -1.0) * 2.0944 + 3.14159 * (st / 55.0 + fi / 10.0)) * 0.5 + 0.5, uSpec);',
        '      lastCol = oc;',
        '      col += oc * (bSize / max(0.02, length(p + pos)));',
        '    }',
        '    col = pow(dist, 0.5) * pow(max(col, 0.0), vec3(1.3)) + 0.15 * lastCol;',
        '  } else if (uMode < 25.5) {',
        '    float st = uTime * 1.8;',
        '    vec2 p = uv * 1.4;',
        '    float dist = length(p);',
        '    for (int i = 0; i < 16; i++) {',
        '      float fi = float(i);',
        '      p.y -= (fi / 15.0) * cos(p.y * 0.8 + st / 10.0) * 0.18 + 0.08 * sin(p.x * 0.5 - st / 12.0);',
        '      p.x += (fi / 8.0) * sin(p.x * 0.8 - st / 15.0) * 0.12 - 0.08 * cos(p.y * 0.5 + st / 10.0);',
        '      float t = 1.1 * fi * 3.14159 / 16.0 * 6.0;',
        '      vec2 pos = 0.22 * vec2(-2.5 * tan(t + st / 10.0), sin(t / (0.6 + dist)));',
        '      float dn = sin(3.14159 * sin(p.x * 0.9) * cos(p.y * 1.1));',
        '      pos /= sign(dn) * max(0.32, abs(dn));',
        '      vec3 oc = mix(mix(uCol1, uCol2, mod(fi, 2.0)), cos(vec3(0.0, 1.0, -1.0) * 2.0944 + 3.14159 * (5.0 + fi / 5.0)) * 0.5 + 0.5, uSpec);',
        '      col += (fi / 40.0) * (0.055 + uBass * 0.04) / max(0.02, length(p - pos * 0.9)) * oc;',
        '    }',
        '    col = pow(max(col, 0.0), vec3(1.35));',
        '  } else if (uMode < 26.5) {',
        '    float st = uTime * 1.2;',
        '    vec2 p = uv * 1.3;',
        '    p *= k_rot(st / 9.0);',
        '    float dist = length(p);',
        '    p = k_kale(p - vec2(0.18 * dist), 6.0);',
        '    float vol = max(0.16, 0.24 + uBass * 0.75 + uMid * 0.25);',
        '    float oSize = vol * 0.045;',
        '    for (float i = 0.0; i < 15.0; i += 1.0) {',
        '      float t = i / 3.14159 / 15.0 * 8.0;',
        '      float x = t * 0.55 * cos(dist * t - st / 1.5) - sin(dist + st) * 0.35;',
        '      vec3 oc = mix(mix(uCol1, uCol2, mod(i, 2.0)), cos(vec3(-2.0, 0.0, -1.0) * 2.0944 + 3.14159 * (i / 7.5)) * 0.5 + 0.5, uSpec);',
        '      col += pow(oc * (oSize / max(0.015, length(p - vec2(x, 0.0)))), vec3(1.35));',
        '    }',
        '  } else if (uMode < 27.5) {',
        '    float st = uTime * 1.5;',
        '    vec2 p = uv * 1.3;',
        '    p = mix(p, abs(p), 0.5 + 0.5 * sin(uTime * 0.4 + uBass * 0.5));',
        '    float dist = length(p);',
        '    float vol = max(0.16, 0.24 + uBass * 0.75 + uTreb * 0.25);',
        '    for (int i = 0; i < 16; i++) {',
        '      float fi = float(i);',
        '      p.y += 0.08 * fi * 0.25 * cos(p.y * 1.2 + st / 11.0) + 0.06 * sin(p.x * 1.1 - st / 12.0);',
        '      p.x += 0.08 * fi * 0.25 * sin(p.x * 1.2 - st / 11.0) - 0.06 * sin(p.y * 1.1 + st / 12.0);',
        '      float t = 0.04 * dist * fi * 3.14159 / 16.0 * 6.0;',
        '      vec2 pos = 0.45 * vec2(-cos(t), sin(t / max(0.4, dist)));',
        '      float dn = sin(3.14159 * sin(p.x * 1.4) * cos(p.y * 1.3));',
        '      pos /= sign(dn) * max(0.32, abs(dn));',
        '      vec3 oc = mix(mix(uCol1, uCol2, mod(fi, 2.0)), cos(vec3(0.0, 1.0, -1.0) * 2.0944 + 3.14159 * (st / 5.0 + fi / 5.0)) * 0.5 + 0.5, uSpec);',
        '      col += (fi * 0.08 * vol * 0.032) / max(0.02, length(p - pos * 0.9)) * oc;',
        '    }',
        '    col = pow(max(col, 0.0), vec3(1.35));',
        '  } else if (uMode < 28.5) {',
        '    float st = uTime * 1.15;',
        '    vec2 p = uv * 1.25;',
        '    p = mix(p, abs(p), 0.5 + 0.5 * cos(uTime * 0.3 + uMid * 0.4));',
        '    float dist = max(0.08, length(p));',
        '    float thing = 0.04 * sin(2.5 * dot(p, p) / dist - st / 4.0);',
        '    p *= k_rot(1.4 * (dist - st));',
        '    float grid = cos(p.x * 3.2 - st / 4.0) + sin(p.y * 3.2 + st / 10.0);',
        '    p /= sign(thing * grid) * max(0.18, abs(thing * grid) * 8.0);',
        '    p *= dist;',
        '    p.x += p.y;',
        '    float vol = max(0.18, 0.25 + uBass * 0.75 + uTreb * 0.25);',
        '    for (int i = 0; i < 5; i++) {',
        '      float fi = float(i);',
        '      p *= k_rot(dist * fi);',
        '      float t = fi * 3.14159 / 5.0;',
        '      vec2 pos = 0.35 * vec2(tan(t), cos(t));',
        '      vec3 oc = mix(mix(uCol1, uCol2, mod(fi, 2.0)), cos(vec3(0.0, 1.0, -1.0) * 2.0944 + 3.14159 * (st / 20.0 + fi / 5.0)) * 0.5 + 0.5, uSpec);',
        '      col += (vol * 0.085) / max(0.025, length(p + pos)) * oc;',
        '    }',
        '    col = pow(max(col, 0.0), vec3(1.35));',
        '  } else if (uMode < 29.5) {',
        '    float st = uTime * 1.65;',
        '    vec2 p = uv * 1.35;',
        '    p *= cos(0.0005 * dot(p, p) - st / 20.0);',
        '    p *= k_rot(st / 120.0);',
        '    float vol = max(0.16, 0.24 + uBass * 0.75 + uMid * 0.25);',
        '    float bSize = pow(vol, 1.16) * 0.045;',
        '    for (int i = 0; i < 16; i++) {',
        '      float fi = float(i);',
        '      p.y -= (fi / 16.0) * 0.12 * sin(p.y) - 0.07 * cos(p.y * 1.2 + st / 8.0);',
        '      p.x += (fi / 12.0) * 0.10 * sin(p.x * 1.2 + st / 14.0) * 0.25 * cos(p.y * 0.9 + st / 6.0);',
        '      float t = 5.1 * fi * 3.14159 / 16.0 * 3.0 + st / 100.0;',
        '      vec2 pos = 0.42 * vec2(-tan(t + st / 1000.0), sin(t * 0.7));',
        '      float dn = sin(3.14159 * sin(p.x * 0.9 + st / 10.0));',
        '      pos /= sign(dn) * max(0.32, abs(dn));',
        '      vec3 oc = mix(mix(uCol1, uCol2, mod(fi, 2.0)), cos(st / 10.0 + vec3(0.0, 1.0, -1.0) * 2.0944 + 3.14159 * (5.0 + fi / 5.0)) * 0.5 + 0.5, uSpec);',
        '      col += (fi / 40.0) * bSize / max(0.02, length(p - pos * 0.9)) * oc;',
        '    }',
        '    col = pow(max(col, 0.0), vec3(1.35));',
        '  } else if (uMode < 30.5) {',
        '    float st = uTime * 1.25;',
        '    vec2 p = uv * 1.3;',
        '    p *= k_rot(st / 10.0);',
        '    p = mix(p, abs(p), 0.5 + 0.5 * sin(uTime * 0.35 + uBass * 0.5));',
        '    p = mix(p, p * sin(0.001 * dot(p, p) + st / 5.0), 0.35);',
        '    float vol = max(0.16, 0.24 + uBass * 0.75 + uTreb * 0.25);',
        '    float bSize = pow(vol, 0.75) * 0.042;',
        '    for (int i = 0; i < 16; i++) {',
        '      float fi = float(i);',
        '      p.y -= (fi / 18.0) * p.x * 0.14 - 0.07 * cos(p.y * 1.1 + st / 2.0);',
        '      p.x += (fi / 14.0) * sin(p.x * 1.1 + st / 5.0) * 0.42 * cos(p.y * 0.9 + st / 1.5);',
        '      float t = 1.1 * fi * 3.14159 / 16.0 * 3.0 + st / 90.0;',
        '      vec2 pos = 0.42 * vec2(-tan(t - st / 10.0), sin(t * 0.8));',
        '      float dn = sin(3.14159 * sin(p.x * 1.1));',
        '      pos /= sign(dn) * max(0.32, abs(dn));',
        '      vec3 oc = mix(mix(uCol1, uCol2, mod(fi, 2.0)), cos(vec3(0.0, 1.0, -1.0) * 2.0944 + 3.14159 * (0.4 + fi / 5.0)) * 0.5 + 0.5, uSpec);',
        '      col += (fi / 40.0) * bSize / max(0.02, length(p - pos * 0.9)) * oc;',
        '    }',
        '    col = pow(max(col, 0.0), vec3(1.35));',
        '  } else if (uMode < 31.5) {',
        '    float st = uTime * 1.2;',
        '    vec2 p = abs(uv * 1.2);',
        '    p /= max(0.14, dot(p, p));',
        '    float vol = max(0.16, 0.24 + uBass * 0.75 + uMid * 0.25);',
        '    float oSize = vol * 0.04;',
        '    for (float i = 0.0; i < 16.0; i += 1.0) {',
        '      p.x += 0.10 * sin(p.y * 2.0 + st * 0.7) + 0.05 * cos(p.y * 1.2 - st / 2.0);',
        '      p.y += 0.10 * cos(p.x * 2.0 - st * 0.7) - 0.05 * sin(p.x * 1.2 - st / 2.0);',
        '      float t = i * 3.14159 / 16.0 * 2.0;',
        '      vec2 pos = 0.42 * vec2(tan(t - st / 50.0), cos(t + st / 50.0));',
        '      vec3 oc = mix(mix(uCol1, uCol2, mod(i, 2.0)), 1.0 - (cos(vec3(-2.0, 0.0, -1.0) * 2.0944 + 3.14159 * (i / 8.0)) * 0.5 + 0.5), uSpec);',
        '      col += pow(oc * (oSize / max(0.015, length(p + pos))), vec3(1.35));',
        '    }',
        '  } else if (uMode < 32.5) {',
        '    float st = uTime * 1.15;',
        '    vec2 p = uv * 1.25;',
        '    float dist = length(p);',
        '    p *= k_rot(st / 14.0);',
        '    p = k_kale(p - vec2(dist * 0.45), 6.0);',
        '    float vol = max(0.16, 0.24 + uBass * 0.75 + uTreb * 0.25);',
        '    float oSize = vol * 0.042;',
        '    for (float i = 0.0; i < 15.0; i += 1.0) {',
        '      float t = i / 3.14159 / 15.0 * 15.0 - cos(0.01 * dist * p.x * 0.5 - st / 10.2) * sin(dist - p.x / 14.0 - st / 8.0);',
        '      float x = t * 0.35 + 0.42 * cos(dist * t + st / 3.0) * sin(dist + st / 2.5);',
        '      vec2 pos = vec2(x + sin(x + st / 2.0 + dist) * 0.25, 0.0);',
        '      vec3 oc = mix(mix(uCol1, uCol2, mod(i, 2.0)), cos(vec3(-2.0, 0.0, -1.0) * 2.0944 + 3.14159 * (i / 7.5)) * 0.5 + 0.5, uSpec);',
        '      col += pow(oc * (oSize / max(0.015, length(p - pos))), vec3(1.35));',
        '    }',
        '  } else if (uMode < 33.5) {',
        '    float st = uTime * 0.45;',
        '    vec2 p = uv * 1.3;',
        '    float dist = length(p);',
        '    p *= k_rot(-0.8 * st);',
        '    p = k_kale(p, 6.0);',
        '    p *= k_rot(st);',
        '    p += sin(1.4 * dot(p + 0.5 * sin(p - st), p)) * 0.25;',
        '    float dn = dot(tan(clamp(p, -1.1, 1.1)), cos(p));',
        '    p /= sign(dn) * max(0.35, abs(dn));',
        '    float vol = max(0.16, 0.24 + uBass * 0.75 + uMid * 0.25);',
        '    for (float i = 0.0; i < 16.0; i += 1.0) {',
        '      float t = i * 3.14159 / 16.0 * 2.0;',
        '      vec2 pos = 0.42 * vec2(tan(cos(t - st / 10.0) - st / 10.0), cos(sin(t + st / 10.0) + st / 20.0));',
        '      vec3 oc = mix(mix(uCol1, uCol2, mod(i, 2.0)), cos(vec3(-2.0, 0.0, -1.0) * 2.0944 + 3.14159 * (i / 8.0)) * 0.5 + 0.5, uSpec);',
        '      float sz = max(0.012, (p.x * 0.02 * dist + 0.036) * pow(vol, 0.7));',
        '      col += pow(oc * (sz / max(0.015, length(p + pos))), vec3(1.35));',
        '    }',
        '  } else if (uMode < 34.5) {',
        '    float st = uTime * 1.8;',
        '    vec2 p = mix(uv * 1.25, abs(uv * 1.25), 0.5 + 0.5 * sin(uTime * 0.3 + uBass * 0.5));',
        '    float dist = max(0.08, length(p));',
        '    float thing = 0.04 * sin(2.5 * dot(p, p) / dist - st / 2.0);',
        '    p *= k_rot(1.2 * (dist - st / 13.0));',
        '    float grid = cos(p.x * 3.0 - st / 8.0) + sin(p.y * 3.0 + st / 6.0);',
        '    p /= sign(thing * grid) * max(0.2, abs(thing * grid) * 7.5);',
        '    p *= dist;',
        '    p.x = p.y;',
        '    float vol = max(0.18, 0.25 + uBass * 0.75 + uTreb * 0.25);',
        '    for (int i = 0; i < 14; i++) {',
        '      float fi = float(i);',
        '      p *= k_rot(dist * fi * 0.4);',
        '      float t = fi * 3.14159 / 14.0;',
        '      vec2 pos = 0.35 * vec2(tan(t), cos(t));',
        '      vec3 oc = mix(mix(uCol1, uCol2, mod(fi, 2.0)), cos(vec3(0.0, 1.0, -1.0) * 2.0944 + 3.14159 * (st / 20.0 + fi / 5.0)) * 0.5 + 0.5, uSpec);',
        '      col += (vol * 0.042) / max(0.025, length(p + pos)) * oc;',
        '    }',
        '    col = pow(max(col, 0.0), vec3(1.35));',
        '  } else if (uMode < 35.5) {',
        '    float st = uTime * 0.95;',
        '    vec2 p = uv * 1.35;',
        '    p = mix(p, abs(p), 0.5 + 0.5 * cos(uTime * 0.25 + uMid * 0.4));',
        '    p *= k_rot(-st / 3.0 + length(0.6 * cos(p - st / 4.0)));',
        '    p = 0.65 * (log(max(vec2(0.05), abs(p))) + 1.5 * cos(p));',
        '    float dist = max(0.08, length(p));',
        '    float thing = 0.04 * sin(2.2 * dot(p, p) / dist - st * 2.0);',
        '    p *= k_rot(1.1 * (dist + st * 0.5));',
        '    float grid = cos(p.x * 2.6 - st / 5.0) - sin(p.y * 2.6 - st / 10.0);',
        '    p /= sign(thing * grid) * max(0.22, abs(thing * grid) * 7.0);',
        '    p *= 0.25 * dist;',
        '    float vol = max(0.18, 0.25 + uBass * 0.75 + uMid * 0.25);',
        '    for (int i = 0; i < 14; i++) {',
        '      float fi = float(i);',
        '      p *= k_rot(dist * fi * 0.35);',
        '      float t = fi * 3.14159 / 14.0 - st / 140.0;',
        '      vec2 pos = 0.35 * vec2(tan(t), cos(t));',
        '      vec3 oc = mix(mix(uCol1, uCol2, mod(fi, 2.0)), cos(vec3(0.0, 1.0, -1.0) * 2.0944 + 3.14159 * (st / 500.0 + p.y / 8.0 + fi / 5.0)) * 0.5 + 0.5, uSpec);',
        '      col += (vol * 0.045) / max(0.025, length(p + pos)) * oc;',
        '    }',
        '    col = pow(max(col, 0.0), vec3(1.35));',
        '  } else if (uMode < 36.5) {',
        '    float st = uTime * 0.75;',
        '    vec2 p = uv * 1.4;',
        '    p *= k_rot(-st / 5.0);',
        '    float dist = max(0.08, length(p));',
        '    float thing = dist * 0.04 * sin(2.4 * dot(p, p) / dist - st * 2.5);',
        '    float grid = cos(p.x * 3.2 - st) + sin(p.y * 3.2 + st * 2.0);',
        '    p /= sign(thing * grid) * max(0.2, abs(thing * grid) * 7.0);',
        '    p *= dist;',
        '    float ii = p.x * 1.8;',
        '    vec2 pos = vec2(sin(ii), cos(ii));',
        '    vec3 oc = mix(mix(uCol1, uCol2, 0.5 + 0.5 * sin(ii)), cos(vec3(0.0, 1.0, -1.0) * 2.0944 + 3.14159 * (ii / 3.0)) * 0.5 + 0.5, uSpec);',
        '    float vol = max(0.22, 0.3 + uBass * 0.8 + uTreb * 0.3);',
        '    col = vol * (0.18 / max(0.03, length(p + pos))) * oc;',
        '    col = pow(max(col, 0.0), vec3(1.3));',
        '  } else if (uMode < 37.5) {',
        '    float st = uTime * 0.85;',
        '    vec2 p = uv * 1.35;',
        '    float dist = max(0.08, length(p));',
        '    for (int i = 0; i < 5; i++) {',
        '      float fi = float(i);',
        '      p *= k_rot(0.4 * sin(3.14159 * (1.0 + fi)) + st * 0.35 * dist);',
        '      float t = fi * 3.14159 / 5.0;',
        '      float a1 = cos(fi * dist - p.x * 0.8);',
        '      float b1 = 0.32 * sin(t) * cos(st * 0.9 + p.x + sin(p.y * 1.2));',
        '      float c1 = sin(p.y * 1.4);',
        '      vec2 pos = vec2(0.25 - a1 * p.x / dist * 1.4 + b1, 0.38 * cos(dist + p.x + t - st * 1.8));',
        '      vec3 oc = mix(mix(uCol1, uCol2, mod(fi, 2.0)), cos(c1 + vec3(-2.0, 0.0, -1.0) * 2.0944 + 3.14159 * (st * 0.4)) * 0.5 + 0.5, uSpec);',
        '      col += (0.12 + uBass * 0.1) / max(0.03, length(p - pos * 0.9)) * oc;',
        '    }',
        '    col = clamp(1.0 - pow(abs(log(max(vec3(0.02), abs(col)))), vec3(1.35)), 0.0, 1.0) * (0.75 + uBass * 0.45);',
        '  } else if (uMode < 38.5) {',
        '    float st = uTime * 0.75;',
        '    vec2 p = uv * 1.6;',
        '    float thicc = (0.55 + uBass * 0.45) * length(abs(p)) * length(sin(p + st));',
        '    float n1 = k_fbm(p * 1.4 + st * 0.45);',
        '    vec2 ap = abs(p);',
        '    float n2 = k_fbm(ap * 1.7 - st * 0.35);',
        '    float d1 = abs(sin(st + p.x * 1.8) * thicc * (cos(p.x + st) + abs(n1)));',
        '    float d2 = abs(sin(st - ap.y * 1.8) * thicc * (sin(ap.y - st) * abs(n2)));',
        '    float d3 = abs(cos(st + ap.x * ap.y) * thicc / max(0.25, ap.x + abs(n1)));',
        '    vec3 c1 = pal(st * 0.08), c2 = pal(st * 0.08 + 0.33), c3 = pal(st * 0.08 + 0.66);',
        '    vec3 raw = d1 * 0.8 * abs(sin(c1 - st / 20.0)) + d2 * 0.8 * abs(cos(c2 - st / 20.0)) + d3 * 0.5 * c3;',
        '    col = clamp(0.5 - sin(log(max(vec3(0.02), raw))), 0.0, 1.0) * (0.75 + uMid * 0.35);',
        '  } else if (uMode < 39.5) {',
        '    float st = uTime * 0.85;',
        '    vec2 p = uv * 1.25;',
        '    p = normalize(abs(p) + sin(abs(p) - st) * 0.45) * length(p);',
        '    p *= k_rot(0.5);',
        '    float vol = max(0.16, 0.24 + uBass * 0.75 + uMid * 0.25);',
        '    float bSize = pow(vol, 0.75) * 0.036;',
        '    for (int i = 0; i < 15; i++) {',
        '      float fi = float(i);',
        '      p.y += 0.08 * sin(p.y * 1.5 + st / 5.0) * sin(p.x - st / 3.0);',
        '      p.x -= 0.08 * sin(p.x * 1.5 - st / 5.0) * sin(p.x / 1.1 + st);',
        '      float t = fi * 3.14159 / 15.0 * 6.0 + st / 5000.0;',
        '      vec2 pos = 0.38 * vec2(-2.0 * tan(t * 0.6), 2.0 * sin(t * 0.6));',
        '      vec3 oc = mix(mix(uCol1, uCol2, mod(fi, 2.0)), cos(vec3(0.0, 1.0, -1.0) * 2.0944 + 3.14159 * (st / 20.0 + fi / 5.0)) * 0.5 + 0.5, uSpec);',
        '      col += oc * (bSize / max(0.018, length(p - pos * 0.9)));',
        '    }',
        '    col = pow(max(col, 0.0), vec3(1.3));',
        '  } else if (uMode < 40.5) {',
        '    float st = uTime * 0.65;',
        '    vec2 p = uv * 1.25;',
        '    float dist = length(p);',
        '    p *= k_rot(-st / 5.0);',
        '    p = k_kale(p, 5.0);',
        '    p *= k_rot(st);',
        '    p += sin(1.2 * dot(p + 0.5 * sin(p - st), p)) * 0.24;',
        '    float dn = dot(tan(clamp(p, -1.1, 1.1)), cos(p));',
        '    p /= sign(dn) * max(0.35, abs(dn));',
        '    float vol = max(0.16, 0.24 + uBass * 0.75 + uTreb * 0.25);',
        '    for (float i = 0.0; i < 16.0; i += 1.0) {',
        '      float t = i * 3.14159 / 16.0 * 2.0;',
        '      vec2 pos = 0.42 * vec2(tan(t - st * 1.1), cos(t + st * 1.1));',
        '      vec3 oc = mix(mix(uCol1, uCol2, mod(i, 2.0)), cos(vec3(-2.0, 0.0, -1.0) * 2.0944 + 3.14159 * (i / 8.0)) * 0.5 + 0.5, uSpec);',
        '      float sz = max(0.012, p.y * 0.01 * dist + 0.036 * pow(vol, 0.7));',
        '      col += pow(oc * (sz / max(0.016, length(p + pos))), vec3(1.35));',
        '    }',
        '  } else if (uMode < 41.5) {',
        '    float st = uTime * 0.65;',
        '    vec2 p = uv * 1.3;',
        '    mat2 rot = k_rot(st * 0.5);',
        '    float vol = max(0.16, 0.25 + uBass * 0.75 + uMid * 0.25);',
        '    vec2 target = vec2(sin(uv.x * 2.0), cos(uv.y * 2.0)) * 0.45;',
        '    for (float i = 0.0; i < 14.0; i += 1.0) {',
        '      p *= rot;',
        '      p = abs(p) * 1.38 - 0.85;',
        '      vec3 oc = pal(i / 14.0 + st * 0.08);',
        '      col += pow(oc * (vol * 0.045 / max(0.02, length(p + target))), vec3(1.3));',
        '    }',
        '  } else if (uMode < 42.5) {',
        '    float st = uTime * 0.45;',
        '    vec2 p = uv * 1.2;',
        '    p /= max(0.14, dot(p, p));',
        '    p *= k_rot(st);',
        '    float vol = max(0.16, 0.24 + uBass * 0.75 + uTreb * 0.25);',
        '    float oSize = pow(vol, 0.6) * 0.045;',
        '    for (float i = 0.0; i < 10.0; i += 1.0) {',
        '      p.x += 0.14 * cos(1.8 * p.y);',
        '      p.y += 0.14 * cos(1.8 * p.x + st * 4.5);',
        '      float t = i * 3.14159 / 10.0 * 2.0;',
        '      vec2 pos = 0.42 * vec2(tan(t - st / 2.4), cos(t - st / 1.7));',
        '      vec3 oc = pal(i / 10.0 + st * 0.1);',
        '      col += pow(oc * (oSize / max(0.018, length(p + pos))), vec3(1.3));',
        '    }',
        '    col = clamp(1.0 - pow(abs(1.0 - log(max(vec3(0.02), abs(col)))), vec3(1.35)), 0.0, 1.0) * (0.75 + uBass * 0.45);',
        '  } else if (uMode < 43.5) {',
        '    float st = uTime * 0.85, mr = 0.0;',
        '    vec2 q = uv * 1.2 * k_rot(st / 15.0);',
        '    for (float a = 0.0; a < 20.0; a += 1.0) {',
        '      q = abs(q) * k_rot(a / 50.0);',
        '      vec3 p = mr * vec3(q, 0.45);',
        '      float ang = cos(st * 0.02 - 0.01 * mr / max(0.08, abs(q.y))) * 1.2 - st * 0.15;',
        '      p.xy *= k_rot(ang);',
        '      p.z += st * 0.475;',
        '      p = abs(fract(p) - 0.5);',
        '      mr += (p.x + p.y + p.z - 0.38) * 0.42;',
        '    }',
        '    col = mix(0.17 - vec3(mr * mr * length(q) * 0.02), 1.1 * cos(mr - (vec3(0.1, 0.7, 1.1) - length(q))) * 0.5 + 0.5, exp(-mr * 0.04)) * (0.7 + uBass * 0.45);',
        '    if (uSpec < 0.5) col = mix(uCol1, uCol2, dot(col, vec3(0.33))) * (0.8 + uBass * 0.4);',
        '  } else if (uMode < 44.5) {',
        '    float st = uTime * 0.85;',
        '    vec2 p = uv * 1.25 * k_rot(st / 20.0);',
        '    for (float i = 0.0; i < 5.0; i += 1.0) {',
        '      p *= k_rot(1.1 / (i + 1.0));',
        '      float t = i * 3.14159 / 4.0 * 1.5;',
        '      vec2 pos = vec2(0.2 - cos(2.0 * p.x - st * 0.5) * p.x * 0.8 + 0.4 * cos(t + st / 10.0) * cos(st * 2.0 - p.x * sin(p.y / 4.0 - st / 1.6)), 0.42 * cos(st / 30.0 - 2.5 * p.x + t + 1.0));',
        '      vec3 oc = mix(mix(uCol1, uCol2, mod(i, 2.0)), cos(sin(p.y / 7.0 - st / 40.0) + vec3(-2.0, 0.0, -1.0) * 2.0944 + 3.14159) * 0.5 + 0.5, uSpec);',
        '      col += (0.11 + uBass * 0.08) / max(0.03, length(p - pos * 0.9)) * oc;',
        '    }',
        '    col = clamp(1.0 - pow(abs(log(max(vec3(0.02), abs(col)))), vec3(1.35)), 0.0, 1.0) * (0.75 + uMid * 0.4);',
        '  } else if (uMode < 45.5) {',
        '    float st = uTime * 1.35;',
        '    vec2 p = uv * 1.1 * k_rot(st / 21.0);',
        '    float vol = max(0.16, 0.24 + uBass * 0.75 + uMid * 0.25);',
        '    for (float i = 0.0; i < 14.0; i += 1.0) {',
        '      p *= 1.08;',
        '      float a1 = 0.45 * cos(p.x + st / 14.0), b1 = 0.45 * sin(p.y - st / 5.0);',
        '      float c1 = 0.35 * sin(2.0 * p.x - st / 2.5), d1 = 0.35 * cos(2.0 * p.y - st / 5.5);',
        '      float x = a1 * b1 - c1 + d1;',
        '      vec3 oc = pal(i / 14.0 + st * 0.06);',
        '      col += pow(oc * (vol * 0.045 / max(0.02, length(p + vec2(x, x)))), vec3(1.3));',
        '    }',
        '  } else if (uMode < 46.5) {',
        '    float st = uTime * 0.35;',
        '    vec2 p = uv * 1.25;',
        '    p /= max(0.14, dot(p, p));',
        '    p = mix(p, p * p, 0.5 + 0.5 * sin(uTime * 0.3 + uBass * 0.4));',
        '    float dist = max(0.1, length(p));',
        '    float vol = max(0.16, 0.24 + uBass * 0.75 + uTreb * 0.25);',
        '    for (int i = 0; i < 16; i++) {',
        '      float fi = float(i);',
        '      p *= k_rot(0.45 + st / 5.0);',
        '      float t = fi * 3.14159 / 16.0 * 2.0;',
        '      vec2 pos = vec2(0.35 * cos(p.x - st * 4.0) * p.x + 0.35 * tan(t) * cos(p.x + sin(p.y * 0.5)), 0.4 * cos(0.2 / dist * p.x + t + 2.0 * st));',
        '      vec3 oc = mix(mix(uCol1, uCol2, mod(fi, 2.0)), cos(vec3(-2.0, 0.0, -1.0) * 2.0944 + 3.14159 * (st / 15.0)) * 0.5 + 0.5, uSpec);',
        '      col += (vol * 0.036) / max(0.025, length(p - pos * 0.9)) * oc;',
        '    }',
        '    col = clamp(1.0 - pow(abs(log(max(vec3(0.02), abs(col)))), vec3(1.35)), 0.0, 1.0) * (0.75 + uBass * 0.45);',
        '  } else if (uMode < 47.5) {',
        '    float st = uTime * 1.1;',
        '    vec2 p = uv * 1.25;',
        '    float dist = max(0.08, length(p));',
        '    p *= k_rot(st / 12.0);',
        '    p = k_kale(p, 6.0);',
        '    p *= k_rot(-st / 15.0);',
        '    p *= sin(1.4 * dot(p + 0.4 * cos(p), 0.15 / dist * p + 0.4 * cos(p)) - st / 10.0);',
        '    float vol = max(0.16, 0.24 + uBass * 0.75 + uMid * 0.25);',
        '    float sz = (1.0 / max(0.25, length(p))) * pow(vol, 0.83) * 0.028;',
        '    for (float i = 0.0; i < 16.0; i += 1.0) {',
        '      float t = i * 3.14159 / 16.0 * 2.0;',
        '      vec2 pos = 0.42 * vec2(sin(t + st / 10.0), cos(t - st / 10.0));',
        '      vec3 oc = mix(mix(uCol1, uCol2, mod(i, 2.0)), cos(vec3(-2.0, 0.0, -1.0) * 2.0944 + 3.14159 * (i / 8.0)) * 0.5 + 0.5, uSpec);',
        '      col += pow(oc * (sz / max(0.015, length(p + pos))), vec3(1.35));',
        '    }',
        '  } else if (uMode < 48.5) {',
        '    float st = uTime * 1.1;',
        '    vec2 p = uv * 1.3 * k_rot(1.5708 + st / 10.0);',
        '    float dist = length(p);',
        '    float vol = max(0.16, 0.24 + uBass * 0.75 + uMid * 0.25);',
        '    float bSize = pow(vol, 0.7) * 0.045;',
        '    for (int i = 0; i < 16; i++) {',
        '      float fi = float(i);',
        '      p.y += 0.08 * fi * 0.2 * cos(p.y * 1.2 - st) + 0.06 * sin(p.x * 1.1 - st);',
        '      p.x += 0.08 * fi * 0.2 * cos(p.y * 1.2 - st) + 0.06 * sin(p.x * 1.1 + st) - 0.05 * sin(p.y);',
        '      float t = 0.08 * dist * fi * 3.14159 / 16.0 * 6.0;',
        '      vec2 pos = 0.4 * vec2(-cos(t), sin(t));',
        '      float dn = sin(3.14159 * sin(p.y * 0.8) * cos(p.y * 0.8));',
        '      pos /= sign(dn) * max(0.32, abs(dn));',
        '      vec3 oc = mix(mix(uCol1, uCol2, mod(fi, 2.0)), cos(vec3(0.0, 1.0, -1.0) * 2.0944 + 3.14159 * (st / 2.0 + fi / 5.0)) * 0.5 + 0.5, uSpec);',
        '      col += bSize / max(0.02, length(p - pos * 0.9)) * oc;',
        '    }',
        '    col = clamp(pow(max(vec3(0.01), log(max(vec3(1.02), col + 1.0))), vec3(1.35)), 0.0, 1.0);',
        '  } else if (uMode < 49.5) {',
        '    float st = uTime * 0.35;',
        '    vec2 p = uv * 1.2 * k_rot(-st * 1.5);',
        '    p *= 1.1 + cos(2.4 * dot(p, p) + st * 2.0) * 0.45;',
        '    p = abs(p);',
        '    float vol = max(0.16, 0.24 + uBass * 0.75 + uTreb * 0.25);',
        '    for (float i = 5.0; i < 15.0; i += 1.0) {',
        '      p *= 1.06;',
        '      float x = 0.4 * cos(p.x + st * 4.0) * 0.4 * sin(p.y + st * 2.0) - 0.3 * sin(p.x * 2.0 + st * 3.0) + 0.3 * cos(p.y * 2.0 - st * 3.0);',
        '      vec3 oc = pal(i / 10.0 + st * 0.2 + length(p) * 0.2);',
        '      col += pow(oc * (vol * 0.045 / max(0.02, length(p + vec2(x, x)))), vec3(1.3));',
        '    }',
        '  } else if (uMode < 50.5) {',
        '    float st = uTime * 0.4;',
        '    vec2 p = uv * 1.2 * k_rot(st * 2.5);',
        '    p /= max(0.14, dot(p, p));',
        '    p *= k_rot(st * 0.5);',
        '    p *= 1.0 + 0.4 * sin(1.4 * cos(p.x + st * 2.0) * p.y + st * 2.0);',
        '    p -= 0.35 * tan(clamp(p.x - st * 1.2, -1.1, 1.1));',
        '    float vol = max(0.16, 0.24 + uBass * 0.75 + uMid * 0.25);',
        '    for (float i = 0.0; i < 5.0; i += 1.0) {',
        '      p *= k_rot(1.1);',
        '      float t = i * 3.14159 / 5.0 * 3.0;',
        '      vec2 pos = 0.4 * vec2(tan(-t * 3.14159), sin(t + st * 2.0));',
        '      float dn = cos(1.4 * cos(st * 2.0 - p.x)) * sin(st * 2.5 - p.y);',
        '      pos /= sign(dn) * max(0.32, abs(dn));',
        '      vec3 oc = mix(mix(uCol1, uCol2, mod(i, 2.0)), cos(vec3(0.0, 1.0, -1.0) * 2.0944 + 3.14159 * (0.9 * i / 5.0)) * 0.5 + 0.5, uSpec);',
        '      col += (0.08 + pow(vol, 0.4) * 0.04) / max(0.025, length(p - pos * 0.9)) * oc;',
        '    }',
        '    col = clamp(1.0 - pow(abs(1.0 - log(max(vec3(0.02), abs(col)))), vec3(1.35)), 0.0, 1.0) * (0.75 + uBass * 0.45);',
        '  } else if (uMode < 51.5) {',
        '    float st = uTime * 1.1;',
        '    vec2 p = uv * 1.25 * k_rot(st / 62.0);',
        '    float dist = length(sin(cos(p + st / 33.0) + st / 2.5));',
        '    float vol = max(0.16, 0.24 + uBass * 0.75 + uTreb * 0.25);',
        '    for (float i = 0.0; i < 16.0; i += 1.0) {',
        '      p.x *= clamp(abs(dist + 0.02 * dist * i * p.x * 0.5), 0.45, 1.6);',
        '      float t = (i + 1.0) * 3.14159 / 16.0 * 2.0;',
        '      vec2 pos = 0.42 * vec2(tan(t - st / 4.0), sin(t));',
        '      vec3 oc = mix(mix(uCol1, uCol2, mod(i, 2.0)), cos(vec3(-2.0, 0.0, -1.0) * 2.0944 + 3.14159 * ((i + 100.0) / 8.0)) * 0.5 + 0.5, uSpec);',
        '      col += pow(oc * (vol * 0.042 / max(0.016, length(p + pos))), vec3(1.35));',
        '    }',
        '  } else if (uMode < 52.5) {',
        '    float st = uTime * 1.2;',
        '    vec2 p = uv * 1.25 * k_rot(st / 5.0);',
        '    p = mix(p, abs(p), 0.5 + 0.5 * sin(uTime * 0.35 + uMid * 0.4));',
        '    p /= max(0.14, dot(p, p));',
        '    float vol = max(0.16, 0.24 + uBass * 0.75 + uMid * 0.25);',
        '    for (float i = 0.0; i < 16.0; i += 1.0) {',
        '      p.x += 0.10 * sin(p.y * 2.0 + st * 0.7) - 0.05 * cos(p.y * 1.2 - st / 2.0);',
        '      p.y += 0.10 * cos(p.x * 2.0 - st * 0.7) * sin(p.x * 1.2 - st / 2.0);',
        '      float t = i * 3.14159 / 16.0 * 2.0;',
        '      vec2 pos = 0.42 * vec2(tan(t - st / 5.0), cos(t + st / 5.0));',
        '      vec3 oc = mix(mix(uCol1, uCol2, mod(i, 2.0)), cos(vec3(-2.0, 0.0, -1.0) * 2.0944 + 3.14159 * (i / 8.0)) * 0.5 + 0.5, uSpec);',
        '      col += pow(oc * (vol * 0.04 / max(0.016, length(p + pos))), vec3(1.35));',
        '    }',
        '  } else if (uMode < 53.5) {',
        '    float st = uTime * 0.85;',
        '    vec2 p = uv * 1.3 * k_rot(st / 8.0);',
        '    float vol = max(0.16, 0.24 + uBass * 0.75 + uTreb * 0.25);',
        '    float bSize = pow(vol, 0.86) * 0.032;',
        '    for (float i = 30.0; i < 45.0; i += 1.0) {',
        '      p.y -= (i / 24.0) * 0.12 * cos(p.y * 1.2 + st) + 0.06 * sin(p.x * 1.1 - st);',
        '      p.x -= (i / 30.0) * 0.12 * sin(p.x * 1.2 + st) - 0.06 * cos(p.y * 1.1 + st);',
        '      float t = 1.1 * i * 3.14159 / 45.0 * 6.0;',
        '      vec2 pos = 0.42 * vec2(tan(t + st * 0.5), sin(t + st));',
        '      float dn = cos(3.14159 * sin(p.x + st) * sin(p.y - st));',
        '      pos /= sign(dn) * max(0.32, abs(dn));',
        '      vec3 oc = mix(mix(uCol1, uCol2, mod(i, 2.0)), cos(vec3(0.0, 1.0, -1.0) * 2.0944 + 3.14159 * (5.0 - i / 3.14159)) * 0.5 + 0.5, uSpec);',
        '      col += bSize / max(0.018, length(p - pos * 0.9)) * oc;',
        '    }',
        '    col = pow(max(col, 0.0), vec3(1.3));',
        '  } else {',
        '    float st = uTime * 0.75;',
        '    vec2 p = uv * 1.25 * k_rot(st / 1.28);',
        '    p *= 1.0 + 0.4 * sin(1.4 * cos(p.x + st * 2.0) * p.y + st);',
        '    float vol = max(0.16, 0.24 + uBass * 0.75 + uMid * 0.25);',
        '    for (float i = 0.0; i < 10.0; i += 1.0) {',
        '      p *= k_rot(1.05);',
        '      float t = i * 3.14159 / 10.0 * 3.0;',
        '      vec2 pos = 0.4 * vec2(tan(st / 31.3 - t * 3.14159), tan(t + st / 33.8));',
        '      float dn = cos(1.4 * cos(st * 2.0 - p.x)) * sin(st * 2.0 - p.y);',
        '      pos /= sign(dn) * max(0.32, abs(dn));',
        '      vec3 oc = mix(mix(uCol1, uCol2, mod(i, 2.0)), cos(vec3(0.0, 1.0, -1.0) * 2.0944 + 3.14159 * (0.9 * i / 5.0)) * 0.5 + 0.5, uSpec);',
        '      col += (0.06 + vol * 0.03) / max(0.025, length(p - pos * 0.9)) * oc;',
        '    }',
        '    col = clamp(1.0 - pow(abs(1.0 - log(max(vec3(0.02), abs(col)))), vec3(1.35)), 0.0, 1.0) * (0.75 + uBass * 0.45);',
        '  }',
        '  gl_FragColor = vec4(clamp(col, 0.0, 1.0), 1.0);',
        '}'
      ].join('\n');

      function initWebGL1() {
        if (gl && glProg) return true;
        if (glFailed) return false;
        try {
          gl = kaleidoCanvas.getContext('webgl', { alpha: false, antialias: false, preserveDrawingBuffer: false }) ||
               kaleidoCanvas.getContext('experimental-webgl', { alpha: false, antialias: false });
          if (!gl) { glFailed = true; return false; }

          function compile(type, src) {
            const sh = gl.createShader(type);
            gl.shaderSource(sh, src);
            gl.compileShader(sh);
            if (!gl.getShaderParameter(sh, gl.COMPILE_STATUS)) {
              gl.deleteShader(sh);
              return null;
            }
            return sh;
          }
          const vs = compile(gl.VERTEX_SHADER, VERT_SRC);
          const fs = compile(gl.FRAGMENT_SHADER, FRAG_SRC);
          if (!vs || !fs) { glFailed = true; return false; }

          glProg = gl.createProgram();
          gl.attachShader(glProg, vs);
          gl.attachShader(glProg, fs);
          gl.linkProgram(glProg);
          if (!gl.getProgramParameter(glProg, gl.LINK_STATUS)) {
            glFailed = true; return false;
          }
          gl.useProgram(glProg);

          glPosBuf = gl.createBuffer();
          gl.bindBuffer(gl.ARRAY_BUFFER, glPosBuf);
          gl.bufferData(gl.ARRAY_BUFFER, new Float32Array([-1,-1, 1,-1, -1,1, -1,1, 1,-1, 1,1]), gl.STATIC_DRAW);
          const aPos = gl.getAttribLocation(glProg, 'aPos');
          gl.enableVertexAttribArray(aPos);
          gl.vertexAttribPointer(aPos, 2, gl.FLOAT, false, 0, 0);

          ['uRes','uTime','uBass','uMid','uTreb','uCol1','uCol2','uMode','uSpec'].forEach(function(n) {
            uLoc[n] = gl.getUniformLocation(glProg, n);
          });
          return true;
        } catch (e) {
          glFailed = true;
          return false;
        }
      }

      function hexToVec3(hex) {
        const clean = String(hex || '').replace('#', '').trim();
        if (clean.length >= 6) {
          return [
            (parseInt(clean.slice(0, 2), 16) || 192) / 255,
            (parseInt(clean.slice(2, 4), 16) || 132) / 255,
            (parseInt(clean.slice(4, 6), 16) || 252) / 255
          ];
        }
        return [0.75, 0.52, 0.99];
      }

      function fillProceduralWave(nowMs) {
        const t = nowMs * 0.001;
        const beat = Math.pow(Math.max(0, 1 - ((t * 2.05) % 1) * 3.1), 2.2);
        const swell = 0.52 + 0.48 * Math.sin(t * 0.48);
        for (let i = 0; i < N_SAMPLES; i++) {
          const n = i / N_SAMPLES;
          const b = Math.sin(n * Math.PI * 6 + t * 11.0) * (36 * beat + 14 * swell);
          const m = Math.sin(n * Math.PI * 24 + t * 21.0) * (20 * swell + 12 * beat);
          const tr = Math.sin(n * Math.PI * 76 + t * 55.0) * (9 * beat + 5);
          waveM[i] = Math.max(0, Math.min(255, Math.round(128 + b + m + tr)));
        }
      }

      function computeAudioEnergy() {
        const reactMult = Math.max(1, parseFloat(kPrefs.reactivity) || 1);
        let bass = 0, mid = 0, treb = 0;
        const bins = 24;
        const step = Math.floor(N_SAMPLES / bins);
        for (let b = 0; b < bins; b++) {
          let sum = 0, maxD = 0;
          const base = b * step;
          for (let j = 0; j < step; j++) {
            const v = Math.abs(waveM[base + j] - 128) / 128;
            const d = j > 0 ? Math.abs(waveM[base + j] - waveM[base + j - 1]) / 128 : 0;
            sum += v;
            if (d > maxD) maxD = d;
          }
          const e = Math.min(1.4, ((sum / step) * 2.4 + maxD * 0.65) * reactMult);
          if (b < 6) bass += e;
          else if (b < 15) mid += e;
          else treb += e;
        }
        sBass = sBass * 0.72 + (bass / 6) * 0.28;
        sMid = sMid * 0.72 + (mid / 9) * 0.28;
        sTreb = sTreb * 0.72 + (treb / (bins - 15)) * 0.28;
      }

      function pickNextSketch(forceDiff) {
        if (kPrefs.mode === 'fixed') {
          activeSketchId = kPrefs.sketch || 'kaleidoscope';
          return;
        }
        const pool = KALEIDO_SKETCHES.map(function(s) { return s.id; });
        let next = pool[Math.floor(Math.random() * pool.length)];
        if (forceDiff && pool.length > 1 && next === activeSketchId) {
          next = pool[(pool.indexOf(activeSketchId) + 1) % pool.length];
        }
        activeSketchId = next;
        lastCycleAt = performance.now();
        renderKaleidoHeaderOnly();
      }

      function renderKaleidoFrame(now) {
        rafId = null;
        if (!kPrefs.enabled || (typeof state !== 'undefined' && state.isStandby) || document.hidden) return;
        const snap = typeof getCurrentPlaybackSnapshot === 'function' ? getCurrentPlaybackSnapshot() : null;
        if (!snap || !snap.isPlaying) {
          layerEl.classList.remove('is-active');
          return;
        }

        const frameMs = kPrefs.fps === '60' ? 15 : 32;
        if (now - lastDrawAt < frameMs) {
          rafId = requestAnimationFrame(renderKaleidoFrame);
          return;
        }
        lastDrawAt = now;

        if (kPrefs.mode === 'random' && now - lastCycleAt > 25000) {
          pickNextSketch(true);
        }

        if (!initWebGL1()) {
          // Fallback to Simple if WebGL1 is unsupported
          kPrefs.enabled = false;
          saveKPrefs();
          kaleidoSwitch.classList.remove('is-on');
          const simSwitch = document.getElementById('simple-viz-enabled-switch');
          if (simSwitch) simSwitch.click();
          return;
        }

        const scale = kPrefs.quality === 'low' ? 0.35 : (kPrefs.quality === 'high' ? 0.85 : 0.55);
        const rectW = kaleidoCanvas.clientWidth || window.innerWidth || 800;
        const rectH = kaleidoCanvas.clientHeight || window.innerHeight || 480;
        const targetW = Math.max(180, Math.round(rectW * scale));
        const targetH = Math.max(110, Math.round(rectH * scale));
        if (kaleidoCanvas.width !== targetW || kaleidoCanvas.height !== targetH) {
          kaleidoCanvas.width = targetW;
          kaleidoCanvas.height = targetH;
          gl.viewport(0, 0, targetW, targetH);
        }

        const reactMult = Math.max(1, parseFloat(kPrefs.reactivity) || 1);
        const feed = window.__maSharedAudioFeed.sample(now, reactMult, null, null);
        sBass = sBass * 0.58 + feed.bass * 0.42;
        sMid = sMid * 0.58 + feed.mid * 0.42;
        sTreb = sTreb * 0.58 + feed.treb * 0.42;

        const accentHex = document.documentElement.style.getPropertyValue('--active-accent').trim() || '#c084fc';
        const c1 = hexToVec3(accentHex);
        const c2 = [Math.min(1, c1[2] * 0.85 + 0.15), Math.min(1, c1[0] * 0.72 + 0.18), Math.min(1, c1[1] * 0.9 + 0.22)];
        const skObj = KALEIDO_SKETCHES.find(function(s) { return s.id === activeSketchId; }) || KALEIDO_SKETCHES[0];

        gl.useProgram(glProg);
        gl.uniform2f(uLoc.uRes, targetW, targetH);
        gl.uniform1f(uLoc.uTime, now * 0.001);
        gl.uniform1f(uLoc.uBass, sBass);
        gl.uniform1f(uLoc.uMid, sMid);
        gl.uniform1f(uLoc.uTreb, sTreb);
        gl.uniform3f(uLoc.uCol1, c1[0], c1[1], c1[2]);
        gl.uniform3f(uLoc.uCol2, c2[0], c2[1], c2[2]);
        gl.uniform1f(uLoc.uMode, skObj.idx);
        gl.uniform1f(uLoc.uSpec, kPrefs.colorMode === 'spectrum' ? 1.0 : 0.0);
        gl.drawArrays(gl.TRIANGLES, 0, 6);

        rafId = requestAnimationFrame(renderKaleidoFrame);
      }

      function startKaleidoLoop() {
        if (rafId === null) rafId = requestAnimationFrame(renderKaleidoFrame);
      }

      function stopKaleidoLoop() {
        if (rafId !== null) {
          cancelAnimationFrame(rafId);
          rafId = null;
        }
      }

      function getSketchName(id) {
        const found = KALEIDO_SKETCHES.find(function(s) { return s.id === id; });
        return found ? found.name : 'Kaleidoscope';
      }

      function renderKaleidoHeaderOnly() {
        if (!kPrefs.enabled || !showingLabel) return;
        const name = getSketchName(activeSketchId);
        showingLabel.textContent = kPrefs.mode === 'random' ? ('\u27f3 ' + name) : name;
      }

      function buildKaleidoPills(label, key, opts) {
        const cur = kPrefs[key];
        let html = '<div class="simple-opt-row"><span class="simple-opt-label">' + label + '</span><div class="simple-opt-pills">';
        opts.forEach(function(o) {
          html += '<button type="button" class="simple-opt-pill' + (cur === o.val ? ' is-selected' : '') + '" data-kopt-key="' + key + '" data-kopt-val="' + o.val + '">' + o.label + '</button>';
        });
        html += '</div></div>';
        return html;
      }

      function applyKaleidoCanvasFilters() {
        if (!kPrefs.enabled) return;
        kaleidoCanvas.style.filter = mdCanvas.style.filter || '';
        kaleidoCanvas.style.transform = mdCanvas.style.transform || '';
        const tintEl = document.getElementById('milkdrop-tint');
        if (tintEl) tintEl.style.backgroundColor = 'transparent';
      }

      function syncKaleidoUI() {
        kaleidoSwitch.classList.toggle('is-on', kPrefs.enabled);
        kaleidoSwitch.setAttribute('aria-checked', String(kPrefs.enabled));
        kaleidoCanvas.style.display = kPrefs.enabled ? 'block' : 'none';
        if (kPrefs.enabled) {
          mdCanvas.style.display = 'none';
          const simCanvas = document.getElementById('simple-viz-canvas');
          if (simCanvas) simCanvas.style.display = 'none';
          applyKaleidoCanvasFilters();
        }
        if (!kPrefs.enabled) return;

        if (presetSection) presetSection.style.display = 'flex';
        if (starBtn) starBtn.style.display = 'none';
        if (chevron) chevron.classList.toggle('is-open', Boolean(kPrefs.expanded));
        if (presetList) presetList.style.display = kPrefs.expanded ? 'flex' : 'none';
        renderKaleidoHeaderOnly();
        if (!presetList) return;

        const checkSvg = '<svg class="milkdrop-preset-check" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"><polyline points="20 6 9 17 4 12"></polyline></svg>';
        const isRand = kPrefs.mode === 'random';
        let html = '<button type="button" class="milkdrop-preset-item' + (isRand ? ' is-selected' : '') + '" data-kaleido-val="' + RANDOM_KALEIDO_VAL + '">' +
          '<span class="milkdrop-preset-item-name">Random sketch</span>' + (isRand ? checkSvg : '') + '</button>';
        html += '<div class="milkdrop-menu-sep"></div>';
        KALEIDO_SKETCHES.forEach(function(sk) {
          const isSel = kPrefs.mode === 'fixed' && kPrefs.sketch === sk.id;
          html += '<button type="button" class="milkdrop-preset-item' + (isSel ? ' is-selected' : '') + '" data-kaleido-val="' + sk.id + '">' +
            '<span class="milkdrop-preset-item-name">' + sk.name + '</span>' + (isSel ? checkSvg : '') + '</button>';
        });
        html += '<div class="simple-opts-panel" style="margin-top:6px;">';
        html += buildKaleidoPills('Resolution', 'quality', [{ val: 'low', label: 'Low (Echo)' }, { val: 'med', label: 'Med' }, { val: 'high', label: 'High' }]);
        html += buildKaleidoPills('FPS Cap', 'fps', [{ val: '30', label: '30 fps' }, { val: '60', label: '60 fps' }]);
        html += buildKaleidoPills('Reactivity', 'reactivity', [{ val: '1', label: '1x' }, { val: '1.5', label: '1.5x' }, { val: '2', label: '2x' }, { val: '3', label: '3x' }]);
        html += buildKaleidoPills('Color', 'colorMode', [{ val: 'spectrum', label: 'Spectrum' }, { val: 'reactive', label: 'Reactive' }]);
        html += '</div>';
        presetList.innerHTML = html;
      }

      function syncKaleidoPlayback(snap) {
        syncKaleidoUI();
        if (!kPrefs.enabled) {
          stopKaleidoLoop();
          return;
        }
        const currentSnap = snap || (typeof getCurrentPlaybackSnapshot === 'function' ? getCurrentPlaybackSnapshot() : null);
        const isPlaying = Boolean(currentSnap && currentSnap.isPlaying) && !(typeof state !== 'undefined' && state.isStandby);
        if (currentSnap && currentSnap.trackKey && currentSnap.trackKey !== lastTrackKey) {
          const hadPrev = Boolean(lastTrackKey);
          lastTrackKey = currentSnap.trackKey;
          if (hadPrev && isPlaying && kPrefs.mode === 'random') {
            pickNextSketch(true);
          }
        }
        if (isPlaying) {
          layerEl.classList.add('is-active');
          startKaleidoLoop();
        } else {
          layerEl.classList.remove('is-active');
          stopKaleidoLoop();
        }
      }

      window.__maDisableKaleidoViz = function() {
        if (!kPrefs.enabled) return;
        kPrefs.enabled = false;
        saveKPrefs();
        stopKaleidoLoop();
        kaleidoSwitch.classList.remove('is-on');
        kaleidoSwitch.setAttribute('aria-checked', 'false');
        kaleidoCanvas.style.display = 'none';
      };

      if (typeof milkdropController !== 'undefined') {
        const origSync = milkdropController.sync;
        milkdropController.sync = function(snap) {
          origSync(snap);
          if (kPrefs.enabled) {
            syncKaleidoPlayback(snap);
          } else {
            kaleidoCanvas.style.display = 'none';
          }
        };
        const origOpen = milkdropController.openModal;
        milkdropController.openModal = function() {
          origOpen();
          syncKaleidoUI();
        };
        ['setBlur', 'setOpacity', 'setBrightness'].forEach(function(fnName) {
          if (typeof milkdropController[fnName] === 'function') {
            const origFn = milkdropController[fnName];
            milkdropController[fnName] = function(val, commit) {
              origFn(val, commit);
              if (kPrefs.enabled) {
                if (presetSection) presetSection.style.display = 'flex';
                applyKaleidoCanvasFilters();
              }
            };
          }
        });
      }

      kaleidoSwitch.addEventListener('click', function() {
        kPrefs.enabled = !kPrefs.enabled;
        if (kPrefs.enabled) {
          if (isMilkdropOn() && typeof milkdropController !== 'undefined') {
            milkdropController.toggleEnabled();
          }
          if (typeof window.__maDisableSimpleViz === 'function') {
            window.__maDisableSimpleViz();
          }
        }
        saveKPrefs();
        if (!kPrefs.enabled && typeof milkdropController !== 'undefined') {
          milkdropController.openModal();
          milkdropController.sync();
        } else {
          syncKaleidoPlayback();
        }
      });

      if (presetHeader) {
        presetHeader.addEventListener('click', function(evt) {
          if (!kPrefs.enabled) return;
          if (evt.target && evt.target.closest && evt.target.closest('#milkdrop-star-btn')) return;
          evt.stopImmediatePropagation();
          kPrefs.expanded = !kPrefs.expanded;
          saveKPrefs();
          syncKaleidoUI();
        }, { capture: true });
      }

      if (presetList) {
        presetList.addEventListener('click', function(evt) {
          if (!kPrefs.enabled) return;
          const skBtn = evt.target && evt.target.closest ? evt.target.closest('.milkdrop-preset-item[data-kaleido-val]') : null;
          if (skBtn) {
            evt.stopImmediatePropagation();
            const val = skBtn.getAttribute('data-kaleido-val');
            if (val === RANDOM_KALEIDO_VAL) {
              kPrefs.mode = 'random';
              pickNextSketch(true);
            } else {
              kPrefs.mode = 'fixed';
              kPrefs.sketch = val;
              activeSketchId = val;
            }
            saveKPrefs();
            syncKaleidoUI();
            return;
          }
          const pillBtn = evt.target && evt.target.closest ? evt.target.closest('.simple-opt-pill[data-kopt-key]') : null;
          if (pillBtn) {
            evt.stopImmediatePropagation();
            const k = pillBtn.getAttribute('data-kopt-key');
            const v = pillBtn.getAttribute('data-kopt-val');
            if (k && v) {
              kPrefs[k] = v;
              saveKPrefs();
              syncKaleidoUI();
            }
          }
        }, { capture: true });
      }

      document.addEventListener('visibilitychange', function() {
        if (kPrefs.enabled) syncKaleidoPlayback();
      });

      syncKaleidoPlayback();
    })();

    let deferredInstallPrompt = null;
    const installBtn = drawer.querySelector('#ma-plat-install-pwa');
    window.addEventListener('beforeinstallprompt', function(e) {
      e.preventDefault();
      deferredInstallPrompt = e;
      if (installBtn) installBtn.style.display = 'inline-flex';
    });

    if ('serviceWorker' in navigator && (window.location.protocol === 'https:' || window.location.hostname === 'localhost' || window.location.hostname === '127.0.0.1')) {
      navigator.serviceWorker.register('./__ma_platform/sw.js').catch(function() {});
    }

    drawer.querySelector('#ma-plat-fullscreen').addEventListener('click', function() {
      if (!document.fullscreenElement) {
        if (document.documentElement.requestFullscreen) {
          document.documentElement.requestFullscreen().catch(function() {});
        }
      } else if (document.exitFullscreen) {
        document.exitFullscreen().catch(function() {});
      }
      closeDrawer();
    });

    installBtn.addEventListener('click', async function() {
      if (deferredInstallPrompt) {
        deferredInstallPrompt.prompt();
        await deferredInstallPrompt.userChoice;
        deferredInstallPrompt = null;
        installBtn.style.display = 'none';
      }
    });

    let idleTimer = null;
    function wakePill() {
      pill.classList.remove('is-idle');
      if (idleTimer) clearTimeout(idleTimer);
      idleTimer = setTimeout(function() {
        if (!drawer.classList.contains('is-open')) {
          pill.classList.add('is-idle');
        }
      }, 4500);
    }
    window.addEventListener('pointermove', wakePill, { passive: true });
    window.addEventListener('touchstart', wakePill, { passive: true });
    wakePill();

    function openDrawer() {
      renderDrawerBody();
      backdrop.classList.add('is-open');
      drawer.classList.add('is-open');
      pill.classList.remove('is-idle');
      pill.classList.add('is-drawer-open');
    }

    function closeDrawer() {
      backdrop.classList.remove('is-open');
      drawer.classList.remove('is-open');
      pill.classList.remove('is-drawer-open');
      wakePill();
    }

    pill.addEventListener('click', openDrawer);
    backdrop.addEventListener('click', closeDrawer);
    drawer.querySelector('#ma-plat-close').addEventListener('click', closeDrawer);

    let saveDebounce = null;
    function queueProfileSave() {
      if (saveDebounce) clearTimeout(saveDebounce);
      saveDebounce = setTimeout(async function() {
        try {
          const profName = (profilesMap[activeProfileId] && profilesMap[activeProfileId].name) || activeProfileId;
          await apiCall('profile', 'POST', {
            widget: widgetFolder,
            profileId: activeProfileId,
            name: profName,
            values: effectiveValues
          });
          const st = document.getElementById('ma-plat-save-status');
          if (st) {
            st.textContent = '✓ Saved live to profile "' + profName + '"';
            setTimeout(function() { if (st) st.textContent = ''; }, 2200);
          }
        } catch (err) {
          console.error('Failed saving profile:', err);
        }
      }, 280);
    }

    window.__maPlatformUpdateProperty = function(propName, val) {
      effectiveValues[propName] = val;
      window[propName] = val;
      queueProfileSave();
    };

    function renderDrawerBody() {
      const body = drawer.querySelector('#ma-plat-body');
      body.innerHTML = '';

      const profGroup = document.createElement('div');
      profGroup.className = 'ma-plat-group';
      const profileOptions = Object.keys(profilesMap).map(function(pid) {
        const p = profilesMap[pid];
        const sel = pid === activeProfileId ? 'selected' : '';
        return '<option value="' + pid + '" ' + sel + '>' + (p.name || pid) + ' (?profile=' + pid + ')</option>';
      }).join('');

      profGroup.innerHTML = `
        <div class="ma-plat-group-title">Screen Profile</div>
        <div class="ma-plat-field">
          <label class="ma-plat-label">Active Profile for This Screen</label>
          <div style="display:flex;gap:8px;">
            <select class="ma-plat-select" id="ma-plat-prof-select">${profileOptions}</select>
            <button class="ma-plat-btn is-primary" id="ma-plat-new-prof">+ New</button>
          </div>
        </div>
        <div class="ma-plat-group-desc">Tip: To install as a full-screen app on Android or iOS, open your browser's own menu (<b>⋮</b> in Firefox/Chrome or <b>Share</b> in Safari) and tap <b>"Add app to Home screen"</b> / <b>"Install"</b>.</div>
        <div class="ma-plat-status" id="ma-plat-save-status"></div>
      `;
      body.appendChild(profGroup);

      profGroup.querySelector('#ma-plat-prof-select').addEventListener('change', function(e) {
        const nextPid = e.target.value;
        const url = new URL(window.location.href);
        if (nextPid === 'default') url.searchParams.delete('profile');
        else url.searchParams.set('profile', nextPid);
        window.location.href = url.toString();
      });

      profGroup.querySelector('#ma-plat-new-prof').addEventListener('click', async function() {
        const name = window.prompt('Enter a name for the new screen profile (e.g. Office, Kitchen Tablet, Bedroom):');
        if (!name || !name.trim()) return;
        const slug = name.trim().toLowerCase().replace(/[^a-z0-9]+/g, '-').replace(/^-+|-+$/g, '') || ('screen-' + Date.now());
        await apiCall('profile', 'POST', {
          widget: widgetFolder,
          profileId: slug,
          name: name.trim(),
          values: effectiveValues
        });
        const url = new URL(window.location.href);
        url.searchParams.set('profile', slug);
        window.location.href = url.toString();
      });

      // Per-Profile Display Layout & Density Group (Web / Home Assistant Only)
      const layoutCfg = getLayoutConfig();
      const layoutGroup = document.createElement('div');
      layoutGroup.className = 'ma-plat-group';
      layoutGroup.innerHTML = `
        <div class="ma-plat-group-title">Display Layout &amp; Density</div>
        <div class="ma-plat-field">
          <label class="ma-plat-label">Target Aspect Ratio / Layout</label>
          <select class="ma-plat-select" id="ma-plat-layout-aspect">
            <option value="auto" ${layoutCfg.aspect === 'auto' ? 'selected' : ''}>Auto (Match Window)</option>
            <option value="32:9" ${layoutCfg.aspect === '32:9' ? 'selected' : ''}>32:9 Ultrawide (Xeneon Edge)</option>
            <option value="16:9" ${layoutCfg.aspect === '16:9' ? 'selected' : ''}>16:9 Widescreen</option>
            <option value="16:10" ${layoutCfg.aspect === '16:10' ? 'selected' : ''}>16:10 Widescreen</option>
            <option value="3:2" ${layoutCfg.aspect === '3:2' ? 'selected' : ''}>3:2 (Top / Bottom Split)</option>
            <option value="4:3" ${layoutCfg.aspect === '4:3' ? 'selected' : ''}>4:3 (Top / Bottom Split)</option>
            <option value="custom" ${layoutCfg.aspect === 'custom' ? 'selected' : ''}>Custom Resolution (W × H)</option>
          </select>
        </div>
        <div class="ma-plat-field" id="ma-plat-custom-res-row" style="display:${layoutCfg.aspect === 'custom' ? 'flex' : 'none'};">
          <label class="ma-plat-label">Custom Resolution (Width × Height px)</label>
          <div style="display:flex;align-items:center;gap:8px;">
            <input type="number" class="ma-plat-input" id="ma-plat-custom-w" min="240" max="7680" step="1" value="${layoutCfg.customW}" placeholder="Width (px)" />
            <span style="opacity:0.65;font-weight:700;">×</span>
            <input type="number" class="ma-plat-input" id="ma-plat-custom-h" min="240" max="4320" step="1" value="${layoutCfg.customH}" placeholder="Height (px)" />
          </div>
        </div>
        <div class="ma-plat-field">
          <label class="ma-plat-label">Canvas Fit</label>
          <select class="ma-plat-select" id="ma-plat-layout-fit">
            <option value="fill" ${layoutCfg.fit === 'fill' ? 'selected' : ''}>Fill Window (Edge-to-Edge)</option>
            <option value="frame" ${layoutCfg.fit === 'frame' ? 'selected' : ''}>Lock Aspect Ratio Frame (Letterbox Preview)</option>
            <option value="exact" ${layoutCfg.fit === 'exact' ? 'selected' : ''}>Exact Target Pixels (1:1 Preview)</option>
          </select>
        </div>
        <div class="ma-plat-field">
          <label class="ma-plat-label">Display Density</label>
          <select class="ma-plat-select" id="ma-plat-layout-density">
            <option value="compact" ${layoutCfg.density === 'compact' ? 'selected' : ''}>Compact — PC / 4K Desktop Monitor</option>
            <option value="standard" ${layoutCfg.density === 'standard' ? 'selected' : ''}>Standard — Tablet / Touch Panel</option>
            <option value="tenfoot" ${layoutCfg.density === 'tenfoot' ? 'selected' : ''}>10-Foot — Living Room TV</option>
          </select>
        </div>
        <div class="ma-plat-field">
          <label class="ma-plat-label">
            <span>Fine-Tune UI Scale</span>
            <span class="ma-plat-val" id="ma-plat-layout-scale-val">${layoutCfg.scale}%</span>
          </label>
          <input type="range" class="ma-plat-slider" id="ma-plat-layout-scale" min="50" max="150" step="5" value="${layoutCfg.scale}" />
        </div>
        <div class="ma-plat-group-desc" id="ma-plat-layout-summary">Active: ${lastResolvedLayoutSummary}</div>
      `;
      body.appendChild(layoutGroup);

      const aspectSel = layoutGroup.querySelector('#ma-plat-layout-aspect');
      const customRow = layoutGroup.querySelector('#ma-plat-custom-res-row');
      const customWIn = layoutGroup.querySelector('#ma-plat-custom-w');
      const customHIn = layoutGroup.querySelector('#ma-plat-custom-h');
      const fitSel = layoutGroup.querySelector('#ma-plat-layout-fit');
      const densitySel = layoutGroup.querySelector('#ma-plat-layout-density');
      const scaleIn = layoutGroup.querySelector('#ma-plat-layout-scale');
      const scaleValEl = layoutGroup.querySelector('#ma-plat-layout-scale-val');

      aspectSel.addEventListener('change', function(e) {
        effectiveValues._layoutAspect = e.target.value;
        customRow.style.display = e.target.value === 'custom' ? 'flex' : 'none';
        applyPlatformLayout();
        queueProfileSave();
      });

      function onCustomResChange() {
        const w = Math.max(240, Math.min(7680, Math.round(Number(customWIn.value) || 1920)));
        const h = Math.max(240, Math.min(4320, Math.round(Number(customHIn.value) || 1080)));
        effectiveValues._layoutCustomWidth = w;
        effectiveValues._layoutCustomHeight = h;
        applyPlatformLayout();
        queueProfileSave();
      }
      customWIn.addEventListener('input', onCustomResChange);
      customHIn.addEventListener('input', onCustomResChange);

      fitSel.addEventListener('change', function(e) {
        effectiveValues._layoutCanvasFit = e.target.value;
        applyPlatformLayout();
        queueProfileSave();
      });

      densitySel.addEventListener('change', function(e) {
        effectiveValues._layoutDensity = e.target.value;
        applyPlatformLayout();
        queueProfileSave();
      });

      scaleIn.addEventListener('input', function(e) {
        const num = Number(e.target.value) || 100;
        scaleValEl.textContent = num + '%';
        effectiveValues._layoutScale = num;
        applyPlatformLayout();
        queueProfileSave();
      });

      (widgetSchema.groups || []).forEach(function(grp) {
        const gEl = document.createElement('div');
        gEl.className = 'ma-plat-group';

        const titleEl = document.createElement('div');
        titleEl.className = 'ma-plat-group-title';
        titleEl.textContent = grp.title;
        gEl.appendChild(titleEl);

        if (grp.description) {
          const descEl = document.createElement('div');
          descEl.className = 'ma-plat-group-desc';
          descEl.textContent = grp.description;
          gEl.appendChild(descEl);
        }

        (grp.properties || []).forEach(function(propName) {
          const meta = widgetSchema.properties[propName];
          if (!meta) return;

          const fEl = document.createElement('div');
          fEl.className = 'ma-plat-field' + (meta.type === 'switch' ? ' is-row' : '');

          const curVal = effectiveValues[propName] !== undefined ? effectiveValues[propName] : meta.default;

          if (meta.type === 'switch') {
            fEl.innerHTML = `
              <label class="ma-plat-label">${meta.label}</label>
              <input type="checkbox" class="ma-plat-switch" ${curVal ? 'checked' : ''} />
            `;
            fEl.querySelector('input').addEventListener('change', function(e) {
              effectiveValues[propName] = !!e.target.checked;
              window[propName] = effectiveValues[propName];
              notifyWidgetUpdated();
              queueProfileSave();
            });
          } else if (meta.type === 'color') {
            fEl.innerHTML = `
              <label class="ma-plat-label">${meta.label}</label>
              <div class="ma-plat-color-row">
                <input type="color" class="ma-plat-color" value="${curVal || '#ffffff'}" />
                <input type="text" class="ma-plat-input" value="${curVal || '#ffffff'}" />
              </div>
            `;
            const cIn = fEl.querySelector('input[type="color"]');
            const tIn = fEl.querySelector('input[type="text"]');
            function onColor(val) {
              effectiveValues[propName] = val;
              window[propName] = val;
              cIn.value = val;
              tIn.value = val;
              notifyWidgetUpdated();
              queueProfileSave();
            }
            cIn.addEventListener('input', function(e) { onColor(e.target.value); });
            tIn.addEventListener('change', function(e) { onColor(e.target.value.trim()); });
          } else if (meta.type === 'slider') {
            const unit = meta.unit || '';
            fEl.innerHTML = `
              <label class="ma-plat-label">
                <span>${meta.label}</span>
                <span class="ma-plat-val">${curVal}${unit}</span>
              </label>
              <input type="range" class="ma-plat-slider" min="${meta.min}" max="${meta.max}" step="${meta.step}" value="${curVal}" />
            `;
            const sIn = fEl.querySelector('input[type="range"]');
            const vSpan = fEl.querySelector('.ma-plat-val');
            sIn.addEventListener('input', function(e) {
              const num = Number(e.target.value);
              vSpan.textContent = num + unit;
              effectiveValues[propName] = num;
              window[propName] = num;
              notifyWidgetUpdated();
              queueProfileSave();
            });
          } else if (meta.type === 'media-selector') {
            const pathVal = typeof curVal === 'object' && curVal ? (curVal.path || '') : (curVal || '');
            fEl.innerHTML = `
              <label class="ma-plat-label">${meta.label}</label>
              <div class="ma-plat-media-row">
                <input type="text" class="ma-plat-input" placeholder="Image/Video URL or uploaded path" value="${pathVal}" />
                <label class="ma-plat-btn" style="cursor:pointer;">
                  Upload
                  <input type="file" accept="image/*,video/*" style="display:none;" />
                </label>
              </div>
            `;
            const txtIn = fEl.querySelector('input[type="text"]');
            const fileIn = fEl.querySelector('input[type="file"]');
            txtIn.addEventListener('change', function(e) {
              effectiveValues[propName] = e.target.value.trim();
              window[propName] = effectiveValues[propName];
              notifyWidgetUpdated();
              queueProfileSave();
            });
            fileIn.addEventListener('change', async function(e) {
              const file = e.target.files && e.target.files[0];
              if (!file) return;
              const base = getPlatformBasePath();
              const res = await fetch(base + '/__ma_platform/api/upload?filename=' + encodeURIComponent(file.name), {
                method: 'POST',
                body: file
              });
              const data = await res.json();
              if (data.url) {
                txtIn.value = data.url;
                effectiveValues[propName] = data.url;
                window[propName] = data.url;
                notifyWidgetUpdated();
                queueProfileSave();
              }
            });
          } else {
            const isSecret = propName.toLowerCase().indexOf('token') !== -1;
            fEl.innerHTML = `
              <label class="ma-plat-label">${meta.label}</label>
              <input type="${isSecret ? 'password' : 'text'}" class="ma-plat-input" value="${curVal !== undefined ? curVal : ''}" placeholder="${meta.default || ''}" />
            `;
            const txtIn = fEl.querySelector('input');
            txtIn.addEventListener('focus', function() { if (isSecret) txtIn.type = 'text'; });
            txtIn.addEventListener('blur', function() { if (isSecret) txtIn.type = 'password'; });
            txtIn.addEventListener('change', function(e) {
              effectiveValues[propName] = e.target.value;
              window[propName] = effectiveValues[propName];
              notifyWidgetUpdated();
              queueProfileSave();
            });
          }

          gEl.appendChild(fEl);
        });

        body.appendChild(gEl);
      });
    }
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', mountPlatformUI);
  } else {
    mountPlatformUI();
  }
})();
"""


# =====================================================================
# Launcher & Profile Manager UI (GET /)
# =====================================================================
LAUNCHER_HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>Music Assistant Widgets — Launcher & Home Assistant Manager</title>
  <style>
    :root {
      --bg: #0b0813;
      --card: rgba(24, 18, 38, 0.85);
      --border: rgba(255, 255, 255, 0.11);
      --accent: #c084fc;
      --accent-strong: #9333ea;
      --text: #f8fafc;
      --muted: #94a3b8;
    }
    * { box-sizing: border-box; }
    body {
      margin: 0;
      min-height: 100vh;
      font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif;
      background: radial-gradient(circle at 20% 0%, #24123d 0%, var(--bg) 60%);
      color: var(--text);
      padding: 32px 24px 64px;
    }
    .container {
      max-width: 1120px;
      margin: 0 auto;
      display: flex;
      flex-direction: column;
      gap: 28px;
    }
    .hero {
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      justify-content: space-between;
      gap: 16px;
      padding: 24px 28px;
      background: var(--card);
      border: 1px solid var(--border);
      border-radius: 18px;
      backdrop-filter: blur(16px);
    }
    .hero h1 {
      margin: 0 0 6px;
      font-size: 24px;
      font-weight: 800;
      letter-spacing: -0.02em;
    }
    .hero p {
      margin: 0;
      color: var(--muted);
      font-size: 14px;
    }
    .grid {
      display: grid;
      grid-template-columns: repeat(auto-fill, minmax(340px, 1fr));
      gap: 20px;
    }
    .card {
      background: var(--card);
      border: 1px solid var(--border);
      border-radius: 16px;
      padding: 22px;
      display: flex;
      flex-direction: column;
      gap: 16px;
    }
    .card-header {
      display: flex;
      align-items: center;
      gap: 14px;
    }
    .card-icon {
      width: 48px;
      height: 48px;
      border-radius: 12px;
      background: rgba(192, 132, 252, 0.14);
      border: 1px solid rgba(192, 132, 252, 0.3);
      display: flex;
      align-items: center;
      justify-content: center;
      padding: 8px;
    }
    .card-icon img {
      width: 100%;
      height: 100%;
      object-fit: contain;
    }
    .card-title {
      font-size: 18px;
      font-weight: 700;
      margin: 0;
    }
    .card-sub {
      font-size: 12px;
      color: var(--muted);
    }
    .card-desc {
      font-size: 13.5px;
      line-height: 1.5;
      color: #cbd5e1;
      margin: 0;
    }
    .prof-list {
      display: flex;
      flex-direction: column;
      gap: 10px;
      margin-top: 4px;
    }
    .prof-item {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 8px;
      padding: 10px 12px;
      border-radius: 10px;
      background: rgba(0, 0, 0, 0.3);
      border: 1px solid rgba(255, 255, 255, 0.07);
    }
    .prof-name {
      font-size: 13px;
      font-weight: 600;
    }
    .prof-url {
      font-size: 11px;
      color: var(--muted);
      font-family: monospace;
    }
    .btn-row {
      display: flex;
      flex-wrap: wrap;
      gap: 6px;
    }
    .btn {
      background: rgba(255, 255, 255, 0.08);
      border: 1px solid rgba(255, 255, 255, 0.14);
      color: var(--text);
      padding: 7px 12px;
      border-radius: 8px;
      font-size: 12px;
      font-weight: 600;
      cursor: pointer;
      text-decoration: none;
      display: inline-flex;
      align-items: center;
      gap: 6px;
    }
    .btn:hover { background: rgba(255, 255, 255, 0.15); }
    .btn.primary { background: var(--accent-strong); border-color: #a855f7; }
    .btn.primary:hover { background: #a855f7; }
    .btn.pin-active { background: rgba(74, 222, 128, 0.18); border-color: #4ade80; color: #86efac; }
    .form-grid {
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(240px, 1fr));
      gap: 14px;
    }
    .field {
      display: flex;
      flex-direction: column;
      gap: 6px;
    }
    .field label {
      font-size: 12px;
      font-weight: 600;
      color: #cbd5e1;
    }
    .field input, .field select {
      background: rgba(0, 0, 0, 0.35);
      border: 1px solid rgba(255, 255, 255, 0.16);
      border-radius: 8px;
      padding: 9px 12px;
      color: #fff;
      font-size: 13px;
    }
    .toast {
      font-size: 13px;
      color: #4ade80;
      min-height: 18px;
    }
  </style>
</head>
<body>
  <div class="container">
    <div class="hero">
      <div>
        <h1>Music Assistant Widgets Hub</h1>
        <p>Multi-widget server, per-screen profile manager, and Home Assistant Sidebar integration</p>
      </div>
      <div class="toast" id="status-toast"></div>
    </div>

    <div class="card">
      <h2 class="card-title">Shared Music Assistant Connection & Ingress Defaults</h2>
      <p class="card-desc">
        Configure your Music Assistant connection once here—every widget and screen profile inherits these defaults automatically unless overridden in a specific profile.
      </p>
      <div class="form-grid">
        <div class="field">
          <label>LAN - Music Assistant Server URL</label>
          <input type="text" id="g-localServerUrl" placeholder="http://192.168.1.2:8095" />
        </div>
        <div class="field">
          <label>WAN - Remote ID (Optional)</label>
          <input type="text" id="g-remoteId" placeholder="Music Assistant Remote ID" />
        </div>
        <div class="field">
          <label>Long-Lived Access Token</label>
          <input type="password" id="g-accessToken" placeholder="Paste MA Access Token" />
        </div>
        <div class="field">
          <label>Default Speaker (Optional)</label>
          <input type="text" id="g-targetSpeaker" placeholder="Speaker Name or Player ID" />
        </div>
        <div class="field">
          <label>Default Home Assistant Sidebar View</label>
          <select id="g-defaultIngressTarget"></select>
        </div>
        <div class="field">
          <label>Browser Base URL for Pinned HA Sidebar Panels</label>
          <input type="text" id="g-externalBaseUrl" placeholder="Auto-detected (e.g. http://192.168.1.2:8096)" />
        </div>
      </div>
      <div class="btn-row">
        <button class="btn primary" id="save-global-btn">Save Shared Defaults</button>
      </div>
    </div>

    <div class="grid" id="widgets-grid"></div>
  </div>

  <script>
    let appState = null;

    function showToast(msg, isErr) {
      const el = document.getElementById('status-toast');
      el.style.color = isErr ? '#f87171' : '#4ade80';
      el.textContent = msg;
      setTimeout(() => { if (el.textContent === msg) el.textContent = ''; }, 4000);
    }

    async function loadState() {
      const res = await fetch('./__ma_platform/api/state');
      appState = await res.json();
      render();
    }

    function render() {
      const g = appState.global || {};
      document.getElementById('g-localServerUrl').value = g.localServerUrl || '';
      document.getElementById('g-remoteId').value = g.remoteId || '';
      document.getElementById('g-accessToken').value = g.accessToken || '';
      document.getElementById('g-targetSpeaker').value = g.targetSpeaker || '';
      document.getElementById('g-externalBaseUrl').value = g.externalBaseUrl || '';

      const targetSelect = document.getElementById('g-defaultIngressTarget');
      targetSelect.innerHTML = '<option value="launcher">Show This Multi-Widget Launcher</option>';
      Object.values(appState.widgets).forEach(w => {
        const profs = appState.profiles[w.folder] || {};
        Object.values(profs).forEach(p => {
          const val = w.folder + ':' + p.id;
          const opt = document.createElement('option');
          opt.value = val;
          opt.textContent = w.name + ' — ' + p.name;
          if (g.defaultIngressTarget === val) opt.selected = true;
          targetSelect.appendChild(opt);
        });
      });

      const grid = document.getElementById('widgets-grid');
      grid.innerHTML = '';

      Object.values(appState.widgets).forEach(w => {
        const card = document.createElement('div');
        card.className = 'card';
        const profs = appState.profiles[w.folder] || {};

        let profRows = '';
        Object.values(profs).forEach(p => {
          const relUrl = './' + w.folder + '/' + (p.id === 'default' ? '' : ('?profile=' + encodeURIComponent(p.id)));
          const pinKey = ('ma-' + w.folder + '-' + p.id).toLowerCase().replace(/[^a-z0-9-]/g, '-');
          const isPinned = !!(appState.haPins && appState.haPins[pinKey]);

          profRows += `
            <div class="prof-item">
              <div>
                <div class="prof-name">${p.name}</div>
                <div class="prof-url">/${w.folder}/${p.id === 'default' ? '' : ('?profile=' + p.id)}</div>
              </div>
              <div class="btn-row">
                <a class="btn primary" href="${relUrl}">Launch</a>
                <button class="btn ${isPinned ? 'pin-active' : ''}" data-pin="${pinKey}" data-widget="${w.folder}" data-prof="${p.id}" data-name="${w.name} (${p.name})">
                  ${isPinned ? '★ Pinned to HA Sidebar' : 'Pin to HA Sidebar'}
                </button>
              </div>
            </div>
          `;
        });

        card.innerHTML = `
          <div class="card-header">
            <div class="card-icon"><img src=".${w.preview_icon}" alt="${w.name}" /></div>
            <div>
              <h3 class="card-title">${w.name}</h3>
              <div class="card-sub">v${w.version} • Folder: /${w.folder}</div>
            </div>
          </div>
          <p class="card-desc">${w.description}</p>
          <div class="prof-list">${profRows}</div>
          <div class="btn-row">
            <button class="btn" data-new-prof="${w.folder}">+ Add Screen Profile</button>
          </div>
        `;

        card.querySelector('[data-new-prof]').addEventListener('click', async () => {
          const name = prompt('Enter a name for the new screen profile (e.g. Office, Kitchen, Living Room):');
          if (!name || !name.trim()) return;
          const slug = name.trim().toLowerCase().replace(/[^a-z0-9]+/g, '-').replace(/^-+|-+$/g, '') || ('screen-' + Date.now());
          await fetch('./__ma_platform/api/profile', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ widget: w.folder, profileId: slug, name: name.trim(), values: {} })
          });
          showToast('Created profile "' + name.trim() + '"');
          loadState();
        });

        card.querySelectorAll('[data-pin]').forEach(btn => {
          btn.addEventListener('click', async () => {
            const urlPath = btn.getAttribute('data-pin');
            const widget = btn.getAttribute('data-widget');
            const profileId = btn.getAttribute('data-prof');
            const title = btn.getAttribute('data-name');
            const baseUrl = (document.getElementById('g-externalBaseUrl').value || window.location.origin).replace(/\/+$/, '');
            try {
              const res = await fetch('./__ma_platform/api/ha/pin', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ urlPath, widget, profileId, title, baseUrl })
              });
              const data = await res.json();
              if (!res.ok || data.error) throw new Error(data.error || 'Failed to pin');
              showToast(data.pinned ? ('Pinned "' + title + '" to Home Assistant Sidebar!') : ('Unpinned "' + title + '" from Home Assistant Sidebar.'));
              loadState();
            } catch (err) {
              showToast(err.message, true);
            }
          });
        });

        grid.appendChild(card);
      });
    }

    document.getElementById('save-global-btn').addEventListener('click', async () => {
      const payload = {
        localServerUrl: document.getElementById('g-localServerUrl').value.trim(),
        remoteId: document.getElementById('g-remoteId').value.trim(),
        accessToken: document.getElementById('g-accessToken').value.trim(),
        targetSpeaker: document.getElementById('g-targetSpeaker').value.trim(),
        defaultIngressTarget: document.getElementById('g-defaultIngressTarget').value,
        externalBaseUrl: document.getElementById('g-externalBaseUrl').value.trim()
      };
      await fetch('./__ma_platform/api/global', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload)
      });
      showToast('✓ Saved shared defaults!');
      loadState();
    });

    loadState();
  </script>
</body>
</html>
"""


# =====================================================================
# Standard Library HTTP Handler
# =====================================================================
class WidgetRequestHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args: Any) -> None:
        logger.info("%s - %s", self.address_string(), fmt % args)

    def _send_common_headers(self) -> None:
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, HEAD, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "*")
        self.send_header("Access-Control-Allow-Private-Network", "true")
        self.send_header("Connection", "close")
        self.close_connection = True

    def _send_bytes(self, body: bytes, content_type: str, status: int = 200) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache")
        self._send_common_headers()
        self.end_headers()
        if getattr(self, "command", "GET") != "HEAD":
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

    def _send_json(self, obj: Any, status: int = 200) -> None:
        body = json.dumps(obj).encode("utf-8")
        self._send_bytes(body, "application/json; charset=utf-8", status=status)

    def _read_body(self) -> bytes:
        length = int(self.headers.get("Content-Length", "0"))
        return self.rfile.read(length) if length > 0 else b""

    def do_HEAD(self) -> None:
        self.do_GET()

    def do_OPTIONS(self) -> None:
        self.send_response(204)
        self.send_header("Content-Length", "0")
        self._send_common_headers()
        self.end_headers()

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        req_path = unquote(parsed.path)
        query = {k: v[0] for k, v in parse_qs(parsed.query).items() if v}

        widgets = discover_widgets()
        STORE.ensure_widget_profiles(widgets)

        # 1. Root / Launcher
        if req_path == "/" or req_path == "":
            force_launcher = query.get("launcher") == "1"
            default_target = STORE.data["global"].get("defaultIngressTarget", "launcher")
            if not force_launcher and default_target and default_target != "launcher" and ":" in default_target:
                folder, prof_id = default_target.split(":", 1)
                if folder in widgets:
                    suffix = f"?profile={prof_id}" if prof_id and prof_id != "default" else ""
                    self.send_response(302)
                    self.send_header("Location", f"./{folder}/{suffix}")
                    self.send_header("Content-Length", "0")
                    self._send_common_headers()
                    self.end_headers()
                    return
            self._send_bytes(LAUNCHER_HTML.encode("utf-8"), "text/html; charset=utf-8")
            return

        # 2. Platform API State
        if req_path.endswith("/__ma_platform/api/state"):
            self._send_json(
                {
                    "widgets": widgets,
                    "global": STORE.data["global"],
                    "profiles": STORE.data["profiles"],
                    "haPins": STORE.data["haPins"],
                }
            )
            return

        # 3. Platform Bridge JS
        if req_path.endswith("/__ma_platform/bridge.js"):
            parts = [p for p in req_path.split("/") if p]
            widget_folder = query.get("widget") or (parts[0] if parts and parts[0] in widgets else "MA-Roon")
            profile_id = query.get("profile") or "default"
            if widget_folder not in widgets:
                self._send_bytes(b"// Unknown widget", "application/javascript; charset=utf-8")
                return
            schema = widgets[widget_folder]
            effective = STORE.get_effective_values(schema, profile_id)
            initial_state = {
                "widget": schema,
                "profileId": profile_id,
                "profiles": STORE.data["profiles"].get(widget_folder, {}),
                "global": STORE.data["global"],
                "effectiveValues": effective,
            }
            js_code = BRIDGE_JS_TEMPLATE.replace("__INITIAL_STATE_JSON__", json.dumps(initial_state))
            self._send_bytes(js_code.encode("utf-8"), "application/javascript; charset=utf-8")
            return

        # 3b. Dynamic Web App Manifest, Icons & Service Worker (PWA / Standalone Home Screen App)
        if req_path.endswith("/__ma_platform/icon-192.png"):
            self._send_bytes(get_app_icon_png(192), "image/png")
            return

        if req_path.endswith("/__ma_platform/icon-512.png"):
            self._send_bytes(get_app_icon_png(512), "image/png")
            return

        if req_path.endswith("/__ma_platform/manifest.webmanifest"):
            parts = [p for p in req_path.split("/") if p]
            widget_folder = query.get("widget") or (parts[0] if parts and parts[0] in widgets else "MA-Roon")
            profile_id = query.get("profile") or "default"
            schema = widgets.get(widget_folder) or (next(iter(widgets.values())) if widgets else {})
            w_name = schema.get("name", widget_folder)
            prof_map = STORE.data["profiles"].get(widget_folder, {})
            prof_name = prof_map.get(profile_id, {}).get("name", profile_id)
            display_name = f"{w_name} ({prof_name})" if profile_id != "default" else w_name
            effective = STORE.get_effective_values(schema, profile_id) if schema else {}
            bg_color = effective.get("backgroundColor") or "#12091c"
            start_suffix = f"?profile={profile_id}" if profile_id != "default" else ""
            # Resolve prefix before /<widget_folder>/__ma_platform or /__ma_platform
            prefix_before_plat = req_path.split("/__ma_platform/manifest.webmanifest", 1)[0]
            if not prefix_before_plat.endswith(f"/{widget_folder}"):
                widget_base_path = f"{prefix_before_plat.rstrip('/')}/{widget_folder}"
            else:
                widget_base_path = prefix_before_plat
            manifest_data = {
                "id": f"{widget_base_path}/{start_suffix}",
                "name": display_name,
                "short_name": w_name,
                "description": schema.get("description") or "Music Assistant Touchscreen Player",
                "start_url": f"{widget_base_path}/{start_suffix}",
                "scope": f"{widget_base_path}/",
                "display": "standalone",
                "orientation": "any",
                "background_color": bg_color,
                "theme_color": bg_color,
                "icons": [
                    {
                        "src": f"{widget_base_path}/__ma_platform/icon-192.png",
                        "sizes": "192x192",
                        "type": "image/png",
                        "purpose": "any maskable",
                    },
                    {
                        "src": f"{widget_base_path}/__ma_platform/icon-512.png",
                        "sizes": "512x512",
                        "type": "image/png",
                        "purpose": "any maskable",
                    },
                    {
                        "src": f"{widget_base_path}/resources/icon.svg",
                        "sizes": "any",
                        "type": "image/svg+xml",
                        "purpose": "any",
                    },
                ],
            }
            self._send_bytes(
                json.dumps(manifest_data, indent=2).encode("utf-8"),
                "application/manifest+json; charset=utf-8",
            )
            return

        if req_path.endswith("/__ma_platform/sw.js"):
            sw_code = (
                "self.addEventListener('install', () => self.skipWaiting());\n"
                "self.addEventListener('activate', (e) => e.waitUntil(self.clients.claim()));\n"
                "self.addEventListener('fetch', () => {});\n"
            )
            self._send_bytes(sw_code.encode("utf-8"), "application/javascript; charset=utf-8")
            return

        # 4. Uploaded Media Assets
        if "/__ma_platform/uploads/" in req_path:
            fname = Path(req_path.split("/__ma_platform/uploads/", 1)[1]).name
            target = (UPLOADS_DIR / fname).resolve()
            if target.is_file() and str(target).startswith(str(UPLOADS_DIR.resolve())):
                ctype = mimetypes.guess_type(str(target))[0] or "application/octet-stream"
                self._send_bytes(target.read_bytes(), ctype)
                return
            self._send_bytes(b"Not found", "text/plain", status=404)
            return

        # 5. Widget Route: /<WidgetName> or /<WidgetName>/<subpath>
        parts = [p for p in req_path.split("/") if p]
        if not parts:
            self._send_bytes(b"Not found", "text/plain", status=404)
            return

        if parts[0] in widgets:
            widget_folder = parts[0]
            subpath = "/".join(parts[1:])
        elif parts[0] in ("styles", "scripts", "resources") and widgets:
            # Fallback if a browser requests a relative asset without the widget prefix
            referer = self.headers.get("Referer", "")
            matched_folder = next((w for w in widgets if f"/{w}" in referer), next(iter(widgets.keys())))
            widget_folder = matched_folder
            subpath = "/".join(parts)
        else:
            self._send_bytes(b"Not found", "text/plain", status=404)
            return

        widget_dir = ROOT_DIR / widget_folder

        if not subpath or subpath == "index.html":
            profile_id = query.get("profile", "default")
            raw_html = (widget_dir / "index.html").read_text(encoding="utf-8")
            base_tag = f'<base href="./{widget_folder}/" />' if not req_path.endswith("/") and not subpath else ""
            bridge_src = f"./__ma_platform/bridge.js?widget={widget_folder}&profile={profile_id}"
            manifest_href = f"./__ma_platform/manifest.webmanifest?widget={widget_folder}&profile={profile_id}"
            pwa_tags = (
                f'<link rel="manifest" href="{manifest_href}" />\n'
                f'  <link rel="apple-touch-icon" href="./__ma_platform/icon-192.png" />\n'
                f'  <meta name="mobile-web-app-capable" content="yes" />\n'
                f'  <meta name="apple-mobile-web-app-capable" content="yes" />\n'
                f'  <meta name="apple-mobile-web-app-status-bar-style" content="black-translucent" />\n'
                f'  <meta name="apple-mobile-web-app-title" content="{widget_folder}" />\n'
                f'  <meta name="theme-color" content="#12091c" />'
            )
            injection = f"\n  {base_tag}\n  {pwa_tags}\n  <script src=\"{bridge_src}\"></script>"
            # Inject immediately after <head> so <base> applies to all <link rel="stylesheet"> tags in <head>
            if re.search(r"<head[^>]*>", raw_html, flags=re.IGNORECASE):
                modified_html = re.sub(
                    r"(<head[^>]*>)",
                    r"\1" + injection,
                    raw_html,
                    count=1,
                    flags=re.IGNORECASE,
                )
            else:
                modified_html = injection + raw_html
            self._send_bytes(modified_html.encode("utf-8"), "text/html; charset=utf-8")
            return

        target_file = (widget_dir / subpath).resolve()
        if not target_file.is_file() or not str(target_file).startswith(str(widget_dir.resolve())):
            self._send_bytes(b"Not found", "text/plain", status=404)
            return

        ctype = mimetypes.guess_type(str(target_file))[0] or "application/octet-stream"
        self._send_bytes(target_file.read_bytes(), ctype)

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        req_path = unquote(parsed.path)
        query = {k: v[0] for k, v in parse_qs(parsed.query).items() if v}

        widgets = discover_widgets()
        STORE.ensure_widget_profiles(widgets)

        if req_path.endswith("/__ma_platform/api/global"):
            body = json.loads(self._read_body().decode("utf-8") or "{}")
            for key in ("localServerUrl", "remoteId", "accessToken", "targetSpeaker", "defaultIngressTarget", "externalBaseUrl"):
                if key in body:
                    STORE.data["global"][key] = body[key]
            STORE.save()
            self._send_json({"ok": True, "global": STORE.data["global"]})
            return

        if req_path.endswith("/__ma_platform/api/profile"):
            body = json.loads(self._read_body().decode("utf-8") or "{}")
            widget_folder = body.get("widget", "")
            profile_id = body.get("profileId", "default")
            name = body.get("name", profile_id)
            values = body.get("values", {})
            if widget_folder not in widgets:
                self._send_json({"error": f"Unknown widget: {widget_folder}"}, status=404)
                return
            schema_defaults = dict(PLATFORM_LAYOUT_DEFAULTS)
            schema_defaults.update({k: v["default"] for k, v in widgets[widget_folder]["properties"].items()})
            existing = STORE.data["profiles"][widget_folder].get(profile_id, {})
            merged_values = dict(schema_defaults)
            merged_values.update(existing.get("values", {}))
            if isinstance(values, dict):
                merged_values.update(values)
            STORE.data["profiles"][widget_folder][profile_id] = {
                "id": profile_id,
                "name": name,
                "values": merged_values,
            }
            STORE.save()
            self._send_json({"ok": True, "profile": STORE.data["profiles"][widget_folder][profile_id]})
            return

        if req_path.endswith("/__ma_platform/api/upload"):
            raw_bytes = self._read_body()
            orig_name = Path(query.get("filename", "upload.bin")).name
            ext = Path(orig_name).suffix.lower() or ".bin"
            safe_name = f"media_{secrets.token_hex(6)}{ext}"
            dest = UPLOADS_DIR / safe_name
            dest.write_bytes(raw_bytes)
            self._send_json({"ok": True, "url": f"/__ma_platform/uploads/{safe_name}"})
            return

        if req_path.endswith("/__ma_platform/api/ha/pin"):
            body = json.loads(self._read_body().decode("utf-8") or "{}")
            url_path = re.sub(r"[^a-z0-9-]", "-", str(body.get("urlPath", "")).lower()).strip("-")
            if not url_path or "-" not in url_path:
                url_path = f"ma-{url_path or 'widget'}"

            widget_folder = body.get("widget", "MA-Roon")
            profile_id = body.get("profileId", "default")
            title = body.get("title", widget_folder)
            base_url = (body.get("baseUrl") or STORE.data["global"].get("externalBaseUrl") or "").rstrip("/")

            if url_path in STORE.data["haPins"]:
                try:
                    dashboards = ha_ws_call_sync([{"type": "lovelace/dashboards/list"}])[0] or []
                    for d in dashboards:
                        if d.get("url_path") == url_path:
                            ha_ws_call_sync([{"type": "lovelace/dashboards/delete", "dashboard_id": d["id"]}])
                except Exception as exc:
                    self._send_json({"error": str(exc)}, status=400)
                    return
                STORE.data["haPins"].pop(url_path, None)
                STORE.save()
                self._send_json({"ok": True, "pinned": False})
                return

            target_iframe_url = f"{base_url}/{widget_folder}" + (f"?profile={profile_id}" if profile_id != "default" else "")
            try:
                ha_ws_call_sync(
                    [
                        {
                            "type": "lovelace/dashboards/create",
                            "url_path": url_path,
                            "title": title,
                            "icon": "mdi:music-circle-outline",
                            "show_in_sidebar": True,
                            "require_admin": False,
                        },
                        {
                            "type": "lovelace/config/save",
                            "url_path": url_path,
                            "config": {
                                "views": [
                                    {
                                        "title": title,
                                        "path": "default_view",
                                        "panel": True,
                                        "cards": [
                                            {
                                                "type": "iframe",
                                                "url": target_iframe_url,
                                                "aspect_ratio": "100%",
                                            }
                                        ],
                                    }
                                ]
                            },
                        },
                    ]
                )
            except Exception as exc:
                self._send_json({"error": str(exc)}, status=400)
                return

            STORE.data["haPins"][url_path] = {
                "widget": widget_folder,
                "profileId": profile_id,
                "title": title,
                "url": target_iframe_url,
            }
            STORE.save()
            self._send_json({"ok": True, "pinned": True})
            return

        self._send_json({"error": "Not found"}, status=404)


class WidgetHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def run_server() -> None:
    discovered = discover_widgets()
    logger.info(
        "Starting Music Assistant Widgets Server on port %d (discovered widgets: %s)",
        PORT,
        ", ".join(discovered.keys()) or "none",
    )
    server = WidgetHTTPServer(("0.0.0.0", PORT), WidgetRequestHandler)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    run_server()
