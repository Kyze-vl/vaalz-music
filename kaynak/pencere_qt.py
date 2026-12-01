#!/usr/bin/env python3
"""Vaalz Music - Linux uygulama penceresi (Qt WebEngine) + Yerel MPRIS2 & Arka Plan Kontrolu.

Kullanim:
  python3 pencere_qt.py <url> <profil_klasoru> [simge.png] [--gizli] [--otocal]
  python3 pencere_qt.py --komut <show|hide|toggle|play|playpause|next|prev|seek:SN|vol:YUZDE|quit>
"""
import json
import os
import sys
import time
import urllib.request

# Chromium'un jenerik MPRIS kaydini kapatip kendi ozel org.mpris.MediaPlayer2.VaalzMusic servisimizi sunuyoruz
os.environ["QTWEBENGINE_CHROMIUM_FLAGS"] = "--autoplay-policy=no-user-gesture-required --disable-features=HardwareMediaKeyHandling --enable-blink-features=MiddleClickAutoscroll"

from PySide6.QtCore import QUrl, QSettings, QByteArray, QTimer, QObject, Property, Slot, Signal, ClassInfo, Qt, QMetaType
from PySide6.QtDBus import QDBusConnection, QDBusAbstractAdaptor, QDBusObjectPath, QDBusMessage, QDBusArgument
from PySide6.QtGui import QDesktopServices, QIcon, QImage
from PySide6.QtNetwork import QLocalServer, QLocalSocket
from PySide6.QtWidgets import QApplication, QMainWindow
from PySide6.QtWebEngineCore import QWebEnginePage, QWebEngineProfile, QWebEngineSettings
from PySide6.QtWebEngineWidgets import QWebEngineView

IPC_AD = "vaalz-music-ipc"
MPRIS_BUS = "org.mpris.MediaPlayer2.VaalzMusic"
MPRIS_PATH = "/org/mpris/MediaPlayer2"
STATE_PREFIX = "__VAALZ_MPRIS__:"
LAST_TRACK_PATH = os.path.expanduser("~/.local/share/notchpixel-kde/vaalz-last-track.json")


def _runtime_dir():
    return os.environ.get("XDG_RUNTIME_DIR") or "/tmp"


def _pid_yolu():
    return os.path.join(_runtime_dir(), "vaalz-music-qt.pid")


def _live_state_yolu():
    return os.path.join(_runtime_dir(), "vaalz-live-state.json")


def ipc_gonder(komut: str, timeout_ms: int = 450) -> bool:
    soket = QLocalSocket()
    soket.connectToServer(IPC_AD)
    if not soket.waitForConnected(timeout_ms):
        return False
    soket.write((komut + "\n").encode("utf-8"))
    soket.flush()
    soket.waitForBytesWritten(timeout_ms)
    soket.disconnectFromServer()
    return True


def yerel_mi(url: QUrl) -> bool:
    return url.scheme() in ("http", "https") and url.host() in ("127.0.0.1", "localhost")


def _indirilenler(proje_kok: str) -> str:
    """veri/config.json'daki indirilenler klasoru (ayarlardan degistirilmis olabilir); yoksa varsayilan."""
    try:
        with open(os.path.join(proje_kok, "veri", "config.json"), encoding="utf-8") as f:
            yol = json.load(f).get("indirilenler") or ""
        if yol and os.path.isdir(yol):
            return yol
    except (OSError, ValueError):
        pass
    return os.path.join(proje_kok, "Indirilenler")


def _kapak_yerel_url(proje_kok: str, parca_id: str, sunucu_url: str) -> str:
    if not parca_id:
        return ""
    kapak = os.path.join(_indirilenler(proje_kok), ".vaalzmusic", "kapaklar", f"{parca_id}.jpg")
    if os.path.isfile(kapak):
        return QUrl.fromLocalFile(kapak).toString()
    return f"{sunucu_url}/api/kapak/{parca_id}"


_RENK_ONBELLEK = {}


def _kapak_renk_hs(art_url: str):
    if not art_url:
        return (35.0, 38.0)
    if art_url in _RENK_ONBELLEK:
        return _RENK_ONBELLEK[art_url]
    yol = QUrl(art_url).toLocalFile() if art_url.startswith("file://") else ""
    if not yol or not os.path.isfile(yol):
        return (35.0, 38.0)
    img = QImage(yol)
    if img.isNull():
        return (35.0, 38.0)
    img = img.scaled(24, 24, Qt.AspectRatioMode.IgnoreAspectRatio, Qt.TransformationMode.FastTransformation)
    rr = gg = bb = w = 0.0
    for y in range(img.height()):
        for x in range(img.width()):
            c = img.pixelColor(x, y)
            r, g, b = float(c.red()), float(c.green()), float(c.blue())
            mx = max(r, g, b)
            mn = min(r, g, b)
            sat = (mx - mn) / mx if mx > 0 else 0.0
            k = sat * sat * (mx / 255.0) + 0.02
            rr += r * k
            gg += g * k
            bb += b * k
            w += k
    if w <= 0:
        return (35.0, 38.0)
    rr /= w; gg /= w; bb /= w
    mx, mn = max(rr, gg, bb), min(rr, gg, bb)
    dd = mx - mn
    sat = dd / mx if mx > 0 else 0.0
    if sat < 0.14 or dd <= 0:
        res = (35.0, 38.0)
    else:
        if mx == rr:
            h = ((gg - bb) / dd) % 6.0
        elif mx == gg:
            h = (bb - rr) / dd + 2.0
        else:
            h = (rr - gg) / dd + 4.0
        h = (h * 60.0 + 360.0) % 360.0
        res = (round(h, 1), round(max(30.0, min(68.0, sat * 100.0)), 1))
    _RENK_ONBELLEK[art_url] = res
    return res


# ==============================================================================
# Native MPRIS2 DBus Service: org.mpris.MediaPlayer2.VaalzMusic
# ==============================================================================
def _properties_changed(arayuz: str, degisen: dict):
    """org.freedesktop.DBus.Properties.PropertiesChanged (sa{sv}as) sinyali.
    Properties arayuzu icin ayri adaptor KULLANMA: Qt'nin yerlesik Get/GetAll'unu golgeler, KDE hicbir ozelligi okuyamaz."""
    msj = QDBusMessage.createSignal(MPRIS_PATH, "org.freedesktop.DBus.Properties", "PropertiesChanged")
    bos = QDBusArgument()
    bos.beginArray(QMetaType.Type.QString)
    bos.endArray()
    msj.setArguments([arayuz, degisen, bos])
    QDBusConnection.sessionBus().send(msj)


@ClassInfo({"D-Bus Interface": "org.mpris.MediaPlayer2"})
class MprisRootAdaptor(QDBusAbstractAdaptor):
    def __init__(self, parent, pencere):
        super().__init__(parent)
        self._p = pencere

    @Property(bool, constant=True)
    def CanQuit(self):
        return True

    @Property(bool, constant=True)
    def CanRaise(self):
        return True

    @Property(bool, constant=True)
    def HasTrackList(self):
        return False

    @Property(str, constant=True)
    def Identity(self):
        return "Vaalz Music"

    @Property(str, constant=True)
    def DesktopEntry(self):
        return "vaalz-music"

    @Property("QStringList", constant=True)
    def SupportedUriSchemes(self):
        return ["file", "http", "https"]

    @Property("QStringList", constant=True)
    def SupportedMimeTypes(self):
        return ["audio/mpeg", "audio/ogg", "audio/opus", "audio/flac", "audio/mp4"]

    @Slot()
    def Raise(self):
        self._p.ipc_isle("show")

    @Slot()
    def Quit(self):
        self._p.ipc_isle("quit")


@ClassInfo({"D-Bus Interface": "org.mpris.MediaPlayer2.Player"})
class MprisPlayerAdaptor(QDBusAbstractAdaptor):
    Seeked = Signal("qlonglong")

    def __init__(self, parent, pencere):
        super().__init__(parent)
        self._p = pencere
        self._status = "Stopped"
        self._meta = {
            "mpris:trackid": QDBusObjectPath("/com/vaalz/music/track/none"),
        }
        self._pos_us = 0
        self._pos_ts = time.monotonic()
        self._dur_us = 0
        self._volume = 1.0

    def guncelle(self, veri: dict, proje_kok: str, sunucu_url: str):
        changed = {}
        yeni_status = "Playing" if veri.get("playing") else ("Paused" if veri.get("id") else "Stopped")
        if yeni_status != self._status:
            self._status = yeni_status
            changed["PlaybackStatus"] = yeni_status

        parca_id = veri.get("id") or ""
        dur_sn = max(0.0, float(veri.get("dur") or 0.0))
        pos_sn = max(0.0, float(veri.get("pos") or 0.0))
        dur_us = int(dur_sn * 1_000_000)
        pos_us = int(pos_sn * 1_000_000)
        self._dur_us = dur_us
        self._pos_us = pos_us
        self._pos_ts = time.monotonic()
        if "vol" in veri:
            try:
                self._volume = float(veri["vol"])
            except Exception:
                pass

        art_url = _kapak_yerel_url(proje_kok, parca_id, sunucu_url) if veri.get("kapak", True) else ""
        safe_id = "".join(c if c.isalnum() else "_" for c in (parca_id or "none"))
        yeni_meta = {
            "mpris:trackid": QDBusObjectPath(f"/com/vaalz/music/track/{safe_id}"),
            "mpris:length": dur_us,
            "xesam:title": str(veri.get("title") or ""),
            "xesam:artist": [str(veri.get("artist") or "")] if veri.get("artist") else [],
            "xesam:album": str(veri.get("album") or ""),
            "mpris:artUrl": art_url,
        }
        meta_degisti = (yeni_meta != self._meta)
        if meta_degisti:
            self._meta = yeni_meta
            changed["Metadata"] = yeni_meta

        acc_h, acc_s = _kapak_renk_hs(art_url)

        # Write RAM tmpfs live state for instant <0.5ms NotchBridge inotify sync!
        live_payload = {
            "running": True,
            "pid": os.getpid(),
            "id": parca_id,
            "title": veri.get("title") or "",
            "artist": veri.get("artist") or "",
            "album": veri.get("album") or "",
            "artUrl": art_url,
            "accentH": acc_h,
            "accentS": acc_s,
            "playing": bool(veri.get("playing")),
            "pos": pos_sn,
            "dur": dur_sn,
            "vol": float(veri.get("vol", 1.0)),
            "audioVol": float(veri.get("audioVol", 1.0)),
            "gainVal": float(veri.get("gainVal", -1.0)),
            "ctxState": str(veri.get("ctxState", "")),
            "ts": time.time(),
        }
        try:
            tmp = _live_state_yolu() + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(live_payload, f, ensure_ascii=False)
            os.replace(tmp, _live_state_yolu())
        except OSError:
            pass

        # Persist last track on disk when song changes
        if meta_degisti and parca_id:
            try:
                os.makedirs(os.path.dirname(LAST_TRACK_PATH), exist_ok=True)
                with open(LAST_TRACK_PATH, "w", encoding="utf-8") as f:
                    json.dump({
                        "id": parca_id,
                        "title": veri.get("title") or "",
                        "artist": veri.get("artist") or "",
                        "album": veri.get("album") or "",
                        "artUrl": art_url,
                        "accentH": acc_h,
                        "accentS": acc_s,
                        "length": dur_us,
                    }, f, ensure_ascii=False)
            except OSError:
                pass

        if changed:
            _properties_changed("org.mpris.MediaPlayer2.Player", changed)
        if veri.get("seeked"):
            self.Seeked.emit(pos_us)

    @Property(str)
    def PlaybackStatus(self):
        return self._status

    @Property(str)
    def LoopStatus(self):
        return "None"

    @Property(float)
    def Rate(self):
        return 1.0

    @Property(bool)
    def Shuffle(self):
        return False

    @Property("QVariantMap")
    def Metadata(self):
        return self._meta

    @Property(float)
    def Volume(self):
        return self._volume

    @Volume.setter
    def Volume(self, v):
        v = max(0.0, min(2.0, float(v)))
        self._volume = v
        self._p.ipc_isle(f"vol:{int(round(v * 100))}")

    @Property("qlonglong")
    def Position(self):
        if self._status == "Playing":
            gecen = int((time.monotonic() - self._pos_ts) * 1_000_000)
            p = self._pos_us + gecen
            return min(self._dur_us, p) if self._dur_us > 0 else p
        return self._pos_us

    @Property(float, constant=True)
    def MinimumRate(self):
        return 1.0

    @Property(float, constant=True)
    def MaximumRate(self):
        return 1.0

    @Property(bool, constant=True)
    def CanGoNext(self):
        return True

    @Property(bool, constant=True)
    def CanGoPrevious(self):
        return True

    @Property(bool, constant=True)
    def CanPlay(self):
        return True

    @Property(bool, constant=True)
    def CanPause(self):
        return True

    @Property(bool, constant=True)
    def CanSeek(self):
        return True

    @Property(bool, constant=True)
    def CanControl(self):
        return True

    @Slot()
    def Next(self):
        self._p.ipc_isle("next")

    @Slot()
    def Previous(self):
        self._p.ipc_isle("prev")

    @Slot()
    def Pause(self):
        self._p.js_calistir("if (typeof durdurHepsi === 'function') durdurHepsi(); else if (typeof audio !== 'undefined') audio.pause();")

    @Slot()
    def PlayPause(self):
        self._p.ipc_isle("playpause")

    @Slot()
    def Stop(self):
        self.Pause()

    @Slot()
    def Play(self):
        self._p.ipc_isle("play")

    @Slot("qlonglong")
    def Seek(self, offset_us):
        hedef_sn = max(0.0, (self.Position + offset_us) / 1_000_000.0)
        self._p.ipc_isle(f"seek:{hedef_sn:.3f}")

    @Slot(QDBusObjectPath, "qlonglong")
    def SetPosition(self, track_id, pos_us):
        hedef_sn = max(0.0, pos_us / 1_000_000.0)
        self._pos_us = max(0, pos_us)
        self._pos_ts = time.monotonic()
        self._p.ipc_isle(f"seek:{hedef_sn:.3f}")
        self.Seeked.emit(self._pos_us)


class Sayfa(QWebEnginePage):
    def __init__(self, profil, parent, durum_callback):
        super().__init__(profil, parent)
        self._durum_cb = durum_callback

    def javaScriptConsoleMessage(self, level, message, lineNumber, sourceID):
        if message.startswith(STATE_PREFIX):
            try:
                veri = json.loads(message[len(STATE_PREFIX):])
                self._durum_cb(veri)
            except Exception:
                pass
            return
        super().javaScriptConsoleMessage(level, message, lineNumber, sourceID)

    def acceptNavigationRequest(self, url, tur, ana_cerceve):
        if ana_cerceve and not yerel_mi(url) and url.scheme() not in ("about", "data", "blob"):
            QDesktopServices.openUrl(url)
            return False
        return super().acceptNavigationRequest(url, tur, ana_cerceve)

    def createWindow(self, tur):
        gecici = QWebEnginePage(self.profile(), self)
        gecici.urlChanged.connect(lambda u: (QDesktopServices.openUrl(u), gecici.deleteLater()))
        return gecici


class Pencere(QMainWindow):
    def __init__(self, url, profil_yolu, simge, otocal=False):
        super().__init__()
        self._url = url.rstrip("/")
        self._proje_kok = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        self._otocal_bekliyor = otocal
        self.setWindowTitle("Vaalz Music")
        if simge and os.path.exists(simge):
            self.setWindowIcon(QIcon(simge))

        # Native MPRIS2 DBus object (with typed PropertiesChanged adaptor!)
        self._mpris_host = QObject(self)
        self._mpris_root = MprisRootAdaptor(self._mpris_host, self)
        self._mpris_player = MprisPlayerAdaptor(self._mpris_host, self)
        bus = QDBusConnection.sessionBus()
        bus.registerObject(MPRIS_PATH, self._mpris_host)
        bus.registerService(MPRIS_BUS)

        profil = QWebEngineProfile("vaalz-music", self)
        profil.setPersistentStoragePath(os.path.join(profil_yolu, "depo"))
        profil.setCachePath(os.path.join(profil_yolu, "onbellek"))
        profil.setHttpCacheMaximumSize(20 * 1024 * 1024)
        profil.downloadRequested.connect(self.indirme)

        self.gorunum = QWebEngineView(self)
        sayfa = Sayfa(profil, self.gorunum, self._durum_geldi)
        ayar = sayfa.settings()
        ayar.setAttribute(QWebEngineSettings.WebAttribute.PlaybackRequiresUserGesture, False)
        ayar.setAttribute(QWebEngineSettings.WebAttribute.LocalStorageEnabled, True)
        ayar.setAttribute(QWebEngineSettings.WebAttribute.FullScreenSupportEnabled, True)
        sayfa.fullScreenRequested.connect(lambda istek: (istek.accept(),
                                                        self.showFullScreen() if istek.toggleOn() else self.showNormal()))
        sayfa.titleChanged.connect(lambda t: self.setWindowTitle(t or "Vaalz Music"))
        self.gorunum.setPage(sayfa)
        sayfa.loadFinished.connect(self._yuklendi)
        self.gorunum.setUrl(QUrl(url))
        self.setCentralWidget(self.gorunum)

        self.ayarlar = QSettings(os.path.join(profil_yolu, "pencere.ini"), QSettings.Format.IniFormat)
        geo = self.ayarlar.value("geometri")
        if isinstance(geo, QByteArray) and not geo.isEmpty():
            self.restoreGeometry(geo)
        else:
            self.resize(1360, 840)

    def js_calistir(self, js: str):
        self.gorunum.page().runJavaScript(js)

    def _durum_geldi(self, veri: dict):
        self._mpris_player.guncelle(veri, self._proje_kok, self._url)

    def _mpris_koprusu_kur(self):
        js = f"""
        (function() {{
            if (window.__vaalzMprisHooked) return;
            window.__vaalzMprisHooked = true;
            var lastKey = "";
            window.__vaalzEmitState = function(force) {{
                try {{
                    if (typeof S === "undefined" || typeof audio === "undefined") return;
                    var id = (S.queue && S.queue[S.qi]) ? S.queue[S.qi] : "";
                    var t = (id && typeof T === "function") ? T(id) : null;
                    var payload = {{
                        id: id || "",
                        title: t ? (t.title || "") : "",
                        artist: t ? (t.artist || "") : "",
                        album: t ? (t.album || "") : "",
                        kapak: t ? !!t.kapak : false,
                        playing: !audio.paused && !audio.ended,
                        pos: isFinite(audio.currentTime) ? audio.currentTime : 0,
                        dur: (isFinite(audio.duration) && audio.duration > 0) ? audio.duration : (t && t.sure ? t.sure : 0),
                        vol: (typeof V !== "undefined") ? V : audio.volume,
                        audioVol: audio.volume,
                        gainVal: (typeof gainN !== "undefined" && gainN) ? gainN.gain.value : -1,
                        ctxState: (typeof ctx !== "undefined" && ctx) ? ctx.state : "none",
                        seeked: !!force
                    }};
                    var key = payload.id + "|" + payload.playing + "|" + Math.round(payload.dur) + "|" + Math.round(payload.vol * 100);
                    if (force || key !== lastKey) {{
                        lastKey = key;
                        console.debug({json.dumps(STATE_PREFIX)} + JSON.stringify(payload));
                    }}
                }} catch(e) {{}}
            }};
            function bagla() {{
                if (typeof ELEM === "undefined") {{ setTimeout(bagla, 200); return; }}
                ELEM.forEach(function(el) {{
                    ["play", "playing", "pause", "ended", "loadedmetadata", "durationchange", "volumechange"].forEach(function(ev) {{
                        el.addEventListener(ev, function() {{ if (el === audio) window.__vaalzEmitState(false); }});
                    }});
                    el.addEventListener("seeked", function() {{ if (el === audio) window.__vaalzEmitState(true); }});
                }});
                setTimeout(function() {{ window.__vaalzEmitState(true); }}, 450);
                setTimeout(function() {{ window.__vaalzEmitState(true); }}, 1200);
            }}
            bagla();
        }})();
        """
        self.js_calistir(js)

    def _yuklendi(self, ok):
        if not ok:
            return
        self._mpris_koprusu_kur()
        if self._otocal_bekliyor:
            self._otocal_bekliyor = False
            QTimer.singleShot(600, self.cal_baslat)

    def cal_baslat(self):
        js = """
        (function dene(n) {
            if (typeof audio !== 'undefined' && typeof S !== 'undefined' && typeof L !== 'undefined' && L.tracks && Object.keys(L.tracks).length > 0) {
                if (!audio.paused) { if (window.__vaalzEmitState) window.__vaalzEmitState(true); return; }
                if (S.queue && S.queue.length > 0) {
                    if (audio.getAttribute('src')) {
                        if (typeof sesZinciri === 'function') sesZinciri();
                        var basla = function() {
                            if (typeof sesUygula === 'function') sesUygula();
                            if (typeof normUygula === 'function') normUygula();
                            audio.play().then(function() {
                                if (window.__vaalzEmitState) window.__vaalzEmitState(true);
                            }).catch(function() {});
                        };
                        if (typeof ctx !== 'undefined' && ctx && ctx.state === 'suspended') {
                            ctx.resume().then(basla).catch(basla);
                        } else {
                            basla();
                        }
                        return;
                    } else if (n >= 4 && typeof calIndex === 'function') {
                        calIndex(true, 0);
                        return;
                    }
                } else if (n >= 6) {
                    var ids = Object.keys(L.tracks).filter(function(k) { return L.tracks[k] && L.tracks[k].var; });
                    if (ids.length > 0 && typeof kuyrukKur === 'function') {
                        kuyrukKur(ids, ids[0], null, undefined, true);
                        return;
                    }
                }
            }
            if (n < 35) setTimeout(function() { dene(n + 1); }, 220);
        })(0);
        """
        self.js_calistir(js)

    def ipc_isle(self, komut: str):
        k = komut.strip()
        kl = k.lower()
        if kl == "show":
            self.showNormal()
            self.raise_()
            self.activateWindow()
        elif kl == "hide":
            self.hide()
        elif kl == "toggle":
            if self.isVisible() and not self.isMinimized():
                self.hide()
            else:
                self.showNormal()
                self.raise_()
                self.activateWindow()
        elif kl == "play":
            self.cal_baslat()
        elif kl == "playpause":
            self.js_calistir("""
                if (typeof audio !== 'undefined') {
                    if (audio.paused) {
                        if (typeof sesZinciri === 'function') sesZinciri();
                        var basla = function() {
                            if (typeof sesUygula === 'function') sesUygula();
                            if (typeof normUygula === 'function') normUygula();
                            if (S.queue && S.queue.length) {
                                if (!audio.getAttribute('src') && typeof calIndex === 'function') calIndex(true, 0);
                                else audio.play().then(function(){ if (window.__vaalzEmitState) window.__vaalzEmitState(true); }).catch(function(){});
                            }
                        };
                        if (typeof ctx !== 'undefined' && ctx && ctx.state === 'suspended') ctx.resume().then(basla).catch(basla);
                        else basla();
                    } else if (typeof durdurHepsi === 'function') {
                        durdurHepsi();
                        if (window.__vaalzEmitState) window.__vaalzEmitState(true);
                    } else {
                        audio.pause();
                        if (window.__vaalzEmitState) window.__vaalzEmitState(true);
                    }
                }
            """)
        elif kl == "next":
            self.js_calistir("if (typeof sonraki === 'function') sonraki(false);")
        elif kl == "prev":
            self.js_calistir("if (typeof onceki === 'function') onceki();")
        elif kl.startswith("seek:"):
            try:
                sn = max(0.0, float(k.split(":", 1)[1]))
                self._mpris_player._pos_us = int(sn * 1_000_000)
                self._mpris_player._pos_ts = time.monotonic()
                self.js_calistir(f"if (typeof audio !== 'undefined' && isFinite(audio.duration)) {{ audio.currentTime = Math.min(audio.duration, {sn:.3f}); if (typeof dalgaCiz === 'function') dalgaCiz(); if (window.__vaalzEmitState) window.__vaalzEmitState(true); }}")
            except ValueError:
                pass
        elif kl.startswith("vol:"):
            try:
                yuz = max(0, min(200, int(float(k.split(":", 1)[1]))))
                self.js_calistir(f"if (typeof sesUygula === 'function') {{ V = {yuz / 100.0:.3f}; sessizMi = false; sesUygula(); if (window.__vaalzEmitState) window.__vaalzEmitState(true); }}")
            except ValueError:
                pass
        elif kl == "quit":
            self.js_calistir("try { if (typeof oturumKaydet === 'function' && typeof audio !== 'undefined') oturumKaydet(audio.currentTime); } catch(e) {}")
            self.ayarlar.setValue("geometri", self.saveGeometry())
            try:
                urllib.request.urlopen(f"{self._url}/api/kapat", timeout=0.6)
            except Exception:
                pass
            QTimer.singleShot(120, QApplication.instance().quit)

    def indirme(self, istek):
        hedef = os.path.join(os.path.expanduser("~"), "İndirilenler")
        if not os.path.isdir(hedef):
            hedef = os.path.expanduser("~")
        istek.setDownloadDirectory(hedef)
        istek.accept()

    def closeEvent(self, olay):
        self.ayarlar.setValue("geometri", self.saveGeometry())
        super().closeEvent(olay)


def main():
    args = sys.argv[1:]
    if len(args) >= 2 and args[0] == "--komut":
        app = QApplication([sys.argv[0]])
        ok = ipc_gonder(args[1])
        sys.exit(0 if ok else 1)

    gizli = "--gizli" in args
    otocal = "--otocal" in args
    konumsal = [a for a in args if not a.startswith("--")]
    if len(konumsal) < 2:
        sys.exit("kullanim: pencere_qt.py <url> <profil_klasoru> [simge.png] [--gizli] [--otocal]")
    url, profil_yolu = konumsal[0], konumsal[1]
    simge = konumsal[2] if len(konumsal) > 2 else ""
    os.makedirs(profil_yolu, exist_ok=True)

    app = QApplication([sys.argv[0]])
    app.setApplicationName("VaalzMusic")
    app.setApplicationDisplayName("Vaalz Music")
    app.setDesktopFileName("vaalz-music")
    app.setQuitOnLastWindowClosed(not gizli)

    if ipc_gonder("play" if (gizli and otocal) else ("hide" if gizli else "show")):
        sys.exit(0)

    QLocalServer.removeServer(IPC_AD)
    sunucu = QLocalServer(app)
    sunucu.listen(IPC_AD)

    pencere = Pencere(url, profil_yolu, simge, otocal=otocal)

    def yeni_baglanti():
        while sunucu.hasPendingConnections():
            s = sunucu.nextPendingConnection()
            def oku(sock=s):
                veri = bytes(sock.readAll()).decode("utf-8", errors="ignore")
                for satir in veri.splitlines():
                    if satir.strip():
                        pencere.ipc_isle(satir)
                sock.close()
                sock.deleteLater()
            s.readyRead.connect(oku)

    sunucu.newConnection.connect(yeni_baglanti)

    pid_yolu = _pid_yolu()
    try:
        with open(pid_yolu, "w") as pf:
            pf.write(str(os.getpid()))
    except OSError:
        pass

    def temizle():
        try:
            QDBusConnection.sessionBus().unregisterService(MPRIS_BUS)
            sunucu.close()
            QLocalServer.removeServer(IPC_AD)
            for yol in (pid_yolu, _live_state_yolu()):
                if os.path.exists(yol):
                    os.remove(yol)
        except Exception:
            pass

    app.aboutToQuit.connect(temizle)

    if not gizli:
        pencere.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
