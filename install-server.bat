@echo off
setlocal DisableDelayedExpansion
chcp 65001 >nul 2>&1

set "QMT_RPYC_ROOT=%LOCALAPPDATA%\qmt-rpyc"
set "QMT_RPYC_VENV=%QMT_RPYC_ROOT%\manager"
set "QMT_SERVER=%QMT_RPYC_ROOT%\bin\qmt-rpyc-server.cmd"
set "MIGRATE="
set "DOWNLOADED="
set "REPAIR_MANAGER="
if /i "%~1"=="--repair-manager" set "REPAIR_MANAGER=1"
if /i "%~1"=="--migrate" set "MIGRATE=--migrate"
set "PYTHON_CMD="
REM Keep the online installer pin aligned with the release version.
set "QMT_RPYC_VERSION=0.10.10"
set "QMT_RPYC_INDEX=https://pypi.org/simple"
if not "%QMT_RPYC_VERSION:rc=%"=="%QMT_RPYC_VERSION%" set "QMT_RPYC_INDEX=https://test.pypi.org/simple"
set "QMT_RPYC_DOWNLOAD=%TEMP%\qmt-rpyc-bootstrap-%RANDOM%-%RANDOM%"

if defined REPAIR_MANAGER (
    if not exist "%QMT_RPYC_ROOT%\installation.json" (
        echo [ERROR] No managed installation to repair.
        exit /b 1
    )
    goto bundle
)
if exist "%QMT_RPYC_ROOT%\installation.json" (
    echo Already installed. For upgrades run:
    echo "%QMT_SERVER%" update
    exit /b 1
)
if exist "%QMT_RPYC_ROOT%\venv\Scripts\qmt-rpyc-server.exe" (
    if not defined MIGRATE (
        echo Existing installation. To migrate and update it, run:
        echo "%~f0" --migrate
        exit /b 1
    )
) else if defined MIGRATE if "%~2"=="" (
    echo [ERROR] No managed venv. Pass the existing qmt-rpyc-server.exe or python.exe after --migrate.
    exit /b 1
)

:bundle
REM Prefer the bundled acceptance/release wheel; otherwise download the pinned release.
set "BUNDLED_WHEEL="
set "MULTIPLE_WHEELS="
for %%F in ("%~dp0qmt_rpyc-*-py3-none-any.whl") do (
    if exist "%%~fF" (
        if defined BUNDLED_WHEEL set "MULTIPLE_WHEELS=1"
        set "BUNDLED_WHEEL=%%~fF"
    )
)
REM Exit outside FOR so cmd.exe propagates the error to the caller.
if defined MULTIPLE_WHEELS (
    echo [ERROR] Multiple qmt-rpyc wheels found. Extract a clean bundle.
    exit /b 1
)
if defined BUNDLED_WHEEL if not exist "%~dp0qmt_rpyc-%QMT_RPYC_VERSION%-py3-none-any.whl" (
    echo [ERROR] Bundled wheel does not match qmt-rpyc %QMT_RPYC_VERSION%. Extract a clean bundle.
    exit /b 1
)
if defined BUNDLED_WHEEL (
    set "INSTALL_SOURCE=%BUNDLED_WHEEL%"
) else (
    set "INSTALL_SOURCE=%QMT_RPYC_INDEX% qmt-rpyc==%QMT_RPYC_VERSION%"
)
echo Installing from "%INSTALL_SOURCE%"
REM Use the selected release channel even when the user's pip config adds mirrors.
for /f "tokens=1 delims==" %%P in ('set PIP_ 2^>nul') do set "%%P="
set "PIP_CONFIG_FILE=nul"
set "PYTHONPATH="
set "PYTHONHOME="

py -3 -c "import sys; sys.exit(0 if sys.version_info >= (3, 9) and sys.maxsize > 2**32 else 1)" >nul 2>&1
if not errorlevel 1 set "PYTHON_CMD=py -3"
if not defined PYTHON_CMD (
    python -c "import sys; sys.exit(0 if sys.version_info >= (3, 9) and sys.maxsize > 2**32 else 1)" >nul 2>&1
    if not errorlevel 1 set "PYTHON_CMD=python"
)
if not defined PYTHON_CMD (
    echo [ERROR] 64-bit Python 3.9 or newer is required.
    echo Download: https://www.python.org/downloads/windows/
    exit /b 1
)

if not exist "%QMT_RPYC_VENV%\Scripts\python.exe" (
    echo Creating the independent manager at "%QMT_RPYC_VENV%"
    %PYTHON_CMD% -m venv "%QMT_RPYC_VENV%"
    if errorlevel 1 exit /b 1
)

"%QMT_RPYC_VENV%\Scripts\python.exe" -c "import sys; sys.exit(0 if sys.version_info >= (3, 9) and sys.maxsize > 2**32 else 1)"
if errorlevel 1 (
    echo [ERROR] The managed environment requires 64-bit Python 3.9 or newer.
    echo Environment: "%QMT_RPYC_VENV%"
    exit /b 1
)

set "MANAGER_PYTHON=%QMT_RPYC_VENV%\Scripts\python.exe"
if not defined BUNDLED_WHEEL (
    mkdir "%QMT_RPYC_DOWNLOAD%"
    if errorlevel 1 exit /b 1
    set "DOWNLOADED=1"
    "%MANAGER_PYTHON%" -I -m pip --timeout 120 download --no-deps --only-binary=:all: --index-url "%QMT_RPYC_INDEX%" --dest "%QMT_RPYC_DOWNLOAD%" "qmt-rpyc==%QMT_RPYC_VERSION%"
    if errorlevel 1 exit /b 1
    set "BUNDLED_WHEEL=%QMT_RPYC_DOWNLOAD%\qmt_rpyc-%QMT_RPYC_VERSION%-py3-none-any.whl"
)
REM Check the manager entry before replacing an existing manager during repair.
"%MANAGER_PYTHON%" -I -c "import sys, zipfile; sys.exit(0 if 'qmt_rpyc/cli/deployment.py' in zipfile.ZipFile(sys.argv[1]).namelist() else 1)" "%BUNDLED_WHEEL%"
if errorlevel 1 (
    echo [ERROR] This wheel has no managed installer. Extract the complete updated Windows ZIP.
    exit /b 1
)
"%MANAGER_PYTHON%" -I -m pip --timeout 120 install --force-reinstall --only-binary=:all: --index-url https://pypi.org/simple "%BUNDLED_WHEEL%[server]"
if errorlevel 1 exit /b 1
"%MANAGER_PYTHON%" -I -m pip check
if errorlevel 1 exit /b 1
"%MANAGER_PYTHON%" -I "%~dp0verify-install.py" --expected-version "%QMT_RPYC_VERSION%"
if errorlevel 1 exit /b 1

if defined REPAIR_MANAGER (
    "%MANAGER_PYTHON%" -I -m qmt_rpyc.cli.deployment --repair-manager
    if errorlevel 1 exit /b 1
    if defined DOWNLOADED rmdir /s /q "%QMT_RPYC_DOWNLOAD%"
    exit /b 0
)

REM The new manager owns migration. Never invoke the existing update worker.
if defined MIGRATE (
    "%MANAGER_PYTHON%" -I -m qmt_rpyc.cli.deployment --wheel "%BUNDLED_WHEEL%" --version "%QMT_RPYC_VERSION%" --migrate "%~2"
) else (
    "%MANAGER_PYTHON%" -I -m qmt_rpyc.cli.deployment --wheel "%BUNDLED_WHEEL%" --version "%QMT_RPYC_VERSION%"
)
if errorlevel 1 exit /b 1
if defined DOWNLOADED rmdir /s /q "%QMT_RPYC_DOWNLOAD%"
if defined MIGRATE goto complete
if exist "%QMT_RPYC_ROOT%\config.env" goto complete
call "%QMT_SERVER%" init %*
if errorlevel 1 (
    echo [ERROR] Installed. To finish configuration run "%QMT_SERVER%" init
    exit /b 1
)
:complete
echo.
echo Installation complete. Use this launcher for all future commands:
echo PowerShell: Set-Alias qmt-rpyc-server "%QMT_SERVER%"
echo "%QMT_SERVER%" --version
echo "%QMT_SERVER%" check
echo "%QMT_SERVER%" start
echo "%QMT_SERVER%" update
echo BigQMT: separately install the matching GBK strategy inside QMT.
exit /b 0
