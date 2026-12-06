"""
ffmpeg_utils.py — 定位 ffmpeg / ffprobe 可执行文件
"""

import os
import shutil
import sys

_COMMON_PATHS_WINDOWS = [
    r"C:\ffmpeg\bin",
    r"C:\Program Files\ffmpeg\bin",
    r"C:\ProgramData\chocolatey\bin",
    os.path.expanduser(r"~\ffmpeg\bin"),
    os.path.expanduser(r"~\scoop\shims"),
    os.path.expanduser(r"~\AppData\Local\Microsoft\WindowsApps"),
]


def find_executable(name: str) -> str:
    """按优先级查找可执行文件：
    1. PyInstaller 冻结运行时内置（sys._MEIPASS，add-binary 解压目录）
    2. PATH
    3. 常见安装路径
    4. 项目自带 bin/ 目录
    """
    # 冻结环境：exe 内嵌的 ffmpeg（打包时 --add-binary 注入）
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        p = os.path.join(meipass, name + ".exe")
        if os.path.isfile(p):
            return p
    found = shutil.which(name)
    if found:
        return found
    candidates = _COMMON_PATHS_WINDOWS + [os.path.join(os.path.dirname(os.path.abspath(__file__)), "bin")]
    for d in candidates:
        p = os.path.join(d, name + ".exe")
        if os.path.isfile(p):
            return p
    return ""


def check_ffmpeg() -> tuple:
    """返回 (ffmpeg路径, ffprobe路径)；任一缺失返回空串"""
    return find_executable("ffmpeg"), find_executable("ffprobe")


if __name__ == "__main__":
    ff, fp = check_ffmpeg()
    print("ffmpeg :", ff or "未找到")
    print("ffprobe:", fp or "未找到")
