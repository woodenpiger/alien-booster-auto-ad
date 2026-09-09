@echo off
rem 重新打包 GUI 为 exe（修改代码后运行本脚本）
chcp 65001 >nul
cd /d "%~dp0"
python -m PyInstaller --noconfirm --clean --noconsole --name AlienBooster ^
  --exclude-module matplotlib ^
  --collect-all uiautomator2 --collect-all adbutils --collect-all rapidocr_onnxruntime ^
  gui.py
if errorlevel 1 (echo 打包失败 & pause & exit /b 1)
rem 瘦身：删打包中间产物 + 剔除用不到的视频ffmpeg(30MB) + 清编译缓存/pyi存根
rd /s /q build
del /q /s "dist\AlienBooster\_internal\cv2\opencv_videoio_ffmpeg*.dll" >nul 2>&1
del /q /s "dist\AlienBooster\_internal\cv2\*.pyi" >nul 2>&1
for /d /r "dist\AlienBooster\_internal" %%D in (__pycache__) do rd /s /q "%%D" >nul 2>&1
rem 改成中文名并放入 config.json
if exist "dist\外星仔刷时长" rmdir /s /q "dist\外星仔刷时长"
ren "dist\AlienBooster" 外星仔刷时长
cd "dist\外星仔刷时长"
ren AlienBooster.exe 外星仔刷时长.exe
copy /y "..\..\config.json" . >nul
echo.
echo 打包完成: dist\外星仔刷时长\外星仔刷时长.exe
pause
