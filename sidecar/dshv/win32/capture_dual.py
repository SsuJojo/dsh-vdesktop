"""D1 双通道捕获：显示 DC + 强化心跳（通道 1）/ PrintWindow 逐顶层窗合成（通道 2）。

调用约定：
- 调用 capture_dual 之前，调用线程必须已 SetThreadDesktop(目标桌面)。
- 环境变量 CAPTURE_CHANNEL=auto|display|printwindow 控制模式；auto 时先 display，
  is_black_frame 判黑则自动降级 PrintWindow，结果里 fallback=True。

环境限制（RDP 空闲会话 + 非前台桌面窗口）：
- 在 RDP 客户端空闲时，会话级渲染暂停（见 F2）。此时对 dshv-* 桌面（非前台）的
  窗口截图通道产出的是 DWM 最后一次合成快照，之后内容变化不再产生新帧。
- 具体表现：首次捕获能得到"窗口已绘制"的完整帧；此后对窗口的任何内容变化
  （SetWindowTextW 输入、标题改动、菜单展开）都不会刷新该快照。
- 注（v0.2.4 复核）：以下结论仅在 RDP 空闲会话成立；本机 console 活跃会话实测
  PrintWindow(PW_RENDERFULLCONTENT) 逐窗口合成是 LIVE 的（改文字后像素变化）。
  真正的黑帧来源是「桌面里没有窗口」+ display 兜底把纯黑图误报为好帧。
- 原始窗口 DC（GetWindowDC / GetDC(Edit)）在空闲会话下返回"首绘前"黑帧，
  比 PrintWindow 更差，不可作为替代通道。
- 影响：e2e 中模型看到的截图是第一帧快照，不是实时状态。视觉验证不可靠。
- 规避：在 RDP 客户端活跃时（用户在场、会话有渲染输出）重跑视觉验证流程。
- 已知影响范围：GUI 内容视觉验证；不影响 input.read_text、文件落盘、桌面生命周期
  管理、RPC 链路、工具注册——这些路径不依赖窗口像素。
"""
from __future__ import annotations

import ctypes
import os
import threading
import time
from ctypes import c_void_p, c_int, c_uint, byref, WINFUNCTYPE
from ctypes.wintypes import HWND, HDC, HBITMAP, DWORD, BOOL, UINT, LPARAM, RECT, POINT

from dshv.win32 import capture_gdi, dpi
from dshv.win32 import desktop as win_desktop
from dshv import encode as dshv_encode

# #6-scale（大脑 0c11408715ef）：Pillow 可选，缺失则纯 Python 回落
try:
    from PIL import Image as _PILImage
    _HAS_PIL = True
except Exception:
    _PILImage = None
    _HAS_PIL = False

user32 = ctypes.windll.user32
gdi32 = ctypes.windll.gdi32
kernel32 = ctypes.windll.kernel32

# --- Win32 常量 ---
WS_POPUP = 0x80000000
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_TOPMOST = 0x00000008
WS_EX_NOACTIVATE = 0x08000000
SW_HIDE = 0
SW_SHOWNOACTIVATE = 4
HWND_TOPMOST = -1
SWP_NOSIZE = 0x0001
SWP_NOACTIVATE = 0x0010
SWP_SHOWWINDOW = 0x0040
RDW_INVALIDATE = 0x0001
RDW_ALLCHILDREN = 0x0080
RDW_UPDATENOW = 0x0100
RDW_FRAME = 0x0400
PW_RENDERFULLCONTENT = 0x00000002
BI_RGB = 0
DIB_RGB_COLORS = 0
SRCCOPY = 0x00CC0020

class BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", DWORD), ("biWidth", c_int), ("biHeight", c_int),
        ("biPlanes", ctypes.c_ushort), ("biBitCount", ctypes.c_ushort),
        ("biCompression", DWORD), ("biSizeImage", DWORD),
        ("biXPelsPerMeter", c_int), ("biYPelsPerMeter", c_int),
        ("biClrUsed", DWORD), ("biClrImportant", DWORD),
    ]

class BITMAPINFO(ctypes.Structure):
    _fields_ = [("bmiHeader", BITMAPINFOHEADER), ("bmiColors", DWORD * 3)]

def _set_proto():
    user32.CreateWindowExW.restype = HWND
    user32.CreateWindowExW.argtypes = [DWORD, ctypes.c_wchar_p, ctypes.c_wchar_p,
                                       DWORD, c_int, c_int, c_int, c_int,
                                       HWND, HWND, c_void_p, c_void_p]
    user32.FindWindowW.restype = HWND
    user32.FindWindowW.argtypes = [ctypes.c_wchar_p, ctypes.c_wchar_p]
    # NOTE: no argtypes for GetWindowRect here on purpose — process.py passes
    # byref(defs.RECT) while this module uses wintypes.RECT; a typed argtype
    # with one RECT class breaks the other ("expected LP_RECT instance ...").
    user32.EnumWindows.argtypes = [c_void_p, LPARAM]
    user32.EnumDesktopWindows.argtypes = [c_void_p, c_void_p, LPARAM]
    user32.EnumChildWindows.argtypes = [HWND, c_void_p, LPARAM]
    user32.PrintWindow.argtypes = [HWND, HDC, UINT]
    user32.PrintWindow.restype = BOOL
    user32.GetWindowDC.restype = HDC
    user32.GetWindowDC.argtypes = [HWND]
    user32.ReleaseDC.argtypes = [HWND, HDC]
    user32.GetClassNameW.argtypes = [HWND, ctypes.c_wchar_p, c_int]
    user32.GetThreadDesktop.restype = c_void_p
    user32.GetThreadDesktop.argtypes = [c_uint]
    gdi32.CreateCompatibleDC.restype = HDC
    gdi32.CreateCompatibleDC.argtypes = [HDC]
    gdi32.CreateDIBSection.restype = HBITMAP
    # 大脑 job 79a81a408d1c（同 fix #8 RECT 模式）：第二参数用 c_void_p，
    # 不再绑本模块 BITMAPINFO 类，避免与 capture_gdi 的 defs.BITMAPINFO 撞型
    gdi32.CreateDIBSection.argtypes = [HDC, ctypes.c_void_p, UINT,
                                       ctypes.POINTER(c_void_p), c_void_p, DWORD]
    gdi32.SelectObject.restype = c_void_p
    gdi32.SelectObject.argtypes = [HDC, c_void_p]
    gdi32.BitBlt.argtypes = [HDC, c_int, c_int, c_int, c_int, HDC, c_int, c_int, DWORD]
    gdi32.DeleteObject.argtypes = [c_void_p]
    gdi32.DeleteDC.argtypes = [HDC]
    # v0.2.5: handles are pointer-sized on x64; the default c_int restype
    # truncated GetCurrentObject and made GdipCreateBitmapFromHBITMAP fail.
    gdi32.GetCurrentObject.restype = c_void_p
    gdi32.GetCurrentObject.argtypes = [HDC, c_int]

_set_proto()

def _create_dib(w: int, h: int):
    """返回 (hdc, hbm, ppv)，画布 32bpp top-down BGRA。"""
    bmi = BITMAPINFO()
    bmi.bmiHeader.biSize = ctypes.sizeof(BITMAPINFOHEADER)
    bmi.bmiHeader.biWidth = w
    bmi.bmiHeader.biHeight = -h  # top-down
    bmi.bmiHeader.biPlanes = 1
    bmi.bmiHeader.biBitCount = 32
    bmi.bmiHeader.biCompression = BI_RGB
    ppv = c_void_p()
    hdc = gdi32.CreateCompatibleDC(None)
    hbm = gdi32.CreateDIBSection(hdc, byref(bmi), DIB_RGB_COLORS, byref(ppv), None, 0)
    if not hbm:
        raise OSError(f"CreateDIBSection failed: {kernel32.GetLastError()}")
    gdi32.SelectObject(hdc, hbm)
    return hdc, hbm, ppv

def _bgra_to_rgb(raw: bytes, w: int, h: int) -> bytes:
    arr = bytearray(raw)
    del arr[3::4]  # 去掉 alpha，剩 BGR BGR ...
    out = bytearray(w * h * 3)
    out[0::3] = arr[2::3]
    out[1::3] = arr[1::3]
    out[2::3] = arr[0::3]
    return bytes(out)

def _class_name(hwnd) -> str:
    buf = ctypes.create_unicode_buffer(256)
    user32.GetClassNameW(hwnd, buf, 256)
    return buf.value


# ---- primary (Default desktop) taskbar layer --------------------------------
# The Default desktop's Shell_TrayWnd captures correctly via PrintWindow even
# when the calling thread is attached to another desktop (PrintWindow is keyed by
# HWND, not by the caller's desktop). We cache the HWND once from the Default
# desktop and composite it at the bottom of every full-desktop frame.
_PRIMARY_TRAY_HWND = None
_PRIMARY_TRAY_LOCK = threading.Lock()


def remember_primary_taskbar():
    """Call once while the calling thread is still on the Default desktop."""
    global _PRIMARY_TRAY_HWND
    try:
        h = user32.FindWindowW("Shell_TrayWnd", None)
        if h:
            with _PRIMARY_TRAY_LOCK:
                _PRIMARY_TRAY_HWND = h
    except Exception:
        pass
    return _PRIMARY_TRAY_HWND


def _composite_primary_taskbar(hdc_canvas, vw, vh, vx, vy):
    """Blit the Default desktop's taskbar onto the bottom of the composed canvas.
    Returns True when something was drawn."""
    global _PRIMARY_TRAY_HWND
    with _PRIMARY_TRAY_LOCK:
        hwnd = _PRIMARY_TRAY_HWND
    if not hwnd or not user32.IsWindow(hwnd):
        return False
    r = RECT()
    if not user32.GetWindowRect(hwnd, byref(r)):
        return False
    w = r.right - r.left
    h = r.bottom - r.top
    if w <= 0 or h <= 0:
        return False
    hdc_t, hbm_t, ppv_t = _create_dib(w, h)
    try:
        ctypes.memset(ppv_t, 0, w * h * 4)
        if not user32.PrintWindow(hwnd, hdc_t, PW_RENDERFULLCONTENT):
            return False
        # Align to the bottom edge of the virtual screen (taskbar may sit on any
        # monitor edge; we only handle the common bottom-docked case).
        y = vh - h
        x = 0
        gdi32.BitBlt(hdc_canvas, x, y, min(w, vw), min(h, vh),
                     hdc_t, 0, 0, SRCCOPY)
        return True
    finally:
        gdi32.DeleteObject(hbm_t)
        gdi32.DeleteDC(hdc_t)

def _scale_rgb(rgb_bytes, src_w, src_h, max_long_edge):
    """缩放 RGB bytes 到 max_long_edge 约束。

    优先 Pillow BILINEAR（本机 12.1.1，预期 1920x1080→1280x720 ~15-30ms）；
    Pillow 缺失或异常时回落纯 Python 最近邻（旧实现，~390-420ms）。
    返回 (scaled_rgb_bytes, sw, sh)。
    （大脑 0c11408715ef 段 B；调用点按 T15 适配新签名/返回值）
    """
    if src_w <= max_long_edge and src_h <= max_long_edge:
        return rgb_bytes, src_w, src_h
    if src_w >= src_h:
        sw = max_long_edge
        sh = int(round(src_h * max_long_edge / float(src_w)))
    else:
        sh = max_long_edge
        sw = int(round(src_w * max_long_edge / float(src_h)))
    if sw < 1: sw = 1
    if sh < 1: sh = 1

    if _HAS_PIL:
        try:
            img = _PILImage.frombuffer(
                "RGB", (src_w, src_h), rgb_bytes, "raw", "RGB", 0, 1)
            img2 = img.resize((sw, sh), _PILImage.BILINEAR)
            return img2.tobytes(), sw, sh
        except Exception:
            pass

    # 纯 Python 最近邻回落（保底）
    out = bytearray(sw * sh * 3)
    x_ratio = src_w / float(sw)
    y_ratio = src_h / float(sh)
    idx = 0
    for y in range(sh):
        sy = int(y * y_ratio)
        row = sy * src_w * 3
        for x in range(sw):
            sx = int(x * x_ratio)
            si = row + sx * 3
            out[idx] = rgb_bytes[si]
            out[idx + 1] = rgb_bytes[si + 1]
            out[idx + 2] = rgb_bytes[si + 2]
            idx += 3
    return bytes(out), sw, sh

# --- DB-005 (大脑 53b66cc4f5b0)：printwindow worker 化 ---
# 主线程卡死 = sidecar RPC 停摆；worker 线程 + 超时让主线程永不卡死。
import queue as _queue
from dshv.win32.desktop import set_thread_desktop  # T10 转录补 import

_PW_WORKERS = {}
_PW_WORKERS_LOCK = threading.Lock()
_PW_TIMEOUT_S = 2.5

class _PwWorker:
    """专用 daemon 线程串行执行 capture_printwindow。

    chrome 等 DWM 应用在节流时 pump 消息停滞，PrintWindow 同步等
    会永久阻塞；worker + timeout 保证主线程不卡死。
    超时后弃用本实例（不 join），下次调用新建。
    """

    def __init__(self, hdesk, name):
        self.name = name
        self._in = _queue.Queue()
        self._out = _queue.Queue()
        self._lock = threading.Lock()
        self._alive = True
        self._seq = 0
        self._attach_err = None
        t = threading.Thread(target=self._run, args=(hdesk,),
                             daemon=True, name="pw-%s" % name)
        self._t = t
        t.start()

    def _run(self, hdesk):
        try:
            if hdesk is not None:
                set_thread_desktop(hdesk)
        except Exception as e:
            self._attach_err = repr(e)
        while True:
            item = self._in.get()
            if item is None:
                return
            tid, args, kwargs = item
            try:
                res = capture_printwindow(*args, **kwargs)
                self._out.put((tid, res, None))
            except Exception as e:
                self._out.put((tid, None, repr(e)))

    def submit(self, args, kwargs, timeout_s):
        with self._lock:
            if not self._alive:
                raise RuntimeError("pw worker dead")
            self._seq += 1
            tid = self._seq
            self._in.put((tid, args, kwargs))
        deadline = time.monotonic() + timeout_s
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                with self._lock:
                    self._alive = False
                raise TimeoutError("pw worker timeout")
            try:
                got_tid, res, err = self._out.get(timeout=min(remaining, 0.1))
            except _queue.Empty:
                continue
            if got_tid != tid:
                continue
            if err is not None:
                raise RuntimeError(err)
            return res

    def alive(self):
        with self._lock:
            return self._alive and self._t.is_alive()

def _get_pw_worker(name, hdesk):
    key = name if name is not None else "_default"
    with _PW_WORKERS_LOCK:
        w = _PW_WORKERS.get(key)
        if w is None or not w.alive():
            w = _PwWorker(hdesk, key)
            _PW_WORKERS[key] = w
        return w

def _printwindow_via_worker(name, hdesk, out_path, max_long_edge, fmt, quality,
                            full_desktop=False):
    w = _get_pw_worker(name, hdesk)
    # v0.2.3: a failed SetThreadDesktop used to be silently ignored, so the
    # worker captured the DEFAULT desktop while claiming it captured the vdesk.
    # Fail loudly instead of returning a misleading frame.
    err = getattr(w, "_attach_err", None)
    if err:
        raise RuntimeError("printwindow worker not attached to desktop: " + err)
    return w.submit(
        (out_path, max_long_edge, fmt, quality, full_desktop, hdesk), {},
        timeout_s=_PW_TIMEOUT_S,
    )


# ---------------- 输入 worker（DB-007，大脑裁决 A；与 _PwWorker 同族，
#                  独立注册表）。通用化：worker 只负责 attach + 执行
#                  callable，不感知 click/type/read_text；callable 签名
#                  fn(hdesk, params) -> dict，由 rpc_stdio 侧提供。
#                  语义约束：输入是操作序列（click/type/read_text），
#                  同一桌面必须串行，故 per-session 单 worker。
#                  超时弃用 worker，下一次调用重建。 ----------------
_INPUT_WORKERS = {}
_INPUT_WORKERS_LOCK = threading.Lock()
_INPUT_TIMEOUT_S = 5.0


class _InputWorker:
    """per-session daemon 线程串行执行 input callable。
    与 _PwWorker 同族：主线程 submit + timeout，超时弃用。
    通用化：worker 不感知 op，接受 fn(hdesk, params) -> dict。
    语义约束：输入是操作序列（click/type/read_text）需同一 worker 串行。"""

    def __init__(self, hdesk, name):
        self.name = name
        self._hdesk = hdesk
        self._in = _queue.Queue()
        self._out = _queue.Queue()
        self._lock = threading.Lock()
        self._alive = True
        self._seq = 0
        self._attach_err = None
        t = threading.Thread(target=self._run, args=(hdesk,),
                             daemon=True, name="input-" + str(name))
        self._t = t
        t.start()

    def _run(self, hdesk):
        try:
            if hdesk is not None:
                win_desktop.set_thread_desktop(hdesk)
        except Exception as e:
            self._attach_err = repr(e)
        while True:
            item = self._in.get()
            if item is None:
                return
            tid, fn, params = item
            try:
                res = fn(hdesk, params)
                self._out.put((tid, res, None))
            except Exception as e:
                self._out.put((tid, None, repr(e)))

    def submit(self, fn, params, timeout_s):
        # T27（DB-008 修复）：等待循环移出 with self._lock，与 _PwWorker.submit
        # 同构；原转录把整个 while 嵌在锁内，超时分支的嵌套 with self._lock
        # 对非可重入 Lock 自死锁 → 主线程永久卡 submit。
        with self._lock:
            if not self._alive:
                raise RuntimeError("input worker dead")
            self._seq += 1
            tid = self._seq
            self._in.put((tid, fn, params))
        deadline = time.monotonic() + timeout_s
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                with self._lock:
                    self._alive = False
                try:
                    import sys as _sys
                    _sys.stderr.write("[dshv] input worker %s timeout after %dms (seq=%d)\n" % (self.name, int(timeout_s * 1000), tid))
                    _sys.stderr.flush()
                except Exception:
                    pass
                raise TimeoutError("input worker timeout")
            try:
                got_tid, res, err = self._out.get(timeout=min(remaining, 0.1))
            except _queue.Empty:
                continue
            if got_tid != tid:
                continue
            if err is not None:
                raise RuntimeError(err)
            return res

    def alive(self):
        with self._lock:
            return self._alive and self._t.is_alive()


def _get_input_worker(name, hdesk):
    key = name if name is not None else "_default"
    with _INPUT_WORKERS_LOCK:
        w = _INPUT_WORKERS.get(key)
        if w is None or not w.alive():
            try:
                import sys as _sys
                _sys.stderr.write("[dshv] input worker %s respawned\n" % key)
                _sys.stderr.flush()
            except Exception:
                pass
            w = _InputWorker(hdesk, key)
            _INPUT_WORKERS[key] = w
        return w


def _input_via_worker(name, hdesk, fn, params, timeout_s=None):
    w = _get_input_worker(name, hdesk)
    return w.submit(fn, params,
                    timeout_s=timeout_s if timeout_s is not None else _INPUT_TIMEOUT_S)


# ---------------- 会话级心跳单例（大脑 0aa2669e6cd7 替换块 1A，
#                  170 修复版 de1bc553f2fc：owner 线程 attach 后建窗，
#                  主 RPC 线程永不持窗） ----------------
_HEARTBEATS = {}  # name -> {"hb": Heartbeat, "owner": Thread, "stop_evt": Event}
_HEARTBEATS_LOCK = threading.RLock()

def _owner_main(hdesk, hb, stop_evt, ready_evt, ready):
    # 关键：在专用 owner 线程上 attach 目标桌面后再建窗
    try:
        win_desktop.set_thread_desktop(hdesk)
        ready["ok"] = True
    except Exception as e:
        ready["ok"] = False
        ready["err"] = repr(e)
    if ready["ok"]:
        try:
            hb.start()  # CreateWindowExW 落在此 owner 线程
        except Exception as e:
            ready["ok"] = False
            ready["err"] = repr(e)
    ready_evt.set()
    # 自旋等待停止信号
    try:
        stop_evt.wait()
    except Exception:
        pass
    # 关键：在 owner 线程内 stop()，DestroyWindow 落回创建线程
    # （大脑 1527ba854fe1 owner 停止序列）
    destroyed = False
    try:
        destroyed = bool(hb.stop())
    except Exception:
        destroyed = False
    # 仅当窗口已被销毁时，才尝试解绑回 Default（否则会撞 170）；
    # 若窗口残留（没拿到锁），不要切桌面，让线程自然退出
    # （Windows 在线程终止时自动解绑 desktop）
    if destroyed:
        try:
            hdef = win_desktop.open_desktop("Default")
            if hdef:
                win_desktop.set_thread_desktop(hdef)
        except Exception:
            pass

def start_session_heartbeat(name, hdesk):
    with _HEARTBEATS_LOCK:
        ent = _HEARTBEATS.get(name)
        if ent is not None and ent["owner"].is_alive():
            hb0 = ent["hb"]
            if getattr(hb0, "hwnd", None) is not None:
                return hb0
            # owner 活着但窗口没了（异常销毁）：清账重建
            _HEARTBEATS.pop(name, None)
        hb = Heartbeat(interval_s=0.3)
        stop_evt = threading.Event()
        ready_evt = threading.Event()
        ready = {"ok": False, "err": None}
        owner = threading.Thread(
            target=_owner_main, args=(hdesk, hb, stop_evt, ready_evt, ready),
            name="vdesk-hb-owner-%s" % name, daemon=True)
        _HEARTBEATS[name] = {"hb": hb, "owner": owner, "stop_evt": stop_evt}
        owner.start()
        # 等 owner 完成 SetThreadDesktop + hb.start()，
        # 避免主线程 tick 撞空 hwnd
        ready_evt.wait(timeout=2.0)
        if not ready["ok"]:
            # 启动失败：清账，避免半初始化状态被复用
            ent = _HEARTBEATS.get(name)
            if ent is not None and ent["hb"] is hb:
                _HEARTBEATS.pop(name, None)
            raise RuntimeError(
                "start_session_heartbeat failed: %s" % ready["err"])
        return hb

def get_session_heartbeat(name):
    with _HEARTBEATS_LOCK:
        ent = _HEARTBEATS.get(name)
        return ent["hb"] if ent else None

def stop_session_heartbeat(name):
    with _HEARTBEATS_LOCK:
        ent = _HEARTBEATS.pop(name, None)
    if ent is None:
        return
    try:
        ent["stop_evt"].set()  # 唤醒 owner，owner 内 hb.stop() 做 DestroyWindow
    except Exception:
        pass
    try:
        ent["owner"].join(timeout=3.0)
    except Exception:
        pass

def stop_all_session_heartbeats():
    with _HEARTBEATS_LOCK:
        names = list(_HEARTBEATS.keys())
    for n in names:
        stop_session_heartbeat(n)

# ---------------- 冷热状态（替换块 1A 续） ----------------
_COLD_GAP_S = 5.0  # DEPRECATED: 仅保留占位，_is_cold 已改用 owner 存活判据
_BLACK_STREAK_LIMIT = 3
_REVIVE_PROBE_INTERVAL_S = 30.0
_SESSION_STATE = {}  # name -> {"last_ok_ts", "black_streak", "visual_dead"}
_STATE_LOCK = threading.RLock()

def _get_state(name):
    with _STATE_LOCK:
        st = _SESSION_STATE.get(name)
        if st is None:
            st = {"last_ok_ts": 0.0, "black_streak": 0,
                  "visual_dead": False, "last_probe_ts": 0.0}
            _SESSION_STATE[name] = st
        return st

def reset_session_state(name):
    with _STATE_LOCK:
        _SESSION_STATE.pop(name, None)

def _is_cold(name):
    # 判据：心跳 owner 存活 + 心跳窗句柄有效 → 热帧。
    # 不再用"距上次抓帧时长"：owner 0.3s tick，窗口一直活，
    # 时长判据会误判成冷帧，白做一次探针 + 主线程 tick + sleep。
    with _HEARTBEATS_LOCK:
        ent = _HEARTBEATS.get(name)
    if ent is None:
        return True
    if not ent["owner"].is_alive():
        return True
    hb = ent["hb"]
    if getattr(hb, "hwnd", None) is None:
        return True
    return False

def _mark_ok(name):
    st = _get_state(name)
    st["last_ok_ts"] = time.monotonic()
    st["black_streak"] = 0
    st["visual_dead"] = False

def _bump_black(name):
    st = _get_state(name)
    st["black_streak"] += 1
    return st["black_streak"]

def _mark_visual_dead(name):
    st = _get_state(name)
    st["visual_dead"] = True
    st["last_probe_ts"] = time.monotonic()

def _should_revive_probe(name):
    """visual_dead 后每 _REVIVE_PROBE_INTERVAL_S 放行一次真探针。
    返回 True = 本次走一次 printwindow 复活检测；False = 继续短路。"""
    st = _get_state(name)
    now = time.monotonic()
    if (now - st.get("last_probe_ts", 0.0)) >= _REVIVE_PROBE_INTERVAL_S:
        st["last_probe_ts"] = now
        return True
    return False

class Heartbeat:
    """2x2 心跳窗 + 300ms tick（移动 / 闪烁 / RedrawWindow 自身与 Progman/WorkerW）。

    start() 必须在已 SetThreadDesktop(目标桌面) 的线程里调用。
    stop() 幂等，保证单进程 shot 命令可靠结束。
    """

    EXCLUDE_CLASSES = {"Progman", "WorkerW", "Shell_TrayWnd"}

    def __init__(self, interval_s: float = 0.3):
        self.interval_s = interval_s
        self.hwnd = None
        self._stop = threading.Event()
        self._tick_lock = threading.RLock()  # 大脑 01d1bb5dc0f5：tick 互斥
        self._thread = None
        self._offset = 0
        self._visible = True
        self._x0 = self._y0 = 0

    def start(self):
        # 建窗 + 首次展示整段持锁，防 tick 线程启动后与 start 尾部交叉
        # （大脑 01d1bb5dc0f5）
        with self._tick_lock:
            if self.hwnd is not None:
                return
            vx, vy, vw, vh = dpi.virtual_screen_rect()
            x = vx + vw - 8 - 2
            y = vy + vh - 8 - 2
            self._x0, self._y0 = x, y
            hwnd = user32.CreateWindowExW(
                WS_EX_TOOLWINDOW | WS_EX_TOPMOST | WS_EX_NOACTIVATE,
                "Static", "", WS_POPUP,
                x, y, 2, 2, None, None, None, None)
            if not hwnd:
                raise OSError(f"CreateWindowExW failed: {kernel32.GetLastError()}")
            self.hwnd = hwnd
            user32.ShowWindow(hwnd, SW_SHOWNOACTIVATE)
            self._stop.clear()
            self._thread = threading.Thread(
                target=self._run, daemon=True, name="vdesk-hb-tick")
            self._thread.start()

    def _run(self):
        while not self._stop.wait(self.interval_s):
            try:
                self.tick()
            except Exception:
                pass

    def tick(self):
        # 整段持锁：owner 循环 tick 与主线程显式 tick 互斥
        # （大脑 01d1bb5dc0f5，防同窗 GDI 同步调用锁反转死锁）
        with self._tick_lock:
            if not self.hwnd:
                return
            # 4px 范围内来回移动 1px
            self._offset = (self._offset + 1) % 4
            nx = self._x0 + (1 if self._offset % 2 else -1)
            ny = self._y0
            user32.SetWindowPos(self.hwnd, HWND_TOPMOST, nx, ny, 2, 2,
                                SWP_NOACTIVATE | SWP_SHOWWINDOW)
            # 显示/隐藏交替
            self._visible = not self._visible
            user32.ShowWindow(self.hwnd, SW_SHOWNOACTIVATE if self._visible else SW_HIDE)
            # 大脑 1527ba854fe1 F2：去掉 RDW_UPDATENOW（同步等 WM_PAINT，
            # 冻结桌面下窗口线程不响应会无限阻塞持锁）；只留异步标脏，
            # 唤醒语义保留
            flags = RDW_INVALIDATE | RDW_FRAME | RDW_ALLCHILDREN
            for h in (self.hwnd,
                      user32.FindWindowW("Progman", None),
                      user32.FindWindowW("WorkerW", None)):
                if h:
                    try:
                        user32.RedrawWindow(h, None, None, flags)
                    except Exception:
                        pass

    def stop(self):
        # 顺序（大脑 01d1bb5dc0f5 + 1527ba854fe1 F3）：
        # stop 事件 → join tick 线程 → 限时拿锁再销毁。
        # 拿不到锁（tick 线程可能还卡在冻结桌面 GDI）就跳过 DestroyWindow，
        # 2x2 顶层窗随 CloseDesktop 一并销毁；返回 destroyed 供诊断。
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=2)
            self._thread = None
        got = False
        try:
            got = self._tick_lock.acquire(timeout=1.5)
        except Exception:
            got = False
        destroyed = False
        if got:
            try:
                if self.hwnd is not None:
                    try:
                        user32.DestroyWindow(self.hwnd)
                        destroyed = True
                    except Exception:
                        pass
                    self.hwnd = None
            finally:
                try:
                    self._tick_lock.release()
                except Exception:
                    pass
        return destroyed

def is_black_frame(rgb: bytes, w: int, h: int) -> dict:
    """64x64 网格最近邻采样，L=0.299R+0.587G+0.114B。

    判黑：mean<5 且 std<2，或 暗像素(L<8)占比>0.99。
    """
    if w <= 0 or h <= 0 or len(rgb) < w * h * 3:
        return {"black": True, "mean": 0.0, "std": 0.0, "dark_ratio": 1.0, "samples": 0}
    sx = max(1, w // 64)
    sy = max(1, h // 64)
    n = 0
    s = 0.0
    s2 = 0.0
    dark = 0
    for y in range(0, h, sy):
        base = y * w
        for x in range(0, w, sx):
            i = (base + x) * 3
            r = rgb[i]; g = rgb[i + 1]; b = rgb[i + 2]
            L = 0.299 * r + 0.587 * g + 0.114 * b
            s += L
            s2 += L * L
            if L < 8:
                dark += 1
            n += 1
    if n == 0:
        return {"black": True, "mean": 0.0, "std": 0.0, "dark_ratio": 1.0, "samples": 0}
    mean = s / n
    var = max(0.0, s2 / n - mean * mean)
    std = var ** 0.5
    dr = dark / n
    black = (mean < 5.0 and std < 2.0) or (dr > 0.99)
    return {"black": black, "mean": mean, "std": std,
            "dark_ratio": dr, "samples": n}

def _probe_rgb_small(max_dim: int = 320):
    """抓一份小尺寸原始像素用于判黑；失败抛异常。"""
    vx, vy, vw, vh = dpi.virtual_screen_rect()
    if vw <= 0 or vh <= 0:
        raise OSError(f"bad virtual screen {vx},{vy},{vw},{vh}")
    scale = min(1.0, max_dim / max(vw, vh))
    sw = max(1, int(vw * scale))
    sh = max(1, int(vh * scale))
    dc = capture_gdi._display_dc()
    try:
        with capture_gdi._Grab(dc, vx, vy, vw, vh) as g:
            small = g.scaled(sw, sh)
            try:
                buf = small.read()
            finally:
                small._cleanup()
            rgb = capture_gdi._bgr_to_rgb(buf, sw, sh)
            return rgb, sw, sh
    finally:
        try:
            gdi32.DeleteDC(dc)
        except Exception:
            pass

# ---- GDI+ wallpaper decode (no Pillow dependency in the sidecar runtime) ----
# The managed sidecar Python has no Pillow, so the old Pillow-based loader always
# returned None and left the "full desktop" canvas pure black. GDI+ ships with
# Windows and decodes PNG/JPG/BMP via pure ctypes, so the wallpaper is always
# present even on an empty virtual desktop (Doubao-style complete desktop).
class _GdiplusStartupInput(ctypes.Structure):
    _fields_ = [("GdiplusVersion", ctypes.c_uint32),
                ("DebugEventCallback", ctypes.c_void_p),
                ("SuppressBackgroundThread", c_int),
                ("SuppressExternalCodecs", c_int)]

_gp = None
_gp_token = ctypes.c_ulonglong(0)
_gp_lock = threading.Lock()
_UNIT_PIXEL = 2
_INTERP_HIGH_QUALITY_BICUBIC = 5

def _gdiplus():
    """Lazily initialise the process-wide GDI+ DLL with the ctypes prototypes we need."""
    global _gp, _gp_token
    with _gp_lock:
        if _gp is None:
            dll = ctypes.WinDLL("gdiplus.dll")
            dll.GdiplusStartup.argtypes = [ctypes.POINTER(ctypes.c_ulonglong),
                                           ctypes.POINTER(_GdiplusStartupInput),
                                           ctypes.c_void_p]
            dll.GdiplusStartup.restype = c_int
            dll.GdipLoadImageFromFile.argtypes = [ctypes.c_wchar_p, ctypes.POINTER(c_void_p)]
            dll.GdipLoadImageFromFile.restype = c_int
            dll.GdipGetImageWidth.argtypes = [c_void_p, ctypes.POINTER(c_uint)]
            dll.GdipGetImageWidth.restype = c_int
            dll.GdipGetImageHeight.argtypes = [c_void_p, ctypes.POINTER(c_uint)]
            dll.GdipGetImageHeight.restype = c_int
            dll.GdipCreateFromHDC.argtypes = [HDC, ctypes.POINTER(c_void_p)]
            dll.GdipCreateFromHDC.restype = c_int
            dll.GdipSetInterpolationMode.argtypes = [c_void_p, c_int]
            dll.GdipSetInterpolationMode.restype = c_int
            dll.GdipDrawImageRectRectI.argtypes = [
                c_void_p, c_void_p, c_int, c_int, c_int, c_int,
                c_int, c_int, c_int, c_int, c_uint, c_void_p, c_void_p, c_void_p]
            dll.GdipDrawImageRectRectI.restype = c_int
            dll.GdipDeleteGraphics.argtypes = [c_void_p]
            dll.GdipDeleteGraphics.restype = c_int
            dll.GdipDisposeImage.argtypes = [c_void_p]
            dll.GdipDisposeImage.restype = c_int
            si = _GdiplusStartupInput()
            si.GdiplusVersion = 1
            st = dll.GdiplusStartup(byref(_gp_token), byref(si), None)
            if st != 0:
                raise OSError("GdiplusStartup failed: status=%d" % st)
            _gp = dll
        return _gp


def _load_wallpaper_dib(vw: int, vh: int):
    """Compose the session wallpaper into a full-size top-down BGRA DIB via GDI+.

    Reads HKCU\\Control Panel\\Desktop (Wallpaper / WallpaperStyle / TileWallpaper)
    and falls back to the standard TransposedWallpaper.jpg locations. Scaling
    follows the Windows styles: Fill (10, default here), Fit (3/6), Stretch (2),
    Center (0), Tile (TileWallpaper=1), Span (22, approximated as Fill).
    Returns (hdc, hbm) or None; caller frees with DeleteObject + DeleteDC.
    """
    import winreg

    def _read_val(subkey, name):
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, subkey) as k:
                v, _ = winreg.QueryValueEx(k, name)
                return v
        except Exception:
            return None

    candidates = []
    wp = _read_val(r"Control Panel\Desktop", "Wallpaper")
    if wp:
        candidates.append(wp)
    for base in (os.environ.get("USERPROFILE"),
                 r"C:\Windows\System32\config\systemprofile"):
        if base:
            candidates.append(os.path.join(
                base, "AppData", "Roaming", "Microsoft", "Windows",
                "Themes", "TransposedWallpaper.jpg"))
    try:
        style = int(_read_val(r"Control Panel\Desktop", "WallpaperStyle") or 10)
    except Exception:
        style = 10
    tile = str(_read_val(r"Control Panel\Desktop", "TileWallpaper") or "0") == "1"

    gp = _gdiplus()
    for path in candidates:
        if not path or not os.path.isfile(path):
            continue
        img = c_void_p()
        if gp.GdipLoadImageFromFile(path, byref(img)) != 0:
            continue
        try:
            iw, ih = c_uint(), c_uint()
            if gp.GdipGetImageWidth(img, byref(iw)) != 0 or \
                    gp.GdipGetImageHeight(img, byref(ih)) != 0:
                continue
            iw, ih = iw.value, ih.value
            if iw <= 0 or ih <= 0:
                continue
            hdc, hbm, ppv = _create_dib(vw, vh)
            # Clear to opaque black so Fit/Center letterbox bands are black.
            ctypes.memset(ppv, 0, vw * vh * 4)
            gfx = c_void_p()
            if gp.GdipCreateFromHDC(hdc, byref(gfx)) != 0:
                gdi32.DeleteObject(hbm)
                gdi32.DeleteDC(hdc)
                continue
            try:
                gp.GdipSetInterpolationMode(gfx, _INTERP_HIGH_QUALITY_BICUBIC)
                if tile:
                    for y in range(0, vh, ih):
                        for x in range(0, vw, iw):
                            gp.GdipDrawImageRectRectI(
                                gfx, img, x, y, iw, ih, 0, 0, iw, ih,
                                _UNIT_PIXEL, None, None, None)
                else:
                    if style == 2:  # Stretch
                        dw, dh = vw, vh
                    elif style in (3, 6):  # Fit: contain, centred, black bars
                        s = min(vw / float(iw), vh / float(ih))
                        dw, dh = int(iw * s), int(ih * s)
                    elif style == 0:  # Center: native size, black bars
                        dw, dh = iw, ih
                    else:  # Fill (10) / Span (22): cover, centred crop
                        s = max(vw / float(iw), vh / float(ih))
                        dw, dh = int(iw * s) + 1, int(ih * s) + 1
                    dx, dy = (vw - dw) // 2, (vh - dh) // 2
                    gp.GdipDrawImageRectRectI(
                        gfx, img, dx, dy, dw, dh, 0, 0, iw, ih,
                        _UNIT_PIXEL, None, None, None)
            finally:
                gp.GdipDeleteGraphics(gfx)
            return (hdc, hbm)
        except Exception:
            continue
        finally:
            if img.value:
                gp.GdipDisposeImage(img)
    return None


# ---- wallpaper canvas cache -------------------------------------------------
# Decoding the session wallpaper (a multi-megabyte PNG) through GDI+ on every
# frame cost ~120 ms and dominated the empty-desktop frame time. Cache one
# composed canvas per (size, source, style) key; the cache owns the handles and
# callers only BitBlt from it, never free it. Invalidated when the wallpaper
# file, its mtime, the style, or the desktop size changes.
_WP_CANVAS_LOCK = threading.Lock()
_WP_CANVAS = None  # {"key": tuple, "hdc": int, "hbm": int}


def _wallpaper_signature(vw: int, vh: int):
    """Return the cache key for the current wallpaper settings, or None."""
    import winreg

    def _read_val(subkey, name):
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, subkey) as k:
                v, _ = winreg.QueryValueEx(k, name)
                return v
        except Exception:
            return None

    wp = _read_val(r"Control Panel\Desktop", "Wallpaper")
    style = _read_val(r"Control Panel\Desktop", "WallpaperStyle")
    tile = _read_val(r"Control Panel\Desktop", "TileWallpaper")
    mtime = None
    if wp:
        try:
            mtime = int(os.path.getmtime(wp))
        except OSError:
            mtime = None
    return (int(vw), int(vh), str(wp), str(style), str(tile), mtime)


def invalidate_wallpaper_cache():
    """Drop the cached wallpaper canvas (resolution / settings changed)."""
    global _WP_CANVAS
    with _WP_CANVAS_LOCK:
        c = _WP_CANVAS
        _WP_CANVAS = None
    if c:
        try:
            gdi32.DeleteObject(c["hbm"])
            gdi32.DeleteDC(c["hdc"])
        except Exception:
            pass


def _wallpaper_canvas(vw: int, vh: int):
    """Cached full-size wallpaper DC (read-only for callers) or None."""
    global _WP_CANVAS
    key = _wallpaper_signature(vw, vh)
    if key is None:
        return None
    with _WP_CANVAS_LOCK:
        c = _WP_CANVAS
        if c is not None and c["key"] == key:
            return c["hdc"]
        _WP_CANVAS = None
    if c:
        try:
            gdi32.DeleteObject(c["hbm"])
            gdi32.DeleteDC(c["hdc"])
        except Exception:
            pass
    built = _load_wallpaper_dib(vw, vh)
    if built is None:
        return None
    with _WP_CANVAS_LOCK:
        # Another thread may have built the same key meanwhile; keep theirs.
        if _WP_CANVAS is not None and _WP_CANVAS["key"] == key:
            try:
                gdi32.DeleteObject(built[1])
                gdi32.DeleteDC(built[0])
            except Exception:
                pass
            return _WP_CANVAS["hdc"]
        _WP_CANVAS = {"key": key, "hdc": built[0], "hbm": built[1]}
        return built[0]


# ---- native GDI+ scale + encode (v0.2.5 frame-rate fix) --------------------
# Without Pillow the pure-Python pipeline cost ~170 ms to downscale a frame and
# ~16 ms for PNG (JPEG was a 39 s pure-Python DCT). GDI+ does the same in C:
# GdipDrawImageRectRectI (HQ bicubic) ~4 ms + GdipSaveImageToFile ~6-10 ms.
class _GpGuid(ctypes.Structure):
    _fields_ = [("D1", c_uint), ("D2", ctypes.c_ushort), ("D3", ctypes.c_ushort),
                ("D4", ctypes.c_ubyte * 8)]


class _GpImageCodecInfo(ctypes.Structure):
    # Gdipluscodec.h order: Clsid, FormatID, CodecName, DllName,
    # FormatDescription, FilenameExtension, MimeType, Flags, Version,
    # SigCount, SigSize, SigPattern, SigMask  (FilenameExtension is easy to miss)
    _fields_ = [("Clsid", _GpGuid), ("FormatID", _GpGuid), ("CodecName", ctypes.c_wchar_p),
                ("DllName", ctypes.c_wchar_p), ("FormatDescription", ctypes.c_wchar_p),
                ("FilenameExtension", ctypes.c_wchar_p), ("MimeType", ctypes.c_wchar_p),
                ("Flags", c_uint), ("Version", c_uint), ("SigCount", c_uint),
                ("SigSize", c_uint), ("SigPattern", c_void_p), ("SigMask", c_void_p)]


_GP_CODECS = None
_GP_CODECS_LOCK = threading.Lock()


def _gp_codecs():
    """{mime: Clsid} for the built-in GDI+ encoders, discovered once."""
    global _GP_CODECS
    with _GP_CODECS_LOCK:
        if _GP_CODECS is not None:
            return _GP_CODECS
        gp = _gdiplus()
        gp.GdipGetImageEncodersSize.argtypes = [ctypes.POINTER(c_uint), ctypes.POINTER(c_uint)]
        gp.GdipGetImageEncodersSize.restype = c_int
        gp.GdipGetImageEncoders.argtypes = [c_uint, c_uint, c_void_p]
        gp.GdipGetImageEncoders.restype = c_int
        n, sz = c_uint(), c_uint()
        if gp.GdipGetImageEncodersSize(byref(n), byref(sz)) != 0 or not n.value:
            return {}
        buf = ctypes.create_string_buffer(sz.value)
        if gp.GdipGetImageEncoders(n.value, sz.value, buf) != 0:
            return {}
        arr = ctypes.cast(buf, ctypes.POINTER(_GpImageCodecInfo))
        out = {}
        for i in range(n.value):
            mt = arr[i].MimeType
            if mt:
                out[mt] = _GpGuid.from_buffer_copy(arr[i].Clsid)
        _GP_CODECS = out
        return out


def _gp_scale_encode(hdc_src, vw, vh, out_path, max_long_edge, fmt, quality, hbm_src=None):
    """Scale the composed canvas DIB with GDI+ and write it as PNG/JPEG.

    Returns (ow, oh, hdc_scaled, hbm_scaled, rgb_small) where the scaled 24bpp
    DIB (owned by caller; free with DeleteObject/DeleteDC) is reused for the
    black-frame check, or None when GDI+ cannot do it so the caller falls back
    to the pure-Python path. ``hbm_src`` is the canvas HBITMAP when known.
    """
    gp = _gdiplus()
    gp.GdipCreateBitmapFromHBITMAP.argtypes = [HBITMAP, ctypes.c_void_p, ctypes.POINTER(c_void_p)]
    gp.GdipCreateBitmapFromHBITMAP.restype = c_int
    gp.GdipSaveImageToFile.argtypes = [c_void_p, ctypes.c_wchar_p, ctypes.POINTER(_GpGuid), c_void_p]
    gp.GdipSaveImageToFile.restype = c_int
    mime = "image/png" if fmt == "png" else "image/jpeg"
    codecs = _gp_codecs()
    if mime not in codecs:
        return None
    long_edge = max(vw, vh)
    scale = 1.0 if long_edge <= max_long_edge else max_long_edge / float(long_edge)
    ow = max(1, int(vw * scale))
    oh = max(1, int(vh * scale))
    # Source HBITMAP: caller passes the canvas bitmap when known; otherwise
    # look it up (GetCurrentObject is pointer-sized, see _set_proto).
    OBJ_BITMAP = 6
    if not hbm_src:
        hbm_src = gdi32.GetCurrentObject(hdc_src, OBJ_BITMAP)
    src = c_void_p()
    if not hbm_src or gp.GdipCreateBitmapFromHBITMAP(HBITMAP(hbm_src), None, byref(src)) != 0:
        return None
    hdc_s, hbm_s, ppv_s, stride_s = _create_dib24(ow, oh)
    # 24bpp dest keeps the saved PNG/JPEG a plain RGB image (no alpha channel).
    gfx = c_void_p()
    try:
        if gp.GdipCreateFromHDC(hdc_s, byref(gfx)) != 0:
            gdi32.DeleteObject(hbm_s); gdi32.DeleteDC(hdc_s)
            return None
        try:
            gp.GdipSetInterpolationMode(gfx, _INTERP_HIGH_QUALITY_BICUBIC)
            if gp.GdipDrawImageRectRectI(gfx, src, 0, 0, ow, oh, 0, 0, vw, vh,
                                         _UNIT_PIXEL, None, None, None) != 0:
                gdi32.DeleteObject(hbm_s); gdi32.DeleteDC(hdc_s)
                return None
        finally:
            gp.GdipDeleteGraphics(gfx)
        dst = c_void_p()
        if gp.GdipCreateBitmapFromHBITMAP(HBITMAP(hbm_s), None, byref(dst)) != 0:
            gdi32.DeleteObject(hbm_s); gdi32.DeleteDC(hdc_s)
            return None
        try:
            st = gp.GdipSaveImageToFile(dst, out_path, byref(codecs[mime]), None)
        finally:
            gp.GdipDisposeImage(dst)
        if st != 0 or not os.path.isfile(out_path):
            gdi32.DeleteObject(hbm_s); gdi32.DeleteDC(hdc_s)
            return None
        # black check on the scaled pixels (24bpp DIB rows are 4-byte aligned)
        raw_s = ctypes.string_at(ppv_s, stride_s * oh)
        rgb_small = _bgr_rows_to_rgb(raw_s, stride_s, ow, oh)
        return (ow, oh, hdc_s, hbm_s, rgb_small)
    finally:
        gp.GdipDisposeImage(src)


def _create_dib24(w: int, h: int):
    """24bpp top-down DIB; returns (hdc, hbm, ppv, stride) with stride = ((w*3+3)//4)*4."""
    bmi = BITMAPINFO()
    bmi.bmiHeader.biSize = ctypes.sizeof(BITMAPINFOHEADER)
    bmi.bmiHeader.biWidth = w
    bmi.bmiHeader.biHeight = -h
    bmi.bmiHeader.biPlanes = 1
    bmi.bmiHeader.biBitCount = 24
    bmi.bmiHeader.biCompression = BI_RGB
    ppv = c_void_p()
    hdc = gdi32.CreateCompatibleDC(None)
    hbm = gdi32.CreateDIBSection(hdc, byref(bmi), DIB_RGB_COLORS, byref(ppv), None, 0)
    if not hbm:
        gdi32.DeleteDC(hdc)
        raise OSError(f"CreateDIBSection(24bpp) failed: {kernel32.GetLastError()}")
    gdi32.SelectObject(hdc, hbm)
    stride = ((w * 3 + 3) // 4) * 4
    return hdc, hbm, ppv, stride


def _bgr_rows_to_rgb(raw: bytes, stride: int, w: int, h: int) -> bytes:
    """24bpp BGR rows with padding -> packed RGB top-down."""
    out = bytearray(w * h * 3)
    for y in range(h):
        ro = y * stride
        po = y * w * 3
        out[po:po + w * 3] = raw[ro:ro + w * 3]
    # swap R/B in place via slicing
    b = out[0::3]; r = out[2::3]
    out[0::3] = r
    out[2::3] = b
    return bytes(out)


def _create_dib_from_raw(w: int, h: int, raw_bgra: bytes):
    """把 BGRA raw bytes 装进 32bpp top-down DIB，返回 (hdc, hbm, ppv)。"""
    bmi = BITMAPINFO()
    bmi.bmiHeader.biSize = ctypes.sizeof(BITMAPINFOHEADER)
    bmi.bmiHeader.biWidth = w
    bmi.bmiHeader.biHeight = -h
    bmi.bmiHeader.biPlanes = 1
    bmi.bmiHeader.biBitCount = 32
    bmi.bmiHeader.biCompression = BI_RGB
    ppv = c_void_p()
    hdc = gdi32.CreateCompatibleDC(None)
    hbm = gdi32.CreateDIBSection(hdc, byref(bmi), DIB_RGB_COLORS,
                                 byref(ppv), None, 0)
    if not hbm:
        gdi32.DeleteDC(hdc)
        raise OSError(f"CreateDIBSection(wallpaper) failed: {kernel32.GetLastError()}")
    gdi32.SelectObject(hdc, hbm)
    buf = (ctypes.c_char * len(raw_bgra)).from_buffer_copy(raw_bgra)
    ctypes.memmove(ppv, buf, len(raw_bgra))
    return hdc, hbm, ppv


def capture_printwindow(out_path, max_long_edge=1280, fmt="jpeg", quality=80,
                        full_desktop=False, hdesk=None):
    """PrintWindow 逐顶层窗合成。调用线程须已 SetThreadDesktop。

    v0.2.3: when ``hdesk`` is supplied, enumerate via EnumDesktopWindows(hdesk)
    instead of EnumWindows().  EnumWindows() enumerates the calling thread's
    current desktop; if SetThreadDesktop silently failed, it composited the
    default desktop into a frame that was reported as the virtual desktop's.
    """
    _t0 = time.monotonic()
    _tk = {}
    vx, vy, vw, vh = dpi.virtual_screen_rect()
    if vw <= 0 or vh <= 0:
        raise OSError(f"bad virtual screen {vx},{vy},{vw},{vh}")
    hdc_canvas, hbm_canvas, ppv_canvas = _create_dib(vw, vh)
    wallpaper_dc = None
    if full_desktop:
        try:
            # Cached, read-only canvas owned by _wallpaper_canvas(); never freed here.
            wallpaper_dc = _wallpaper_canvas(vw, vh)
            if wallpaper_dc is not None:
                gdi32.BitBlt(hdc_canvas, 0, 0, vw, vh,
                             wallpaper_dc, 0, 0, SRCCOPY)
        except Exception:
            wallpaper_dc = None

    # 过滤规则：可见、尺寸 >0、非 Progman/WorkerW、非 2x2 心跳；
    # M7：full_desktop 时纳入 Shell_TrayWnd（任务栏）
    def _keep(hwnd):
        if not user32.IsWindowVisible(hwnd):
            return None
        r = RECT()
        if not user32.GetWindowRect(hwnd, byref(r)):
            return None
        w = r.right - r.left
        h = r.bottom - r.top
        if w <= 0 or h <= 0:
            return None
        cls = _class_name(hwnd)
        if cls in ("Progman", "WorkerW"):
            return None
        # v0.2.5: skip Shell_TrayWnd entirely — the vdesk's own tray renders black
        # via PrintWindow on a non-foreground desktop, and full_desktop composites
        # the Default desktop's real taskbar instead (see _composite_primary_taskbar).
        if cls == "Shell_TrayWnd":
            return None
        # IME/UAC overlay helpers render as black squares on a non-foreground
        # desktop; they carry no content worth showing.
        if cls in ("UAC_InputIndicatorOverlayWnd", "UAC Input Indicator",
                   "MSCTFIME UI", "IME", "CiceroUIWndFrame"):
            return None
        if w <= 4 and h <= 4:
            return None
        return (hwnd, r, cls)

    hwnds = []

    @WINFUNCTYPE(BOOL, HWND, LPARAM)
    def _enum_cb(hwnd, lparam):
        k = _keep(hwnd)
        if k:
            hwnds.append(k)
        return True

    if hdesk:
        user32.EnumDesktopWindows(hdesk, _enum_cb, 0)
    else:
        user32.EnumWindows(_enum_cb, 0)
    _tk["enum"] = time.monotonic()

    try:
        # Desktop icons: verified 2026-12-07 that Win11 composites the icon list
        # at desktop level, so SHELLDLL_DefView's own surface never contains the
        # icons (PrintWindow returns wallpaper-only or opaque black depending on
        # DWM timing). Compositing it would risk painting black over our wallpaper,
        # so we keep the deterministic GDI+ wallpaper and skip the DefView layer.

        # v0.2.5 (Doubao parity): taskbar. The vdesk's own explorer taskbar is a
        # DWM-composed XAML surface that renders black via PrintWindow on a
        # non-foreground desktop (verified). The Default desktop's taskbar does
        # capture correctly, so composite it as a visual layer at the bottom of
        # the frame — the desktop now looks complete (wallpaper + taskbar) while
        # clicks keep routing to the vdesk's own taskbar actions.
        if full_desktop:
            try:
                _composite_primary_taskbar(hdc_canvas, vw, vh, vx, vy)
            except Exception:
                pass

        for hwnd, r, cls in reversed(hwnds):  # EnumWindows 是顶→底，反向即底→顶
            ww = r.right - r.left
            wh = r.bottom - r.top
            hdc_w, hbm_w, ppv_w = _create_dib(ww, wh)
            try:
                ok = user32.PrintWindow(hwnd, hdc_w, PW_RENDERFULLCONTENT)
                if not ok:
                    hdc_src = user32.GetWindowDC(hwnd)
                    if hdc_src:
                        gdi32.BitBlt(hdc_w, 0, 0, ww, wh, hdc_src, 0, 0, SRCCOPY)
                        user32.ReleaseDC(hwnd, hdc_src)
                gdi32.BitBlt(hdc_canvas, r.left - vx, r.top - vy, ww, wh,
                             hdc_w, 0, 0, SRCCOPY)
            finally:
                gdi32.DeleteObject(hbm_w)
                gdi32.DeleteDC(hdc_w)

        _tk["pw"] = time.monotonic()
        # v0.2.5: native GDI+ scale+encode straight from the composed canvas.
        # Falls back to the pure-Python pipeline if GDI+ is unavailable.
        _native = None
        try:
            _native = _gp_scale_encode(hdc_canvas, vw, vh, out_path, max_long_edge, fmt, quality,
                                       hbm_src=hbm_canvas)
        except Exception:
            _native = None
        _tk["compose"] = time.monotonic()
        if _native is None:
            raw = ctypes.string_at(ppv_canvas, vw * vh * 4)
            rgb = _bgra_to_rgb(raw, vw, vh)
    finally:
        gdi32.DeleteObject(hbm_canvas)
        gdi32.DeleteDC(hdc_canvas)
        # wallpaper_dc belongs to the cache; it must not be deleted here.

    if _native is not None:
        ow, oh, hdc_s, hbm_s, rgb_small = _native
        try:
            black_info = is_black_frame(rgb_small, ow, oh)
        finally:
            gdi32.DeleteObject(hbm_s)
            gdi32.DeleteDC(hdc_s)
        _tk["bgra"] = _tk["scale"] = time.monotonic()
        _tk["encode"] = time.monotonic()
        scale = ow / float(vw)
        _perf = {
            "enum_ms": int((_tk.get("enum", _t0) - _t0) * 1000),
            "pw_ms": int((_tk.get("pw", _t0) - _t0) * 1000),
            "compose_ms": int((_tk.get("compose", _t0) - _t0) * 1000),
            "bgra_ms": int((_tk.get("bgra", _t0) - _t0) * 1000),
            "scale_ms": int((_tk.get("scale", _t0) - _t0) * 1000),
            "encode_ms": int((_tk.get("encode", _t0) - _t0) * 1000),
            "total_ms": int((time.monotonic() - _t0) * 1000),
            "pipeline": "gdiplus",
        }
        return {
            "imagePath": out_path,
            "bytes": os.path.getsize(out_path) if os.path.exists(out_path) else 0,
            "width": ow, "height": oh,
            "sourceWidth": vw, "sourceHeight": vh,
            "scale": scale,
            "origin": [vx, vy],
            "channel": "desktop" if full_desktop else "printwindow",
            "black": bool(black_info["black"]),
            "black_info": black_info,
            "perf": _perf,
        }

    _tk["bgra"] = time.monotonic()
    # 缩放 + 编码
    long_edge = max(vw, vh)
    scale = 1.0
    ow, oh = vw, vh
    if long_edge > max_long_edge:
        scale = max_long_edge / long_edge
        ow = max(1, int(vw * scale))
        oh = max(1, int(vh * scale))
    if (ow, oh) != (vw, vh):
        rgb, ow, oh = _scale_rgb(rgb, vw, vh, max_long_edge)  # T15
    # Q3（大脑 0aa2669e6cd7 替换块 1B）：black 报缩放后像素真值
    black_info = is_black_frame(rgb, ow, oh)
    _tk["scale"] = time.monotonic()
    dshv_encode.save_image(out_path, rgb, ow, oh, fmt, quality)
    _tk["encode"] = time.monotonic()
    _perf = {
        "enum_ms": int((_tk.get("enum", _t0) - _t0) * 1000),
        "pw_ms": int((_tk.get("pw", _t0) - _t0) * 1000),
        "compose_ms": int((_tk.get("compose", _t0) - _t0) * 1000),
        "bgra_ms": int((_tk.get("bgra", _t0) - _t0) * 1000),
        "scale_ms": int((_tk.get("scale", _t0) - _t0) * 1000),
        "encode_ms": int((_tk.get("encode", _t0) - _t0) * 1000),
        "total_ms": int((time.monotonic() - _t0) * 1000),
        "pipeline": "python",
    }
    return {
        "imagePath": out_path,
        "bytes": os.path.getsize(out_path) if os.path.exists(out_path) else 0,
        "width": ow, "height": oh,
        "sourceWidth": vw, "sourceHeight": vh,
        "scale": scale,
        "origin": [vx, vy],
        "channel": "desktop" if full_desktop else "printwindow",
        "black": bool(black_info["black"]),
        "black_info": black_info,
        "perf": _perf,
    }

def capture_dual(out_path, max_long_edge=1280, fmt="jpeg", quality=80,
                 region=None, wait_after_attach=0.8, session_name=None,
                 hdesk=None, full_desktop=False):
    """D1 主入口。调用线程须已 SetThreadDesktop(目标桌面)。

    （大脑 0aa2669e6cd7 替换块 1C）热帧（session_name 已知且非冷）直走
    printwindow 快速路径，per-call 心跳 0；冷帧/热帧失败走一次冷补救
    （ensure 会话心跳 + 一次 tick + 320 短探针 + display/printwindow 回落）；
    全黑连续 _BLACK_STREAK_LIMIT 次 → 会话 visual_dead 短路。
    session_name=None 保留旧冷帧行为，仅供未改造调用方。
    """
    t0 = time.monotonic()
    mode = (os.environ.get("CAPTURE_CHANNEL") or "auto").strip().lower()
    if mode not in ("auto", "display", "printwindow"):
        mode = "auto"

    # --- 会话视觉已判死：短路 ---
    if session_name is not None:
        st = _get_state(session_name)
        if st["visual_dead"]:
            if not _should_revive_probe(session_name):
                res = {"imagePath": None, "bytes": 0, "width": 0, "height": 0,
                       "channel": "short_circuit",
                       "black": True,
                       "black_info": {"black": True,
                                      "reason": "session_visual_dead"},
                       }
                return _finalize(res, t0, fmt, quality, session_name,
                                 black_reason="session_visual_dead")
            # 复活探测：只走 printwindow 热路径，不走冷路径
            t_cap = time.monotonic()
            try:
                res = _printwindow_via_worker(session_name, hdesk, out_path,
                                              max_long_edge, fmt, quality,
                                              full_desktop)
            except Exception:
                res = None
            capture_ms = int((time.monotonic() - t_cap) * 1000)
            if res is not None and not res.get("black", False):
                res["captureMs"] = capture_ms
                res["heartbeatMs"] = 0
                _mark_ok(session_name)
                return _finalize(res, t0, fmt, quality, session_name)
            res = {"imagePath": None, "bytes": 0, "width": 0, "height": 0,
                   "channel": "short_circuit",
                   "black": True,
                   "black_info": {"black": True,
                                  "reason": "revive_probe_still_black"},
                   }
            return _finalize(res, t0, fmt, quality, session_name,
                             black_reason="revive_probe_still_black")

    # --- 显式 display：保留旧路径（仍用于冷帧/探针诊断） ---
    if mode == "display":
        res = _cold_capture(out_path, max_long_edge, fmt, quality, region,
                            session_name, wait_after_attach, t0, hdesk,
                            full_desktop=full_desktop)
        if res.get("black"):
            _bump_black(session_name) if session_name else None
        else:
            _mark_ok(session_name) if session_name else None
        return _finalize(res, t0, fmt, quality, session_name)

    # --- auto / printwindow ---
    hot = (session_name is not None) and (not _is_cold(session_name))
    if hot:
        # 热帧：直走 printwindow 快速路径
        t_cap = time.monotonic()
        try:
            res = _printwindow_via_worker(session_name, hdesk, out_path,
                                           max_long_edge, fmt, quality, full_desktop)
        except Exception:
            res = None
        capture_ms = int((time.monotonic() - t_cap) * 1000)
        if res is not None and not res.get("black", False):
            res["captureMs"] = capture_ms
            res["heartbeatMs"] = 0
            _mark_ok(session_name)
            return _finalize(res, t0, fmt, quality, session_name)
        # 黑或失败：计数
        streak = _bump_black(session_name)
        if streak >= _BLACK_STREAK_LIMIT:
            _mark_visual_dead(session_name)
            if res is None:
                res = {"imagePath": None, "bytes": 0, "width": 0, "height": 0,
                       "channel": "printwindow",
                       "black": True,
                       "black_info": {"black": True,
                                      "reason": "printwindow_all_black_streak"},
                       }
            res["captureMs"] = capture_ms
            return _finalize(res, t0, fmt, quality, session_name,
                             black_reason="printwindow_all_black_streak")
        # 未达阈值：走一次冷补救
        cold = _cold_capture(out_path, max_long_edge, fmt, quality, region,
                             session_name, wait_after_attach, t0, hdesk,
                             full_desktop=full_desktop)
        if not cold.get("black", True):
            _mark_ok(session_name)
        return _finalize(cold, t0, fmt, quality, session_name)

    # 冷帧：走冷捕获路径
    cold = _cold_capture(out_path, max_long_edge, fmt, quality, region,
                         session_name, wait_after_attach, t0, hdesk,
                         full_desktop=full_desktop)
    if session_name is not None:
        if cold.get("black", True):
            streak = _bump_black(session_name)
            if streak >= _BLACK_STREAK_LIMIT:
                _mark_visual_dead(session_name)
        else:
            _mark_ok(session_name)
    return _finalize(cold, t0, fmt, quality, session_name)


def _cold_capture(out_path, max_long_edge, fmt, quality, region,
                  session_name, wait_after_attach, t0, hdesk=None,
                  full_desktop=False):
    """冷帧或热帧失败补救：ensure 会话心跳 + 直走 printwindow worker。

    0.2.1 修复：
      - 0.2.0 函数体引用 full_desktop 但签名缺该参数 → NameError 被
        `except Exception: res=None` 吞掉 → 黑帧 printwindow_failed（截图 bug 根因）。
      - printwindow worker 失败/黑帧时降级 display 通道（capture_gdi），
        保证工具面截图总能拿到画面。
    """
    heartbeat_ms = 0
    if session_name is not None:
        if hdesk is None:
            raise RuntimeError(
                "_cold_capture: hdesk is required when session_name is set; "
                "pass the OpenDesktopW handle from rpc_stdio._open_or_get")
        hb = start_session_heartbeat(session_name, hdesk)
        # T13（待大脑复核）：显式主线程 tick 造成跨线程同步窗口调用
        # （ShowWindow/SetWindowPos 发往 owner 线程，其正停在
        # stop_evt.wait 不 pump）→ 主线程持锁永久阻塞（faulthandler
        # 实证）。恢复大脑 01d1bb5dc0f5 裁决：owner 0.3s tick 即唤醒源，
        # 主线程不做显式 tick。
        heartbeat_ms = 0
    try:
        time.sleep(min(wait_after_attach, 0.3))
    except Exception:
        pass

    # 直走 printwindow worker（display 探针层已删，见 #6）
    t_cap = time.monotonic()
    try:
        res = _printwindow_via_worker(session_name, hdesk, out_path,
                                      max_long_edge, fmt, quality,
                                      full_desktop)
    except Exception:
        res = None
    capture_ms = int((time.monotonic() - t_cap) * 1000)
    if res is None or res.get("black"):
        # 0.2.1：PrintWindow 失败或黑帧 → display 通道降级（GDI BitBlt）。
        # display 通道在当前线程（已 attach 目标桌面）上抓屏，是最可靠的兜底。
        try:
            disp = capture_gdi.capture_desktop(
                out_path, max_long_edge=max_long_edge, fmt=fmt, quality=quality)
            # 0.2.1: GDI capture returns imagePath but no bytes field; fill it
            # so callers (vdesk_screenshot / vdesk_zoom) report real file size.
            try:
                disp["bytes"] = os.path.getsize(disp.get("imagePath") or out_path)
            except OSError:
                disp["bytes"] = 0
            disp["channel"] = "display"
            # v0.2.4: on a non-input HDESK the DISPLAY surface is empty, so
            # BitBlt yields an all-black bitmap. capture_desktop now reports
            # real blackness; do NOT hardcode False, or the panel shows a
            # forever-black frame that the client cannot detect/recover from.
            _dbi = disp.get("blackInfo") or {}
            disp["black"] = bool(disp.get("black", False))
            disp["black_info"] = {"black": disp["black"],
                                  "reason": ("display_fallback_black" if disp["black"]
                                             else "display_fallback"),
                                  "mean": _dbi.get("mean"),
                                  "std": _dbi.get("std"),
                                  "dark_ratio": _dbi.get("dark_ratio")}
            disp["captureMs"] = capture_ms
            disp["heartbeatMs"] = heartbeat_ms
            return disp
        except Exception as e:
            if res is None:
                res = {"imagePath": None, "bytes": 0, "width": 0, "height": 0,
                       "channel": "printwindow",
                       "black": True,
                       "black_info": {"black": True,
                                      "reason": "printwindow_and_display_failed: %s" % e},
                       }
    res["captureMs"] = capture_ms
    res["heartbeatMs"] = heartbeat_ms
    return res


def _finalize(res, t0, fmt, quality, session_name, black_reason=None):
    """补齐 timing / black_info / session 字段（替换块 1C 后半）。"""
    if res is None:
        res = {"imagePath": None, "bytes": 0, "width": 0, "height": 0,
               "channel": "none", "black": True,
               "black_info": {"black": True,
                              "reason": black_reason or "no_frame"},
               }
    if black_reason is not None:
        bi = dict(res.get("black_info") or {})
        bi["reason"] = black_reason
        res["black_info"] = bi
    res["totalMs"] = int((time.monotonic() - t0) * 1000)
    res.setdefault("captureMs", res.get("captureMs"))
    res.setdefault("heartbeatMs", res.get("heartbeatMs"))
    res.setdefault("encodeMs", res.get("encodeMs"))
    res["session"] = session_name
    return res
