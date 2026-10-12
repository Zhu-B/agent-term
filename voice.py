# -*- coding: utf-8 -*-
"""voice.py — M11 语音转文字底座: 三件事, 全部纯 stdlib+ctypes(仅 Windows 实装).

  1. 系统语音输入(Win+H): 免 key 免配置, 唤起 Windows 自带听写, 文字直接打进
     聚焦的输入框 —— 默认引擎("不接 agent"的那条路).
  2. MicRecorder: winmm waveIn* 采集 16kHz/16bit/mono PCM. 不注册回调
     (CALLBACK_NULL), 轮询线程收块 —— 回调会从 winmm 自开的线程扎进 Python,
     轮询把跨线程面收到最小(dropfiles.py 同款纪律).
  3. transcribe: OpenAI 兼容 /audio/transcriptions(multipart) —— 智谱 glm-asr
     与 whisper 类中转站通用, 这是"留给用户接 agent 语音转文字"的接口.

线程铁律: 本模块绝不碰 tkinter 控件; on_done 回调在轮询线程里被调, 调用方
只准 queue.put. key 一律走本地 key 库(家法: key 不进仓库/trace/settings 明文).
"""
from __future__ import annotations

import io
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
import wave

import provider as pm

_WIN = sys.platform == "win32"

# 默认引擎参数(智谱预设): 与 providers.json 的 glm 家同一 base_url
ZHIPU_ASR_BASE = "https://open.bigmodel.cn/api/paas/v4"
ZHIPU_ASR_MODEL = "glm-asr"
VOICE_KEY = "voice"          # 本地 key 库里的专用槽(自定义引擎/覆盖智谱用)

DEFAULT_CFG = {"engine": "system",     # "system" | "api"
               "base_url": ZHIPU_ASR_BASE, "model": ZHIPU_ASR_MODEL,
               "auto_send": False}     # 聊天窗识别后直接发送(默认进输入框)


class VoiceError(Exception):
    """语音链路的人话错误(UI 直接显示)."""


# ---------------- cfg(settings.json 的 voice 节 + key 解析链) ----------------

def load_voice_cfg() -> dict:
    cfg = dict(DEFAULT_CFG)
    saved = (pm.load_settings().get("voice") or {})
    if isinstance(saved, dict):
        cfg.update({k: v for k, v in saved.items() if k in DEFAULT_CFG})
    return cfg


def save_voice_cfg(cfg: dict) -> None:
    """只动 voice 节, 其余设置(默认档等)原样保留."""
    s = pm.load_settings()
    s["voice"] = {k: cfg.get(k, DEFAULT_CFG[k]) for k in DEFAULT_CFG}
    pm.save_settings(s)


def resolve_key(cfg: dict) -> str:
    """api 引擎的 key 解析链: 语音专用 > (智谱域名时) env 智谱 > 本地库 glm."""
    store = pm.load_key_store()
    k = (store.get(VOICE_KEY) or "").strip()
    if k:
        return k
    if "bigmodel.cn" in (cfg.get("base_url") or ""):
        k = (os.environ.get("ZHIPU_API_KEY") or "").strip()
        if k:
            return k
        return (store.get("glm") or "").strip()
    return ""


def cfg_ready(cfg: dict) -> bool:
    if cfg.get("engine") == "system":
        return True
    return bool((cfg.get("base_url") or "").startswith("http")
                and cfg.get("model") and resolve_key(cfg))


# ---------------- 系统语音输入(Win+H) ----------------

def _send_win_h():
    """keybd_event 发 Win+H 组合键(与真人按键等价; Win11=语音输入开关)."""
    if not _WIN:
        return False
    import ctypes
    user32 = ctypes.windll.user32
    VK_LWIN, VK_H, UP = 0x5B, 0x48, 0x0002
    user32.keybd_event(VK_LWIN, 0, 0, 0)
    user32.keybd_event(VK_H, 0, 0, 0)
    user32.keybd_event(VK_H, 0, UP, 0)
    user32.keybd_event(VK_LWIN, 0, UP, 0)
    return True


def launch_system_voice(widget) -> bool:
    """聚焦目标输入控件后唤起系统语音输入 —— 听到的字由系统直接打进该控件."""
    try:
        widget.focus_set()
    except Exception:
        pass
    return _send_win_h()


def dismiss_system_voice() -> bool:
    """收起语音输入条(Win+H 是开关, 再发一次即关)."""
    return _send_win_h()


# ---------------- MicRecorder(winmm 轮询采集) ----------------

class _MicWin:
    """Windows 实装体(MicRecorder 的内脏; 结构体与缓冲全挂在实例上防 GC)."""

    def __init__(self, rate, max_secs, on_done):
        import ctypes
        from ctypes import c_uint, c_ushort, c_void_p, c_size_t, POINTER

        self._ct = ctypes
        self.rate = rate
        self.max_secs = max_secs
        self.on_done = on_done
        self._lock = threading.Lock()
        self._running = False
        self._finished = False      # 终态旗(到点自动收工后人工 stop 返 None)
        self._delivered = False     # 交付旗: wav 只交付一次(cap 与人工不双发)
        self._cancelled = False     # 取消旗: 轮询线程尾部不再回填 _wav
        self._wav = None
        self._chunks = []
        self._t0 = 0.0

        class WAVEFORMATEX(ctypes.Structure):
            _fields_ = [("wFormatTag", c_ushort), ("nChannels", c_ushort),
                        ("nSamplesPerSec", c_uint), ("nAvgBytesPerSec", c_uint),
                        ("nBlockAlign", c_ushort), ("wBitsPerSample", c_ushort),
                        ("cbSize", c_ushort)]

        # WAVEHDR 真身 8 字段, x64 sizeof=48 —— 两个实机坑都记档:
        # ① dwUser 是 DWORD_PTR(8 字节), 当 4 字节 DWORD 摆会把 dwFlags
        #    错位到 20(真身在 24), 录到了也判不出 DONE;
        # ② prepare 会校验 dwFlags, 脏值直接 INVALPARAM.
        class WAVEHDR(ctypes.Structure):
            _fields_ = [("lpData", c_void_p), ("dwBufferLength", c_uint),
                        ("dwBytesRecorded", c_uint), ("dwUser", c_size_t),
                        ("dwFlags", c_uint), ("dwLoops", c_uint),
                        ("lpNext", c_void_p), ("reserved", c_void_p)]

        self._WAVEFORMATEX = WAVEFORMATEX
        self._WAVEHDR = WAVEHDR
        # x64 上 HWAVEIN 是指针尺寸: 不声明 argtypes, ctypes 按 32 位 int 传句柄,
        # 高位是垃圾 → INVALHANDLE/INVALPARAM(实机踩过).
        mm = ctypes.windll.winmm
        mm.waveInOpen.argtypes = [POINTER(c_void_p), c_uint, c_void_p,
                                  c_void_p, c_void_p, c_uint]
        mm.waveInStart.argtypes = [c_void_p]
        mm.waveInReset.argtypes = [c_void_p]
        mm.waveInClose.argtypes = [c_void_p]
        for fn in (mm.waveInPrepareHeader, mm.waveInAddBuffer,
                   mm.waveInUnprepareHeader):
            fn.argtypes = [c_void_p, c_void_p, c_uint]
        self._winmm = mm
        self._hw = None
        self._hdrs = []             # [(WAVEHDR, buffer)] 挂实例防 GC
        self._thread = None

    # ---- winmm 三件套壳: prepare/add 失败=设备已亡, 下轮收不到块自然暴露;
    #      unprepare 在 reset 竞态下偶发非 0, 一律忽略不炸 ----
    def _api(self, fn, hdr):
        try:
            fn(self._hw, self._ct.byref(hdr), self._ct.sizeof(self._WAVEHDR))
        except Exception:
            pass

    def start(self):
        ct = self._ct
        with self._lock:
            if self._finished or self._running:
                raise VoiceError("录音已在进行")
            fmt = self._WAVEFORMATEX(1, 1, self.rate, self.rate * 2, 2, 16, 0)
            hw = ct.c_void_p(0)
            rc = self._winmm.waveInOpen(ct.byref(hw), 0xFFFFFFFF, ct.byref(fmt),
                                        None, None, 0)   # WAVE_MAPPER, CALLBACK_NULL
            if rc != 0:
                raise VoiceError("打不开录音设备(code %d) —— 没插麦/被别的程序占用?" % rc)
            self._hw = hw
            for _ in range(4):                       # 4×100ms 环形缓冲
                buf = ct.create_string_buffer(3200)
                hdr = self._WAVEHDR(ct.cast(buf, ct.c_void_p), 3200, 0, 0, 0, 0,
                                    None, None)
                self._hdrs.append((hdr, buf))
                self._api(self._winmm.waveInPrepareHeader, hdr)
                self._api(self._winmm.waveInAddBuffer, hdr)
            self._winmm.waveInStart(self._hw)
            self._running = True
            self._t0 = time.time()
        self._thread = threading.Thread(target=self._poll, daemon=True)
        self._thread.start()

    def _poll(self):
        while True:
            time.sleep(0.04)
            with self._lock:
                if not self._running:
                    break
                self._collect_locked()
                if time.time() - self._t0 >= self.max_secs:
                    self._running = False
                    self._winmm.waveInReset(self._hw)
                    break
        with self._lock:                             # 收尾: 清干净设备
            self._collect_locked()
            self._teardown_locked()
        if not self._cancelled:                      # cancel 过: 不回填不交付
            self._wav = self._assemble()
            cb = self.on_done
            if cb is not None:
                self._delivered = True
                try:
                    cb(self._wav)                    # 到点自动收工才通知;
                except Exception:                    # 人工 stop/cancel 走返回值
                    pass

    def _collect_locked(self):
        for hdr, buf in self._hdrs:
            if hdr.dwFlags & 0x1:                    # WHDR_DONE
                n = hdr.dwBytesRecorded
                if n:
                    self._chunks.append(buf.raw[:n])
                self._api(self._winmm.waveInUnprepareHeader, hdr)
                if self._running:                    # 复用缓冲继续接
                    self._api(self._winmm.waveInPrepareHeader, hdr)
                    self._api(self._winmm.waveInAddBuffer, hdr)

    def _teardown_locked(self):
        if self._hw is None:
            return
        for hdr, _ in self._hdrs:
            try:
                self._winmm.waveInUnprepareHeader(
                    self._hw, self._ct.byref(hdr),
                    self._ct.sizeof(self._WAVEHDR))
            except Exception:
                pass
        self._winmm.waveInClose(self._hw)
        self._hw = None
        self._finished = True

    def _assemble(self):
        """PCM → WAV bytes. 空录也返回只含 44 字节头的合法 wav —— 交付语义
        统一成"None=已被 cap/取消交付过", 空与不空由 transcribe 拦(不卡 UI)."""
        pcm = b"".join(self._chunks)
        bio = io.BytesIO()
        with wave.open(bio, "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(self.rate)
            w.writeframes(pcm)
        return bio.getvalue()

    def stop(self):
        """人工收工(UI 线程): 返回 wav bytes; 已交付过(cap/重复 stop)或空则返 None."""
        with self._lock:
            if self._running:
                self._running = False
                self._winmm.waveInReset(self._hw)
        if self._thread is not None:
            self._thread.join(timeout=2)
        if self._wav is None or self._delivered:
            return None
        self._delivered = True
        return self._wav

    def cancel(self):
        with self._lock:
            self._cancelled = True
            self._wav = None
            if self._running:
                self._running = False
                self._winmm.waveInReset(self._hw)
        if self._thread is not None:
            self._thread.join(timeout=2)

    @property
    def running(self):
        return self._running


class _MicStub:                                      # 非 Windows: 降级占位
    def __init__(self, rate=16000, max_secs=60, on_done=None):
        self.max_secs = max_secs

    def start(self):
        raise VoiceError("录音仅 Windows 实装")

    def stop(self):
        return None

    def cancel(self):
        pass

    @property
    def running(self):
        return False


class MicRecorder:
    """一次录音一只: start() 起设备, stop() 收工返 wav bytes, cancel() 丢弃.

    max_secs 到点自动收工并回调 on_done(wav)(在轮询线程里调, 只准 queue.put);
    之后 stop() 返 None(不重复交付). 幂等: 重复 stop/cancel 安全."""

    def __init__(self, rate=16000, max_secs=60, on_done=None):
        self.max_secs = max_secs
        self._impl = (_MicWin if _WIN else _MicStub)(rate, max_secs, on_done)

    def start(self):
        self._impl.start()

    def stop(self):
        return self._impl.stop()

    def cancel(self):
        self._impl.cancel()

    @property
    def running(self):
        return self._impl.running


# ---------------- transcribe(OpenAI 兼容 /audio/transcriptions) ----------------

def build_multipart(wav_bytes: bytes, model: str, boundary: str) -> bytes:
    """multipart/form-data 手拼(纯函数, 回归网直接验格式): model 字段 + wav 文件."""
    parts = [("--%s\r\nContent-Disposition: form-data; name=\"model\"\r\n\r\n%s\r\n"
              % (boundary, model)).encode("utf-8"),
             ("--%s\r\nContent-Disposition: form-data; name=\"file\"; "
              "filename=\"audio.wav\"\r\nContent-Type: audio/wav\r\n\r\n"
              % boundary).encode("utf-8"),
             wav_bytes, b"\r\n",
             ("--%s--\r\n" % boundary).encode("utf-8")]
    return b"".join(parts)


def transcribe(wav_bytes: bytes, cfg: dict, timeout: int = 90) -> str:
    """wav 上传转写, 返回文本. 网络层失败抛 VoiceError(带原因)."""
    if not wav_bytes or len(wav_bytes) <= 100:       # 44字节头+一点点=没实质声音
        raise VoiceError("没录到声音(太短/设备被占?)")
    base = (cfg.get("base_url") or "").rstrip("/")
    model = cfg.get("model") or ""
    key = resolve_key(cfg)
    if not base.startswith("http") or not model:
        raise VoiceError("引擎未配置完整(base_url/型号)")
    if not key:
        raise VoiceError("没有可用的 key —— 「语音转文字」页导入")
    boundary = "----atvoice" + uuid.uuid4().hex
    body = build_multipart(wav_bytes, model, boundary)
    req = urllib.request.Request(
        base + "/audio/transcriptions", data=body, method="POST",
        headers={"Authorization": "Bearer " + key,
                 "Content-Type": "multipart/form-data; boundary=" + boundary})
    try:
        with pm._open(req, timeout) as r:            # 直连优先/失败回代理(同 provider)
            data = json.loads(r.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as ex:
        try:
            detail = ex.read().decode("utf-8", "replace")[:200]
        except Exception:
            detail = ""
        if "no audio segment" in detail:   # 智谱 VAD: 整段没检出语音(环境静/离麦远)
            raise VoiceError("没检测到语音 —— 离麦近一点、说完再点结束") from None
        raise VoiceError("转写服务 HTTP %s: %s" % (ex.code, detail)) from None
    except VoiceError:
        raise
    except Exception as ex:
        raise VoiceError("%s: %s" % (type(ex).__name__, ex)) from None
    text = (data.get("text") or data.get("output") or "").strip()
    if not text:
        raise VoiceError("转写结果为空(响应没有 text 字段)")
    return text
