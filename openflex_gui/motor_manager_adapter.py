from pathlib import Path
import sys

from PySide6.QtCore import QThread
from PySide6.QtWidgets import QWidget


class MotorManagerAdapter:
    def __init__(self, manager_dir: str | Path, controller_factory=None):
        self.manager_dir = Path(manager_dir).expanduser().resolve()
        self._controller_factory = controller_factory
        self.page: QWidget | None = None
        self.controller = None
        self.is_shutdown = False
        self._theme = "day"
        self._language = "zh_CN"
        self._validate_manager_dir()

    def _validate_manager_dir(self) -> None:
        required = (
            self.manager_dir / "main.py",
            self.manager_dir / "ui",
            self.manager_dir / "controllers",
            self.manager_dir / "config",
        )
        missing = [str(path) for path in required if not path.exists()]
        if missing:
            raise FileNotFoundError(
                "openflex_manager is incomplete; missing: " + ", ".join(missing)
            )

    def create_page(self) -> QWidget:
        if self.is_shutdown:
            raise RuntimeError("motor manager adapter has been shut down")
        if self.page is not None:
            return self.page

        manager_path = str(self.manager_dir)
        if manager_path not in sys.path:
            sys.path.insert(0, manager_path)

        from ui import MotorManagementPage

        manager_theme = "light" if self._theme == "day" else "dark"
        self.page = MotorManagementPage(initial_theme=manager_theme)
        return self.page

    def initialize_controller(self):
        """Create hardware-facing controllers only when maintenance is opened."""
        if self.is_shutdown:
            raise RuntimeError("motor manager adapter has been shut down")
        if self.controller is not None:
            return self.controller
        if self.page is None:
            self.create_page()

        controller_factory = self._controller_factory
        if controller_factory is None:
            from controllers import MainController

            controller_factory = MainController
        self.controller = controller_factory(self.page)
        self.page.controller = self.controller
        return self.controller

    def set_theme(self, theme: str) -> None:
        if theme not in {"day", "night"}:
            raise ValueError(f"unsupported control-center theme: {theme}")
        self._theme = theme
        if self.page is not None:
            self.page.apply_theme("light" if theme == "day" else "dark")

    def set_language(self, language: str) -> None:
        self._language = language
        if self.page is not None:
            from utils.i18n import translator

            translator.set_language(language)
            self.page.retranslate_ui()
        if self.controller is None:
            return
        ui_controller = getattr(self.controller, "ui_controller", None)
        setter = getattr(ui_controller, "set_language", None)
        if setter is not None:
            setter(language, persist=False)

    def has_active_connection(self) -> bool:
        if self.controller is None:
            return False
        # MainController constructs both Arm buses eagerly, so controller
        # existence itself means the direct-maintenance path owns hardware.
        return True

    def has_pending_arm_operation(self) -> bool:
        arm = getattr(self.controller, "arm_controller", None)
        if arm is None:
            return False
        return any(isinstance(value, QThread) and value.isRunning()
                   for value in vars(arm).values())

    def shutdown(self) -> None:
        if self.is_shutdown:
            return
        self.is_shutdown = True
        if self.controller is not None:
            arm = getattr(self.controller, "arm_controller", None)
            if arm is not None:
                arm.stop_monitoring()
                arm.long_press_timer.stop()
            self.controller.shutdown()
        if self.page is not None:
            self.page.controller = None
