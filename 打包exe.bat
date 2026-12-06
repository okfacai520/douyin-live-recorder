@echo off
chcp 65001 >nul
cd /d %~dp0

rem 打包环境：系统 Python 3.12（必须自带 tkinter；WorkBuddy 内置 3.13 缺 tkinter，不能用）
set PYTHON="C:\Users\Administrator\AppData\Local\Programs\Python\Python312\python.exe"
rem 依赖需已安装：py -m pip install requests playwright==1.65.2 pyinstaller pillow
rem ffmpeg 使用 WorkBuddy 内置目录下随环境提供的可执行文件（ffprobe 源码未使用，不打包）
set FFMPEG=C:\Users\Administrator\AppData\Local\Programs\WorkBuddy\resources\vendor\python\ffmpeg.exe
set PW_BROWSERS=%LOCALAPPDATA%\ms-playwright

if not exist %PYTHON% (
    echo [错误] 未找到打包用 Python：%PYTHON%
    pause
    exit /b 1
)
if not exist %FFMPEG% (
    echo [错误] 未找到 ffmpeg：%FFMPEG%
    pause
    exit /b 1
)

rem 检查 tkinter（缺失会导致 exe 启动报 No module named 'tkinter'）
%PYTHON% -c "import tkinter" >nul 2>nul
if errorlevel 1 (
    echo [错误] 当前 Python 缺少 tkinter，请换用官方 Python 完整安装版
    pause
    exit /b 1
)

echo 清理旧的构建产物...
if exist build rmdir /s /q build
if exist dist rmdir /s /q dist

echo 开始打包 onedir 模式（约 1-2 分钟）...
%PYTHON% -m PyInstaller -D -w ^
    -i portal.ico ^
    --name master ^
    --add-binary "%FFMPEG%;." ^
    --hidden-import playwright.sync_api ^
    --collect-all playwright ^
    --noconfirm ^
    main.py

if errorlevel 1 (
    echo.
    echo [错误] 打包失败，请查看上方日志
    pause
    exit /b 1
)

rem 重命名为中文产品名（用 Python 宽字符 API，规避 bat 的中文编码问题）
%PYTHON% rename_script.py dist\master
if errorlevel 1 (
    echo [错误] 重命名失败
    pause
    exit /b 1
)

rem 复制图标到 exe 同级目录（冻结态窗口图标从这里读取）
copy /Y portal.ico dist\master\portal.ico >nul

rem 复制 Playwright 内核（Chromium 1255），保证复制到别的电脑也能扫码登录
if exist "%PW_BROWSERS%\chromium-1255" (
    xcopy "%PW_BROWSERS%\chromium-1255" "dist\master\ms-playwright\chromium-1255\" /E /I /Y /Q >nul
    echo 已复制 chromium-1255
) else (
    echo [警告] 未找到 chromium-1255，扫码登录将回退系统 Edge
)
rem 登录固定 headless=False，只需 chromium-1255，不复制 headless shell

rem 附带说明文档
copy /Y 使用说明.md dist\master\ >nul
copy /Y 图文使用说明.html dist\master\ >nul
copy /Y 知乎热文_抖音直播录屏大师.md dist\master\ >nul
copy /Y 知乎封面.png dist\master\ >nul
xcopy docs_assets dist\master\docs_assets\ /E /I /Y /Q >nul

echo.
echo ============================================
echo  打包完成！
echo.
echo  分发方式：把 dist\master 整个文件夹复制到另一台电脑即可运行，
echo  双击「抖音直播录屏大师.exe」直接用，无需安装 Python / ffmpeg / 任何依赖。
echo ============================================
pause