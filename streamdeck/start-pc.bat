@echo off
setlocal
cd /d "%~dp0"
title 스트림덱 PC 도우미

rem Python을 py 런처, python, 설치 경로 순서로 찾아서 도우미를 켜요.
py -3 --version >nul 2>nul
if not errorlevel 1 (
  py -3 pc-agent.py %*
  goto end
)
python --version >nul 2>nul
if not errorlevel 1 (
  python pc-agent.py %*
  goto end
)
for %%P in ("%LocalAppData%\Programs\Python\Python313\python.exe" "%LocalAppData%\Programs\Python\Python312\python.exe" "%ProgramFiles%\Python313\python.exe" "%ProgramFiles%\Python312\python.exe") do (
  if exist %%P (
    %%P pc-agent.py %*
    goto end
  )
)

echo.
echo  이 PC에 Python이 없어서 설치할게요. 처음 한 번만 하고, 1~2분 걸려요.
echo.
where winget >nul 2>nul
if errorlevel 1 (
  echo  자동 설치를 할 수 없어요. https://www.python.org/downloads/ 에서 Python을 설치한 뒤
  echo  이 파일을 다시 더블클릭해 주세요. 설치 첫 화면에서 Add python.exe to PATH 에 체크하세요.
  goto end
)
winget install -e --id Python.Python.3.12 --accept-source-agreements --accept-package-agreements
for %%P in ("%LocalAppData%\Programs\Python\Python312\python.exe" "%ProgramFiles%\Python312\python.exe") do (
  if exist %%P (
    %%P pc-agent.py %*
    goto end
  )
)
echo.
echo  설치가 끝났어요. 이 창을 닫고 start-pc.bat 을 다시 더블클릭해 주세요.

:end
echo.
pause
