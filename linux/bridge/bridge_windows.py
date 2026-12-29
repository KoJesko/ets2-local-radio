# SPDX-License-Identifier: MIT
"""Windows platform layer of coach-mpris-bridge (imported by coach-mpris-bridge.py on Windows only).

* Players: the Windows media controls (GlobalSystemMediaTransportControlsSessionManager, "SMTC" - what the volume
  flyout shows), via the winrt-* packages, mapped to the same MPRIS-shaped dicts the Linux code reads.
* Audio for song recognition: WASAPI process loopback of the browser (Windows 10 2004+), so the game is not
  recorded; system-wide loopback of the default output only if process loopback is unavailable.
* Recognition: shazamio (the Shazam client songrec also talks to), same JSON as `songrec recognize -j`.
Everything else (Local Radio, ICY titles, YAMNet, HTTP) is shared with Linux in coach-mpris-bridge.py.
"""

import asyncio
import ctypes
import ctypes.wintypes as wt
import datetime
import hashlib
import os
import struct
import threading
import time
import uuid
import wave

from winrt.windows.media.control import GlobalSystemMediaTransportControlsSessionManager as _Manager

REC_NAME = "shazamio"
MAX_COVER = 8 * 1024 * 1024


def log(*a):  # replaced by the bridge's logger
    pass


# --------------------------------------------------------------------------- Windows media controls (SMTC)

_loop = asyncio.new_event_loop()
threading.Thread(target=_loop.run_forever, daemon=True, name="smtc").start()
_lock = threading.Lock()
_manager = None
_sessions = {}     # name -> session object (from the last players() call)
_thumbs = {}       # "smtc:<name>:<hash>" -> thumbnail stream reference
_names = {}        # app id -> display name

STATUS = {3: "Stopped", 4: "Playing", 5: "Paused"}   # GlobalSystemMediaTransportControlsSessionPlaybackStatus


def _run(coro, timeout=3.0):
    return asyncio.run_coroutine_threadsafe(coro, _loop).result(timeout)


def _secs(td):
    try:
        return max(td.total_seconds(), 0.0)
    except (AttributeError, OverflowError):
        return 0.0


def _model(name, aumid, props, info, tl):
    """MPRIS-shaped properties: PlaybackStatus, Metadata (xesam:*, mpris:length/artUrl), Position (microseconds)."""
    status = STATUS.get(int(info.playback_status), "Stopped") if info else "Stopped"
    title = artist = album = ""
    md = {"bridge:app": aumid}
    if props is not None:
        title, artist, album = props.title or "", props.artist or "", props.album_title or ""
        if props.thumbnail is not None:
            key = f"smtc:{name}:" + hashlib.sha1(f"{title}\n{artist}\n{album}".encode()).hexdigest()[:12]
            _thumbs[key] = props.thumbnail
            md["mpris:artUrl"] = key
    md.update({"xesam:title": title, "xesam:artist": artist, "xesam:album": album})
    length = pos = 0.0
    if tl is not None:
        length = max(_secs(tl.end_time) - _secs(tl.start_time), 0.0)
        pos = _secs(tl.position)
        # The position is a snapshot from last_updated_time: move it on while playing.
        upd = tl.last_updated_time
        if status == "Playing" and upd and upd.year > 1601:
            now = datetime.datetime.now(datetime.timezone.utc)
            rate = (info.playback_rate if info and info.playback_rate else 1.0)
            pos += max((now - upd).total_seconds(), 0.0) * rate
        if length:
            pos = min(pos, length)
    md["mpris:length"] = int(length * 1e6)
    return {"PlaybackStatus": status, "Metadata": md, "Position": int(pos * 1e6)}


async def _list():
    global _manager
    if _manager is None:
        _manager = await _Manager.request_async()
    out, seen = [], {}
    for s in _manager.get_sessions():
        aumid = s.source_app_user_model_id or "unknown"
        seen[aumid] = seen.get(aumid, 0) + 1
        name = aumid if seen[aumid] == 1 else f"{aumid}#{seen[aumid]}"
        try:
            props = await s.try_get_media_properties_async()
        except Exception:
            props = None
        try:
            info, tl = s.get_playback_info(), s.get_timeline_properties()
        except Exception:
            info = tl = None
        out.append((name, s, _model(name, aumid, props, info, tl)))
    return out


def players():
    """(name, properties) of all media sessions; name = the app's id (AppUserModelID)."""
    try:
        found = _run(_list())
    except Exception as e:
        log(f"media controls: {e!r}")
        return []
    with _lock:
        _sessions.clear()
        _sessions.update({n: s for n, s, _ in found})
        if len(_thumbs) > 64:   # old tracks
            live = {p["Metadata"].get("mpris:artUrl") for _, _, p in found}
            for k in [k for k in _thumbs if k not in live]:
                _thumbs.pop(k, None)
    return [(n, p) for n, _, p in found]


def get_props(name):
    return next((p for n, p in players() if n == name), None)


KNOWN_APPS = {"brave": "Brave", "chrome": "Google Chrome", "msedge": "Microsoft Edge", "308046b0af4a39cb": "Firefox",
              "firefox": "Firefox", "opera": "Opera", "vivaldi": "Vivaldi", "spotify": "Spotify", "vlc": "VLC"}


def identity(name):
    aumid = (name or "").split("#")[0]
    if aumid not in _names:
        display = ""
        try:
            from winrt.windows.applicationmodel import AppInfo
            display = AppInfo.get_from_app_user_model_id(aumid).display_info.display_name
        except Exception:
            pass
        if not display:
            base = aumid.replace("\\", "/").split("/")[-1].split("!")[-1]
            parts = (base[:-4] if base.lower().endswith(".exe") else base).split(".")
            # Reverse-domain ids (io.music-assistant.companion): the name is the part after the domain ending.
            stem = parts[1] if len(parts) > 2 and parts[0].lower() in ("com", "org", "net", "io", "app", "dev") \
                else parts[0]
            display = KNOWN_APPS.get(stem.lower(), stem or aumid)
        _names[aumid] = display
    return _names[aumid]


def position(name):
    with _lock:
        known = name in _sessions
    p = get_props(name) if known else None
    return (p or {}).get("Position", 0) / 1e6


def command(name, action):
    with _lock:
        s = _sessions.get(name)
    if s is None:
        return False
    try:
        op = {"previous": s.try_skip_previous_async, "playpause": s.try_toggle_play_pause_async,
              "next": s.try_skip_next_async}[action]()
        return bool(_run(op))
    except Exception as e:
        log(f"{action}: {e!r}")
        return False


def seek(name, props, seconds):
    with _lock:
        s = _sessions.get(name)
    if s is None:
        return False
    try:
        return bool(_run(s.try_change_playback_position_async(int(max(seconds, 0) * 1e7))))
    except Exception as e:
        log(f"seek: {e!r}")
        return False


async def _read_thumb(ref):
    from winrt.windows.storage.streams import DataReader
    stream = await ref.open_read_async()
    size = int(stream.size)
    if not size or size > MAX_COVER:
        return None
    reader = DataReader(stream.get_input_stream_at(0))
    got = await reader.load_async(size)
    return bytes(reader.read_buffer(got))


def thumbnail(src):
    """Image bytes of a session's thumbnail ("smtc:..." cover address from players())."""
    ref = _thumbs.get(src)
    if ref is None:
        return None
    try:
        return _run(_read_thumb(ref), timeout=5)
    except Exception as e:
        log(f"cover: {e!r}")
        return None


# --------------------------------------------------------------------------- browser process

class _PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [("dwSize", wt.DWORD), ("cntUsage", wt.DWORD), ("th32ProcessID", wt.DWORD),
                ("th32DefaultHeapID", ctypes.c_size_t), ("th32ModuleID", wt.DWORD), ("cntThreads", wt.DWORD),
                ("th32ParentProcessID", wt.DWORD), ("pcPriClassBase", ctypes.c_long), ("dwFlags", wt.DWORD),
                ("szExeFile", ctypes.c_wchar * 260)]


_k32 = ctypes.WinDLL("kernel32", use_last_error=True)
_k32.CreateToolhelp32Snapshot.restype = wt.HANDLE
_k32.CreateToolhelp32Snapshot.argtypes = (wt.DWORD, wt.DWORD)
_k32.Process32FirstW.argtypes = _k32.Process32NextW.argtypes = (wt.HANDLE, ctypes.POINTER(_PROCESSENTRY32W))
_k32.CloseHandle.argtypes = (wt.HANDLE,)
_k32.CreateEventW.restype = wt.HANDLE
_k32.CreateEventW.argtypes = (ctypes.c_void_p, wt.BOOL, wt.BOOL, wt.LPCWSTR)
_k32.WaitForSingleObject.argtypes = (wt.HANDLE, wt.DWORD)
_k32.WaitForSingleObject.restype = wt.DWORD


def _processes():
    snap = _k32.CreateToolhelp32Snapshot(0x2, 0)  # TH32CS_SNAPPROCESS
    if not snap or snap == wt.HANDLE(-1).value:
        return []
    out, e = [], _PROCESSENTRY32W()
    e.dwSize = ctypes.sizeof(e)
    try:
        ok = _k32.Process32FirstW(snap, ctypes.byref(e))
        while ok:
            out.append((e.th32ProcessID, e.th32ParentProcessID, e.szExeFile.lower()))
            ok = _k32.Process32NextW(snap, ctypes.byref(e))
    finally:
        _k32.CloseHandle(snap)
    return out


BROWSER_EXES = {"brave": "brave.exe", "chrome": "chrome.exe", "msedge": "msedge.exe", "308046b0af4a39cb": "firefox.exe",
                "firefox": "firefox.exe", "librewolf": "librewolf.exe", "vivaldi": "vivaldi.exe", "opera": "opera.exe"}


def browser_pid(app):
    """Main process of the program that owns the media session `app` (its app id): the audio of a Chromium browser
    comes from a child process (the audio service), so the whole process tree under this one is recorded.
    Without a match: any running browser's main process (like the Linux build picks any browser stream)."""
    procs = _processes()
    exe_of = {pid: exe for pid, _, exe in procs}
    base = (app or "").replace("\\", "/").split("/")[-1].lower()
    want = {base} if base.endswith(".exe") else {BROWSER_EXES.get(base.split(".")[0].split("!")[0],
                                                                   base.split(".")[0] + ".exe")} if base else set()
    for names in (want, set(BROWSER_EXES.values())):
        roots = [pid for pid, ppid, exe in procs if exe in names and exe_of.get(ppid) != exe]
        if roots:
            return roots[0]
    return None


# --------------------------------------------------------------------------- WASAPI loopback capture

class _GUID(ctypes.Structure):
    _fields_ = [("d1", ctypes.c_ulong), ("d2", ctypes.c_ushort), ("d3", ctypes.c_ushort), ("d4", ctypes.c_ubyte * 8)]


def _guid(s):
    return _GUID.from_buffer_copy(uuid.UUID(s).bytes_le)


IID_IUnknown = _guid("00000000-0000-0000-C000-000000000046")
IID_IAgileObject = _guid("94ea2b94-e9cc-49e0-c0ff-ee64ca8f5b90")
IID_IActivateCompletion = _guid("41D949AB-9862-444A-80F6-C261334DA5EB")
IID_IAudioClient = _guid("1CB9AD4C-DBFA-4c32-B178-C2F568A703B2")
IID_IAudioCaptureClient = _guid("C8ADBD64-E71E-48a0-A4DE-185C395CD317")
CLSID_MMDeviceEnumerator = _guid("BCDE0395-E52F-467C-8E3D-C4579291692E")
IID_IMMDeviceEnumerator = _guid("A95664D2-9614-4F35-A746-DE8DB63617E6")

LOOPBACK, EVENTCALLBACK = 0x00020000, 0x00040000
AUTOCONVERTPCM, SRC_DEFAULT_QUALITY = 0x80000000, 0x08000000
BUFFERFLAGS_SILENT = 0x2
RATE, CHANNELS, BITS = 16000, 1, 16   # 16 kHz mono s16: what Shazam fingerprints use and YAMNet expects


class _WAVEFORMATEX(ctypes.Structure):
    _pack_ = 1
    _fields_ = [("wFormatTag", ctypes.c_ushort), ("nChannels", ctypes.c_ushort), ("nSamplesPerSec", ctypes.c_ulong),
                ("nAvgBytesPerSec", ctypes.c_ulong), ("nBlockAlign", ctypes.c_ushort),
                ("wBitsPerSample", ctypes.c_ushort), ("cbSize", ctypes.c_ushort)]


class _BLOBVARIANT(ctypes.Structure):  # PROPVARIANT holding a VT_BLOB
    _fields_ = [("vt", ctypes.c_ushort), ("r1", ctypes.c_ushort), ("r2", ctypes.c_ushort), ("r3", ctypes.c_ushort),
                ("cbSize", ctypes.c_ulong), ("pBlobData", ctypes.c_void_p)]


def _vcall(ptr, index, *argtypes):
    """Method `index` of the COM object at `ptr` (HRESULT failures raise OSError)."""
    vtbl = ctypes.cast(ptr, ctypes.POINTER(ctypes.c_void_p))[0]
    fn = ctypes.cast(vtbl, ctypes.POINTER(ctypes.c_void_p))[index]
    proto = ctypes.WINFUNCTYPE(ctypes.HRESULT, ctypes.c_void_p, *argtypes)(fn)
    return lambda *a: proto(ptr, *a)


def _release(ptr):
    if ptr:
        vtbl = ctypes.cast(ptr, ctypes.POINTER(ctypes.c_void_p))[0]
        fn = ctypes.cast(vtbl, ctypes.POINTER(ctypes.c_void_p))[2]
        ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)(fn)(ptr)


class _CompletionHandler:
    """IActivateAudioInterfaceCompletionHandler (+ IAgileObject) in plain ctypes. One instance, kept forever."""
    _QI = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(_GUID), ctypes.POINTER(ctypes.c_void_p))
    _REF = ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)
    _DONE = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.c_void_p)

    def __init__(self):
        self.done = threading.Event()
        known = [bytes(g) for g in (IID_IUnknown, IID_IAgileObject, IID_IActivateCompletion)]

        def qi(this, riid, ppv):
            if bytes(riid.contents) in known:
                ppv[0] = this
                return 0
            ppv[0] = None
            return -2147467262  # E_NOINTERFACE

        self._fns = [self._QI(qi), self._REF(lambda this: 1), self._REF(lambda this: 1),
                     self._DONE(lambda this, op: (self.done.set(), 0)[1])]
        self._vtbl = (ctypes.c_void_p * 4)(*[ctypes.cast(f, ctypes.c_void_p) for f in self._fns])
        self._obj = (ctypes.c_void_p * 1)(ctypes.addressof(self._vtbl))
        self.ptr = ctypes.addressof(self._obj)


_handler = None
_capture_lock = threading.Lock()
_com_threads = set()


def _com_init():
    if threading.get_ident() not in _com_threads:
        try:
            ctypes.oledll.ole32.CoInitializeEx(None, 0)  # COINIT_MULTITHREADED
        except OSError:
            pass  # already initialised in another mode: fine for these calls
        _com_threads.add(threading.get_ident())


def _process_client(pid):
    """IAudioClient that captures what process `pid` and its children play (Windows 10 2004+)."""
    global _handler
    if _handler is None:
        _handler = _CompletionHandler()
    _handler.done.clear()
    params = ctypes.create_string_buffer(struct.pack("<iII", 1, pid, 0), 12)  # PROCESS_LOOPBACK, pid, include tree
    pv = _BLOBVARIANT(vt=65, cbSize=12, pBlobData=ctypes.addressof(params))  # VT_BLOB
    op = ctypes.c_void_p()
    ctypes.oledll.mmdevapi.ActivateAudioInterfaceAsync(
        ctypes.c_wchar_p("VAD\\Process_Loopback"), ctypes.byref(IID_IAudioClient), ctypes.byref(pv),
        ctypes.c_void_p(_handler.ptr), ctypes.byref(op))
    try:
        if not _handler.done.wait(5):
            raise OSError("process loopback activation timed out")
        hr, unk = ctypes.c_long(), ctypes.c_void_p()
        _vcall(op.value, 3, ctypes.POINTER(ctypes.c_long), ctypes.POINTER(ctypes.c_void_p))(
            ctypes.byref(hr), ctypes.byref(unk))
        if hr.value < 0:
            raise ctypes.WinError(hr.value)
        return unk.value
    finally:
        _release(op.value)


def _system_client():
    """IAudioClient of the default output device (system-wide loopback: also records the game)."""
    enum = ctypes.c_void_p()
    ctypes.oledll.ole32.CoCreateInstance(ctypes.byref(CLSID_MMDeviceEnumerator), None, 0x17,
                                         ctypes.byref(IID_IMMDeviceEnumerator), ctypes.byref(enum))
    dev = ctypes.c_void_p()
    try:
        _vcall(enum.value, 4, ctypes.c_int, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p))(0, 0, ctypes.byref(dev))
    finally:
        _release(enum.value)
    client = ctypes.c_void_p()
    try:
        _vcall(dev.value, 3, ctypes.POINTER(_GUID), ctypes.c_ulong, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p))(
            ctypes.byref(IID_IAudioClient), 0x17, None, ctypes.byref(client))
    finally:
        _release(dev.value)
    return client.value


_mode_logged = set()


def capture(pid, seconds):
    """`seconds` of 16 kHz mono s16 PCM of process `pid`'s audio (pid None: the whole system), as bytes.
    While the browser plays nothing, process loopback delivers nothing, so the result may be shorter."""
    _com_init()
    with _capture_lock:
        client = None
        mode = "process" if pid and os.environ.get("CNP_LOOPBACK") != "system" else "system"
        if mode == "process":
            try:
                client = _process_client(pid)
            except OSError as e:
                if "fallback" not in _mode_logged:
                    _mode_logged.add("fallback")
                    log(f"process loopback unavailable ({e}) - recording all system audio instead (includes the game)")
                mode = "system"
        if client is None:
            client = _system_client()
        if mode not in _mode_logged:
            _mode_logged.add(mode)
            log(f"recording: {'browser process tree (pid %d)' % pid if mode == 'process' else 'all system audio'}")
        event = _k32.CreateEventW(None, False, False, None)
        cap = ctypes.c_void_p()
        frames = bytearray()
        try:
            fmt = _WAVEFORMATEX(1, CHANNELS, RATE, RATE * CHANNELS * BITS // 8, CHANNELS * BITS // 8, BITS, 0)
            flags = LOOPBACK | AUTOCONVERTPCM | SRC_DEFAULT_QUALITY | (EVENTCALLBACK if mode == "process" else 0)
            _vcall(client, 3, ctypes.c_int, ctypes.c_ulong, ctypes.c_longlong, ctypes.c_longlong,
                   ctypes.POINTER(_WAVEFORMATEX), ctypes.c_void_p)(0, flags, 10_000_000, 0, ctypes.byref(fmt), None)
            if mode == "process":
                _vcall(client, 13, wt.HANDLE)(event)
            _vcall(client, 14, ctypes.POINTER(_GUID), ctypes.POINTER(ctypes.c_void_p))(
                ctypes.byref(IID_IAudioCaptureClient), ctypes.byref(cap))
            get_buffer = _vcall(cap.value, 3, ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(ctypes.c_uint32),
                                ctypes.POINTER(ctypes.c_ulong), ctypes.c_void_p, ctypes.c_void_p)
            release_buffer = _vcall(cap.value, 4, ctypes.c_uint32)
            next_packet = _vcall(cap.value, 5, ctypes.POINTER(ctypes.c_uint32))
            block = CHANNELS * BITS // 8
            _vcall(client, 10)()  # Start
            deadline = time.monotonic() + seconds
            try:
                while time.monotonic() < deadline:
                    _k32.WaitForSingleObject(event, 100)
                    n = ctypes.c_uint32()
                    next_packet(ctypes.byref(n))
                    while n.value:
                        data, count, fl = ctypes.c_void_p(), ctypes.c_uint32(), ctypes.c_ulong()
                        get_buffer(ctypes.byref(data), ctypes.byref(count), ctypes.byref(fl), None, None)
                        size = count.value * block
                        frames += bytes(size) if fl.value & BUFFERFLAGS_SILENT or not data.value \
                            else ctypes.string_at(data.value, size)
                        release_buffer(count.value)
                        next_packet(ctypes.byref(n))
            finally:
                _vcall(client, 11)()  # Stop
        finally:
            _release(cap.value)
            _release(client)
            _k32.CloseHandle(event)
        return bytes(frames)


# --------------------------------------------------------------------------- recognition

_have_shazamio = None


def rec_ready():
    global _have_shazamio
    if _have_shazamio is None:
        try:
            import shazamio  # noqa: F401
            _have_shazamio = True
        except Exception:
            _have_shazamio = False
    return _have_shazamio


def record_clip(app, wav, seconds):
    """Record the browser's audio into `wav` (16 kHz mono s16). False if there's no browser to record."""
    pid = browser_pid(app)
    if not pid:
        return False
    pcm = capture(pid, seconds)
    with wave.open(wav, "wb") as w:
        w.setnchannels(CHANNELS)
        w.setsampwidth(BITS // 8)
        w.setframerate(RATE)
        w.writeframes(pcm)
    return True


def identify_clip(wav):
    """Shazam's "track" for the clip ({} if no match), as `songrec recognize -j` gives it."""
    from shazamio import Shazam

    async def go():
        async with Shazam() as shazam:
            return await shazam.recognize(wav)
    try:
        return (asyncio.run(go()) or {}).get("track") or {}
    except Exception as e:
        raise OSError(f"shazamio: {e!r}") from e
