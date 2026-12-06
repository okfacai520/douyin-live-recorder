"""
preview.py — 实时预览（视频帧流 + 音频管线）

视频：ffmpeg image2pipe 输出 MJPEG 帧流，按 JPEG SOI/EOI 边界切帧，
     经回调交 GUI（PIL 渲染）。
音频：另起一个 ffmpeg 进程输出 PCM（s16le 44.1kHz 立体声），音频线程
     读管道写入 sounddevice 声卡流；audioop 做音量缩放；默认静音
     （继续读管道丢弃，保证取消静音即时恢复）。

两条管线与录制进程完全分离，互不影响。
音频依赖缺失或无声卡时自动降级：只有画面，不影响预览。
"""

import audioop
import subprocess
import threading


def reconnect_options(url: str) -> list:
    """http(s) 流才需要断线重连选项；本地文件输入加上会报错"""
    if url.startswith(("http://", "https://")):
        return ["-reconnect", "1", "-reconnect_streamed", "1",
                "-reconnect_delay_max", "5"]
    return []


class PreviewManager:
    """单房间实时预览管理器（全局同时只保留一个实例）"""

    # 音频参数（与 ffmpeg 输出保持一致）
    SAMPLE_RATE = 44100
    CHANNELS = 2
    DTYPE = "int16"
    PCM_CHUNK = 8192  # 字节，≈46ms@44.1kHz 立体声 16bit

    def __init__(self, ffmpeg_path: str, on_frame=None, on_error=None, on_stopped=None):
        self.ffmpeg = ffmpeg_path
        self.on_frame = on_frame      # callback(jpeg_bytes)
        self.on_error = on_error      # callback(str)
        self.on_stopped = on_stopped  # callback()

        self._proc = None             # 视频 ffmpeg
        self._thread = None           # 视频线程
        self._stop_flag = threading.Event()

        # ---- 音频状态 ----
        self._audio_proc = None
        self._audio_thread = None
        self._stream = None           # sounddevice.RawOutputStream
        self._muted = True            # 默认静音
        self._volume = 0.6            # 0.0 ~ 1.0
        self._audio_lock = threading.Lock()
        self._audio_failed = False    # 音频不可用（缺库/无声卡），只提示一次

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    @property
    def muted(self) -> bool:
        return self._muted

    # ---- 公共接口 ----

    def start(self, url: str, fps: int = 5, width: int = 720) -> None:
        if self.running:
            return
        self._stop_flag.clear()
        self._muted = True
        self._thread = threading.Thread(target=self._run_video, args=(url, fps, width),
                                        daemon=True, name="preview-video")
        self._thread.start()
        self._audio_thread = threading.Thread(target=self._run_audio, args=(url,),
                                              daemon=True, name="preview-audio")
        self._audio_thread.start()

    def stop(self) -> None:
        self._stop_flag.set()
        self._kill(self._proc)
        self._kill(self._audio_proc)
        self._close_stream()

    def set_muted(self, muted: bool) -> None:
        with self._audio_lock:
            self._muted = bool(muted)

    def set_volume(self, volume: float) -> None:
        with self._audio_lock:
            self._volume = max(0.0, min(1.0, float(volume)))

    # ---- 内部：视频 ----

    def _kill(self, proc) -> None:
        if proc and proc.poll() is None:
            try:
                proc.kill()
            except Exception:
                pass

    def _run_video(self, url: str, fps: int, width: int) -> None:
        cmd = [
            self.ffmpeg, "-hide_banner", "-loglevel", "error",
            *reconnect_options(url),
            "-i", url,
            "-vf", f"fps={fps},scale={width}:-2",
            "-f", "image2pipe", "-vcodec", "mjpeg",
            "-",
        ]
        try:
            proc = subprocess.Popen(
                cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except Exception as e:
            self._emit_error(f"预览进程启动失败：{e}")
            return
        self._proc = proc

        # stderr 单独线程抽取，便于报错时给出原因
        stderr_lines = []

        def _drain_stderr():
            try:
                for line in proc.stderr:
                    stderr_lines.append(line.decode("utf-8", "ignore").strip())
            except Exception:
                pass

        threading.Thread(target=_drain_stderr, daemon=True).start()

        SOI, EOI = b"\xff\xd8", b"\xff\xd9"
        buf = b""
        got_frame = False
        try:
            while not self._stop_flag.is_set():
                chunk = proc.stdout.read(4096)
                if not chunk:
                    break
                buf += chunk
                # 异常流保护：若一直收不到 EOI，buf 会无限增长吃光内存
                if len(buf) > 8 * 1024 * 1024:
                    buf = buf[-2:]
                    continue
                # 切分完整 JPEG 帧
                while True:
                    start = buf.find(SOI)
                    if start < 0:
                        buf = buf[-2:] if len(buf) > 2 else buf
                        break
                    end = buf.find(EOI, start + 2)
                    if end < 0:
                        break
                    frame = buf[start:end + 2]
                    buf = buf[end + 2:]
                    if self.on_frame and len(frame) > 100:
                        got_frame = True
                        try:
                            self.on_frame(frame)
                        except Exception:
                            pass
        except Exception as e:
            if not self._stop_flag.is_set():
                self._emit_error(f"预览流出错：{e}")
        finally:
            self._kill(proc)
            if not got_frame and stderr_lines and not self._stop_flag.is_set():
                # 一帧都没拿到：把 ffmpeg 的错误抛出来（流地址失效/未开播等）
                self._emit_error("; ".join(stderr_lines[-3:])[:200])
            if self.on_stopped and not self._stop_flag.is_set():
                try:
                    self.on_stopped()
                except Exception:
                    pass

    # ---- 内部：音频 ----

    def _run_audio(self, url: str) -> None:
        """拉音频 PCM 流；默认静音（读管道丢弃），取消静音后写声卡"""
        try:
            import sounddevice as sd
        except Exception:
            self._audio_fail("未安装 sounddevice，预览无声音（pip install sounddevice 可开启）")
            return

        cmd = [
            self.ffmpeg, "-hide_banner", "-loglevel", "error",
            *reconnect_options(url),
            "-i", url,
            "-vn",
            "-f", "s16le", "-acodec", "pcm_s16le",
            "-ar", str(self.SAMPLE_RATE), "-ac", str(self.CHANNELS),
            "-",
        ]
        try:
            proc = subprocess.Popen(
                cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except Exception as e:
            self._audio_fail(f"音频进程启动失败：{e}")
            return
        self._audio_proc = proc

        try:
            while not self._stop_flag.is_set():
                chunk = proc.stdout.read(self.PCM_CHUNK)
                if not chunk:
                    break
                with self._audio_lock:
                    muted, volume = self._muted, self._volume
                if muted:
                    continue  # 静音：丢弃数据但保持读取，防止管道占满
                try:
                    data = audioop.mul(chunk, 2, volume) if volume != 1.0 else chunk
                    stream = self._ensure_stream(sd)
                    if stream is not None:
                        stream.write(data)
                except Exception as e:
                    # 声卡写入失败（设备拔出等）：关流降级，下次重试
                    self._close_stream()
                    self._audio_fail(f"声卡输出失败：{e}")
                    with self._audio_lock:
                        self._muted = True  # 回到静音，避免持续报错刷屏
                    return
        except Exception:
            pass
        finally:
            self._kill(proc)
            self._close_stream()

    def _ensure_stream(self, sd):
        """惰性打开声卡流（首次取消静音时）；失败返回 None"""
        if self._stream is not None:
            return self._stream
        try:
            self._stream = sd.RawOutputStream(
                samplerate=self.SAMPLE_RATE, channels=self.CHANNELS,
                dtype=self.DTYPE, blocksize=2048,
            )
            self._stream.start()
            return self._stream
        except Exception as e:
            self._audio_fail(f"无声卡或声卡打开失败：{e}（预览继续，仅无声音）")
            self._stream = None
            return None

    def _close_stream(self) -> None:
        stream, self._stream = self._stream, None
        if stream is not None:
            try:
                stream.stop()
                stream.close()
            except Exception:
                pass

    def _audio_fail(self, msg: str) -> None:
        """音频不可用提示（只报一次，不刷屏）"""
        if self._audio_failed:
            return
        self._audio_failed = True
        self._emit_error(f"[音频] {msg}")

    def _emit_error(self, msg: str) -> None:
        if self.on_error:
            try:
                self.on_error(msg)
            except Exception:
                pass
