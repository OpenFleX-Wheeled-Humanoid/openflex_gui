"""Small, dependency-light translation support for the control console."""

from __future__ import annotations

from pathlib import Path

import yaml
from PySide6.QtCore import QSettings
from PySide6.QtWidgets import QAbstractButton, QComboBox, QLabel, QLineEdit, QWidget


LANGUAGES = (
    ("zh_CN", "中文"),
    ("en_US", "English"),
    ("ja_JP", "日本語"),
    ("ru_RU", "Русский"),
)
_LANGUAGE_CODES = {code for code, _name in LANGUAGES}
_TRANSLATIONS_DIR = Path(__file__).with_name("translations")


class TranslationManager:
    """Loads source-text translations and persists the selected language."""

    def __init__(self, settings: QSettings | None = None):
        self.settings = settings or QSettings("OpenFlex", "ControlCenter")
        language = str(self.settings.value("appearance/language", "zh_CN"))
        self.language = language if language in _LANGUAGE_CODES else "zh_CN"
        self._catalogs = self._load_catalogs()

    @staticmethod
    def _load_catalogs() -> dict[str, dict[str, str]]:
        catalogs: dict[str, dict[str, str]] = {}
        for code, _name in LANGUAGES:
            path = _TRANSLATIONS_DIR / f"{code}.yaml"
            try:
                data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
                catalogs[code] = dict(data.get("strings", {}))
            except (OSError, yaml.YAMLError, TypeError):
                catalogs[code] = {}
        return catalogs

    def set_language(self, language: str, *, persist: bool = True) -> None:
        if language not in _LANGUAGE_CODES:
            language = "zh_CN"
        self.language = language
        if persist:
            self.settings.setValue("appearance/language", language)

    def text(self, source: str, **values) -> str:
        if self.language == "zh_CN":
            translated = source
        else:
            translated = self._catalogs.get(self.language, {}).get(
                source,
                self._catalogs.get("en_US", {}).get(source, source),
            )
        try:
            return translated.format(**values)
        except (KeyError, ValueError):
            return translated


def set_localized_text(widget, source: str, translator: TranslationManager, **values) -> None:
    """Bind a widget to stable source text so it can be refreshed repeatedly."""
    widget.setProperty("openflexSourceText", source)
    widget.setText(translator.text(source, **values))


def set_localized_tooltip(widget, source: str, translator: TranslationManager) -> None:
    widget.setProperty("openflexSourceTooltip", source)
    widget.setToolTip(translator.text(source))


def localize_widget_tree(root: QWidget, translator: TranslationManager) -> None:
    """Translate static widget text while retaining its original source string."""
    widgets = [root, *root.findChildren(QWidget)]
    for widget in widgets:
        managed = widget
        while managed is not None and not managed.property("openflexManagedTranslation"):
            managed = managed.parentWidget()
        if managed is not None:
            continue
        if isinstance(widget, (QLabel, QAbstractButton)):
            source = widget.property("openflexSourceText")
            if source is None:
                source = widget.text()
                widget.setProperty("openflexSourceText", source)
            widget.setText(translator.text(str(source)))

        if isinstance(widget, QLineEdit):
            source = widget.property("openflexSourcePlaceholder")
            if source is None and widget.placeholderText():
                source = widget.placeholderText()
                widget.setProperty("openflexSourcePlaceholder", source)
            if source is not None:
                widget.setPlaceholderText(translator.text(str(source)))

        tooltip = widget.property("openflexSourceTooltip")
        if tooltip is None and widget.toolTip():
            tooltip = widget.toolTip()
            widget.setProperty("openflexSourceTooltip", tooltip)
        if tooltip is not None:
            widget.setToolTip(translator.text(str(tooltip)))

        if isinstance(widget, QComboBox) and not widget.property("openflexSkipItemTranslation"):
            sources = widget.property("openflexSourceItems")
            if sources is None:
                sources = [widget.itemText(index) for index in range(widget.count())]
                widget.setProperty("openflexSourceItems", sources)
            for index, source in enumerate(sources):
                if index < widget.count():
                    widget.setItemText(index, translator.text(str(source)))
