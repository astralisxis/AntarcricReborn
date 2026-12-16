@echo off
rem Платёжный бот Stars. Нужен STARS_BOT_TOKEN для @AntarStart_bot.
rem Основной магазин создаёт ссылки на счета, этот процесс подтверждает оплату.
setlocal
cd /d "%~dp0.."
.venv\Scripts\python.exe -m app.bot.stars_main
