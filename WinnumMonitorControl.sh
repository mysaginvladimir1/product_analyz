#!/usr/bin/env bash

# Простое меню управления WinnumSetupMonitor через пользовательский cron.
# Файл должен лежать рядом с бинарником WinnumSetupMonitor.

set -u

SCRIPT_DIR="$(CDPATH= cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
BINARY="$SCRIPT_DIR/WinnumSetupMonitor"
LOCK_FILE="$SCRIPT_DIR/.run.lock"
SCHEDULER_LOG="$SCRIPT_DIR/scheduler.log"
INTERVAL_FILE="$SCRIPT_DIR/.schedule_minutes"
CRON_BEGIN="# BEGIN WINNUM_SETUP_MONITOR"
CRON_END="# END WINNUM_SETUP_MONITOR"
DEFAULT_INTERVAL=10

pause_menu() {
    printf '\nНажмите Enter, чтобы вернуться в меню...'
    read -r _
}

fail() {
    printf 'Ошибка: %s\n' "$1" >&2
    return 1
}

require_runtime() {
    command -v crontab >/dev/null 2>&1 || {
        fail "не найден cron. Обратитесь к администратору."
        return 1
    }
    command -v flock >/dev/null 2>&1 || {
        fail "не найден flock. Обратитесь к администратору."
        return 1
    }
    [[ -f "$BINARY" ]] || {
        fail "рядом со скриптом нет файла WinnumSetupMonitor."
        return 1
    }
    [[ -x "$BINARY" ]] || {
        fail "WinnumSetupMonitor не имеет права на запуск."
        printf 'Администратору нужно выполнить: chmod +x %q\n' "$BINARY" >&2
        return 1
    }
}

current_crontab() {
    crontab -l 2>/dev/null || true
}

without_monitor_job() {
    awk -v begin="$CRON_BEGIN" -v end="$CRON_END" -v binary="$BINARY" '
        $0 == begin { hidden = 1; next }
        $0 == end   { hidden = 0; next }
        index($0, binary) > 0 { next }
        !hidden     { print }
    '
}

shell_quote() {
    local value=${1//\'/\'\\\'\'}
    printf "'%s'" "$value"
}

read_interval() {
    local value="$DEFAULT_INTERVAL"
    if [[ -f "$INTERVAL_FILE" ]]; then
        read -r value < "$INTERVAL_FILE" || value="$DEFAULT_INTERVAL"
    fi
    case "$value" in
        5|10|15|20|30|60) printf '%s' "$value" ;;
        *) printf '%s' "$DEFAULT_INTERVAL" ;;
    esac
}

cron_expression() {
    if [[ "$1" == "60" ]]; then
        printf '0 * * * *'
    else
        printf '*/%s * * * *' "$1"
    fi
}

install_schedule() {
    local minutes="$1"
    local temporary existing expression command_line
    temporary="$(mktemp)" || return 1
    existing="$(current_crontab | without_monitor_job)"
    expression="$(cron_expression "$minutes")"
    command_line="/usr/bin/flock -n $(shell_quote "$LOCK_FILE") $(shell_quote "$BINARY") >> $(shell_quote "$SCHEDULER_LOG") 2>&1"

    {
        if [[ -n "$existing" ]]; then
            printf '%s\n' "$existing"
        fi
        printf '%s\n' "$CRON_BEGIN"
        printf '%s %s\n' "$expression" "$command_line"
        printf '%s\n' "$CRON_END"
    } > "$temporary"

    if ! crontab "$temporary"; then
        rm -f -- "$temporary"
        fail "не удалось обновить расписание cron."
        return 1
    fi
    rm -f -- "$temporary"
    printf '%s\n' "$minutes" > "$INTERVAL_FILE"
}

schedule_enabled() {
    current_crontab | grep -Fq "$BINARY"
}

start_monitor() {
    require_runtime || return 1
    local minutes
    minutes="$(read_interval)"
    install_schedule "$minutes" || return 1
    nohup /usr/bin/flock -n "$LOCK_FILE" "$BINARY" \
        >> "$SCHEDULER_LOG" 2>&1 </dev/null &
    printf 'Монитор включён. Проверка выполняется каждые %s минут.\n' "$minutes"
    printf 'Первая проверка запущена сейчас.\n'
}

change_interval() {
    require_runtime || return 1
    local choice minutes
    printf '\nВыберите период проверки:\n'
    printf '  1) 5 минут\n'
    printf '  2) 10 минут\n'
    printf '  3) 15 минут\n'
    printf '  4) 20 минут\n'
    printf '  5) 30 минут\n'
    printf '  6) 60 минут\n'
    printf 'Ваш выбор: '
    read -r choice
    case "$choice" in
        1) minutes=5 ;;
        2) minutes=10 ;;
        3) minutes=15 ;;
        4) minutes=20 ;;
        5) minutes=30 ;;
        6) minutes=60 ;;
        *) fail "неизвестный вариант."; return 1 ;;
    esac
    install_schedule "$minutes" || return 1
    printf 'Период изменён: проверка каждые %s минут. Монитор включён.\n' "$minutes"
}

stop_monitor() {
    command -v crontab >/dev/null 2>&1 || {
        fail "не найден cron."
        return 1
    }
    local temporary
    temporary="$(mktemp)" || return 1
    current_crontab | without_monitor_job > "$temporary"
    if ! crontab "$temporary"; then
        rm -f -- "$temporary"
        fail "не удалось отключить расписание."
        return 1
    fi
    rm -f -- "$temporary"
    printf 'Монитор выключен. Новые проверки запускаться не будут.\n'
    printf 'Если проверка уже выполняется, она спокойно завершится.\n'
}

show_status() {
    local minutes
    minutes="$(read_interval)"
    if schedule_enabled; then
        printf 'Статус: ВКЛЮЧЁН, проверка каждые %s минут.\n' "$minutes"
    else
        printf 'Статус: ВЫКЛЮЧЕН. Последний выбранный период — %s минут.\n' "$minutes"
    fi
    printf 'Основной лог: %s\n' "$SCRIPT_DIR/logs/winnum_setup_monitor.log"
    printf 'Лог планировщика: %s\n' "$SCHEDULER_LOG"
}

install_shortcut() {
    local applications desktop_file escaped_script
    applications="$HOME/.local/share/applications"
    desktop_file="$applications/winnum-monitor-control.desktop"
    escaped_script=${SCRIPT_DIR//\\/\\\\}
    escaped_script=${escaped_script//\"/\\\"}
    mkdir -p -- "$applications" || {
        fail "не удалось создать каталог ярлыков."
        return 1
    }
    {
        printf '[Desktop Entry]\n'
        printf 'Type=Application\n'
        printf 'Name=Контроль Winnum\n'
        printf 'Comment=Включение и настройка монитора наладок\n'
        printf 'Exec=/usr/bin/env bash "%s/WinnumMonitorControl.sh"\n' "$escaped_script"
        printf 'Icon=preferences-system-time\n'
        printf 'Terminal=true\n'
        printf 'Categories=Utility;\n'
    } > "$desktop_file" || {
        fail "не удалось создать ярлык."
        return 1
    }
    chmod +x -- "$desktop_file"
    printf 'Ярлык «Контроль Winnum» добавлен в меню приложений.\n'
    printf 'Если он не появился сразу, выйдите из сеанса Debian и войдите снова.\n'
}

run_menu() {
    while true; do
        clear 2>/dev/null || true
        printf '========================================\n'
        printf '       Контроль монитора Winnum\n'
        printf '========================================\n'
        show_status
        printf '\n'
        printf '  1) Включить монитор\n'
        printf '  2) Изменить период проверки\n'
        printf '  3) Выключить монитор\n'
        printf '  4) Обновить статус\n'
        printf '  5) Добавить ярлык в меню приложений\n'
        printf '  0) Закрыть\n'
        printf '\nВаш выбор: '
        read -r action
        printf '\n'
        case "$action" in
            1) start_monitor; pause_menu ;;
            2) change_interval; pause_menu ;;
            3) stop_monitor; pause_menu ;;
            4) continue ;;
            5) install_shortcut; pause_menu ;;
            0) exit 0 ;;
            *) printf 'Неизвестный вариант.\n'; pause_menu ;;
        esac
    done
}

case "${1:-menu}" in
    menu) run_menu ;;
    start) start_monitor ;;
    stop) stop_monitor ;;
    status) show_status ;;
    install-shortcut) install_shortcut ;;
    *)
        printf 'Использование: %s [menu|start|stop|status|install-shortcut]\n' "$0" >&2
        exit 2
        ;;
esac
