"""
recorder.py — 单房间 ffmpeg 录制器

每个房间独立持有一个 ffmpeg 子进程；进程异常退出后若外部未要求停止，
自动换新文件重试（断线续录）。多房间并行即多个本类实例。

容器策略（解决"长时间录制后文件打不开"）：
- MP4 的索引 moov 写在文件末尾，必须 ffmpeg 干净退出才能落盘；一旦被强杀
  （主播下播 / 网络波动导致 ffmpeg 卡在重连循环）moov 丢失 → 文件打不开。
- 因此 MP4 目标改为「先录 MPEG-TS（无集中索引，天然抗截断，强杀也能播），
  停止时再无损封装为 MP4（本地文件封装写 moov 安全，且可 +faststart）」。
- FLV / TS / MKV 本身流式或分段，抗截断，直接录制原格式。

中间文件标记：
- MP4 的 TS 中间文件会同时写一个同名的 .pending 空标记，封装成功后删除。
- 崩溃恢复只处理带标记的 TS，绝不碰用户自己保存的 .ts 视频或其他无关文件。
"""

import datetime
import os
import re
import subprocess
import threading
import time

# TS 中间文件的标记后缀（崩溃恢复只认带此标记的文件）
MARKER_SUFFIX = ".pending"


def sanitize_name(name: str, maxlen: int = 40) -> str:
    """清理主播名/文件名中的非法字符"""
    name = re.sub(r'[\\/:*?"<>|\r\n\t]', "_", name or "").strip().strip(".")
    return (name or "未知主播")[:maxlen]


def reconnect_options(url: str) -> list:
    """http(s) 流才需要断线重连选项；本地文件输入加上会报错。

    -reconnect_max_retries 让"真正下播"的永久 EOF 在有限次重试后放弃并干净退出
    （否则 reconnect_streamed 会无限重连，永远不写文件尾、不收尾）。
    delay 压到 2s：下播后少空转，结束时刻更贴近真实下播时间。
    """
    if url.startswith(("http://", "https://")):
        return ["-reconnect", "1", "-reconnect_streamed", "1",
                "-reconnect_delay_max", "2", "-reconnect_on_network_error", "1",
                "-reconnect_max_retries", "3"]
    return []


def input_options(url: str) -> list:
    """输入侧选项（必须放在 -i 之前）：让录制起点/时间轴对齐真实录制时刻。

    - +genpts：直播流常缺 PTS 或重连后时间戳跳变，补生成时间戳避免时间线断裂。
    - analyzeduration/probesize 降到 2s：默认 5s 探测会让"开始录制"到出画面
      之间白白多等几秒（表现为开头延迟）。
    - HLS 专用 live_start_index -1：ffmpeg 默认从倒数第 3 个分片开始，会把几秒
      ~十几秒之前的内容录进来（表现为开头"提前"）；改为从最新分片起录。
      该选项只对 m3u8 有效，给 FLV 输入会直接报 Option not found，故按 URL 判断。
    """
    opts = ["-fflags", "+genpts",
            "-analyzeduration", "2000000",
            "-probesize", "2000000"]
    if ".m3u8" in url.lower():
        opts += ["-live_start_index", "-1"]
    return opts


def normalize_mux_options() -> list:
    """输出侧：把时间轴拉回从 0 开始、统一时间基，消除时长虚高/起点偏移。"""
    return ["-map", "0", "-avoid_negative_ts", "make_zero"]


def remux_cmd(ffmpeg: str, src: str, dst: str) -> list:
    """TS → MP4 无损封装（重建时间轴）。供正常收尾与崩溃恢复共用。"""
    return [ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
            "-i", src, "-c", "copy",
            *normalize_mux_options(),
            "-video_track_timescale", "90000",   # 统一时间基，消除封装取整误差
            "-movflags", "+faststart", dst]


def remux_cmd_plain(ffmpeg: str, src: str, dst: str) -> list:
    """保守回退封装：某些 TS 探测信息不足时，用最朴素参数保证能出可播放的 MP4。"""
    return [ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
            "-i", src, "-c", "copy", "-movflags", "+faststart", dst]


def do_remux(ffmpeg: str, ts_path: str, mp4_path: str, on_log=None) -> bool:
    """执行封装；归一化参数失败时自动回退到朴素参数，保证一定能出 MP4。
    失败时清理半截产物，避免留下一个打不开的 .mp4 让用户误以为录制成功。"""
    last_err = ""
    for cmd in (remux_cmd(ffmpeg, ts_path, mp4_path),
                remux_cmd_plain(ffmpeg, ts_path, mp4_path)):
        try:
            r = subprocess.run(
                cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                timeout=900,
            )
            if r.returncode == 0 and os.path.isfile(mp4_path) and os.path.getsize(mp4_path) > 0:
                return True
            last_err = r.stderr.decode("utf-8", "ignore") if r.stderr else ""
        except Exception as e:
            last_err = str(e)
        # 本次失败产生的半截 mp4 必须删掉（下次会用 -y 覆盖，但两次都失败会留垃圾）
        try:
            if os.path.isfile(mp4_path):
                os.remove(mp4_path)
        except OSError:
            pass
    if on_log:
        on_log("MP4 封装失败，已保留可直接播放的 TS 文件：" + last_err[-200:])
    return False


def _safe_remove(path: str) -> None:
    try:
        if path and os.path.isfile(path):
            os.remove(path)
    except OSError:
        pass


class RoomRecorder:
    """单个直播间的录制器"""

    def __init__(self, nickname: str, url: str, out_dir: str, fmt: str,
                 ffmpeg_path: str, on_log=None, on_state=None, retry_delay: int = 10):
        self.nickname = sanitize_name(nickname)
        self.url = url
        self.out_dir = out_dir
        self.fmt = fmt if fmt in ("flv", "mp4", "ts", "mkv") else "flv"
        self.ffmpeg = ffmpeg_path
        self.on_log = on_log          # callback(str)
        self.on_state = on_state      # callback(str) recording/stopped/reconnecting
        self.retry_delay = max(3, int(retry_delay))

        self._proc = None
        self._thread = None
        self._stop_flag = threading.Event()
        self._seq = 0
        self._quick_fails = 0
        self._start_ts = ""
        self._lock = threading.Lock()
        self._quit_sent = False       # 当前进程是否已发过 'q'

    # ---- 公共接口 ----

    @property
    def running(self) -> bool:
        return (self._thread is not None and self._thread.is_alive()
                and not self._stop_flag.is_set())

    @property
    def active(self) -> bool:
        """线程仍活着（含正在收尾/封装），用于退出前等待。"""
        return self._thread is not None and self._thread.is_alive()

    def start(self) -> None:
        if self.running:
            return
        self._stop_flag.clear()
        self._seq = 0
        self._quick_fails = 0
        with self._lock:
            self._quit_sent = False
        self._thread = threading.Thread(target=self._run, daemon=True,
                                        name=f"rec-{self.nickname}")
        self._thread.start()

    def stop(self) -> None:
        """非阻塞停止：只发退出指令，等待/强杀交给后台线程。
        这样点「停止录制 / 全部停止 / 关闭窗口」时界面不会卡住十几秒。"""
        self._stop_flag.set()
        self._request_quit()
        threading.Thread(target=self._watchdog, args=(12,), daemon=True,
                         name=f"rec-watchdog-{self.nickname}").start()

    def terminate(self) -> None:
        """程序退出前的最后兜底：立刻杀掉 ffmpeg，防止留下孤儿进程一直录制。"""
        self._stop_flag.set()
        with self._lock:
            proc = self._proc
        if proc is not None and proc.poll() is None:
            try:
                proc.kill()
            except Exception:
                pass

    # ---- 内部 ----

    def _request_quit(self) -> None:
        """向 ffmpeg stdin 发一次 'q'，让它写完当前帧并正常收尾。"""
        with self._lock:
            proc = self._proc
            if self._quit_sent:
                return
            self._quit_sent = True
        if proc is None or proc.poll() is not None:
            return
        try:
            if proc.stdin:
                proc.stdin.write(b"q")
                proc.stdin.flush()
        except Exception:
            pass

    def _watchdog(self, timeout: int) -> None:
        """兜底：q 在重连循环里没被响应时，超时强杀（TS 中间文件仍可播放）。"""
        deadline = time.time() + timeout
        while time.time() < deadline:
            with self._lock:
                proc = self._proc
            if proc is None or proc.poll() is not None:
                return
            if not self._stop_flag.is_set():
                return
            time.sleep(0.3)
        with self._lock:
            proc = self._proc
        if proc is not None and proc.poll() is None:
            try:
                proc.kill()
            except Exception:
                pass

    def _record_ext(self) -> str:
        """实际落盘格式：MP4 目标先录 TS，其余直接录目标格式"""
        return "ts" if self.fmt == "mp4" else self.fmt

    def _out_path(self) -> str:
        """每段用「该段实际开始时刻」命名；若目标已存在（重启后序号归零），
        自动递增序号，绝不覆盖已有录像。"""
        ext = self._record_ext()
        stamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
        while True:
            self._seq += 1
            fname = f"{self.nickname}_{stamp}_{self._seq:03d}.{ext}"
            path = os.path.join(self.out_dir, fname)
            if not os.path.exists(path) and not os.path.exists(path + MARKER_SUFFIX):
                return path

    def _drain_stderr(self, proc) -> None:
        """独立线程持续抽 stderr，避免管道写满把 ffmpeg 卡死。"""
        try:
            for line in proc.stderr:
                text = line.decode("utf-8", "ignore").strip()
                if text:
                    self._log(f"[ffmpeg] {text}")
        except Exception:
            pass

    def _remux_to_mp4(self, ts_path: str, marker: str = "") -> None:
        """把录制好的 TS 无损封装为 MP4；失败则保留 TS + 标记供下次启动恢复。"""
        if not os.path.isfile(ts_path):
            _safe_remove(marker)
            return
        if os.path.getsize(ts_path) < 1024:
            # 空/极短片段没有可封装内容，直接清掉，避免残留垃圾
            _safe_remove(ts_path)
            _safe_remove(marker)
            return
        mp4_path = os.path.splitext(ts_path)[0] + ".mp4"
        if do_remux(self.ffmpeg, ts_path, mp4_path, on_log=self._log):
            _safe_remove(ts_path)
            _safe_remove(marker)
            self._log(f"已生成 → {os.path.basename(mp4_path)}")

    def _run(self) -> None:
        try:
            os.makedirs(self.out_dir, exist_ok=True)
        except Exception as e:
            self._log(f"录制输出目录创建失败：{e}（请检查保存目录设置）")
            self._notify_state("stopped")
            return

        while not self._stop_flag.is_set():
            out = self._out_path()
            is_mp4_target = (self.fmt == "mp4")
            marker = out + MARKER_SUFFIX if is_mp4_target else ""
            cmd = [
                self.ffmpeg, "-y", "-hide_banner", "-loglevel", "warning",
                *input_options(self.url),        # 快起播 / 补 PTS / HLS 从最新分片
                *reconnect_options(self.url),
                "-i", self.url,
                "-c", "copy",
                "-avoid_negative_ts", "make_zero",   # 时间轴起点归一到 0
            ]
            if is_mp4_target:
                cmd += ["-f", "mpegts"]          # 显式指定容器，与文件名解耦
                self._log(f"开始录制 → {os.path.basename(out)}（TS 中间文件，停止后封装 MP4）")
                try:
                    with open(marker, "w", encoding="utf-8"):
                        pass
                except OSError:
                    pass
            else:
                self._log(f"开始录制 → {os.path.basename(out)}")
            cmd.append(out)
            t0 = time.time()
            try:
                proc = subprocess.Popen(
                    cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
            except Exception as e:
                self._log(f"ffmpeg 启动失败：{e}")
                _safe_remove(marker)
                self._notify_state("stopped")
                return
            with self._lock:
                self._proc = proc
                self._quit_sent = False
            self._notify_state("recording")
            threading.Thread(target=self._drain_stderr, args=(proc,), daemon=True,
                             name=f"rec-log-{self.nickname}").start()

            # stop() 可能在 Popen 完成之前就到达：立即补发退出指令，
            # 避免线程卡在 stderr 读取/进程等待上、ffmpeg 变成孤儿进程一直录。
            if self._stop_flag.is_set():
                self._request_quit()

            # 轮询等待（可被 stop 及时打断），不再阻塞在读 stderr 上
            while proc.poll() is None:
                if self._stop_flag.is_set():
                    self._request_quit()
                time.sleep(0.2)
            proc.wait()
            with self._lock:
                self._proc = None

            # MP4 目标：把 TS 中间文件封装成 MP4
            if is_mp4_target:
                self._remux_to_mp4(out, marker)

            if self._stop_flag.is_set():
                break

            # 进程退出：短命进程视为异常，累计快速失败上限后停止
            if time.time() - t0 < 5:
                self._quick_fails += 1
                if self._quick_fails >= 8:
                    self._log("ffmpeg 连续异常退出，停止录制（可能是流地址失效）")
                    break
            else:
                self._quick_fails = 0

            self._log("录制中断，等待重试…")
            self._notify_state("reconnecting")
            if self._stop_flag.wait(self.retry_delay):
                break

        self._notify_state("stopped")
        self._log("录制已停止")

    def _log(self, msg: str) -> None:
        if self.on_log:
            try:
                self.on_log(msg)
            except Exception:
                pass

    def _notify_state(self, state: str) -> None:
        if self.on_state:
            try:
                self.on_state(state)
            except Exception:
                pass


def recover_orphan_ts(out_dir: str, ffmpeg_path: str, on_log=None, min_age_sec: int = 30) -> int:
    """启动时恢复上次崩溃/强关留下的 MP4 中间文件。

    安全第一：只处理带 .pending 标记的 TS 中间文件。用户主动选择 ts 格式录制的
    成品、以及目录里任何其他 .ts 视频，一律不碰、不转换、不删除。
    返回成功封装的文件数。
    """
    if not ffmpeg_path or not os.path.isdir(out_dir):
        return 0
    now = time.time()
    count = 0
    for f in os.listdir(out_dir):
        if not f.endswith(MARKER_SUFFIX):
            continue
        ts_name = f[:-len(MARKER_SUFFIX)]
        if not ts_name.lower().endswith(".ts"):
            continue
        marker_path = os.path.join(out_dir, f)
        full = os.path.join(out_dir, ts_name)
        try:
            if not os.path.isfile(full):
                _safe_remove(marker_path)   # 孤立标记，清掉
                continue
            if now - os.path.getmtime(full) < min_age_sec:
                continue                    # 可能正在写入，跳过
            if os.path.getsize(full) < 1024:
                _safe_remove(full)
                _safe_remove(marker_path)
                continue
        except OSError:
            continue
        mp4 = os.path.splitext(full)[0] + ".mp4"
        if do_remux(ffmpeg_path, full, mp4, on_log=on_log):
            _safe_remove(full)
            _safe_remove(marker_path)
            count += 1
            if on_log:
                on_log(f"已恢复上次未封装的录像 → {os.path.basename(mp4)}")
        else:
            if on_log:
                on_log(f"残留 TS 封装失败，已保留：{ts_name}")
    return count
