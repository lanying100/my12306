@echo off
cd /d "%~dp0"

rem 监听所有网卡，允许同一局域网内的手机访问
set "MY12306_HOST=0.0.0.0"
set "MY12306_PORT=8765"

set "PY=D:\Program Files\python3.13\python.exe"
if not exist "%PY%" set "PY=python"

for /f "delims=" %%i in ('powershell -NoProfile -Command "(Get-NetIPAddress -AddressFamily IPv4 -ErrorAction SilentlyContinue | Where-Object { $_.IPAddress -notlike '127.*' -and $_.IPAddress -notlike '169.254.*' -and $_.InterfaceAlias -notmatch 'Loopback|WSL|vEthernet|VMware|VirtualBox' } | Select-Object -First 1).IPAddress"') do set "LANIP=%%i"
if "%LANIP%"=="" set "LANIP=本机IP"

rem 首次运行需要管理员放行 Windows 防火墙 8765 端口（只需一次）
netsh advfirewall firewall show rule name="my12306-lan-8765" >nul 2>&1
if errorlevel 1 (
    echo 正在放行 Windows 防火墙 8765 端口，如弹出权限提示请点“是”...
    powershell -NoProfile -Command "try { Start-Process -FilePath 'netsh' -ArgumentList 'advfirewall','firewall','add','rule','name=my12306-lan-8765','dir=in','action=allow','protocol=TCP','localport=8765' -Verb RunAs -WindowStyle Hidden -Wait } catch { }"
    timeout /t 1 /nobreak >nul
)

echo.
echo  my12306 服务启动中...
echo  电脑访问: http://127.0.0.1:8765/
echo  手机访问: http://%LANIP%:8765/   （手机需连同一个 Wi-Fi）
echo  关闭本窗口或按 Ctrl+C 停止服务
echo.

"%PY%" -m app.main
pause