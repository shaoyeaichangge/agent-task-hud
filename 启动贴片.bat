@echo off
setlocal
set "APP=%~dp0task_hud.pyw"
set "PY="

rem ============================================================
rem  如果你的 Python 装在别处，改下面第一行，写成你的
rem  pythonw.exe 完整路径即可。
rem ============================================================

if exist "E:/Program Files/Anaconda3/pythonw.exe" set "PY=E:/Program Files\Anaconda3\pythonw.exe"
if not defined PY if exist "C:/ProgramData/Anaconda3/pythonw.exe" set "PY=C:/ProgramData/Anaconda3/pythonw.exe"
if not defined PY if exist "C:/ProgramData/anaconda3/pythonw.exe" set "PY=C:/ProgramData/anaconda3/pythonw.exe"
if not defined PY if exist "%USERPROFILE%\anaconda3\pythonw.exe" set "PY=%USERPROFILE%\anaconda3\pythonw.exe"
if not defined PY if exist "%USERPROFILE%\miniconda3\pythonw.exe" set "PY=%USERPROFILE%\miniconda3\pythonw.exe"
if not defined PY if exist "%LOCALAPPDATA%\Programs\Python\Python313\pythonw.exe" set "PY=%LOCALAPPDATA%\Programs\Python\Python313\pythonw.exe"
if not defined PY if exist "%LOCALAPPDATA%\Programs\Python\Python312\pythonw.exe" set "PY=%LOCALAPPDATA%\Programs\Python\Python312\pythonw.exe"

if not defined PY goto nopy

rem 用 python.exe 校验 tkinter，避免 pythonw 失败时弹窗
set "PYC=%PY:pythonw.exe=python.exe%"
if not exist "%PYC%" set "PYC=%PY%"
"%PYC%" -c "import tkinter" >nul 2>&1
if errorlevel 1 goto notk

start "" "%PY%" "%APP%"
exit /b 0


:nopy
echo.
echo   没找到 Python。
echo.
echo   请用记事本打开本文件，把顶部第一行 set "PY=..." 改成
echo   你自己 pythonw.exe 的完整路径，保存后再运行。
echo.
pause
exit /b 1


:notk
echo.
echo   找到的 Python 缺少 tkinter 界面库，启动不了贴片：
echo     %PY%
echo.
echo   请改用 Anaconda / 完整版 Python，或把 set "PY=..." 改成
echo   另一个带 tkinter 的 pythonw.exe 路径。
echo.
pause
exit /b 1
