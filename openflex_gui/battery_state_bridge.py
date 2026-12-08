"""ROS battery-state subscription kept outside the Qt event loop."""

from __future__ import annotations

import math
import threading
import time

from PySide6.QtCore import QObject, Signal


class BatteryStateBridge(QObject):
    """Forward ``sensor_msgs/BatteryState`` messages to the Qt thread.

    The ROS imports are intentionally lazy.  The control console can still be
    imported and its UI tests can run on a machine where ROS is not sourced.
    """

    state_received = Signal(object)
    error = Signal(str)

    def __init__(self, topic: str = "/battery_state", parent=None):
        super().__init__(parent)
        self.topic = topic
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._run,
            name="openflex-battery-state",
            daemon=True,
        )
        self._thread.start()

    def stop(self, timeout: float = 2.0) -> None:
        self._stop_event.set()
        thread = self._thread
        if thread and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout)
        self._thread = None

    def _run(self) -> None:
        try:
            import rclpy
            from rclpy.executors import SingleThreadedExecutor
            from sensor_msgs.msg import BatteryState
        except Exception as exc:  # noqa: BLE001
            self.error.emit(f"ROS 电池消息订阅不可用: {exc}")
            return

        owns_context = False
        node = None
        executor = None
        try:
            if not rclpy.ok():
                rclpy.init(args=None)
                owns_context = True

            node = rclpy.create_node("openflex_gui_battery_state")
            executor = SingleThreadedExecutor()
            executor.add_node(node)
            node.create_subscription(
                BatteryState,
                self.topic,
                self._on_message,
                10,
            )

            while not self._stop_event.is_set() and rclpy.ok():
                executor.spin_once(timeout_sec=0.25)
        except Exception as exc:  # noqa: BLE001
            if not self._stop_event.is_set():
                self.error.emit(f"ROS 电池消息订阅失败: {exc}")
        finally:
            if executor is not None:
                try:
                    executor.remove_node(node)
                except Exception:  # noqa: BLE001
                    pass
                try:
                    executor.shutdown()
                except Exception:  # noqa: BLE001
                    pass
            if node is not None:
                try:
                    node.destroy_node()
                except Exception:  # noqa: BLE001
                    pass
            if owns_context and rclpy.ok():
                rclpy.shutdown()

    def _on_message(self, message) -> None:
        def finite(value) -> bool:
            try:
                return math.isfinite(float(value))
            except (TypeError, ValueError):
                return False

        percentage = float(message.percentage) * 100.0 if finite(message.percentage) else None
        if percentage is not None:
            percentage = max(0.0, min(100.0, percentage))

        self.state_received.emit(
            {
                "percentage": percentage,
                "voltage": float(message.voltage) if finite(message.voltage) else None,
                "current": float(message.current) if finite(message.current) else None,
                "status": int(message.power_supply_status),
                "present": bool(message.present),
                "location": str(message.location or ""),
                "received_at": time.monotonic(),
            }
        )
