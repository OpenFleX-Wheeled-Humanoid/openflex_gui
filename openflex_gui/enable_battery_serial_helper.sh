#!/bin/bash
# OpenFlex battery serial helper
# Uses pkexec for a single elevation step, then grants temporary access only
# to the USB serial device identified as the battery adapter.  GNSS and
# actuator-controller serial devices are intentionally left unchanged.

set -euo pipefail

echo "=================================================="
echo "OpenFlex battery serial permission helper"
echo "=================================================="

BATTERY_BY_ID_DIR="/dev/serial/by-id"
BATTERY_SERIAL_PREFIX="usb-1a86_USB_Single_Serial_"
BATTERY_PREFERRED="${BATTERY_BY_ID_DIR}/${BATTERY_SERIAL_PREFIX}5B63036207-if00"

resolve_battery_port() {
    if [[ -e "${BATTERY_PREFERRED}" ]]; then
        printf '%s\n' "${BATTERY_PREFERRED}"
        return 0
    fi

    local candidates=()
    while IFS= read -r candidate; do
        [[ -e "${candidate}" ]] && candidates+=("${candidate}")
    done < <(compgen -G "${BATTERY_BY_ID_DIR}/${BATTERY_SERIAL_PREFIX}*" || true)
    if [[ ${#candidates[@]} -eq 1 ]]; then
        printf '%s\n' "${candidates[0]}"
        return 0
    fi

    return 1
}

if [[ $# -gt 1 ]]; then
    echo "[ERR] Usage: $0 [battery-serial-port]"
    exit 1
fi

port="${1:-}"
expected_port=""
if ! expected_port="$(resolve_battery_port)"; then
    echo "[ERR] Battery USB serial device was not found or is ambiguous"
    exit 1
fi
if [[ -z "${port}" ]]; then
    port="${expected_port}"
fi

resolved_port="$(readlink -f -- "${port}" 2>/dev/null || true)"
resolved_expected="$(readlink -f -- "${expected_port}" 2>/dev/null || true)"
if [[ -z "${resolved_port}" || ! -c "${resolved_port}" ]]; then
    echo "[ERR] Not a serial character device: ${port}"
    exit 1
fi
if [[ "${resolved_port}" != "${resolved_expected}" ]]; then
    echo "[ERR] Refusing to change permissions on a non-battery serial device: ${port}"
    exit 1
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
        bash "$0" "$port"
fi

if chmod a+rw "${port}"; then
    echo "[ OK ] ${port} readable/writable"
else
    echo "[ERR] Failed to chmod ${port}"
    exit 1
fi

echo "=================================================="
echo "Battery serial permission complete"
echo "=================================================="
exit 0
