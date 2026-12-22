# -*- coding: utf-8 -*-
"""Kamerka - nadawanie na zywo na kilku portalach naraz."""
import base64
import collections
import ctypes
import hashlib
import html
import json
import os
import queue
import sys
import threading
import time
import urllib.parse
import urllib.request
import webbrowser
from fractions import Fraction

os.environ.setdefault("OPENCV_VIDEOIO_MSMF_ENABLE_HW_TRANSFORMS", "0")
os.environ.setdefault("OPENCV_FFMPEG_CAPTURE_OPTIONS", "rtsp_transport;tcp|fflags;nobuffer")

import cv2
import numpy as np

VERSION = "1.5"
REPO = "bari12pl/Kamerka"
APP = "Kamerka"
CAM_NAME = "Kamerka"          # tak nazywa sie kamera widoczna w przegladarce
WINDOWS = sys.platform == "win32"

RESOLUTIONS = [("1080p  (1920 × 1080)", 1920, 1080),
               ("720p  (1280 × 720)", 1280, 720),
               ("540p  (960 × 540)", 960, 540)]
FPS = [25, 30, 50, 60]

DEFAULTS = {
    "camera": "", "camera_name": "", "wifi": "",
    "height": 1080, "fps": 30,
    "fill": True, "mirror": False,
    "brightness": 0, "contrast": 0, "saturation": 0,
    "break_text": "Zaraz wracam",
    "mic": "default", "mic_muted": "",
    "bitrate": 0, "audio_delay": 0, "encoder": "auto",
    "platforms": [],
}


def force_exit(code=0):
    """Konczy proces od razu. Zwykle wyjscie potrafi zawisnac na sterowniku kamery."""
    if WINDOWS:
        k = ctypes.WinDLL("kernel32")
        k.GetCurrentProcess.restype = ctypes.c_void_p
        k.TerminateProcess.argtypes = [ctypes.c_void_p, ctypes.c_uint]
        k.TerminateProcess(k.GetCurrentProcess(), code)
    os._exit(code)


# ------------------------------------------------------------ ustawienia
def settings_path():
    base = os.environ.get("APPDATA") or os.path.expanduser("~/.config")
    return os.path.join(base, APP, "ustawienia.json")


def protect(text):
    """Szyfruje klucz tak, ze odczyta go tylko to konto Windows."""
    if not text:
        return ""
    return base64.b64encode(_dpapi(text.encode("utf-8"), True)).decode("ascii")


def unprotect(text):
    try:
        return _dpapi(base64.b64decode(text), False).decode("utf-8") if text else ""
    except Exception:
        return ""


def _dpapi(data, lock):
    if not WINDOWS:
        return data

    class Blob(ctypes.Structure):
        _fields_ = [("n", ctypes.c_uint32), ("p", ctypes.c_void_p)]
    buf = ctypes.create_string_buffer(data, len(data))
    src, dst = Blob(len(data), ctypes.addressof(buf)), Blob()
    fn = ctypes.windll.crypt32.CryptProtectData if lock else ctypes.windll.crypt32.CryptUnprotectData
    if not fn(ctypes.byref(src), None, None, None, None, 1, ctypes.byref(dst)):
        raise OSError("DPAPI")
    out = ctypes.string_at(dst.p, dst.n)
    ctypes.windll.kernel32.LocalFree(ctypes.c_void_p(dst.p))
    return out


def platform(p):
    """Uzupelnia wpis platformy; klucz, uzytkownik i haslo sa zaszyfrowane."""
    return {"name": str(p["name"]), "url": str(p.get("url", "")), "on": bool(p.get("on", True)),
            "server": str(p.get("server", "")), "key": str(p.get("key", "")),
            "user": str(p.get("user", "")), "password": str(p.get("password", ""))}


def is_direct(p):
    return bool(p["server"] and p["key"])


def load_settings():
    s = json.loads(json.dumps(DEFAULTS))
    try:
        with open(settings_path(), encoding="utf-8") as f:
            data = json.load(f)
        for k, v in data.items():
            if k in s and isinstance(v, type(s[k])):
                s[k] = v
        s["platforms"] = [platform(p) for p in s["platforms"] if isinstance(p, dict) and p.get("name")]
        if s["mic"] == "none":
            s["mic"] = "default"
        s["audio_delay"] = max(0, min(1000, s["audio_delay"]))
        if s["height"] not in [r[2] for r in RESOLUTIONS]:
            s["height"] = 1080
        if s["fps"] not in FPS:
            s["fps"] = 30
        for k in ("brightness", "contrast", "saturation"):
            s[k] = max(-100, min(100, s[k]))
    except FileNotFoundError:
        pass
    except Exception:
        s = json.loads(json.dumps(DEFAULTS))
    return s


def save_settings(s):
    p = settings_path()
    os.makedirs(os.path.dirname(p), exist_ok=True)
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(s, f, ensure_ascii=False, indent=1)
    os.replace(tmp, p)


# ------------------------------------------------------------ kamery
def list_cameras(include_own=False):
    """Lista (identyfikator, nazwa, numer, sterownik)."""
    if not WINDOWS:
        return []
    out = []
    try:
        from cv2_enumerate_cameras import enumerate_cameras
        for c in enumerate_cameras(cv2.CAP_DSHOW):
            if c.name == CAM_NAME and not include_own:
                continue
            out.append((c.path or c.name, c.name, c.index, cv2.CAP_DSHOW))
    except Exception:
        out = [(f"nr{i}", f"Kamera {i + 1}", i, cv2.CAP_DSHOW) for i in range(3)]
    return out


def open_usb(cam_id, name, w, h, fps):
    cams = list_cameras()
    hit = [c for c in cams if c[0] == cam_id] or [c for c in cams if c[1] == name]
    if not hit:
        return None
    _id, name, index, backend = hit[0]
    cap = cv2.VideoCapture(index, backend)
    if cap.isOpened():
        cap.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*"MJPG"))
        cap.set(cv2.CAP_PROP_FRAME_WIDTH, w)
        cap.set(cv2.CAP_PROP_FRAME_HEIGHT, h)
        cap.set(cv2.CAP_PROP_FPS, fps)
        for _ in range(5):
            if cap.read()[0]:
                return cap
    cap.release()
    # drugi sterownik Windows, gdy pierwszy nie dziala z dana kamera
    try:
        from cv2_enumerate_cameras import enumerate_cameras
        for c in enumerate_cameras(cv2.CAP_MSMF):
            if c.name == name:
                cap = cv2.VideoCapture(c.index, cv2.CAP_MSMF)
                cap.set(cv2.CAP_PROP_FRAME_WIDTH, w)
                cap.set(cv2.CAP_PROP_FRAME_HEIGHT, h)
                cap.set(cv2.CAP_PROP_FPS, fps)
                if cap.isOpened() and cap.read()[0]:
                    return cap
                cap.release()
    except Exception:
        pass
    return None


def open_wifi(url):
    cap = cv2.VideoCapture(url, cv2.CAP_FFMPEG,
                           [cv2.CAP_PROP_OPEN_TIMEOUT_MSEC, 6000,
                            cv2.CAP_PROP_READ_TIMEOUT_MSEC, 4000])
    if cap.isOpened():
        return cap
    cap.release()
    return None


class Capture(threading.Thread):
    """Czyta kamere i trzyma zawsze najnowsza klatke. Sama wznawia polaczenie."""

    def __init__(self, source, w, h, fps):
        super().__init__(daemon=True)
        self.source, self.w, self.h, self.fps = source, w, h, fps
        self.frame, self.stamp = None, 0.0
        self.state = "connecting"        # connecting / ok / lost
        self.real = ""
        self.stop_flag = threading.Event()

    def run(self):
        while not self.stop_flag.is_set():
            kind, a, b = self.source
            try:
                cap = open_wifi(a) if kind == "wifi" else open_usb(a, b, self.w, self.h, self.fps)
            except Exception:
                cap = None
            if cap is None:
                self.state = "lost"
                self.stop_flag.wait(2)
                continue
            bad = 0
            while not self.stop_flag.is_set():
                try:
                    ok, frame = cap.read()
                except Exception:
                    ok, frame = False, None
                if ok and frame is not None and frame.ndim == 3:
                    bad = 0
                    self.frame, self.stamp = frame, time.monotonic()
                    self.real = f"{frame.shape[1]} × {frame.shape[0]}"
                    self.state = "ok"
                else:
                    bad += 1
                    if bad > 15:
                        break
                    self.stop_flag.wait(0.05)
            cap.release()
            if not self.stop_flag.is_set():
                self.state = "lost"
                self.stop_flag.wait(1)

    def stop(self):
        self.stop_flag.set()


# ------------------------------------------------------------ mikrofon
class Mic:
    """Lista mikrofonow i wyciszanie w Windows (Core Audio, bez dodatkowych bibliotek)."""

    @staticmethod
    def _guid(text):
        import uuid
        return (ctypes.c_byte * 16).from_buffer_copy(uuid.UUID(text).bytes_le)

    @staticmethod
    def _call(ptr, index, *args):
        table = ctypes.cast(ptr, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
        types = [type(a) if isinstance(a, ctypes._SimpleCData) else ctypes.c_void_p for a in args]
        fn = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, *types)(table[index])
        hr = fn(ptr, *args)
        if hr < 0:
            raise OSError(f"Core Audio {hr & 0xffffffff:08x}")

    @classmethod
    def _release(cls, ptr):
        if ptr:
            table = ctypes.cast(ptr, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
            ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)(table[2])(ptr)

    @classmethod
    def _enumerator(cls):
        ctypes.windll.ole32.CoInitialize(None)
        p = ctypes.c_void_p()
        hr = ctypes.windll.ole32.CoCreateInstance(
            cls._guid("BCDE0395-E52F-467C-8E3D-C4579291692E"), None, 23,
            cls._guid("A95664D2-9614-4F35-A746-DE8DB63617E6"), ctypes.byref(p))
        if hr < 0:
            raise OSError("Core Audio")
        return p

    @classmethod
    def _device_id(cls, dev):
        w = ctypes.c_void_p()
        cls._call(dev, 5, ctypes.byref(w))
        text = ctypes.wstring_at(w.value)
        ctypes.windll.ole32.CoTaskMemFree(w)
        return text

    @classmethod
    def _name(cls, dev):
        store = ctypes.c_void_p()
        cls._call(dev, 4, ctypes.c_uint(0), ctypes.byref(store))
        try:
            key = (ctypes.c_byte * 20)()
            ctypes.memmove(key, cls._guid("a45c254e-df1c-4efd-8020-67d146a850e0"), 16)
            key[16] = 14
            val = (ctypes.c_uint64 * 3)()
            cls._call(store, 5, ctypes.byref(key), ctypes.byref(val))
            text = ctypes.wstring_at(val[1]) if (val[0] & 0xffff) == 31 and val[1] else "Mikrofon"
            ctypes.windll.ole32.PropVariantClear(ctypes.byref(val))
            return text
        finally:
            cls._release(store)

    @classmethod
    def list(cls):
        """[(identyfikator, nazwa)] aktywnych mikrofonow."""
        if not WINDOWS:
            return []
        out, en, col = [], None, ctypes.c_void_p()
        try:
            en = cls._enumerator()
            cls._call(en, 3, ctypes.c_uint(1), ctypes.c_uint(1), ctypes.byref(col))
            n = ctypes.c_uint()
            cls._call(col, 3, ctypes.byref(n))
            for i in range(n.value):
                dev = ctypes.c_void_p()
                cls._call(col, 4, ctypes.c_uint(i), ctypes.byref(dev))
                try:
                    out.append((cls._device_id(dev), cls._name(dev)))
                finally:
                    cls._release(dev)
        except OSError:
            pass
        finally:
            cls._release(col)
            cls._release(en)
        return out

    @classmethod
    def _volume(cls, mic_id):
        en, dev, vol = None, ctypes.c_void_p(), ctypes.c_void_p()
        try:
            en = cls._enumerator()
            if mic_id == "default":
                cls._call(en, 4, ctypes.c_uint(1), ctypes.c_uint(0), ctypes.byref(dev))
            else:
                cls._call(en, 5, ctypes.c_wchar_p(mic_id), ctypes.byref(dev))
            cls._call(dev, 3, ctypes.byref(cls._guid("5CDF2C82-841E-4546-9722-0CF74078229A")),
                      ctypes.c_uint(23), None, ctypes.byref(vol))
            return cls._device_id(dev), vol
        finally:
            cls._release(dev)
            cls._release(en)

    @classmethod
    def muted(cls, mic_id):
        _id, vol = cls._volume(mic_id)
        try:
            v = ctypes.c_int()
            cls._call(vol, 15, ctypes.byref(v))
            return bool(v.value)
        finally:
            cls._release(vol)

    @classmethod
    def mute(cls, mic_id, on):
        """Zwraca identyfikator urzadzenia, ktore zostalo ustawione."""
        real, vol = cls._volume(mic_id)
        try:
            cls._call(vol, 14, ctypes.c_int(1 if on else 0), None)
            now = ctypes.c_int()
            cls._call(vol, 15, ctypes.byref(now))
            if bool(now.value) != bool(on):
                raise OSError("mikrofon nie przyjął zmiany")
            return real
        finally:
            cls._release(vol)


# ------------------------------------------------------------ obraz
def color_matrix(brightness, contrast, saturation):
    """Jasnosc, kontrast i nasycenie zlozone w jedno szybkie przeksztalcenie."""
    if not (brightness or contrast or saturation):
        return None
    c = 1 + contrast / 100 * (0.5 if contrast < 0 else 0.8)
    b = brightness * 0.8 + 128 * (1 - c)
    s = 1 + saturation / 100
    luma = np.array([0.114, 0.587, 0.299], np.float32)   # B, G, R
    m = np.eye(3, dtype=np.float32) * s + np.tile(luma * (1 - s), (3, 1))
    return np.hstack([m * c, np.full((3, 1), b, np.float32)]).astype(np.float32)


def fit(frame, w, h, fill):
    fh, fw = frame.shape[:2]
    if (fw, fh) == (w, h):
        return frame
    k = max(w / fw, h / fh) if fill else min(w / fw, h / fh)
    nw, nh = max(1, round(fw * k)), max(1, round(fh * k))
    img = cv2.resize(frame, (nw, nh),
                     interpolation=cv2.INTER_AREA if k < 1 else cv2.INTER_LINEAR)
    if fill:
        x, y = max(0, (nw - w) // 2), max(0, (nh - h) // 2)
        img = img[y:y + h, x:x + w]
        nh, nw = img.shape[:2]
    if (nw, nh) != (w, h):
        x, y = (w - nw) // 2, (h - nh) // 2
        img = cv2.copyMakeBorder(img, y, h - nh - y, x, w - nw - x,
                                 cv2.BORDER_CONSTANT, value=(0, 0, 0))
    return img


# ------------------------------------------------------------ wirtualna kamera
class VirtualCam:
    def __init__(self, dll=None):
        self.cam = None
        path = dll or os.path.join(os.path.dirname(os.path.abspath(sys.executable)), "kamera64.dll")
        lib = ctypes.CDLL(path)
        lib.scCreateCamera.restype = ctypes.c_void_p
        lib.scCreateCamera.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_float]
        lib.scDeleteCamera.argtypes = [ctypes.c_void_p]
        lib.scSendFrame.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        lib.scIsConnected.restype = ctypes.c_bool
        lib.scIsConnected.argtypes = [ctypes.c_void_p]
        self.lib = lib

    def open(self, w, h, fps):
        self.cam = self.lib.scCreateCamera(w, h, float(fps))
        return bool(self.cam)

    def send(self, img):
        img = np.ascontiguousarray(img)
        self.lib.scSendFrame(self.cam, img.ctypes.data)

    def connected(self):
        return bool(self.cam) and bool(self.lib.scIsConnected(self.cam))

    def close(self):
        if self.cam:
            self.lib.scDeleteCamera(self.cam)
            self.cam = None


class Output(threading.Thread):
    """Wirtualna kamera dziala caly czas; START decyduje tylko, czy widac obraz."""

    def __init__(self, vcam):
        super().__init__(daemon=True)
        self.vcam = vcam
        self.capture = None
        self.w, self.h, self.fps = 1920, 1080, 30
        self.fill, self.mirror, self.matrix = True, False, None
        self.card = self.idle_card = np.zeros((1080, 1920, 3), np.uint8)
        self.paused = False
        self.live = False            # czy widzowie widza obraz
        self.ready = False           # czy wirtualna kamera dziala
        self.error = ""
        self.receiving = False
        self.preview = None
        self.preview_size = (960, 540)
        self.real_fps = 0.0
        self.current = None
        self.streamer = None
        self.stop_flag = threading.Event()

    def camera_image(self):
        cap = self.capture
        if cap is None or cap.frame is None or time.monotonic() - cap.stamp > 1.5:
            return None
        img = fit(cap.frame, self.w, self.h, self.fill)
        if self.mirror:
            img = cv2.flip(img, 1)
        m = self.matrix
        if m is not None:
            img = cv2.transform(img, m)
        return img

    def connect(self):
        """Otwiera wirtualna kamere albo otwiera ja ponownie po zmianie jakosci."""
        want = (self.w, self.h, self.fps)
        if self.vcam is None or (self.ready and self.current == want):
            return
        if self.ready:
            self.vcam.close()
            self.ready = False
        # przegladarka potrzebuje chwili, zeby zwolnic poprzedni obraz
        end = time.monotonic() + 3
        while not self.stop_flag.is_set():
            if self.vcam.open(*want):
                self.ready, self.current, self.error = True, want, ""
                return
            if time.monotonic() > end:
                self.error = "start"
                return
            self.stop_flag.wait(0.05)

    def run(self):
        t0, n, last_prev = time.monotonic(), 0, 0.0
        nxt, retry = time.monotonic(), 0.0
        while not self.stop_flag.is_set():
            try:
                if time.monotonic() >= retry:
                    self.connect()
                    if not self.ready:
                        retry = time.monotonic() + 2
                w, h, fps = self.current if self.ready else (self.w, self.h, self.fps)
                now = time.monotonic()
                show = now - last_prev > 0.045
                cam = None
                if (self.live and not self.paused) or (show and not self.live):
                    cam = self.camera_image()
                if not self.live:
                    img = self.idle_card
                elif self.paused or cam is None:
                    img = self.card
                else:
                    img = cam
                if show:
                    last_prev = now
                    pic = img if self.live or cam is None else cam
                    self.preview = cv2.resize(pic, self.preview_size, interpolation=cv2.INTER_AREA)
                if img.shape[:2] != (h, w):
                    img = fit(img, w, h, True)
                st = self.streamer
                if st is not None:
                    st.video(img)
                if self.ready:
                    self.vcam.send(img)              # sam pilnuje rownego tempa
                    self.receiving = self.vcam.connected()
                    nxt = time.monotonic()
                else:
                    self.receiving = False
                    nxt = max(nxt + 1 / (fps if st else min(fps, 30)), time.monotonic() - 0.1)
                    time.sleep(max(0.001, nxt - time.monotonic()))
            except Exception as e:
                self.error = f"obraz: {e}"
                time.sleep(0.1)
            n += 1
            dt = time.monotonic() - t0
            if dt >= 2:
                self.real_fps = n / dt
                t0, n = time.monotonic(), 0
        if self.ready:
            self.vcam.close()        # przegladarka pokaze czarny obraz
            self.ready = False


# ------------------------------------------------------------ dzwiek
class Audio(threading.Thread):
    """Odbiera dzwiek z wybranego mikrofonu; po odlaczeniu wznawia sam."""

    def __init__(self, name):
        super().__init__(daemon=True)
        self.name_wanted = name          # "" = domyslny, None = bez dzwieku
        self.blocks = collections.deque(maxlen=400)
        self.rate = 48000
        self.level = 0.0
        self.stamp = 0.0
        self.ok = False
        self.stop_flag = threading.Event()

    def _find(self, sd):
        apis = sd.query_hostapis()
        api = next((i for i, a in enumerate(apis) if "WASAPI" in a["name"]), None)
        if api is None:
            api = sd.default.hostapi if apis else None
            if api is None or api < 0:
                return None
        if not self.name_wanted:
            i = apis[api]["default_input_device"]
            return i if i >= 0 else None
        for i, d in enumerate(sd.query_devices()):
            if d["hostapi"] == api and d["max_input_channels"] > 0 and d["name"] == self.name_wanted:
                return i
        return None

    def _callback(self, data, _frames, _time, _status):
        x = np.array(data, np.float32)
        if x.shape[1] == 1:
            x = np.repeat(x, 2, axis=1)
        self.level = max(float(np.abs(x).max()) if len(x) else 0.0, self.level * 0.85)
        self.stamp = time.monotonic()
        self.blocks.append(x[:, :2])

    def run(self):
        if self.name_wanted is None:
            return
        if WINDOWS:
            ctypes.windll.ole32.CoInitialize(None)
        while not self.stop_flag.is_set():
            sd = None
            try:
                import sounddevice as sd
                dev = self._find(sd)
                if dev is not None:
                    info = sd.query_devices(dev)
                    self.rate = int(info["default_samplerate"])
                    with sd.InputStream(device=dev, channels=min(2, info["max_input_channels"]),
                                        samplerate=self.rate, dtype="float32", callback=self._callback):
                        self.stamp = time.monotonic()
                        self.ok = True
                        while not self.stop_flag.wait(0.2):
                            if time.monotonic() - self.stamp > 2:
                                break
            except Exception:
                pass
            self.ok, self.level = False, 0.0
            if self.stop_flag.wait(2):
                break
            try:                         # nowa lista urzadzen po podlaczeniu kabla
                sd._terminate()
                sd._initialize()
            except Exception:
                pass

    def take(self):
        out = []
        while self.blocks:
            out.append(self.blocks.popleft())
        return out

    def stop(self):
        self.stop_flag.set()


# ------------------------------------------------------------ nadawanie prosto z programu
def auto_bitrate(h, fps):
    base = {1080: 4500, 720: 2800, 540: 1600}.get(h, 2800)
    return int(base * (1.35 if fps > 30 else 1))


class Target(threading.Thread):
    """Jedno polaczenie z serwerem portalu. Klopot z jednym nie zatrzymuje innych."""

    def __init__(self, streamer, name, server, key, user, password):
        super().__init__(daemon=True)
        self.streamer, self.name_ = streamer, name
        self.server, self.key, self.user, self.password = server, key, user, password
        self.packets = queue.Queue(maxsize=600)
        self.state = "connecting"        # connecting / live / retry / ended
        self.fresh = True                # czekaj na pelna klatke
        self.lost = 0
        self.stop_flag = threading.Event()

    def push(self, item):
        kind, _data, _pts, _dts, _tb, key = item
        if self.state != "live":
            return
        if self.fresh:
            if not (kind == 0 and key):
                return
            self.fresh = False
        try:
            self.packets.put_nowait(item)
        except queue.Full:               # lacze nie nadaza: zacznij od nowej pelnej klatki
            self.lost += 1
            self.fresh = True
            self.clear()

    def clear(self):
        while True:
            try:
                self.packets.get_nowait()
            except queue.Empty:
                return

    def connect(self):
        import av
        u = urllib.parse.urlsplit(self.server.strip().rstrip("/"))
        host = u.netloc.rsplit("@", 1)[-1]
        login = ""
        if self.user:
            login = urllib.parse.quote(self.user, safe="") + ":" + \
                urllib.parse.quote(self.password, safe="") + "@"
        app = u.path.lstrip("/") + ("?" + u.query if u.query else "")
        url = f"{u.scheme}://{login}{host}/{app}"
        out = av.open(url, "w", format="flv", timeout=12, options={
            "rtmp_app": app, "rtmp_playpath": self.key.strip(), "rtmp_live": "live",
            "rtmp_tcurl": f"{u.scheme}://{host}/{app}", "flvflags": "no_duration_filesize"})
        try:
            streams = [out.add_stream_from_template(t) for t in self.streamer.templates]
            out.start_encoding()
        except Exception:
            self.shut(out)
            raise
        return out, streams

    @staticmethod
    def shut(out):
        try:
            out.close()
        except Exception:
            pass

    def run(self):
        import av
        wait = 2
        while not self.stop_flag.is_set():
            out = None
            try:
                out, streams = self.connect()
                self.clear()
                self.fresh, self.state, start = True, "live", None
                self.streamer.want_key = True
                since = time.monotonic()
                while not self.stop_flag.is_set():
                    try:
                        kind, data, pts, dts, tb, key = self.packets.get(timeout=0.5)
                    except queue.Empty:
                        continue
                    if start is None:
                        start = dts * tb
                    shift = int(round(start / tb))
                    if dts - shift < 0:
                        continue
                    p = av.Packet(data)
                    p.pts, p.dts, p.time_base, p.is_keyframe = pts - shift, dts - shift, tb, key
                    p.stream = streams[kind]
                    out.mux(p)
                    if time.monotonic() - since > 20:
                        wait = 2
            except Exception:
                pass                     # tresc bledu zawiera klucz, wiec nigdzie jej nie pokazujemy
            if self.stop_flag.is_set():
                self.state = "ended"
            else:
                self.state = "retry"
            if out is not None:
                self.shut(out)
            self.clear()
            if self.stop_flag.wait(wait):
                break
            wait = min(wait * 2, 15)
        self.state = "ended"

    def stop(self):
        self.stop_flag.set()


class _Nowhere:
    def write(self, b):
        return len(b)


# Profil "baseline" z definicji nie ma ramek B, na ktore skarza sie niektore portale
ENCODERS = [
    ("h264_nvenc", {"preset": "p4", "tune": "ll", "rc": "cbr", "zerolatency": "1", "forced-idr": "1",
                    "profile": "baseline"}, "NVIDIA"),
    ("h264_amf", {"usage": "lowlatency", "quality": "balanced", "rc": "cbr", "forced_idr": "1",
                  "profile": "constrained_baseline"}, "AMD"),
    ("h264_qsv", {"preset": "faster", "async_depth": "1", "forced_idr": "1",
                  "profile": "baseline"}, "Intel"),
    ("libx264", {"preset": "veryfast", "tune": "zerolatency", "forced-idr": "1",
                 "x264-params": "nal-hrd=cbr:force-cfr=1"}, "procesor"),
]


class Streamer(threading.Thread):
    """Koduje obraz i dzwiek jeden raz, a gotowe dane rozsyla do wszystkich portali."""
    encoder_cache = {}

    def __init__(self, w, h, fps, bitrate, audio, is_silent, delay_ms=0, encoders=None):
        super().__init__(daemon=True)
        self.w, self.h, self.fps, self.bitrate = w, h, fps, bitrate
        self.audio, self.is_silent, self.delay = audio, is_silent, delay_ms / 1000
        self.encoders = encoders or ENCODERS
        self.frames = queue.Queue(maxsize=4)
        self.targets = {}
        self.pending = []
        self.templates = None
        self.want_key = False
        self.dropped = self.sent = 0
        self.encoder = ""
        self.state = "starting"          # starting / ok / error
        self.stop_flag = threading.Event()

    # --- wejscie z watku obrazu
    def video(self, img):
        try:
            self.frames.put_nowait((img, time.monotonic()))
        except queue.Full:
            self.dropped += 1

    def add(self, tid, *args):
        self.remove(tid)
        t = Target(self, *args)
        self.targets[tid] = t
        if self.templates:
            t.start()
        else:
            self.pending.append(t)

    def remove(self, tid):
        t = self.targets.pop(tid, None)
        if t:
            t.stop()

    # --- kodowanie
    def open_encoder(self):
        import av
        last = Streamer.encoder_cache.get("name")
        order = sorted(self.encoders, key=lambda e: e[0] != last)
        for name, opts, label in order:
            try:
                box = av.open(_Nowhere(), "w", format="flv")
                v = box.add_stream(name, rate=self.fps)
                c = v.codec_context
                c.width, c.height = self.w, self.h
                c.pix_fmt = "nv12" if name != "libx264" else "yuv420p"
                c.time_base = Fraction(1, self.fps)
                c.gop_size, c.max_b_frames = self.fps * 2, 0
                c.bit_rate = self.bitrate * 1000
                c.options = dict({"profile": "main"}, **opts, maxrate=f"{self.bitrate}k", bufsize=f"{self.bitrate}k",
                                 color_primaries="bt709", color_trc="bt709", colorspace="bt709",
                                 color_range="tv")
                a = box.add_stream("aac", rate=48000)
                a.codec_context.layout = "stereo"
                a.codec_context.bit_rate = 128000
                box.start_encoding()
                if not c.extradata:      # bez naglowka portal nie odczyta obrazu
                    raise OSError("brak nagłówka")
                self.box, self.v, self.a = box, v, a
                self.label = label
                self.encode_video(np.zeros((self.h, self.w, 3), np.uint8), 0, probe=True)
                Streamer.encoder_cache["name"] = name
                self.encoder = label
                return True
            except Exception:
                continue
        return False

    def encode_video(self, img, pts, probe=False):
        import av
        f = av.VideoFrame.from_ndarray(np.ascontiguousarray(img), format="bgr24")
        f = f.reformat(format=self.v.codec_context.pix_fmt, src_colorspace="ITU709",
                       dst_colorspace="ITU709")
        f.pts, f.time_base = pts, Fraction(1, self.fps)
        if self.want_key and not probe:
            self.want_key = False
            f.pict_type = av.video.frame.PictureType.I
        return self.v.codec_context.encode(f)

    def spread(self, kind, packets):
        for p in packets:
            if p.pts is None:
                continue
            # obraz bez ramek B: czas wyswietlenia i dekodowania musi byc ten sam
            item = (kind, bytes(p), p.pts, p.pts if kind == 0 or p.dts is None else p.dts, p.time_base,
                    bool(p.is_keyframe))
            for t in list(self.targets.values()):
                t.push(item)

    def run(self):
        import av
        if not self.open_encoder():
            self.state = "error"
            return
        self.templates = (self.v, self.a)
        for t in self.pending:
            if not t.stop_flag.is_set():
                t.start()
        self.pending = []
        self.state = "ok"
        t0, last = time.monotonic(), 0
        fifo, resampler, rate = av.AudioFifo(), None, 0
        in_samples = out_samples = 0
        if self.audio:
            self.audio.take()
        while not self.stop_flag.is_set():
            try:
                try:
                    img, t = self.frames.get(timeout=0.01)
                    pts = int(round((t - t0) * self.fps)) + 1
                    if pts <= last - self.fps:
                        continue
                    pts = max(pts, last + 1)
                    last = pts
                    self.spread(0, self.encode_video(img, pts))
                    self.sent += 1
                except queue.Empty:
                    pass
                # dzwiek: zegarem jest czas rzeczywisty, luki wypelnia cisza
                silent = self.is_silent()
                chunks = []
                if self.audio:
                    for b in self.audio.take():
                        if self.audio.rate != 48000:
                            if resampler is None or rate != self.audio.rate:
                                rate = self.audio.rate
                                resampler = av.AudioResampler(format="fltp", layout="stereo", rate=48000)
                            fr = av.AudioFrame.from_ndarray(np.ascontiguousarray(b.T), "fltp", "stereo")
                            fr.sample_rate = rate
                            chunks += [x.to_ndarray() for x in resampler.resample(fr)]
                        else:
                            chunks.append(np.ascontiguousarray(b.T))
                want = int((time.monotonic() - t0 + self.delay) * 48000)
                if not in_samples:
                    chunks.insert(0, np.zeros((2, 1 + int(self.delay * 48000)), np.float32))
                lack = want - in_samples - sum(c.shape[1] for c in chunks)
                if lack > 9600:
                    chunks.insert(0, np.zeros((2, lack - 1200), np.float32))
                for c in chunks:
                    if in_samples - want > 9600:
                        continue
                    if silent:
                        c = np.zeros_like(c)
                    fr = av.AudioFrame.from_ndarray(np.clip(c, -1, 1).astype(np.float32), "fltp", "stereo")
                    fr.sample_rate, fr.pts, fr.time_base = 48000, in_samples, Fraction(1, 48000)
                    in_samples += c.shape[1]
                    fifo.write(fr)
                while True:
                    fr = fifo.read(1024)
                    if fr is None:
                        break
                    fr.pts, fr.time_base = out_samples, Fraction(1, 48000)
                    out_samples += 1024
                    self.spread(1, self.a.codec_context.encode(fr))
            except Exception:
                self.state = "error"
                break
        for t in list(self.targets.values()):
            t.stop()

    def stop(self):
        self.stop_flag.set()
        for t in list(self.targets.values()):
            t.stop()


# ------------------------------------------------------------ aktualizacje
def newer(a, b):
    def nums(x):
        return [int(n) for n in "".join(c if c.isdigit() else " " for c in x).split()]
    return nums(a) > nums(b)


def check_update():
    """(wersja, adres, suma kontrolna) albo None, gdy nie ma nowszej."""
    req = urllib.request.Request(f"https://api.github.com/repos/{REPO}/releases/latest",
                                 headers={"User-Agent": APP, "Accept": "application/vnd.github+json"})
    with urllib.request.urlopen(req, timeout=10) as f:
        data = json.load(f)
    if not newer(data["tag_name"], VERSION):
        return None
    for a in data["assets"]:
        if a["name"] == "Kamerka_Instalator.exe":
            return data["tag_name"].lstrip("v"), a["browser_download_url"], a.get("digest") or ""
    return None


def download_update(url, digest, progress):
    import tempfile
    path = os.path.join(tempfile.mkdtemp(prefix="kamerka_"), "Kamerka_Instalator.exe")
    sha = hashlib.sha256()
    req = urllib.request.Request(url, headers={"User-Agent": APP})
    with urllib.request.urlopen(req, timeout=30) as f, open(path, "wb") as out:
        total, got = int(f.headers.get("Content-Length") or 0), 0
        while True:
            b = f.read(262144)
            if not b:
                break
            out.write(b)
            sha.update(b)
            got += len(b)
            progress(int(got * 100 / total) if total else 0)
    if (total and got != total) or not digest.startswith("sha256:") or digest[7:] != sha.hexdigest():
        os.remove(path)
        raise OSError("plik pobrał się z błędem")
    return path


# ------------------------------------------------------------ test (GitHub)
def test_image(w, h):
    img = np.zeros((h, w, 3), np.uint8)
    img[:, :w // 2] = (200, 40, 40)
    img[:, w // 2:] = (40, 40, 200)
    return img


def send_test(seconds, w=1920, h=1080, dll=None):
    """Nadaje obraz testowy: lewa polowa niebieska, prawa czerwona."""
    vc = VirtualCam(dll)
    end = time.monotonic() + 3
    while not vc.open(w, h, 30):
        if time.monotonic() > end:
            return 1
        time.sleep(0.05)
    img, end = test_image(w, h), time.monotonic() + seconds
    while time.monotonic() < end:
        vc.send(img)
    vc.close()
    return 0


def stream_test():
    """Nadaje na dwa wlasne serwery naraz i sprawdza, co do nich dotarlo."""
    import av
    got = {}

    def server(port):
        try:
            c = av.open(f"rtmp://127.0.0.1:{port}/live/test", options={"listen": "1"}, timeout=25)
            frames, sound, color = 0, 0.0, None
            for p in c.demux():
                if p.dts is None:
                    continue
                for fr in p.decode():
                    if p.stream.type == "video":
                        frames += 1
                        img = fr.to_ndarray(format="bgr24")
                        color = img[img.shape[0] // 2, img.shape[1] // 4].tolist()
                        got[port] = [frames, color, sound]
                    else:
                        sound = max(sound, float(np.abs(fr.to_ndarray()).max()))
        except Exception:
            pass

    class Tone:
        rate, n = 44100, 0

        def take(self):
            now = int(time.monotonic() * self.rate)
            k = min(now - self.n, 4410) if self.n else 441
            t = np.arange(now - k, now) / self.rate
            self.n = now
            x = (0.5 * np.sin(2 * np.pi * 440 * t)).astype(np.float32)
            return [np.stack([x, x], 1)] if k > 0 else []
    ports = (19351, 19352)
    for p in ports:
        threading.Thread(target=server, args=(p,), daemon=True).start()
    time.sleep(1)
    st = Streamer(1280, 720, 30, 2500, Tone(), lambda: False, 100)
    for p in ports:
        st.add(p, "test", f"rtmp://127.0.0.1:{p}/live", "test", "", "")
    st.start()
    img, end, nxt = test_image(1280, 720), time.monotonic() + 9, time.monotonic()
    while time.monotonic() < end:
        st.video(img)
        nxt += 1 / 30
        time.sleep(max(0, nxt - time.monotonic()))
    st.stop()
    time.sleep(1.5)
    good = 0
    for p in ports:
        n, c, snd = got.get(p, [0, None, 0])
        good += n > 100 and c is not None and abs(np.array(c) - (200, 40, 40)).max() < 25 and snd > 0.3
    return good == 2, f"{good} z 2 serwerów, koduje: {st.encoder or 'nic'}, {got}"


def self_test(out_file, dll=None):
    """Dwoch odbiorcow otwiera kamere przed nadajnikiem, potem maja dostac obraz."""
    lines, ok, t = [], False, None
    try:
        cams = list_cameras(include_own=True)
        lines.append("Kamery: " + ", ".join(c[1] for c in cams))
        own = [c for c in cams if c[1] == CAM_NAME]
        if not own:
            raise RuntimeError("wirtualnej kamery nie widać na liście")
        caps = []
        for w, h in ((1280, 720), (640, 480)):
            c = cv2.VideoCapture(own[0][2], cv2.CAP_DSHOW)
            c.set(cv2.CAP_PROP_FRAME_WIDTH, w)
            c.set(cv2.CAP_PROP_FRAME_HEIGHT, h)
            r, f = c.read()
            lines.append(f"Przed startem {w} × {h}: " +
                         (f"{f.shape[1]} × {f.shape[0]}, najjaśniejszy punkt {f.max()}" if r else "brak obrazu"))
            caps.append((c, w, h))
        t = threading.Thread(target=send_test, args=(12, 1920, 1080, dll), daemon=True)
        t.start()
        good, end = [False, False], time.monotonic() + 10
        while time.monotonic() < end and not all(good):
            for i, (c, w, h) in enumerate(caps):
                r, f = c.read()
                if r and f.shape[:2] == (h, w):
                    left, right = f[h // 2, w // 4].astype(int), f[h // 2, w * 3 // 4].astype(int)
                    good[i] = good[i] or bool(abs(left - (200, 40, 40)).max() < 12
                                              and abs(right - (40, 40, 200)).max() < 12)
        for c, _w, _h in caps:
            c.release()
        lines.append(f"Odbiorcy z poprawnym obrazem: {sum(good)} z 2")
        ok = all(good)
    except Exception as e:
        lines.append(f"Błąd: {e}")
    try:
        lines.append("Mikrofony: " + (", ".join(n for _i, n in Mic.list()) or "brak"))
    except Exception as e:
        lines.append(f"Mikrofony: błąd {e}")
    try:
        good, info = stream_test()
        lines.append("Test nadawania: " + ("OK" if good else "NIEUDANY") + f" ({info})")
    except Exception as e:
        lines.append(f"Test nadawania: NIEUDANY ({type(e).__name__})")
    try:
        import sounddevice
        lines.append(f"Moduł dźwięku: OK, urządzeń {len(sounddevice.query_devices())}")
    except Exception as e:
        lines.append(f"Moduł dźwięku: błąd {e}")
    lines.append("Szyfrowanie kluczy: " + ("OK" if unprotect(protect("zażółć")) == "zażółć" else "NIEUDANE"))
    lines.insert(0, "Test wirtualnej kamery: " + ("OK" if ok else "NIEUDANY"))
    with open(out_file, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))
    return 0 if ok else 1


# ------------------------------------------------------------ okno
if "--test" in sys.argv:
    _i = sys.argv.index("--test")
    _code = self_test(sys.argv[_i + 1], sys.argv[_i + 2] if len(sys.argv) > _i + 2 else None)
    force_exit(_code)

if "--nadaj" in sys.argv:
    force_exit(send_test(float(sys.argv[sys.argv.index("--nadaj") + 1])))

from PySide6.QtCore import QEvent, QLockFile, QPointF, QRectF, QSize, Qt, QTimer, Signal
from PySide6.QtGui import (QColor, QFont, QGuiApplication, QIcon, QImage, QPainter, QPainterPath,
                           QPen, QPixmap)
from PySide6.QtWidgets import (QApplication, QButtonGroup, QCheckBox, QComboBox, QDialog,
                               QDialogButtonBox, QFormLayout, QFrame, QHBoxLayout, QLabel,
                               QLineEdit, QListWidget, QListWidgetItem, QMainWindow, QMessageBox,
                               QPushButton, QScrollArea, QSizePolicy, QSlider, QStackedWidget, QStyle, QStyledItemDelegate,
                               QVBoxLayout,
                               QWidget)

LIVE, PAUSE, IDLE = "#ff5240", "#ffb224", "#34363b"

STYLE = """
* { font-family: 'Segoe UI Variable Text', 'Segoe UI', 'Inter', 'DejaVu Sans'; font-size: 14px; color: #f1efea; }
QMainWindow, QDialog, QMessageBox { background: #101113; }
QLabel { background: transparent; }
#side { background: #17181b; }
#head { font-size: 15px; font-weight: 600; }
#hint { color: #a3a19b; font-size: 13px; }
#state { font-size: 15px; font-weight: 600; }
QPushButton { background: #26282c; border: 1px solid transparent; border-radius: 9px; padding: 9px 14px; }
QPushButton:hover { background: #32353a; }
QPushButton:pressed { background: #1f2124; }
QPushButton:disabled { color: #6d6c69; background: #1f2124; }
QPushButton:focus { outline: none; border: 1px solid #8f8d87; }
QPushButton#tab { background: transparent; border: 0; border-radius: 9px; color: #a3a19b; padding: 9px; }
QPushButton#tab:hover { color: #f1efea; }
QPushButton#tab:checked { background: #34363b; color: #f1efea; font-weight: 600; }
#tabs { background: #101113; border-radius: 12px; }
QPushButton#main { background: #f1efea; color: #101113; font-size: 16px; font-weight: 700;
                   border-radius: 24px; min-height: 46px; padding: 0 34px; }
QPushButton#main:hover { background: #ffffff; }
QPushButton#main[live="true"] { background: #ff5240; color: #101113; }
QPushButton#main[live="true"]:hover { background: #ff6b5b; }
QPushButton#pause { font-size: 16px; font-weight: 600; border-radius: 24px; min-height: 46px; padding: 0 30px; }
QPushButton#pause:checked { background: #ffb224; color: #101113; }
QPushButton#accent { background: #f1efea; color: #101113; font-weight: 600; }
QPushButton#accent:hover { background: #ffffff; }
QPushButton#accent:disabled { background: #26282c; color: #6d6c69; }
QComboBox, QLineEdit { background: #222428; border: 1px solid #34363b; border-radius: 9px;
                       padding: 9px 11px; selection-background-color: #5a5c61; }
QComboBox:hover, QLineEdit:hover { border: 1px solid #4a4c51; }
QComboBox:disabled { color: #6d6c69; }
QComboBox:focus, QLineEdit:focus { border: 1px solid #8f8d87; }
QComboBox::drop-down { border: 0; width: 30px; }
QComboBox::down-arrow { image: url(ARROW); width: 14px; height: 14px; }
QComboBox QAbstractItemView { background: #222428; border: 1px solid #34363b;
                              selection-background-color: #3b3d42; outline: 0; }
QListWidget { background: transparent; border: 0; outline: 0; }
QScrollArea, #page { background: transparent; border: 0; }
QScrollBar:vertical { background: transparent; width: 8px; }
QScrollBar::handle:vertical { background: #34363b; border-radius: 4px; min-height: 30px; }
QScrollBar::add-line, QScrollBar::sub-line { height: 0; }
QSlider { background: transparent; min-height: 24px; }
QSlider::groove:horizontal { height: 4px; background: #34363b; border-radius: 2px; }
QSlider::sub-page:horizontal { background: #a3a19b; border-radius: 2px; }
QSlider::handle:horizontal { width: 16px; height: 16px; margin: -6px 0; border-radius: 8px; background: #f1efea; }
QToolTip { background: #26282c; color: #f1efea; border: 1px solid #4a4c51; }
"""


def draw_switch(p, r, on):
    p.setPen(Qt.NoPen)
    p.setBrush(QColor("#f1efea" if on else "#3b3d42"))
    p.drawRoundedRect(r, r.height() / 2, r.height() / 2)
    d = r.height() - 6
    p.setBrush(QColor("#101113" if on else "#a3a19b"))
    p.drawEllipse(QRectF(r.right() - d - 3 if on else r.x() + 3, r.y() + 3, d, d))


class Switch(QCheckBox):
    """Napis z przelacznikiem po prawej."""

    def sizeHint(self):
        return QSize(200, 34)

    def hitButton(self, pos):
        return self.rect().contains(pos)

    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.drawText(self.rect(), Qt.AlignLeft | Qt.AlignVCenter, self.text())
        r = QRectF(self.width() - 42, (self.height() - 22) / 2, 40, 22)
        draw_switch(p, r, self.isChecked())
        if self.hasFocus():
            p.setBrush(Qt.NoBrush)
            p.setPen(QPen(QColor("#8f8d87"), 1))
            p.drawRoundedRect(r.adjusted(-2, -2, 1, 2), 12, 12)


def checked(value):
    """Stan przelacznika; rozne wersje biblioteki podaja go jako liczbe albo jako nazwe."""
    return value in (2, Qt.Checked)


class PlatformDelegate(QStyledItemDelegate):
    def sizeHint(self, _o, _i):
        return QSize(100, 64)

    def switch(self, rect):
        return QRectF(rect.right() - 54, rect.y() + 18, 40, 22)

    def paint(self, p, o, idx):
        p.save()
        p.setRenderHint(QPainter.Antialiasing)
        r = QRectF(o.rect).adjusted(0, 0, 0, -8)
        sel = bool(o.state & QStyle.State_Selected)
        p.setPen(QPen(QColor("#6d6c69" if sel else "#222428"), 1))
        p.setBrush(QColor("#222428"))
        p.drawRoundedRect(r.adjusted(.5, .5, -.5, -.5), 11, 11)
        on = checked(idx.data(Qt.CheckStateRole))
        tw = int(r.width() - 82)
        f = QFont(o.font)
        f.setPixelSize(14)
        f.setWeight(QFont.DemiBold)
        p.setFont(f)
        p.setPen(QColor("#f1efea" if on else "#a3a19b"))
        p.drawText(QRectF(r.x() + 14, r.y() + 9, tw, 20), Qt.AlignVCenter,
                   p.fontMetrics().elidedText(idx.data(), Qt.ElideRight, tw))
        f.setPixelSize(12)
        f.setWeight(QFont.Normal)
        p.setFont(f)
        p.setPen(QColor("#a3a19b"))
        host = idx.data(Qt.UserRole + 1) or ""
        p.setPen(QColor(idx.data(Qt.UserRole + 2) or "#a3a19b"))
        p.drawText(QRectF(r.x() + 14, r.y() + 29, tw, 18), Qt.AlignVCenter,
                   p.fontMetrics().elidedText(host, Qt.ElideRight, tw))
        draw_switch(p, self.switch(o.rect), on)
        p.restore()

    def editorEvent(self, e, model, o, idx):
        hit = e.type() == QEvent.MouseButtonRelease and \
            self.switch(o.rect).adjusted(-10, -14, 10, 14).contains(e.position())
        key = e.type() == QEvent.KeyPress and e.key() == Qt.Key_Space
        if hit or key:
            on = checked(idx.data(Qt.CheckStateRole))
            return model.setData(idx, 0 if on else 2, Qt.CheckStateRole)
        return e.type() == QEvent.MouseButtonDblClick and \
            self.switch(o.rect).adjusted(-10, -14, 10, 14).contains(e.position())


def icon_image(size=256):
    img = QImage(size, size, QImage.Format_ARGB32)
    img.fill(Qt.transparent)
    p = QPainter(img)
    p.setRenderHint(QPainter.Antialiasing)
    p.scale(size / 256, size / 256)
    p.setPen(Qt.NoPen)
    p.setBrush(QColor("#17181b"))
    p.drawRoundedRect(QRectF(8, 8, 240, 240), 52, 52)
    p.setPen(QPen(QColor("#f1efea"), 16))
    p.setBrush(QColor("#101113"))
    p.drawEllipse(QRectF(58, 58, 140, 140))
    p.setPen(Qt.NoPen)
    p.setBrush(QColor(LIVE))
    p.drawEllipse(QRectF(102, 102, 52, 52))
    p.end()
    return img


def break_card(text, w, h):
    img = QImage(w, h, QImage.Format_BGR888)
    img.fill(QColor("#101113"))
    p = QPainter(img)
    p.setRenderHint(QPainter.TextAntialiasing)
    f = QFont("Segoe UI")
    f.setPixelSize(max(20, h // 11))
    f.setWeight(QFont.DemiBold)
    p.setFont(f)
    p.setPen(QColor("#f1efea"))
    p.drawText(QRectF(w * .08, 0, w * .84, h), Qt.AlignCenter | Qt.TextWordWrap, text)
    p.end()
    arr = np.frombuffer(img.constBits(), np.uint8).reshape(h, img.bytesPerLine())
    return arr[:, :w * 3].reshape(h, w, 3).copy()


class Preview(QWidget):
    def __init__(self):
        super().__init__()
        self.setMinimumSize(480, 270)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self.img = None
        self.tally, self.message = IDLE, ""

    def box(self):
        w = min(self.width() - 12, int((self.height() - 12) * 16 / 9))
        h = int(w * 9 / 16)
        return QRectF((self.width() - w) / 2, (self.height() - h) / 2, w, h)

    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHints(QPainter.Antialiasing | QPainter.SmoothPixmapTransform)
        r = self.box()
        path = QPainterPath()
        path.addRoundedRect(r, 12, 12)
        p.save()
        p.setClipPath(path)
        p.fillRect(r, QColor("#08090a"))
        if self.message:
            p.setPen(QColor("#c9c7c1"))
            f = p.font()
            f.setPixelSize(17)
            p.setFont(f)
            p.drawText(r.adjusted(60, 0, -60, 0), Qt.AlignCenter | Qt.TextWordWrap, self.message)
        elif self.img is not None:
            p.drawImage(r, self.img)
        p.restore()
        p.setBrush(Qt.NoBrush)
        p.setPen(QPen(QColor(self.tally), 1.5 if self.tally == IDLE else 4))
        p.drawRoundedRect(r.adjusted(-3, -3, 3, 3), 14, 14)


class PlatformDialog(QDialog):
    def __init__(self, parent, p=None):
        super().__init__(parent)
        p = p or platform({"name": ""})
        self.on = p["on"]
        self.setWindowTitle("Platforma")
        self.setMinimumWidth(520)
        f = QFormLayout(self)
        f.setContentsMargins(22, 22, 22, 22)
        f.setSpacing(11)
        self.name, self.url = QLineEdit(p["name"]), QLineEdit(p["url"])
        self.url.setPlaceholderText("strona, na której masz czat")
        f.addRow("Nazwa", self.name)
        f.addRow("Adres strony", self.url)
        h = QLabel("Nadawanie prosto z programu")
        h.setObjectName("head")
        f.addRow(h)
        t = QLabel("Dane są na portalu, w ustawieniach transmisji przy „OBS” albo „zewnętrzny program”. "
                   "Jeśli portal ich nie ma, zostaw puste pola i nadawaj w przeglądarce. "
                   "Użytkownika i hasło wpisz tylko wtedy, gdy portal pokazuje je obok klucza. "
                   "Nie wpisuj tu logowania do swojego konta.")
        t.setObjectName("hint")
        t.setWordWrap(True)
        f.addRow(t)
        self.server = QLineEdit(p["server"])
        self.server.setPlaceholderText("rtmp://…")
        self.key = self.secret(unprotect(p["key"]))
        self.user = QLineEdit(unprotect(p["user"]))
        self.user.setPlaceholderText("zwykle puste")
        self.password = self.secret(unprotect(p["password"]))
        self.password.setPlaceholderText("zwykle puste")
        f.addRow("Serwer", self.server)
        f.addRow("Klucz", self.key)
        f.addRow("Użytkownik", self.user)
        f.addRow("Hasło", self.password)
        show = Switch("Pokaż klucz i hasło")
        show.toggled.connect(lambda v: [x.setEchoMode(QLineEdit.Normal if v else QLineEdit.Password)
                                        for x in (self.key, self.password)])
        f.addRow("", show)
        self.err = QLabel()
        self.err.setStyleSheet("color:#ff8a7d;")
        self.err.setWordWrap(True)
        f.addRow(self.err)
        bb = QDialogButtonBox()
        ok = bb.addButton("Zapisz", QDialogButtonBox.AcceptRole)
        ok.setObjectName("accent")
        bb.addButton("Anuluj", QDialogButtonBox.RejectRole)
        bb.accepted.connect(self.check)
        bb.rejected.connect(self.reject)
        f.addRow(bb)

    @staticmethod
    def secret(text):
        e = QLineEdit(text)
        e.setEchoMode(QLineEdit.Password)
        return e

    def check(self):
        u, srv = self.url.text().strip(), self.server.text().strip()
        key = self.key.text().strip()
        if u and "://" not in u:
            u = "https://" + u
        host = u.split("://", 1)[-1].split("/")[0]
        if not self.name.text().strip():
            self.err.setText("Wpisz nazwę.")
        elif u and (not u.lower().startswith(("http://", "https://")) or "." not in host or " " in u):
            self.err.setText("Adres strony jest nieprawidłowy.")
        elif srv and (not srv.lower().startswith(("rtmp://", "rtmps://")) or " " in srv
                      or not urllib.parse.urlsplit(srv).path.strip("/")):
            self.err.setText("Serwer musi zaczynać się od rtmp:// albo rtmps:// i mieć coś po ukośniku. "
                             "Skopiuj go z portalu w całości.")
        elif bool(srv) != bool(key):
            self.err.setText("Do nadawania z programu potrzebny jest i serwer, i klucz.")
        elif not srv and not u:
            self.err.setText("Wpisz adres strony albo serwer i klucz.")
        else:
            self.result_value = platform({
                "name": self.name.text().strip(), "url": u, "on": self.on, "server": srv,
                "key": protect(key), "user": protect(self.user.text().strip()),
                "password": protect(self.password.text().strip())})
            self.accept()


class Level(QWidget):
    """Wskaznik glosnosci mikrofonu."""

    def __init__(self):
        super().__init__()
        self.setFixedHeight(8)
        self.v = 0.0

    def set(self, v):
        v = min(1.0, (max(v, 1e-4) ** 0.4)) if v > 0.0005 else 0.0
        if abs(v - self.v) > 0.005:
            self.v = v
            self.update()

    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.setPen(Qt.NoPen)
        r = QRectF(0, 2, self.width(), 4)
        p.setBrush(QColor("#34363b"))
        p.drawRoundedRect(r, 2, 2)
        if self.v > 0.01:
            p.setBrush(QColor(LIVE if self.v > 0.97 else "#7fcf8e"))
            p.drawRoundedRect(QRectF(0, 2, self.width() * self.v, 4), 2, 2)


class WifiDialog(QDialog):
    def __init__(self, parent, url):
        super().__init__(parent)
        self.setWindowTitle("Kamera przez Wi-Fi")
        self.setMinimumWidth(500)
        l = QVBoxLayout(self)
        l.setContentsMargins(20, 20, 20, 20)
        l.setSpacing(12)
        t = QLabel("Wpisz adres obrazu z kamery w Twojej sieci. Telefon może nią być dzięki "
                   "aplikacji typu „IP Webcam”, która pokazuje taki adres.")
        t.setWordWrap(True)
        l.addWidget(t)
        self.url = QLineEdit(url)
        self.url.setPlaceholderText("http://192.168.1.20:8080/video  albo  rtsp://…")
        l.addWidget(self.url)
        self.err = QLabel()
        self.err.setStyleSheet("color:#ff8a7d;")
        l.addWidget(self.err)
        bb = QDialogButtonBox()
        ok = bb.addButton("Połącz", QDialogButtonBox.AcceptRole)
        ok.setObjectName("accent")
        bb.addButton("Anuluj", QDialogButtonBox.RejectRole)
        bb.accepted.connect(self.check)
        bb.rejected.connect(self.reject)
        l.addWidget(bb)

    def check(self):
        if self.url.text().strip().lower().startswith(("http://", "https://", "rtsp://")):
            self.accept()
        else:
            self.err.setText("Adres musi zaczynać się od http:// albo rtsp://")


class Window(QMainWindow):
    update_found = Signal(object, str)
    update_progress = Signal(int)
    update_ready = Signal(str)

    def __init__(self, vcam=None, vcam_error=""):
        super().__init__()
        self.s = load_settings()
        self.vcam_error = vcam_error
        self.capture = None
        self.live_since = None
        self.shown_error = False
        self.mic_note = ""
        self.audio = None
        self.streamer = None
        self.stopping = []
        self.update_info = None
        self.restore_mic()
        self.setWindowTitle(f"{APP} {VERSION}")
        self.setWindowIcon(QIcon(QPixmap.fromImage(icon_image())))
        self.resize(1200, 720)

        root = QWidget()
        self.setCentralWidget(root)
        lay = QHBoxLayout(root)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)

        left = QVBoxLayout()
        left.setContentsMargins(22, 20, 22, 20)
        left.setSpacing(14)
        self.view = Preview()
        left.addWidget(self.view, 1)
        row = QHBoxLayout()
        row.setSpacing(12)
        info = QVBoxLayout()
        info.setSpacing(2)
        self.state = QLabel()
        self.state.setObjectName("state")
        self.status = QLabel()
        self.status.setObjectName("hint")
        self.status.setWordWrap(True)
        self.status.setAlignment(Qt.AlignLeft | Qt.AlignTop)
        self.status.setFixedHeight(38)
        info.addWidget(self.state)
        info.addWidget(self.status)
        row.addLayout(info, 1)
        row.addSpacing(12)
        self.b_start = QPushButton("START")
        self.b_start.setObjectName("main")
        self.b_start.setMinimumWidth(140)
        self.b_pause = QPushButton("Przerwa")
        self.b_pause.setObjectName("pause")
        self.b_pause.setMinimumWidth(140)
        self.b_pause.setCheckable(True)
        self.b_start.clicked.connect(self.toggle_live)
        self.b_pause.toggled.connect(self.toggle_pause)
        row.addWidget(self.b_pause)
        row.addWidget(self.b_start)
        left.addLayout(row)
        lay.addLayout(left, 1)

        side = QFrame()
        side.setObjectName("side")
        side.setFixedWidth(364)
        sl = QVBoxLayout(side)
        sl.setContentsMargins(20, 20, 20, 20)
        sl.setSpacing(0)
        tabbox = QFrame()
        tabbox.setObjectName("tabs")
        tabs = QHBoxLayout(tabbox)
        tabs.setContentsMargins(4, 4, 4, 4)
        tabs.setSpacing(4)
        self.pages = QStackedWidget()
        grp = QButtonGroup(self)
        for i, t in enumerate(("Nadawanie", "Ustawienia")):
            b = QPushButton(t)
            b.setObjectName("tab")
            b.setCheckable(True)
            b.setChecked(i == 0)
            self.tab_settings = b
            b.clicked.connect(lambda _=False, i=i: self.pages.setCurrentIndex(i))
            grp.addButton(b)
            tabs.addWidget(b, 1)
        sl.addWidget(tabbox)
        sl.addWidget(self.pages, 1)
        self.pages.addWidget(self.page_live())
        area = QScrollArea()
        area.setWidgetResizable(True)
        area.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        area.viewport().setAutoFillBackground(False)
        area.setWidget(self.page_settings())
        self.pages.addWidget(area)
        lay.addWidget(side)

        self.out = Output(vcam)
        self.apply_picture()
        self.apply_format()
        self.out.start()
        self.fill_cameras()
        self.start_capture()
        self.start_audio()
        self.update_found.connect(self.on_update_found)
        self.update_progress.connect(lambda n: self.b_update.setText(f"Pobieram… {n}%"))
        self.update_ready.connect(self.on_update_ready)
        if WINDOWS:
            QTimer.singleShot(3000, lambda: self.look_for_update(True))

        self.timer = QTimer(self)
        self.timer.timeout.connect(self.tick)
        self.timer.start(40)

    # ---- strony panelu
    def head(self, text):
        l = QLabel(text)
        l.setObjectName("head")
        return l

    def page_live(self):
        w = QWidget()
        l = QVBoxLayout(w)
        l.setContentsMargins(0, 22, 0, 0)
        l.setSpacing(10)
        l.addWidget(self.head("Kamera"))
        r = QHBoxLayout()
        self.cam_box = QComboBox()
        self.cam_box.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.cam_box.setPlaceholderText("Wybierz kamerę")
        self.cam_box.activated.connect(self.pick_camera)
        b = QPushButton("Odśwież")
        b.clicked.connect(lambda: (self.fill_cameras(), self.fill_mics()))
        r.addWidget(self.cam_box, 1)
        r.addWidget(b)
        l.addLayout(r)
        l.addSpacing(8)
        l.addWidget(self.head("Mikrofon"))
        self.mic_box = QComboBox()
        self.mic_box.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.mic_box.activated.connect(self.pick_mic)
        l.addWidget(self.mic_box)
        self.level = Level()
        l.addWidget(self.level)
        self.fill_mics()
        l.addSpacing(8)
        l.addWidget(self.head("Platformy"))
        self.plist = QListWidget()
        self.plist.setItemDelegate(PlatformDelegate(self.plist))
        self.plist.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.plist.itemChanged.connect(self.platform_checked)
        self.plist.itemDoubleClicked.connect(lambda _: self.edit_platform())
        l.addWidget(self.plist, 1)
        r = QHBoxLayout()
        for t, fn in (("Dodaj", self.add_platform), ("Zmień", self.edit_platform),
                      ("Usuń", self.del_platform)):
            b = QPushButton(t)
            b.clicked.connect(fn)
            r.addWidget(b, 1)
        l.addLayout(r)
        self.b_open = QPushButton("Otwórz zaznaczone")
        self.b_open.setObjectName("accent")
        self.b_open.clicked.connect(self.open_platforms)
        l.addWidget(self.b_open)
        self.fill_platforms()
        return w

    def page_settings(self):
        w = QWidget()
        w.setObjectName("page")
        l = QVBoxLayout(w)
        l.setContentsMargins(0, 22, 8, 0)
        l.setSpacing(9)
        l.addWidget(self.head("Jakość"))
        self.res_box, self.fps_box = QComboBox(), QComboBox()
        for t, _w, h in RESOLUTIONS:
            self.res_box.addItem(t, h)
        for f in FPS:
            self.fps_box.addItem(f"{f} klatek na sekundę", f)
        self.res_box.setCurrentIndex(self.res_box.findData(self.s["height"]))
        self.fps_box.setCurrentIndex(self.fps_box.findData(self.s["fps"]))
        self.res_box.activated.connect(self.format_changed)
        self.fps_box.activated.connect(self.format_changed)
        l.addWidget(self.res_box)
        l.addWidget(self.fps_box)
        self.rate_box = QComboBox()
        self.rate_box.addItem("Szybkość wysyłania: automatyczna", 0)
        for k in (1500, 2500, 3500, 4500, 6000):
            self.rate_box.addItem(f"{k / 1000:.1f} Mb/s na platformę".replace(".", ","), k)
        self.rate_box.setCurrentIndex(max(0, self.rate_box.findData(self.s["bitrate"])))
        self.rate_box.activated.connect(self.rate_changed)
        l.addWidget(self.rate_box)
        self.enc_box = QComboBox()
        self.enc_box.addItem("Obraz koduje karta graficzna", "auto")
        self.enc_box.addItem("Obraz koduje procesor", "cpu")
        self.enc_box.setCurrentIndex(1 if self.s["encoder"] == "cpu" else 0)
        self.enc_box.activated.connect(self.encoder_changed)
        l.addWidget(self.enc_box)
        self.rate_hint = QLabel()
        self.rate_hint.setObjectName("hint")
        self.rate_hint.setWordWrap(True)
        l.addWidget(self.rate_hint)
        self.fmt_hint = QLabel("Aby zmienić jakość, najpierw naciśnij STOP.")
        self.fmt_hint.setObjectName("hint")
        self.fmt_hint.setWordWrap(True)
        self.fmt_hint.hide()
        l.addWidget(self.fmt_hint)
        l.addSpacing(12)
        l.addWidget(self.head("Obraz"))
        self.sliders = {}
        for key, name in (("brightness", "Jasność"), ("contrast", "Kontrast"),
                          ("saturation", "Nasycenie")):
            r = QHBoxLayout()
            t = QLabel(name)
            t.setFixedWidth(78)
            s = QSlider(Qt.Horizontal)
            s.setRange(-100, 100)
            v = QLabel()
            v.setFixedWidth(38)
            v.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
            s.valueChanged.connect(lambda x, k=key, v=v: self.slide(k, x, v))
            r.addWidget(t)
            r.addWidget(s, 1)
            r.addWidget(v)
            l.addLayout(r)
            self.sliders[key] = s
            v.setText(str(self.s[key]))
            s.setValue(self.s[key])
        b = QPushButton("Przywróć obraz z kamery")
        b.clicked.connect(lambda: [x.setValue(0) for x in self.sliders.values()])
        l.addWidget(b)
        self.c_mirror = Switch("Odbicie lustrzane")
        self.c_fill = Switch("Wypełnij kadr bez czarnych pasów")
        self.c_mirror.setChecked(self.s["mirror"])
        self.c_fill.setChecked(self.s["fill"])
        self.c_mirror.toggled.connect(lambda v: self.flag("mirror", v))
        self.c_fill.toggled.connect(lambda v: self.flag("fill", v))
        l.addWidget(self.c_mirror)
        l.addWidget(self.c_fill)
        l.addSpacing(12)
        l.addWidget(self.head("Opóźnienie dźwięku"))
        d = QHBoxLayout()
        self.delay = QSlider(Qt.Horizontal)
        self.delay.setRange(0, 50)
        self.delay_val = QLabel()
        self.delay_val.setFixedWidth(58)
        self.delay_val.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        self.delay.valueChanged.connect(self.delay_changed)
        d.addWidget(self.delay, 1)
        d.addWidget(self.delay_val)
        l.addLayout(d)
        self.delay.setValue(self.s["audio_delay"] // 20)
        self.delay_changed(self.delay.value())
        t = QLabel("Zwiększ, gdy widzowie słyszą Cię, zanim zobaczą ruch ust. Zadziała od następnego START.")
        t.setObjectName("hint")
        t.setWordWrap(True)
        l.addWidget(t)
        l.addSpacing(12)
        l.addWidget(self.head("Napis podczas przerwy"))
        self.e_break = QLineEdit(self.s["break_text"])
        self.e_break.setMaxLength(80)
        self.e_break.editingFinished.connect(self.break_changed)
        l.addWidget(self.e_break)
        l.addSpacing(12)
        l.addWidget(self.head(f"Wersja {VERSION}"))
        self.b_update = QPushButton("Sprawdź aktualizacje")
        self.b_update.clicked.connect(self.update_clicked)
        l.addWidget(self.b_update)
        l.addStretch(1)
        return w

    # ---- mikrofon
    def fill_mics(self):
        self.mic_box.clear()
        self.mic_box.addItem("Domyślny mikrofon Windows", "default")
        for mid, name in Mic.list():
            self.mic_box.addItem(name, mid)
        self.mic_box.addItem("Bez dźwięku", "silent")
        i = self.mic_box.findData(self.s["mic"])
        if i < 0:
            self.mic_box.insertItem(0, "Wybrany mikrofon (odłączony)", self.s["mic"])
            i = 0
        self.mic_box.setCurrentIndex(i)

    def pick_mic(self, _i):
        self.restore_mic()
        self.s["mic"] = self.mic_box.currentData()
        save_settings(self.s)
        self.start_audio()
        if self.out.paused:
            self.mute_mic()

    def mute_mic(self):
        """Wycisza mikrofon; zapamietuje to, zeby go przywrocic nawet po awarii programu."""
        self.mic_note = "off"
        if self.s["mic"] == "silent":
            self.mic_note = "ok"
            return
        try:
            if Mic.muted(self.s["mic"]):
                self.mic_note = "ok"         # byl wyciszony juz wczesniej, nie ruszamy go
                return
            self.s["mic_muted"] = Mic.mute(self.s["mic"], True)
            self.mic_note = "ok"
            save_settings(self.s)
        except Exception:
            self.mic_note = "error"

    def restore_mic(self):
        self.mic_note = ""
        if self.s["mic_muted"]:
            try:
                Mic.mute(self.s["mic_muted"], False)
            except Exception:
                return                       # odlaczony; sprobujemy przy nastepnej okazji
            self.s["mic_muted"] = ""
            save_settings(self.s)

    def start_audio(self):
        if self.audio:
            self.audio.stop()
        name = "" if self.s["mic"] == "default" else None
        for mid, n in Mic.list():
            if mid == self.s["mic"]:
                name = n
        self.audio = Audio(name)
        self.audio.start()
        if self.streamer:
            self.streamer.audio = self.audio

    # ---- nadawanie z programu
    def bitrate(self):
        return self.s["bitrate"] or auto_bitrate(self.s["height"], self.s["fps"])

    def direct_now(self):
        return [p for p in self.s["platforms"] if p["on"] and is_direct(p)]

    def start_stream(self):
        o = self.out
        self.streamer = Streamer(o.w, o.h, o.fps, self.bitrate(), self.audio,
                                 lambda: o.paused or not o.live, self.s["audio_delay"],
                                 ENCODERS[-1:] if self.s["encoder"] == "cpu" else None)
        for p in self.direct_now():
            self.add_target(p)
        self.streamer.start()
        o.streamer = self.streamer

    def add_target(self, p):
        self.streamer.add(id(p), p["name"], p["server"], unprotect(p["key"]),
                          unprotect(p["user"]), unprotect(p["password"]))

    def stop_stream(self):
        self.out.streamer = None
        if self.streamer:
            self.stopping = list(self.streamer.targets.values())
            self.streamer.stop()
            self.streamer = None

    def sync_target(self, p, there=True):
        """Zmiana platformy w trakcie nadawania."""
        if self.streamer:
            self.streamer.remove(id(p))
            if there and p["on"] and is_direct(p):
                self.add_target(p)
        elif self.out.live and there and p["on"] and is_direct(p):
            self.start_stream()

    # ---- aktualizacje
    def look_for_update(self, quiet):
        def work():
            try:
                self.update_found.emit(check_update(), "" if quiet else "none")
            except Exception:
                self.update_found.emit(None, "" if quiet else "error")
        if not quiet:
            self.b_update.setEnabled(False)
            self.b_update.setText("Sprawdzam…")
        threading.Thread(target=work, daemon=True).start()

    def on_update_found(self, info, note):
        self.update_info = info
        self.b_update.setEnabled(True)
        if info:
            self.b_update.setText(f"Aktualizuj do {info[0]}")
            self.b_update.setObjectName("accent")
            self.tab_settings.setText("Ustawienia  •")
        else:
            self.b_update.setText({"none": "Masz najnowszą wersję", "error": "Nie udało się sprawdzić, spróbuj ponownie"
                                   }.get(note, "Sprawdź aktualizacje"))
        self.b_update.style().unpolish(self.b_update)
        self.b_update.style().polish(self.b_update)

    def update_clicked(self):
        if not self.update_info:
            self.look_for_update(False)
            return
        if self.out.live:
            self.note("Najpierw STOP", "Aktualizacja zamyka program, więc zakończ transmisję.")
            return
        _v, url, digest = self.update_info
        self.b_update.setEnabled(False)

        def work():
            try:
                self.update_ready.emit(download_update(url, digest, self.update_progress.emit))
            except Exception:
                self.update_ready.emit("")
        threading.Thread(target=work, daemon=True).start()

    def on_update_ready(self, path):
        self.b_update.setEnabled(True)
        if not path or self.out.live:
            self.b_update.setText("Nie udało się pobrać, spróbuj ponownie" if not path
                                  else f"Aktualizuj do {self.update_info[0]}")
            return
        try:
            os.startfile(path)
        except OSError:                  # odmowa w okienku Windows
            self.b_update.setText(f"Aktualizuj do {self.update_info[0]}")
            return
        self.close()

    # ---- kamera
    def fill_cameras(self):
        self.cams = list_cameras()
        self.cam_box.clear()
        for cid, name, _i, _b in self.cams:
            self.cam_box.addItem(name, ("usb", cid, name))
        saved = self.s["camera"]
        if saved == "wifi" or self.s["wifi"]:
            self.cam_box.addItem("Wi-Fi: " + self.s["wifi"].split("://")[-1].split("@")[-1].split("/")[0], ("wifi", self.s["wifi"], ""))
        self.cam_box.addItem("Kamera przez Wi-Fi…", ("new", "", ""))
        idx = -1
        for i in range(self.cam_box.count()):
            k, a, n = self.cam_box.itemData(i)
            if (k == "usb" and a == saved) or (k == "wifi" and saved == "wifi"):
                idx = i
        if idx < 0 and saved not in ("", "wifi"):
            # ta sama kamera w innym gniezdzie USB
            for i in range(self.cam_box.count()):
                if self.cam_box.itemData(i)[2] == self.s["camera_name"]:
                    idx = i
                    break
        if idx < 0:
            if saved:        # wybrana kamera jest teraz odlaczona
                self.cam_box.insertItem(0, f"{self.s['camera_name']} (odłączona)",
                                        ("usb", saved, self.s["camera_name"]))
                idx = 0
            elif self.cams:
                idx = 0
                self.s["camera"], self.s["camera_name"] = self.cams[0][0], self.cams[0][1]
        self.cam_box.setCurrentIndex(idx)

    def pick_camera(self, i):
        kind, a, name = self.cam_box.itemData(i)
        if kind == "new":
            d = WifiDialog(self, self.s["wifi"])
            if d.exec() != QDialog.Accepted:
                self.fill_cameras()
                return
            self.s["wifi"], self.s["camera"] = d.url.text().strip(), "wifi"
            self.s["camera_name"] = "Kamera Wi-Fi"
        elif kind == "wifi":
            self.s["camera"], self.s["camera_name"] = "wifi", "Kamera Wi-Fi"
        else:
            self.s["camera"], self.s["camera_name"] = a, name
        save_settings(self.s)
        self.fill_cameras()
        self.start_capture()

    def start_capture(self):
        old, self.capture = self.capture, None
        self.out.capture = None
        if old:
            old.stop()
            old.join(3)
        if not self.s["camera"]:
            return
        src = ("wifi", self.s["wifi"], "") if self.s["camera"] == "wifi" \
            else ("usb", self.s["camera"], self.s["camera_name"])
        self.capture = Capture(src, self.out.w, self.out.h, self.out.fps)
        self.out.capture = self.capture
        self.capture.start()

    # ---- ustawienia
    def rate_changed(self):
        self.s["bitrate"] = self.rate_box.currentData()
        self.show_rate()
        save_settings(self.s)

    def encoder_changed(self):
        self.s["encoder"] = self.enc_box.currentData()
        save_settings(self.s)

    def show_rate(self):
        n = len(self.direct_now())
        mb = f"{self.bitrate() / 1000:.1f}".replace(".", ",")
        text = f"Wysyłanie {mb} Mb/s na każdą platformę."
        if n > 1:
            need = f"{n * (self.bitrate() + 128) * 1.25 / 1000:.0f}"
            text += f" Na {n} naraz potrzebujesz około {need} Mb/s uploadu."
        self.rate_hint.setText(text)

    def delay_changed(self, v):
        self.s["audio_delay"] = v * 20
        self.delay_val.setText(f"{v * 20} ms")

    def apply_format(self):
        w, h = next((r[1], r[2]) for r in RESOLUTIONS if r[2] == self.s["height"])
        self.out.w, self.out.h, self.out.fps = w, h, self.s["fps"]
        self.out.card = break_card(self.s["break_text"], w, h)
        self.out.idle_card = break_card("Zaraz zaczynamy", w, h)

    def format_changed(self):
        if self.out.live:
            return
        self.s["height"], self.s["fps"] = self.res_box.currentData(), self.fps_box.currentData()
        self.apply_format()
        self.show_rate()
        save_settings(self.s)
        self.start_capture()

    def apply_picture(self):
        self.out.mirror, self.out.fill = self.s["mirror"], self.s["fill"]
        self.out.matrix = color_matrix(self.s["brightness"], self.s["contrast"], self.s["saturation"])

    def slide(self, key, x, label):
        self.s[key] = x
        label.setText(str(x))
        if hasattr(self, "out"):
            self.apply_picture()

    def flag(self, key, v):
        self.s[key] = v
        self.apply_picture()

    def break_changed(self):
        self.s["break_text"] = self.e_break.text().strip()
        self.out.card = break_card(self.s["break_text"], self.out.w, self.out.h)
        save_settings(self.s)

    # ---- platformy
    def fill_platforms(self, select=0):
        self.plist.blockSignals(True)
        self.plist.clear()
        for p in self.s["platforms"]:
            it = QListWidgetItem(p["name"])
            it.setData(Qt.UserRole, p["url"])
            it.setData(Qt.UserRole + 1, "prosto z programu" if is_direct(p) else "w przeglądarce")
            it.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable | Qt.ItemIsUserCheckable)
            it.setCheckState(Qt.Checked if p["on"] else Qt.Unchecked)
            self.plist.addItem(it)
        self.plist.setCurrentRow(min(select, self.plist.count() - 1))
        self.plist.blockSignals(False)
        self.count_platforms()

    def count_platforms(self):
        n = sum(p["on"] and bool(p["url"]) for p in self.s["platforms"])
        if hasattr(self, "rate_hint"):
            self.show_rate()
        self.b_open.setText(f"Otwórz zaznaczone ({n})")
        self.b_open.setEnabled(n > 0)

    def platform_checked(self, it):
        p, on = self.s["platforms"][self.plist.row(it)], checked(it.data(Qt.CheckStateRole))
        if p["on"] == on:                # zmienil sie tylko napis stanu
            return
        p["on"] = on
        self.sync_target(p)
        self.count_platforms()
        save_settings(self.s)

    def add_platform(self):
        d = PlatformDialog(self)
        if d.exec() == QDialog.Accepted:
            self.s["platforms"].append(d.result_value)
            self.sync_target(d.result_value)
            save_settings(self.s)
            self.fill_platforms(len(self.s["platforms"]))

    def edit_platform(self):
        i = self.plist.currentRow()
        if i < 0:
            return
        p = self.s["platforms"][i]
        d = PlatformDialog(self, p)
        if d.exec() == QDialog.Accepted and p in self.s["platforms"]:
            changed = {k: v for k, v in d.result_value.items() if k != "on"}
            p.update(changed)
            self.sync_target(p)
            save_settings(self.s)
            self.fill_platforms(i)

    def del_platform(self):
        i = self.plist.currentRow()
        if i >= 0 and self.ask("Usunąć platformę?", f"„{self.s['platforms'][i]['name']}” zniknie z listy.", "Usuń"):
            self.sync_target(self.s["platforms"][i], False)
            del self.s["platforms"][i]
            save_settings(self.s)
            self.fill_platforms(i)

    def open_platforms(self):
        for p in self.s["platforms"]:
            if p["on"] and p["url"]:
                webbrowser.open_new_tab(p["url"])

    # ---- nadawanie
    def ask(self, title, text, yes):
        m = QMessageBox(self)
        m.setWindowTitle(APP)
        m.setText(f"<b>{title}</b>")
        m.setInformativeText(text)
        b = m.addButton(yes, QMessageBox.AcceptRole)
        m.setDefaultButton(m.addButton("Anuluj", QMessageBox.RejectRole))
        m.exec()
        return m.clickedButton() is b

    def note(self, title, text):
        m = QMessageBox(self)
        m.setWindowTitle(APP)
        m.setText(f"<b>{title}</b>")
        m.setInformativeText(text)
        m.addButton("Zamknij", QMessageBox.AcceptRole)
        m.exec()

    def toggle_live(self):
        if self.out.live:
            web = ", ".join(p["name"] for p in self.s["platforms"] if p["on"] and not is_direct(p))
            text = "Transmisje wysyłane z programu się skończą."
            if web:
                text += f"<br><br><b>{html.escape(web)}</b> nadaje osobno, z przeglądarki. Zakończ to na stronie."
            if self.ask("Zakończyć?", text, "Zakończ"):
                self.out.live = False
                self.stop_stream()
                self.b_pause.setChecked(False)
            return
        direct = self.direct_now()
        if not direct and self.out.vcam is None:
            self.note("Nie ma dokąd nadawać", "Zaznacz platformę i wpisz jej serwer oraz klucz przyciskiem Zmień.")
            return
        self.out.live = True
        if direct:
            self.start_stream()

    def fail(self, text):
        m = QMessageBox(self)
        m.setWindowTitle(APP)
        m.setText("<b>Nie udało się uruchomić wirtualnej kamery</b>")
        m.setInformativeText(text)
        m.addButton("Zamknij", QMessageBox.AcceptRole)
        m.exec()

    def toggle_pause(self, on):
        self.out.paused = on
        self.b_pause.setText("Wróć" if on else "Przerwa")
        if on:
            self.mute_mic()
        else:
            self.restore_mic()

    def tick(self):
        o, c = self.out, self.capture
        live = o.live
        dpr = self.view.devicePixelRatioF()
        b = self.view.box()
        o.preview_size = (max(16, int(b.width() * dpr)), max(9, int(b.height() * dpr)))
        f = o.preview
        if f is not None:
            self.view.img = QImage(f.data, f.shape[1], f.shape[0], f.shape[1] * 3, QImage.Format_BGR888).copy()
        state = c.state if c else "none"
        if state == "ok" and time.monotonic() - c.stamp > 1.5:
            state = "lost"
        self.view.message = "" if (o.paused and live) or state == "ok" else {
            "none": "Podłącz kamerę i naciśnij Odśwież.\n\nW Fujifilm X-S20 ustaw w menu tryb USB na USB WEBCAM.",
            "connecting": "Łączę się z kamerą…",
            "lost": "Brak obrazu z kamery. Próbuję połączyć się ponownie…\n\n"
                    "Sprawdź kabel i czy kamery nie używa inny program albo karta w przeglądarce."}[state]

        if live and self.live_since is None:
            self.live_since = time.monotonic()
            keep_awake(True)
        if not live and self.live_since is not None:
            self.live_since = None
            keep_awake(False)
        if self.b_start.property("live") != live:
            self.b_start.setProperty("live", live)
            self.b_start.setText("STOP" if live else "START")
            self.b_start.style().unpolish(self.b_start)
            self.b_start.style().polish(self.b_start)
            for x in (self.res_box, self.fps_box, self.rate_box, self.enc_box, self.delay):
                x.setEnabled(not live)
            self.fmt_hint.setVisible(live)
        self.level.set(self.audio.level if self.audio and not (o.paused and live) else 0)
        st, on_air, wanted = self.streamer, 0, 0
        for i, p in enumerate(self.s["platforms"]):
            text, color = ("prosto z programu" if is_direct(p) else "w przeglądarce"), ""
            t = st.targets.get(id(p)) if st else None
            if t:
                wanted += 1
                if t.state == "live":
                    on_air += 1
                    t.was_live = True
                    text, color = "nadaje", "#7fcf8e"
                elif t.state == "retry":
                    text, color = ("zerwane, łączę ponownie" if getattr(t, "was_live", False)
                                   else "nie łączy się, sprawdź klucz"), "#ff8a7d"
                else:
                    text, color = "łączę się…", PAUSE
                if st.state == "error":
                    text, color = "błąd kodowania obrazu", "#ff8a7d"
            it = self.plist.item(i)
            if it and it.data(Qt.UserRole + 1) != text:
                it.setData(Qt.UserRole + 2, color)
                it.setData(Qt.UserRole + 1, text)
        clock = ""
        if live:
            t = int(time.monotonic() - self.live_since)
            clock = f"  {t // 3600}:{t // 60 % 60:02}:{t % 60:02}"
        if o.paused:
            title, tally = "Przerwa" + clock, PAUSE
        elif live:
            title = "Widać Cię" if on_air or o.receiving else "Łączę się" if wanted else "Obraz włączony"
            title, tally = title + clock, LIVE
        else:
            title, tally = "Gotowe, jeszcze Cię nie widać" if state == "ok" else "Czekam na kamerę", IDLE
        self.view.tally = tally
        if self.state.text() != title:
            self.state.setText(title)
            self.state.setStyleSheet("" if tally == IDLE else f"color:{tally};")

        cam = f"Kamera {c.real}. " if c and state == "ok" else ""
        got = "Przeglądarka jest połączona. " if o.receiving else ""
        if o.paused:
            what = "Widzowie widzą napis. " if live else ""
            msg = what + {"ok": "Mikrofon jest wyciszony.",
                          "error": "Z programu idzie cisza. W przeglądarce wycisz mikrofon na portalu."
                          }.get(self.mic_note, "")
        elif live and state != "ok":
            msg = "Brak obrazu z kamery. Widzowie widzą napis przerwy."
        elif not live:
            names = ", ".join(p["name"] for p in self.direct_now())
            msg = (f"START zacznie nadawać na: {names}." if names else
                         got + "Przyciskiem Zmień wpisz serwer i klucz platformy.")
        elif st and st.state == "error":
            msg = "Nie udało się zakodować obrazu. Naciśnij STOP i wybierz niższą jakość."
        elif wanted and self.s["mic"] != "silent" and not self.audio.ok and time.monotonic() - self.live_since > 4:
            msg = "Obraz idzie, ale mikrofon nie daje dźwięku. Wybierz inny albo sprawdź kabel."
        elif 0 < o.real_fps < o.fps * 0.8 and time.monotonic() - self.live_since > 6:
            msg = (f"Komputer nie nadąża: {o.real_fps:.0f} z {o.fps} klatek na sekundę. "
                   "Zatrzymaj i wybierz niższą jakość w Ustawieniach.")
        elif wanted:
            msg = f"Nadaje {on_air} z {wanted}. Obraz przygotowuje {st.encoder or 'program'}."
        elif o.receiving:
            msg = cam + "Przeglądarka jest połączona."
        else:
            msg = "Żadna zaznaczona platforma nie ma serwera i klucza, więc program nigdzie nie nadaje."
        if self.status.text() != msg:
            self.status.setText(msg)
        self.view.update()
        if o.error == "start" and not self.shown_error:
            self.shown_error = True
            QTimer.singleShot(0, lambda: self.fail("Sprawdź, czy program nie jest otwarty drugi raz. "
                                                   "Jeśli nie, zamknij przeglądarkę i otwórz ją ponownie."))

    def closeEvent(self, e):
        if self.out.live and not self.ask("Zamknąć program?", "Transmisje z programu się zakończą.", "Zamknij"):
            e.ignore()
            return
        self.timer.stop()
        self.hide()
        guard = threading.Timer(8, force_exit)      # gdyby cos sie zawiesilo przy zamykaniu
        guard.daemon = True
        guard.start()
        self.restore_mic()
        self.stop_stream()
        end = time.monotonic() + 3
        for t in self.stopping:
            if t.is_alive():
                t.join(max(0, end - time.monotonic()))
        if self.audio:
            self.audio.stop()
        try:
            save_settings(self.s)
        except OSError:
            pass
        self.out.stop_flag.set()
        if self.capture:
            self.capture.stop()
        self.out.join(2)
        if self.capture:
            self.capture.join(2)         # oddaj aparat innym programom
        keep_awake(False)
        e.accept()


def keep_awake(on):
    if WINDOWS:
        ctypes.windll.kernel32.SetThreadExecutionState(0x80000003 if on else 0x80000000)


def arrow_file():
    """Strzalka do list rozwijanych, rysowana przy starcie."""
    import tempfile
    p = os.path.join(tempfile.gettempdir(), "kamerka_strzalka.png")
    img = QImage(28, 28, QImage.Format_ARGB32)
    img.fill(Qt.transparent)
    q = QPainter(img)
    q.setRenderHint(QPainter.Antialiasing)
    q.setPen(QPen(QColor("#a3a19b"), 3, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
    q.drawPolyline([QPointF(6, 10), QPointF(14, 18), QPointF(22, 10)])
    q.end()
    img.save(p)
    return p.replace("\\", "/")


def main():
    if "--ikona" in sys.argv:
        QGuiApplication(["x", "-platform", "offscreen"])
        sys.exit(0 if icon_image().save(sys.argv[sys.argv.index("--ikona") + 1]) else 1)
    app = QApplication(sys.argv)
    app.setStyle("Fusion")
    app.setStyleSheet(STYLE.replace("ARROW", arrow_file()))
    lock = QLockFile(os.path.join(os.path.dirname(settings_path()), "kamerka.lock"))
    os.makedirs(os.path.dirname(settings_path()), exist_ok=True)
    lock.setStaleLockTime(0)
    if not lock.tryLock(300):
        QMessageBox.information(None, APP, "Kamerka jest już otwarta. Poszukaj jej na pasku zadań.")
        sys.exit(0)
    vcam, err = None, ""
    try:
        vcam = VirtualCam()
    except OSError:
        err = "Brakuje pliku kamera64.dll. Zainstaluj program ponownie."
    w = Window(vcam, err)
    w.show()
    code = app.exec()
    lock.unlock()
    force_exit(code)


if __name__ == "__main__":
    main()
