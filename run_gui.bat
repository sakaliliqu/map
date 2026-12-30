@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"

set "PY_CMD="
py -3 -c "import sys" >nul 2>&1 && set "PY_CMD=py -3"
if not defined PY_CMD (
    py -c "import sys" >nul 2>&1 && set "PY_CMD=py"
)
if not defined PY_CMD (
    python -c "import sys" >nul 2>&1 && set "PY_CMD=python"
)

if not defined PY_CMD (
    echo [ERROR] 未检测到可用的 Python 环境，请先安装 Python 3.8+ 并勾选 Add python.exe to PATH。
    pause
    exit /b 1
)

echo [INFO] 使用 Python: %PY_CMD%

%PY_CMD% -c "import UnityPy, PIL; import importlib.util as u; assert u.find_spec('cryptography') or u.find_spec('Crypto')" >nul 2>&1
if errorlevel 1 (
    echo [INFO] 检测到缺少依赖包，正在自动安装 requirements.txt ...
    %PY_CMD% -m pip install -r requirements.txt
    if errorlevel 1 (
        echo [INFO] 默认源安装失败，尝试切换国内清华镜像源...
        %PY_CMD% -m pip install -r requirements.txt -i https://pypi.tuna.tsinghua.edu.cn/simple
    )
    if errorlevel 1 (
        echo [ERROR] 依赖安装失败，请检查网络连接后重试。
        pause
        exit /b 1
    )
)

echo [INFO] 正在启动地图全量提取工具界面...
%PY_CMD% -u map_extractor_gui.py
set "RC=%ERRORLEVEL%"
if not "%RC%"=="0" (
    echo.
    echo [ERROR] 程序异常退出，错误码: %RC%
    pause
    exit /b %RC%
)
endlocal
