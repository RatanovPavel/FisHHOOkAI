@echo off
setlocal enabledelayedexpansion
chcp 65001 > nul
echo [FishHookAI]: Автономный агент синхронизации запущен!
echo Мониторю изменения в папке и отправляю на GitHub...
echo Чтобы остановить синхронизацию, просто закройте это окно терминала.
echo -----------------------------------------------------------

:loop
git status --porcelain | findstr /R "^" >nul
if !errorlevel! equ 0 (
    echo [ Git ]: Обнаружены изменения в коде! Начинаю авто-отправку...
    git add .
    git commit -m "Auto-update: %date% %time%"
    git push -q origin main
    if !errorlevel! equ 0 (
        echo [ Git ]: Код успешно обновлен на GitHub!
    ) else (
        echo [ Git ]: Ошибка отправки на GitHub!
    )
    echo -----------------------------------------------------------
)

timeout /t 15 /nobreak > nul
goto loop
