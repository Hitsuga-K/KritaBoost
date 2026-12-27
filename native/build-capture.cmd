@echo off
setlocal
cd /d "%~dp0"
set "VSWHERE=%ProgramFiles(x86)%\Microsoft Visual Studio\Installer\vswhere.exe"
for /f "usebackq tokens=*" %%I in (`"%VSWHERE%" -latest -products * -requires Microsoft.VisualStudio.Component.VC.Tools.x86.x64 -property installationPath`) do set "VSROOT=%%I"
if not defined VSROOT exit /b 1
call "%VSROOT%\VC\Auxiliary\Build\vcvars64.bat"
if errorlevel 1 exit /b 1
cl /nologo /std:c++20 /EHsc /O2 /MT /utf-8 /DWIN32_LEAN_AND_MEAN /DNOMINMAX window_capture.cpp /Fo:"%TEMP%\KBWindowCapture.obj" /Fe:"..\src\kritaboost\KBWindowCapture.exe" /link windowsapp.lib d3d11.lib dxgi.lib windowscodecs.lib ole32.lib user32.lib
exit /b %errorlevel%