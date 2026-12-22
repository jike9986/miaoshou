@echo off
rem 2026-12-16: cmd 默认代码页是 936(GBK)，这个文件是 UTF-8 带中文路径 ——
rem 不先切 65001 的话路径会被按 GBK 解码，copy 报「系统找不到指定的路径」，
rem xcopy 还会把文件拷到 D:\resources 这种乱码目录里（实测）。
chcp 65001 >nul
taskkill /F /IM AohuangShangpin.exe /T 2>nul
taskkill /F /IM aohuang-server.exe /T 2>nul
timeout /t 3 /nobreak >nul

set SRC=%~dp0..\release\win-unpacked
set DST=D:\软件\奥皇上品

copy /Y "%SRC%\AohuangShangpin.exe" "%DST%\AohuangShangpin.exe"
if errorlevel 1 (echo [1/3] FAILED: AohuangShangpin.exe & exit /b 1)
echo [1/3] AohuangShangpin.exe updated

copy /Y "%SRC%\resources\app.asar" "%DST%\resources\app.asar"
if errorlevel 1 (echo [2/3] FAILED: app.asar & exit /b 1)
echo [2/3] app.asar updated

rmdir /S /Q "%DST%\resources\web"
xcopy /E /I /Y "%SRC%\resources\web" "%DST%\resources\web"
if errorlevel 1 (echo [3/3] FAILED: resources\web & exit /b 1)
echo [3/3] resources\web updated

echo Done. Restart AohuangShangpin.exe manually.
