#!/bin/bash
# Console-owned privileged helper. It blocks on stdin while idle and accepts
# only the fixed CAN operations used by the control console.

set -uo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
BATTERY_SERIAL_HELPER="${SCRIPT_DIR}/enable_battery_serial_helper.sh"
CAN_IFACES=(can0 can1 can2 can3 can4 can5)

enable_can() {
    local iface total=0 found=0 success=0
    for iface in "${CAN_IFACES[@]}"; do
        if ! ip link show "${iface}" &>/dev/null; then
            printf '[SKIP] %s does not exist\n' "${iface}"
            continue
        fi

        found=$((found + 1))
        total=$((total + 1))
        ip link set "${iface}" down 2>/dev/null || true
        if ip link set "${iface}" type can bitrate 1000000 loopback off \
                && ip link set "${iface}" up; then
            success=$((success + 1))
            printf '[ OK ] %s 1000000bps UP\n' "${iface}"
        else
            printf '[ERR] Failed to enable %s\n' "${iface}"
        fi
    done

    printf 'CAN enable complete: %d/%d\n' "${success}" "${total}"
    [[ ${found} -gt 0 && ${success} -eq ${total} ]]
}

disable_can() {
    local iface total=0 found=0 success=0
    for iface in "${CAN_IFACES[@]}"; do
        if ! ip link show "${iface}" &>/dev/null; then
            printf '[SKIP] %s does not exist\n' "${iface}"
            continue
        fi

        found=$((found + 1))
        total=$((total + 1))
        if ip link set "${iface}" down; then
            success=$((success + 1))
            printf '[ OK ] %s DOWN\n' "${iface}"
        else
            printf '[ERR] Failed to disable %s\n' "${iface}"
        fi
    done

    printf 'CAN disable complete: %d/%d\n' "${success}" "${total}"
    [[ ${found} -gt 0 && ${success} -eq ${total} ]]
}

if [[ $# -ne 1 || "$1" != "--broker" ]]; then
    echo "[ERR] Invalid privileged-helper invocation" >&2
    exit 64
fi

if [[ ${EUID} -ne 0 ]]; then
    export DISPLAY="${DISPLAY:-:0}"
    export XAUTHORITY="${XAUTHORITY:-$HOME/.Xauthority}"

    exec pkexec env \
        DISPLAY="$DISPLAY" \
        XAUTHORITY="$XAUTHORITY" \
        HOME="$HOME" \
        USER="$USER" \
        PYTHONIOENCODING=utf-8 \
        bash "$0" --broker
fi

if bash "${BATTERY_SERIAL_HELPER}" >/dev/null 2>&1; then
    printf '%s\n' '__OPENFLEX_BATTERY__:ready'
else
    printf '%s\n' '__OPENFLEX_BATTERY__:failed'
fi
printf '%s\n' '__OPENFLEX_BROKER__:ready'

while IFS= read -r command; do
    case "${command}" in
        enable_can)
            if enable_can; then
                result=0
            else
                result=$?
            fi
            ;;
        disable_can)
            if disable_can; then
                result=0
            else
                result=$?
            fi
            ;;
        quit)
            exit 0
            ;;
        *)
            printf '__OPENFLEX_RESULT__:invalid:64\n'
            continue
            ;;
    esac
    printf '__OPENFLEX_RESULT__:%s:%d\n' "${command}" "${result}"
done
