# -*- coding: utf-8 -*-
"""打包后处理：把英文名 exe 重命名为中文品牌名。
用 Python 宽字符 API（os.rename），确保 NTFS 上的 Unicode 文件名正确，
绕开 bat/命令行参数的中文编码问题。"""
import os
import sys

base = sys.argv[1] if len(sys.argv) > 1 else os.path.join("dist", "master")
src = os.path.join(base, "master.exe")
dst = os.path.join(base, "抖音直播录屏大师.exe")

if not os.path.exists(src):
    print("[错误] 未找到:", src)
    sys.exit(1)
if os.path.exists(dst):
    os.remove(dst)
os.rename(src, dst)
print("[OK] 已重命名 ->", dst)
