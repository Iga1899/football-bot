@echo off
chcp 65001 >nul
cd /d "%~dp0"
title Футбольный бот

if exist .env goto install

echo.
echo ============ Первая настройка ============
echo Скопируйте токен из сообщения @BotFather.
echo Чтобы вставить его сюда, нажмите ПРАВУЮ кнопку мыши.
echo.
:asktoken
set "TOKEN="
set /p TOKEN="Токен бота: "
if "%TOKEN%"=="" goto asktoken
echo.
echo Ваш Telegram ID (узнать у @userinfobot) - чтобы ботом пользовались только вы.
set "USERID="
set /p USERID="ID (можно пропустить - просто нажмите Enter): "
(
echo TELEGRAM_TOKEN=%TOKEN%
echo DEFAULT_LEAGUE=epl
echo ALLOWED_USERS=%USERID%
echo VALUE_EDGE=0.05
echo MAX_ODDS=6
echo SEASONS=4
) > .env
echo Настройки сохранены в файл .env
echo.

:install
if exist venv\installed.ok goto run
echo Устанавливаю библиотеки, 1-3 минуты...
if not exist venv\Scripts\python.exe (
  python -m venv venv
  if errorlevel 1 (
    echo ОШИБКА: не найден Python. Установите его с python.org с галочкой "Add python.exe to PATH".
    pause
    exit /b 1
  )
)
venv\Scripts\python.exe -m pip install --upgrade pip >nul
venv\Scripts\python.exe -m pip install -r requirements.txt
if errorlevel 1 (
  echo ОШИБКА при установке библиотек. Скопируйте текст выше и пришлите его.
  pause
  exit /b 1
)
echo ok > venv\installed.ok

:run
echo.
echo Запускаю бота. Пока это окно открыто - бот работает. Чтобы остановить - закройте окно.
echo Если токен введён с ошибкой - удалите файл .env и запустите start.bat заново.
echo.
venv\Scripts\python.exe bot.py
echo.
pause
