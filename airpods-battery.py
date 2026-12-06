#!/usr/bin/env python3
"""
airpods-battery.py — batterie des AirPods dans une fenêtre façon macOS
(coins arrondis, boutons rouge / jaune / vert, jauges rondes animées).

Dépendances : sudo pacman -S python-bleak python-pyqt6
Lancer (SANS sudo) : python3 airpods-battery.py

Une icône apparaît dans la zone de notification (à côté du Bluetooth, de la
batterie...) : clic gauche = afficher / masquer la fenêtre, clic droit = menu.

Boutons : rouge = masquer (l'icône reste), vert = épingler, jaune = réduire.
Non épinglée, la fenêtre est un petit popup qui se ferme quand on clique ailleurs
(le jaune la masque). Épinglée, c'est une vraie fenêtre au premier plan, avec une
entrée dans la barre des tâches (le jaune la réduit). Glisse la fenêtre
n'importe où pour la déplacer.

Le codec audio en cours (AAC, SBC...) et le volume sont lus via `pactl` (PipeWire) :
la case ▾ à côté du codec permet d'en choisir un autre, et la barre violette règle
le volume des AirPods (clic, glisser ou molette).

Option : --hidden pour démarrer uniquement dans la zone de notification.
"""

import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
import os
import subprocess
import sys
import threading
import time

from bleak import BleakScanner
from PyQt6.QtCore import QEvent, QPointF, QRectF, Qt, QTimer
from PyQt6.QtGui import (QAction, QColor, QFont, QFontMetrics, QGuiApplication,
                         QIcon, QPainter, QPainterPath, QPen, QPixmap,
                         QPolygonF, QRegion)
from PyQt6.QtWidgets import QApplication, QMenu, QSystemTrayIcon, QWidget

VERSION = "1.8.5"  # à garder identique au badge du README

APPLE_ID = 0x004C
RSSI_MIN = -70       # ignore les AirPods trop loin
SCAN_SECONDS = 5     # durée d'un cycle de scan
STALE_AFTER = 30     # secondes sans signal avant de griser
CODEC_EVERY = 2      # secondes entre deux lectures du codec et du volume

state = {"info": None, "ts": 0.0, "error": None, "name": None, "mac": None,
         "codec": None, "codec_id": None, "codecs": [], "sink": None, "volume": None}
lock = threading.Lock()
pactl_executor = ThreadPoolExecutor(max_workers=1)
poller_wakeup = threading.Event()


# ---------- décodage BLE ----------
def pct(v):
    if v == 15:
        return None
    return 100 if v >= 10 else v * 10 + 5


def parse(data: bytes):
    i = 0
    while i + 1 < len(data):
        t, ln = data[i], data[i + 1]
        payload = data[i + 2 : i + 2 + ln]
        if t == 0x07 and len(payload) >= 6:
            status, pods, extra = payload[3], payload[4], payload[5]
            flip = (status & 0x20) == 0
            hi, lo = pods >> 4, pods & 0x0F
            left, right = (hi, lo) if flip else (lo, hi)
            flags = extra >> 4
            return {
                "left": (pct(left), bool(flags & (0x02 if flip else 0x01))),
                "right": (pct(right), bool(flags & (0x01 if flip else 0x02))),
                "case": (pct(extra & 0x0F), bool(flags & 0x04)),
            }
        i += 2 + ln
    return None


def get_rssi(device, adv):
    for obj in (adv, device):
        v = getattr(obj, "rssi", None)
        if isinstance(v, int):
            return v
    try:
        for item in adv.platform_data:
            if isinstance(item, dict) and "RSSI" in item:
                v = item["RSSI"]
                return int(getattr(v, "value", v))
    except Exception:
        pass
    return None


def find_airpods():
    """(adresse MAC, nom réel) des AirPods appairés, lus via bluetoothctl."""
    try:
        out = subprocess.run(["bluetoothctl", "devices"], capture_output=True,
                             text=True, timeout=4).stdout
        for line in out.splitlines():
            parts = line.split(" ", 2)
            if len(parts) == 3 and "airpods" in parts[2].lower():
                return parts[1], parts[2].strip()
    except Exception:
        pass
    return None, None


# ---------- audio Bluetooth : codec et volume (PipeWire, via pactl) ----------
CODEC_NAMES = {
    "sbc": "SBC", "1": "SBC",
    "sbc_xq": "SBC-XQ", "2": "SBC-XQ",
    "aac": "AAC", "4": "AAC",
    "aptx": "aptX", "8": "aptX",
    "aptx_hd": "aptX HD", "16": "aptX HD",
    "ldac": "LDAC", "32": "LDAC",
    "aptx_ll": "aptX LL", "64": "aptX LL",
    "faststream": "FastStream", "128": "FastStream",
    "lc3plus_hr": "LC3plus HR", "256": "LC3plus HR",
    "opus_05": "Opus", "opus": "Opus", "512": "Opus",
    "lc3": "LC3", "1024": "LC3",
    "msbc": "mSBC", "2048": "mSBC",
    "cvsd": "CVSD", "4096": "CVSD",
}
CODEC_TO_PIPEWIRE_ID = {
    "sbc": "1",
    "sbc_xq": "2",
    "aac": "4",
    "aptx": "8",
    "aptx_hd": "16",
    "ldac": "32",
    "aptx_ll": "64",
    "faststream": "128",
    "lc3plus_hr": "256",
    "opus_05": "512",
    "opus": "512",
    "lc3": "1024",
    "msbc": "2048",
    "cvsd": "4096",
}
PROFILE_NAMES = {"a2dp-sink": "A2DP", "headset-head-unit": "HFP"}
PACTL_ENV = {**os.environ, "LC_ALL": "C"}


def card_name(mac):
    return "bluez_card." + mac.upper().replace(":", "_")


def find_sink(mac):
    """Sink Bluetooth des AirPods : {'sink', 'codec', 'profile', 'volume'} ou None."""
    try:
        out = subprocess.run(["pactl", "-f", "json", "list", "sinks"],
                             capture_output=True, text=True,
                             timeout=4, env=PACTL_ENV).stdout
        sinks = json.loads(out)
    except Exception:
        return None

    for sink in sinks:
        props = sink.get("properties", {})
        addr = props.get("api.bluez5.address")
        codec = props.get("api.bluez5.codec")
        if not addr or not codec:
            continue
        if props.get("api.bluez5.connection") == "disconnected":
            continue
        desc = props.get("device.description", "")
        if mac:
            ok = addr.upper() == mac.upper()
        else:
            ok = "airpods" in desc.lower()
        if not ok:
            continue

        vol_pct = None
        for ch in sink.get("volume", {}).values():
            pct_str = ch.get("value_percent", "").rstrip("%")
            if pct_str.isdigit():
                vol_pct = int(pct_str)
                break

        return {
            "sink": sink.get("name"),
            "codec": codec,
            "profile": props.get("api.bluez5.profile"),
            "volume": vol_pct,
        }
    return None


def label_codec(codec, profile):
    name = CODEC_NAMES.get(str(codec).lower(), str(codec).upper())
    proto = PROFILE_NAMES.get(profile) if profile else None
    return f"{name} · {proto}" if proto else name


def list_codecs(mac):
    """Codecs proposés par la carte Bluetooth : liste de tuples (raw_id, label)."""
    if not mac:
        return []
    try:
        out = subprocess.run(["pactl", "send-message", f"/card/{card_name(mac)}/bluez",
                              "list-codecs"], capture_output=True, text=True,
                             timeout=4, env=PACTL_ENV).stdout
        data = json.loads(out)
    except Exception:
        return []

    result = []
    for d in data:
        if isinstance(d, dict):
            raw_id = d.get("name") if d.get("name") is not None else d.get("id")
            if raw_id is None:
                continue
            key = str(raw_id).strip().lower()
            label = d.get("description") or CODEC_NAMES.get(key, str(raw_id).upper())
            result.append((raw_id, label))
        elif d is not None:
            key = str(d).strip().lower()
            result.append((d, CODEC_NAMES.get(key, str(d).upper())))
    return result


def switch_codec(mac, codec_id):
    try:
        subprocess.run(["pactl", "send-message", f"/card/{card_name(mac)}/bluez",
                        "switch-codec", json.dumps(codec_id)],
                       capture_output=True, text=True, timeout=6, env=PACTL_ENV)
    except Exception:
        pass
    finally:
        poller_wakeup.set()


def set_volume(sink, percent):
    try:
        subprocess.run(["pactl", "set-sink-volume", sink, f"{int(percent)}%"],
                       capture_output=True, timeout=3, env=PACTL_ENV)
    except Exception:
        pass


def run_async(fn, *args):
    pactl_executor.submit(fn, *args)


def run_codec_poller():
    cache_key, cache_codecs = None, []
    while True:
        with lock:
            mac = state["mac"]
        if not mac:  # AirPods appairés après le lancement de l'appli
            mac, name = find_airpods()
            if mac:
                with lock:
                    state["mac"], state["name"] = mac, name
        sink = find_sink(mac)
        if sink:
            key = (mac, sink["profile"])
            if key != cache_key or not cache_codecs:  # liste relue seulement si besoin
                cache_key, cache_codecs = key, list_codecs(mac)
            codecs = cache_codecs
        else:
            cache_key, cache_codecs, codecs = None, [], []
        with lock:
            state["codec"] = label_codec(sink["codec"], sink["profile"]) if sink else None
            state["codec_id"] = sink["codec"] if sink else None
            state["codecs"] = codecs
            state["sink"] = sink["sink"] if sink else None
            state["volume"] = sink["volume"] if sink else None
        poller_wakeup.wait(CODEC_EVERY)
        poller_wakeup.clear()


# ---------- scan en arrière-plan ----------
async def scan_forever():
    while True:
        best = None

        def on_detect(device, adv):
            nonlocal best
            raw = adv.manufacturer_data.get(APPLE_ID)
            if not raw:
                return
            rssi = get_rssi(device, adv)
            if rssi is not None and rssi < RSSI_MIN:
                return
            info = parse(bytes(raw))
            if not info:
                return
            score = rssi if rssi is not None else -50
            if best is None or score > best[0]:
                best = (score, info)

        try:
            async with BleakScanner(detection_callback=on_detect):
                await asyncio.sleep(SCAN_SECONDS)
            with lock:
                state["error"] = None
                if best:
                    state["info"], state["ts"] = best[1], time.time()
        except Exception as e:
            with lock:
                state["error"] = str(e)
            await asyncio.sleep(5)


def run_scanner():
    mac, name = find_airpods()
    with lock:
        state["mac"], state["name"] = mac, name
    asyncio.run(scan_forever())


# ---------- couleurs ----------
RED = QColor(255, 69, 58)
GRAY = QColor(142, 142, 147)
PURPLE = QColor(191, 90, 242)  # barre de volume
LIGHTS = [QColor("#ff5f57"), QColor("#febc2e"), QColor("#28c840")]  # fermer, réduire, épingler
# dégradé de la jauge : plein = vert, puis jaune, orange, rouge quand ça descend
STOPS = [(0, (255, 69, 58)), (25, (255, 159, 10)), (50, (255, 214, 10)),
         (80, (48, 209, 88)), (100, (48, 209, 88))]


def level_color(v):
    v = max(0.0, min(100.0, v))
    for (a, ca), (b, cb) in zip(STOPS, STOPS[1:]):
        if v <= b:
            t = (v - a) / (b - a)
            return QColor(*[round(ca[i] + (cb[i] - ca[i]) * t) for i in range(3)])
    return QColor(*STOPS[-1][1])


ITEMS = [("Gauche", "left"), ("Boîtier", "case"), ("Droit", "right")]


MENU_QSS = """
QMenu { background-color: #2a2a2e; color: #f2f2f7; border: 1px solid #4a4a50; padding: 4px; }
QMenu::item { padding: 5px 22px 5px 14px; border-radius: 4px; }
QMenu::item:selected { background-color: #bf5af2; color: white; }
QMenu::item:disabled { color: #8e8e93; }
"""


# ---------- fenêtre façon macOS ----------
class Card(QWidget):
    W, H = 330, 246
    R = 12  # rayon des coins
    # non épinglée : popup sans entrée dans la barre des tâches
    # épinglée : vraie fenêtre au premier plan (réductible dans la barre des tâches)
    FLAGS_POPUP = Qt.WindowType.FramelessWindowHint | Qt.WindowType.Tool
    FLAGS_PINNED = Qt.WindowType.FramelessWindowHint | Qt.WindowType.WindowStaysOnTopHint

    def __init__(self):
        super().__init__()
        self.setWindowFlags(self.FLAGS_POPUP)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setMouseTracking(True)
        self.setWindowTitle("AirPods")
        self.setFixedSize(self.W, self.H)

        # masque arrondi : plus de carré flou autour de la fenêtre
        path = QPainterPath()
        path.addRoundedRect(QRectF(0, 0, self.W, self.H), self.R, self.R)
        self.setMask(QRegion(path.toFillPolygon().toPolygon()))

        self.pinned = False
        self.tray_ok = False
        self.last_auto_hide = 0.0
        self.hover = False
        self.disp = {"left": 0.0, "right": 0.0, "case": 0.0}  # valeurs animées
        self.info, self.age, self.err, self.name = None, None, None, None
        self.codec, self.codec_id, self.codecs, self.sink = None, None, [], None
        self.volume, self.vol_disp = None, 0.0
        self.vol_drag, self.vol_hold_until, self.vol_last_send = False, 0.0, 0.0
        self.menu_open, self.switching_until = False, 0.0
        self.on_volume_ui_change = None

        self.font_ = QFont()
        self.font_.setFamilies(["SF Pro Text", "Inter", "Noto Sans", "Sans Serif"])

        t = QTimer(self)
        t.timeout.connect(self.tick)
        t.start(33)

    def tick(self):
        with lock:
            info, ts, err, name, codec = (state["info"], state["ts"], state["error"],
                                          state["name"], state["codec"])
            codec_id, codecs, sink, volume = (state["codec_id"], state["codecs"],
                                              state["sink"], state["volume"])
        self.info, self.err, self.name, self.codec = info, err, name, codec
        self.codec_id, self.codecs, self.sink = codec_id, codecs, sink
        if not self.vol_drag and time.monotonic() > self.vol_hold_until:
            self.volume = volume
        target = self.volume if self.volume is not None else 0
        self.vol_disp = target if self.vol_drag else self.vol_disp + (target - self.vol_disp) * 0.25
        self.age = (time.time() - ts) if info else None
        for key in self.disp:
            target = (info[key][0] or 0) if info else 0
            self.disp[key] += (target - self.disp[key]) * 0.18
        self.update()

    @property
    def stale(self):
        return self.age is None or self.age > STALE_AFTER

    # -- boutons --
    def light_center(self, i):
        return QPointF(20 + i * 20, 19)

    def light_at(self, pos):
        for i in range(3):
            c = self.light_center(i)
            if (pos.x() - c.x()) ** 2 + (pos.y() - c.y()) ** 2 <= 8 ** 2:
                return i
        return None

    def group_rect(self):
        return QRectF(8, 7, 66, 24)

    # -- géométrie du codec et du volume --
    CODEC_Y = 158  # ligne du codec
    VOL_Y = 196    # centre de la barre de volume

    def _codec_text(self):
        if time.monotonic() < self.switching_until:
            return "Codec : changement…"
        return f"Codec : {self.codec}" if self.codec else "Codec : indisponible"

    def _codec_layout(self):
        """(police, texte, rectangle du texte, rectangle de la case ▾)."""
        cf = QFont(self.font_)
        cf.setPixelSize(12)
        text = self._codec_text()
        tw = QFontMetrics(cf).horizontalAdvance(text)
        has_box = bool(self.codec)
        x0 = (self.W - (tw + (30 if has_box else 0))) / 2
        text_rect = QRectF(x0, self.CODEC_Y, tw, 18)
        box = QRectF(x0 + tw + 8, self.CODEC_Y + 1, 22, 16) if has_box else QRectF()
        return cf, text, text_rect, box

    def vol_track(self):
        return QRectF(24, self.VOL_Y - 3, self.W - 90, 6)

    def vol_hit_rect(self):
        return QRectF(14, self.VOL_Y - 12, self.W - 80, 24)

    def _vol_from_x(self, x):
        t = self.vol_track()
        return max(0, min(100, round((x - t.x()) / t.width() * 100)))

    def _apply_volume(self, v, final=False):
        self.volume = v
        self.vol_hold_until = time.monotonic() + 2.0  # évite que la lecture le « remette »
        if self.on_volume_ui_change:
            self.on_volume_ui_change()
        now = time.monotonic()
        if self.sink and (final or now - self.vol_last_send > 0.08):
            self.vol_last_send = now
            run_async(set_volume, self.sink, v)

    def open_codec_menu(self):
        with lock:
            mac = state["mac"]
        menu = QMenu(self)
        menu.setStyleSheet(MENU_QSS)
        if not self.codecs:
            menu.addAction("Liste des codecs indisponible").setEnabled(False)
        else:
            cur_key = str(self.codec_id or "").lower()
            cur_num = CODEC_TO_PIPEWIRE_ID.get(cur_key, cur_key)
            for raw_id, label in self.codecs:
                act = menu.addAction(label)
                act.setCheckable(True)
                rid_str = str(raw_id).strip().lower()
                is_current = (rid_str == cur_key or rid_str == cur_num)
                act.setChecked(is_current)
                act.setData((raw_id, is_current))
        box = self._codec_layout()[3]
        self.menu_open = True
        chosen = menu.exec(self.mapToGlobal(box.bottomLeft().toPoint()))
        self.menu_open = False
        self.activateWindow()
        data = chosen.data() if chosen is not None else None
        if data and mac:
            raw_id, is_current = data
            if not is_current:
                self.switching_until = time.monotonic() + 3.0
                run_async(switch_codec, mac, raw_id)

    def wheelEvent(self, e):
        if self.sink and self.volume is not None and self.vol_hit_rect().contains(e.position()):
            step = 5 if e.angleDelta().y() > 0 else -5
            self._apply_volume(max(0, min(100, self.volume + step)), final=True)
        else:
            super().wheelEvent(e)

    def mouseReleaseEvent(self, e):
        if self.vol_drag:
            self.vol_drag = False
            if self.volume is not None:
                self._apply_volume(self.volume, final=True)

    def mouseMoveEvent(self, e):
        if self.vol_drag:
            self._apply_volume(self._vol_from_x(e.position().x()))
            return
        h = self.group_rect().contains(e.position())
        if h != self.hover:
            self.hover = h
            self.update()

    def leaveEvent(self, e):
        self.hover = False
        self.update()

    def event(self, e):
        if (e.type() == QEvent.Type.WindowDeactivate and self.tray_ok
                and not self.pinned):
            QTimer.singleShot(120, self._auto_hide)
        return super().event(e)

    def _auto_hide(self):
        if (self.isVisible() and not self.pinned and not self.menu_open
                and not self.isActiveWindow()):
            self.last_auto_hide = time.monotonic()
            self.hide()

    def set_pinned(self, pinned):
        self.pinned = pinned
        pos = self.pos()
        self.setWindowFlags(self.FLAGS_PINNED if pinned else self.FLAGS_POPUP)
        self.move(pos)
        self.show()
        self.raise_()
        self.activateWindow()

    def mousePressEvent(self, e):
        if e.button() != Qt.MouseButton.LeftButton:
            return
        i = self.light_at(e.position())
        if i == 0:
            self.hide() if self.tray_ok else QApplication.quit()
        elif i == 1:
            # épinglée = vraie fenêtre : on la réduit ; sinon (popup) on la masque
            self.showMinimized() if (self.pinned or not self.tray_ok) else self.hide()
        elif i == 2:
            self.set_pinned(not self.pinned)
        elif self.codec and self._codec_layout()[3].contains(e.position()):
            self.open_codec_menu()
        elif self.sink and self.vol_hit_rect().contains(e.position()):
            self.vol_drag = True
            self._apply_volume(self._vol_from_x(e.position().x()))
        elif self.windowHandle():
            self.windowHandle().startSystemMove()

    # -- dessin --
    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        W, H, R = self.W, self.H, self.R

        # corps
        body = QRectF(0, 0, W, H)
        path = QPainterPath()
        path.addRoundedRect(body, R, R)
        p.fillPath(path, QColor(32, 32, 35, 252))
        p.setPen(QPen(QColor(255, 255, 255, 38), 1))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawRoundedRect(body.adjusted(.5, .5, -.5, -.5), R, R)

        # titre = vrai nom des AirPods
        p.setPen(QPen(QColor(0, 0, 0, 90), 1))
        p.drawLine(QPointF(1, 38), QPointF(W - 1, 38))
        f = QFont(self.font_)
        f.setPixelSize(13)
        f.setWeight(QFont.Weight.DemiBold)
        p.setFont(f)
        title = self.name or "AirPods Pro"
        title = QFontMetrics(f).elidedText(title, Qt.TextElideMode.ElideRight, W - 150)
        p.setPen(QColor(255, 255, 255, 170))
        p.drawText(QRectF(0, 0, W, 38), Qt.AlignmentFlag.AlignCenter, title)

        # version de l'appli (en haut à droite)
        vnf = QFont(self.font_)
        vnf.setPixelSize(11)
        p.setFont(vnf)
        p.setPen(QColor(255, 255, 255, 95))
        p.drawText(QRectF(W - 72, 0, 58, 38),
                   Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                   f"v{VERSION}")

        # boutons rouge / jaune / vert
        for i, col in enumerate(LIGHTS):
            c = self.light_center(i)
            p.setPen(QPen(QColor(0, 0, 0, 40), 1))
            p.setBrush(col)
            p.drawEllipse(c, 6, 6)
            if i == 2 and self.pinned and not self.hover:
                p.setPen(Qt.PenStyle.NoPen)
                p.setBrush(QColor(0, 0, 0, 120))
                p.drawEllipse(c, 2, 2)
            if self.hover:
                p.setPen(QPen(QColor(0, 0, 0, 140), 1.4, Qt.PenStyle.SolidLine,
                              Qt.PenCapStyle.RoundCap))
                if i == 0:
                    p.drawLine(QPointF(c.x() - 2, c.y() - 2), QPointF(c.x() + 2, c.y() + 2))
                    p.drawLine(QPointF(c.x() - 2, c.y() + 2), QPointF(c.x() + 2, c.y() - 2))
                else:
                    p.drawLine(QPointF(c.x() - 2.5, c.y()), QPointF(c.x() + 2.5, c.y()))
                    if i == 2:
                        p.drawLine(QPointF(c.x(), c.y() - 2.5), QPointF(c.x(), c.y() + 2.5))

        # jauges rondes
        d, pw = 70, 7
        cell = W / 3
        cy = 38 + 20 + d / 2
        vf = QFont(self.font_)
        vf.setPixelSize(15)
        vf.setWeight(QFont.Weight.DemiBold)
        lf = QFont(self.font_)
        lf.setPixelSize(12)
        for n, (label, key) in enumerate(ITEMS):
            cx = cell * n + cell / 2
            value, charging = (self.info[key] if self.info else (None, False))
            no_value = value is None
            color = GRAY if (no_value or self.stale) else level_color(self.disp[key])

            r = QRectF(cx - d / 2 + pw / 2, cy - d / 2 + pw / 2, d - pw, d - pw)
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.setPen(QPen(QColor(255, 255, 255, 30), pw))
            p.drawEllipse(r)
            if not no_value and self.disp[key] > 0.3:
                p.setPen(QPen(color, pw, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
                p.drawArc(r, 90 * 16, -int(self.disp[key] * 3.6 * 16))

            # texte au centre
            text = "—" if no_value else f"{value}%"
            p.setFont(vf)
            p.setPen(QColor(255, 255, 255, 150 if (no_value or self.stale) else 240))
            dy = 5 if (charging and not no_value) else 0
            p.drawText(QRectF(cx - d / 2, cy - d / 2 + dy, d, d),
                       Qt.AlignmentFlag.AlignCenter, text)

            # éclair si ça charge
            if charging and not no_value:
                bx, by = cx - 4, cy - 21
                bolt = QPolygonF([QPointF(bx + 5, by), QPointF(bx, by + 7.5),
                                  QPointF(bx + 3.5, by + 7.5), QPointF(bx + 2.5, by + 13),
                                  QPointF(bx + 8, by + 5), QPointF(bx + 4.5, by + 5)])
                p.setPen(Qt.PenStyle.NoPen)
                p.setBrush(color)
                p.drawPolygon(bolt)

            # nom sous la jauge
            p.setFont(lf)
            p.setPen(QColor(255, 255, 255, 200))
            p.drawText(QRectF(cx - cell / 2, cy + d / 2 + 6, cell, 18),
                       Qt.AlignmentFlag.AlignCenter, label)

        # codec audio en cours + case pour en choisir un autre
        cf, ctext, trect, box = self._codec_layout()
        p.setFont(cf)
        p.setPen(QColor(255, 255, 255, 175 if self.codec else 100))
        p.drawText(trect, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, ctext)
        if self.codec:
            p.setPen(QPen(QColor(255, 255, 255, 60), 1))
            p.setBrush(QColor(255, 255, 255, 28))
            p.drawRoundedRect(box, 4, 4)
            p.setPen(QPen(QColor(255, 255, 255, 210), 1.6, Qt.PenStyle.SolidLine,
                          Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
            bx, by = box.x(), box.y()
            p.drawPolyline(QPolygonF([QPointF(bx + 7, by + 6), QPointF(bx + 11, by + 10),
                                      QPointF(bx + 15, by + 6)]))

        # volume : barre violette
        has_vol = self.sink is not None and self.volume is not None
        track = self.vol_track()
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(255, 255, 255, 30))
        p.drawRoundedRect(track, 3, 3)
        v = max(0.0, min(100.0, self.vol_disp))
        if has_vol:
            fw = track.width() * v / 100
            if fw > 0.5:
                p.setBrush(PURPLE)
                p.drawRoundedRect(QRectF(track.x(), track.y(), max(fw, 6), track.height()), 3, 3)
            p.setBrush(QColor(255, 255, 255))
            p.drawEllipse(QPointF(track.x() + fw, self.VOL_Y), 6, 6)
        p.setFont(lf)
        p.setPen(QColor(255, 255, 255, 200 if has_vol else 100))
        p.drawText(QRectF(W - 62, self.VOL_Y - 10, 40, 20),
                   Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                   f"{int(round(v))}%" if has_vol else "—")

        # état en bas
        if self.err:
            status, scol = f"Erreur Bluetooth : {self.err[:38]}", RED
        elif self.info is None:
            status, scol = "Recherche des AirPods… (ouvre le boîtier)", None
        elif self.stale:
            status, scol = f"Signal perdu depuis {int(self.age)} s", None
        else:
            status, scol = f"Mis à jour il y a {int(self.age)} s", None
        sf = QFont(self.font_)
        sf.setPixelSize(11)
        p.setFont(sf)
        p.setPen(scol or QColor(255, 255, 255, 105))
        p.drawText(QRectF(0, H - 28, W, 20), Qt.AlignmentFlag.AlignCenter, status)
        p.end()


# ---------- icône de la zone de notification ----------
def make_icon(value, stale):
    """Petit anneau coloré avec le niveau le plus bas des deux écouteurs."""
    pm = QPixmap(64, 64)
    pm.fill(Qt.GlobalColor.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    color = GRAY if (value is None or stale) else level_color(value)
    r = QRectF(6, 6, 52, 52)
    p.setBrush(Qt.BrushStyle.NoBrush)
    p.setPen(QPen(QColor(128, 128, 128, 90), 8))
    p.drawEllipse(r)
    if value is not None:
        p.setPen(QPen(color, 8, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        p.drawArc(r, 90 * 16, -int(value * 3.6 * 16))
    f = QFont()
    f.setBold(True)
    text = "–" if value is None else str(value)
    f.setPixelSize(26 if len(text) < 3 else 20)
    p.setFont(f)
    p.setPen(color)
    p.drawText(QRectF(0, 0, 64, 64), Qt.AlignmentFlag.AlignCenter, text)
    p.end()
    return QIcon(pm)


class Tray:
    def __init__(self, card):
        self.card = card
        self.key = None
        self.tray = QSystemTrayIcon()
        self.tray.setIcon(make_icon(None, True))
        self.tray.setToolTip("AirPods — recherche…")
        self.card.on_volume_ui_change = self.refresh

        menu = QMenu()
        act_show = QAction("Afficher / masquer", menu)
        act_show.triggered.connect(self.toggle)
        act_quit = QAction("Quitter", menu)
        act_quit.triggered.connect(QApplication.quit)
        menu.addAction(act_show)
        menu.addSeparator()
        menu.addAction(act_quit)
        self.menu = menu
        self.tray.setContextMenu(menu)
        self.tray.activated.connect(self.on_activated)
        self.tray.show()

        t = QTimer()
        t.timeout.connect(self.refresh)
        t.start(1000)
        self.timer = t

    def on_activated(self, reason):
        if reason == QSystemTrayIcon.ActivationReason.Trigger:
            self.toggle()

    def toggle(self):
        c = self.card
        if c.isMinimized():  # réduite dans la barre des tâches
            c.showNormal()
            c.raise_()
            c.activateWindow()
        elif c.isVisible():
            c.hide()
        elif time.monotonic() - c.last_auto_hide > 0.4:  # évite le « réouvre aussitôt »
            self.show_popup()

    def show_popup(self):
        c = self.card
        g = self.tray.geometry()
        has_geo = g.isValid() and not g.isEmpty()
        screen = (QGuiApplication.screenAt(g.center()) if has_geo else None) \
            or QGuiApplication.primaryScreen()
        sg = screen.availableGeometry()
        if has_geo:
            x = g.center().x() - c.W // 2
            y = g.bottom() + 8 if g.center().y() < sg.center().y() else g.top() - c.H - 8
        else:  # position inconnue : coin haut droit
            x, y = sg.right() - c.W - 12, sg.top() + 12
        x = max(sg.left() + 8, min(x, sg.right() - c.W - 8))
        y = max(sg.top() + 8, min(y, sg.bottom() - c.H - 8))
        c.move(x, y)
        c.show()
        c.raise_()
        c.activateWindow()

    def refresh(self):
        c = self.card
        info, stale = c.info, c.stale
        pods = [info[k][0] for k in ("left", "right") if info and info[k][0] is not None]
        low = min(pods) if pods else (info["case"][0] if info else None)
        key = (low, stale)
        if key != self.key:
            self.key = key
            self.tray.setIcon(make_icon(low, stale))

        name = c.name or "AirPods Pro"
        if info is None:
            tip = f"{name}\nRecherche…"
        else:
            def fmt(k):
                v, ch = info[k]
                return "?" if v is None else f"{v}%" + (" ⚡" if ch else "")
            tip = (f"{name}\nGauche {fmt('left')}\n"
                   f"Boîtier {fmt('case')}\n"
                   f"Droit {fmt('right')}")
            if c.sink is not None and c.volume is not None:
                tip += f"\nVolume {int(round(c.volume))}%"
            if stale:
                tip += "\n(signal perdu)"
        self.tray.setToolTip(tip)


def main():
    threading.Thread(target=run_scanner, daemon=True).start()
    threading.Thread(target=run_codec_poller, daemon=True).start()
    app = QApplication(sys.argv)
    app.setApplicationName("AirPods")
    app.setDesktopFileName("airpods-battery")
    app.setQuitOnLastWindowClosed(False)

    card = Card()
    card.tray_ok = QSystemTrayIcon.isSystemTrayAvailable()
    tray = Tray(card) if card.tray_ok else None
    if "--hidden" not in sys.argv or tray is None:
        if tray:
            QTimer.singleShot(400, tray.show_popup)  # laisse l'icône s'enregistrer
        else:
            card.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()