@echo off
cd /d %~dp0

set PYTHON="C:\Program Files\python\python.exe"
set PYTHONW="C:\Program Files\python\pythonw.exe"

if not exist %PYTHONW% (
    echo ============================================
    echo  [错误] 未找到 Python，路径：%PYTHONW%
    echo.
    echo  请安装 Python 3.8 或更高版本（官网 python.org）：
    echo  https://www.python.org/downloads/
    echo  安装时请勾选 "Add Python to PATH"
    echo ============================================
    pause
    exit /b 1
)

echo 正在启动抖音直播录屏大师...

rem 先用 python.exe 校验依赖是否齐全（缺依赖时给出提示，避免 pythonw 静默失败）
%PYTHON% -c "import main" >nul 2>&1
if errorlevel 1 (
    echo.
    echo ============================================
    echo  [提示] 程序加载失败，可能是缺少 Python 依赖：
    echo   请执行：%PYTHON% -m pip install -r requirements.txt
    echo.
    echo  或未安装 ffmpeg（需将 ffmpeg 加入 PATH）
    echo ============================================
    pause
    exit /b 1
)

rem 用 pythonw 启动：不显示命令行窗口
start "" %PYTHONW% main.py
exit
