@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0src"

echo ============================================
echo  PureTrace v4.0.0 - Single-File EXE Build
echo ============================================

where python >nul 2>nul
if errorlevel 1 (
  echo [ERROR] Python not found in PATH.
  exit /b 1
)

if exist "%~dp0_build_onefile" rd /s /q "%~dp0_build_onefile" 2>nul
if not exist "%~dp0release" mkdir "%~dp0release"

python -m PyInstaller --noconfirm --clean --distpath "%~dp0_build_onefile\dist" --workpath "%~dp0_build_onefile\work" "%~dp0src\PureTrace_onefile.spec"
if errorlevel 1 (
  echo [ERROR] PyInstaller build failed.
  exit /b 1
)

copy /Y "%~dp0_build_onefile\dist\PureTrace.exe" "%~dp0release\PureTrace_v4.0.0.exe" >nul
rd /s /q "%~dp0_build_onefile" 2>nul

echo Done! Output: %~dp0release\PureTrace_v4.0.0.exe
