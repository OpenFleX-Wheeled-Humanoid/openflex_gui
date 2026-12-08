"""Map selection and RTAB-Map tools inside the OpenFlex console."""

from codecs import getincrementaldecoder
import os
from pathlib import Path
import re
import shutil
import signal
from tempfile import TemporaryDirectory

import numpy as np
import yaml
from PySide6.QtCore import QEvent, QPoint, QPointF, QProcess, QRect, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import (
    QColor, QFont, QIcon, QImage, QKeySequence, QPainter, QPen, QPolygonF, QShortcut,
    QTextCursor, QTransform, QUndoCommand, QUndoStack,
)
from PySide6.QtWidgets import (
    QButtonGroup, QCheckBox, QComboBox, QDialog, QFrame, QGridLayout, QHBoxLayout, QLabel,
    QMessageBox,
    QPlainTextEdit, QScrollArea, QSpinBox, QStyle, QStyledItemDelegate, QVBoxLayout, QWidget,
)

from openflex_rtabmap.map_annotations import (
    annotation_paths, driving_map_yaml, load_annotation_mask, save_annotated_map,
)
from openflex_rtabmap.map_holes import read_pgm, write_pgm
from openflex_rtabmap.policy import (
    check_mapping_sensor_mode, export_commands, map_paths, read_map_sensor_mode,
)


TRASH_RIGHT_MARGIN = 28  # px from the row's right edge, clear of the popup scrollbar
TRASH_GRAY = QColor('#80868f')


def _trash_rect(row_rect):
    size = min(20, row_rect.height() - 4)
    return QRect(row_rect.right() - size - TRASH_RIGHT_MARGIN,
                 row_rect.center().y() - size // 2, size, size)


def paint_trash_can(painter, rect, color=TRASH_GRAY):
    """Classic gray trash can: handle, lid and a tapered body with three ribs."""
    w, h = rect.width(), rect.height()
    x, y = rect.x(), rect.y()
    painter.save()
    painter.setRenderHint(QPainter.Antialiasing)
    painter.setPen(Qt.NoPen)
    painter.setBrush(color)
    # Handle on top of the lid.
    painter.drawRoundedRect(QRectF(x + w * 0.36, y + h * 0.04, w * 0.28, h * 0.12), 1.0, 1.0)
    # Lid.
    painter.drawRoundedRect(QRectF(x + w * 0.10, y + h * 0.14, w * 0.80, h * 0.12), 1.2, 1.2)
    # Body, slightly narrower at the bottom.
    body = QPolygonF([QPointF(x + w * 0.18, y + h * 0.30), QPointF(x + w * 0.82, y + h * 0.30),
                      QPointF(x + w * 0.75, y + h * 0.96), QPointF(x + w * 0.25, y + h * 0.96)])
    painter.drawPolygon(body)
    # Ribs.
    painter.setPen(QPen(QColor(255, 255, 255, 200), max(1.0, w * 0.07), Qt.SolidLine, Qt.RoundCap))
    for top, bottom in ((0.36, 0.38), (0.50, 0.50), (0.64, 0.62)):
        painter.drawLine(QPointF(x + w * top, y + h * 0.40), QPointF(x + w * bottom, y + h * 0.86))
    painter.restore()


class MapItemDelegate(QStyledItemDelegate):
    """Map rows in the popup, each with a trash can near the right edge."""

    def sizeHint(self, option, index):
        hint = super().sizeHint(option, index)
        hint.setHeight(max(hint.height(), 30))
        return hint

    def paint(self, painter, option, index):
        super().paint(painter, option, index)
        paint_trash_can(painter, _trash_rect(option.rect))


class MapSelector(QComboBox):
    """Require an explicit popup selection instead of wheel-scrolling maps."""

    deleteRequested = Signal(str)

    def __init__(self):
        super().__init__()
        self.setItemDelegate(MapItemDelegate(self))
        self.view().viewport().installEventFilter(self)

    def wheelEvent(self, event):
        event.ignore()

    def eventFilter(self, watched, event):
        # A click on a row's trash icon asks to delete that map instead of selecting it.
        if watched is self.view().viewport() and event.type() in (
                QEvent.MouseButtonPress, QEvent.MouseButtonRelease, QEvent.MouseButtonDblClick):
            position = event.position().toPoint()
            index = self.view().indexAt(position)
            if index.isValid() and _trash_rect(self.view().visualRect(index)).contains(position):
                if event.type() == QEvent.MouseButtonRelease:
                    self.hidePopup()
                    self.deleteRequested.emit(index.data())
                return True
        return super().eventFilter(watched, event)


def image_for_map(map_yaml):
    metadata = yaml.safe_load(map_yaml.read_text(encoding='utf-8'))
    if not isinstance(metadata, dict) or not isinstance(metadata.get('image'), str):
        raise ValueError(f'地图 YAML 缺少 image：{map_yaml.name}')
    image = (map_yaml.parent / metadata['image']).resolve()
    if not image.is_relative_to(map_yaml.parent.resolve()) or not image.is_file():
        raise ValueError(f'地图图像缺失或位于地图目录之外：{image}')
    return image, metadata


def map_folders(maps_root):
    if not maps_root.is_dir():
        return []
    folders = (
        path.name for path in maps_root.iterdir()
        if path.is_dir() and not path.is_symlink() and re.fullmatch(r'[A-Za-z0-9_-]+', path.name)
    )
    return sorted(folders, key=lambda name: [
        (0, int(part)) if part.isdigit() else (1, part.casefold())
        for part in re.split(r'(\d+)', name)
    ])


def map_ready(maps_root, map_id):
    paths = map_paths(maps_root, map_id)
    database = Path(paths['database'])
    try:
        if not database.is_file() or not database.stat().st_size:
            return False
        image_for_map(Path(paths['yaml']))
        checked = annotation_paths(maps_root, map_id)['map_yaml']
        if checked.exists():
            image_for_map(checked)
        return True
    except (OSError, ValueError, yaml.YAMLError):
        return False


def reserve_map(maps_root):
    """Create map_vN with the smallest free N (a deleted map_v2 is reused)."""
    maps_root.mkdir(parents=True, exist_ok=True)
    sequence = 1
    while True:
        name = f'map_v{sequence}'
        try:
            (maps_root / name).mkdir()
            return name
        except FileExistsError:
            sequence += 1


def finalize_map(maps_root, map_id, pixels, metadata, mask, free_mask):
    """Stage both occupancy maps before replacing the published files."""
    dest = map_paths(maps_root, map_id)
    with TemporaryDirectory(prefix='.export-', dir=dest['root']) as staging:
        paths = map_paths(staging, map_id)
        Path(paths['export']).mkdir(parents=True)
        write_pgm(paths['pgm'], pixels)
        Path(paths['yaml']).write_text(
            yaml.safe_dump({**metadata, 'image': Path(dest['pgm']).name}, sort_keys=False),
            encoding='utf-8')
        checked = save_annotated_map(paths['yaml'], staging, map_id, mask, free_mask)
        Path(paths['pgm']).write_bytes(Path(checked['map_image']).read_bytes())
        target = annotation_paths(maps_root, map_id)
        Path(dest['export']).mkdir(exist_ok=True)
        target['directory'].mkdir(exist_ok=True)
        for key in ('mask', 'map_image', 'map_yaml'):
            os.replace(checked[key], target[key])
        os.replace(paths['pgm'], dest['pgm'])
        os.replace(paths['yaml'], dest['yaml'])


class MapStroke(QUndoCommand):
    def __init__(self, overlay, before, bounds):
        super().__init__()
        self._overlay = overlay
        self._position = bounds.topLeft()
        self._before = before.copy(bounds)
        self._after = overlay.copy(bounds)
        self.setObsolete(self._before == self._after)

    def _restore(self, image):
        painter = QPainter(self._overlay)
        painter.setCompositionMode(QPainter.CompositionMode_Source)
        painter.drawImage(self._position, image)
        painter.end()

    def redo(self):
        self._restore(self._after)

    def undo(self):
        self._restore(self._before)


class MapCanvas(QWidget):
    def __init__(self):
        super().__init__()
        self.setFixedHeight(280)
        self.setFocusPolicy(Qt.ClickFocus)
        self.image = QImage()
        self.overlay = QImage()
        self.brush_size = 5
        self.erase = False
        self.editable = False
        self.undo_stack = QUndoStack(self)
        self.undo_stack.setUndoLimit(32)
        self.undo_stack.indexChanged.connect(self.update)
        self._stroke_before = None
        self._stroke_bounds = QRect()
        self._pan_anchor = None
        self._previous = None
        self.reset_view()

    def load(self, path, mask, negate=False):
        image = QImage(str(path))
        if image.isNull():
            raise ValueError('无法打开预览地图')
        if negate:
            image.invertPixels()
        self._reset_edits()
        self.image = image
        self.overlay = QImage(image.size(), QImage.Format_RGBA8888)
        self.overlay.fill(Qt.transparent)
        if mask.any():
            rgba = np.zeros((image.height(), image.width(), 4), dtype=np.uint8)
            rgba[mask > 0, 3] = 255
            self.overlay = QImage(rgba.data, image.width(), image.height(),
                                  4 * image.width(), QImage.Format_RGBA8888).copy()
        self.reset_view()

    def clear(self):
        self._reset_edits()
        self.image = QImage()
        self.overlay = QImage()
        self.reset_view()

    def _reset_edits(self):
        self._stroke_before = None
        self._stroke_bounds = QRect()
        self.undo_stack.clear()

    def undo_stroke(self):
        if self._stroke_before is None:
            self.undo_stack.undo()

    def edits(self):
        pixels = np.frombuffer(self.overlay.constBits(), dtype=np.uint8).reshape(
            self.overlay.height(), self.overlay.bytesPerLine() // 4, 4)
        pixels = pixels[:, :self.overlay.width()]
        edited = pixels[:, :, 3] != 0
        white = pixels[:, :, 0] == 255
        return (edited & ~white).astype(np.uint8) * 255, edited & white

    def reset_view(self):
        self._zoom = 1.0
        self._rotation = 0
        self._pan = QPointF()
        self._pan_anchor = None
        self._previous = None
        self.update()

    def rotate_view(self, degrees):
        self._rotation = (self._rotation + degrees) % 360
        self._pan = QPointF()
        self.update()

    def zoom_view(self, factor, anchor=None):
        if self.image.isNull():
            return
        anchor = anchor if anchor is not None else QPointF(self.rect().center())
        point = self._view_transform().inverted()[0].map(anchor)
        self._zoom = min(16.0, max(0.5, self._zoom * factor))
        self._pan += anchor - self._view_transform().map(point)
        self.update()

    def _view_transform(self):
        width, height = self.image.width(), self.image.height()
        view_width, view_height = (height, width) if self._rotation % 180 else (width, height)
        scale = self._zoom * min(self.width() / view_width, self.height() / view_height)
        transform = QTransform()
        transform.translate(self.width() / 2 + self._pan.x(), self.height() / 2 + self._pan.y())
        transform.rotate(self._rotation)
        transform.scale(scale, scale)
        transform.translate(-width / 2, -height / 2)
        return transform

    def paintEvent(self, event):
        if not self.image.isNull():
            painter = QPainter(self)
            painter.setTransform(self._view_transform())
            painter.drawImage(0, 0, self.image)
            painter.drawImage(0, 0, self.overlay)

    def wheelEvent(self, event):
        delta = event.angleDelta().y()
        if not delta or self.image.isNull():
            event.ignore()
            return
        self.zoom_view(1.25 ** (delta / 120), event.position())
        event.accept()

    def _stroke(self, event):
        if not self.editable or self.image.isNull():
            return
        point = self._view_transform().inverted()[0].map(event.position())
        if not (0 <= point.x() < self.image.width() and 0 <= point.y() < self.image.height()):
            self._previous = None
            return
        point = QPoint(int(point.x()), int(point.y()))
        start = self._previous if self._previous is not None else point
        radius = self.brush_size // 2 + 1
        bounds = QRect(start, point).normalized().adjusted(-radius, -radius, radius, radius)
        self._stroke_bounds |= bounds
        painter = QPainter(self.overlay)
        painter.setCompositionMode(QPainter.CompositionMode_Source)
        color = QColor(Qt.white if self.erase else Qt.black)
        painter.setPen(QPen(color, self.brush_size,
                            Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        if self._previous is not None:
            painter.drawLine(self._previous, point)
        else:
            painter.drawPoint(point)
        painter.end()
        self._previous = point
        self.update()

    def mousePressEvent(self, event):
        if self.image.isNull():
            return
        button = event.button()
        if button == Qt.MiddleButton or (button == Qt.LeftButton and not self.editable):
            self._pan_anchor = event.position()
            self._previous = None
        elif button == Qt.LeftButton and self._pan_anchor is None:
            self._stroke_before = QImage(self.overlay)
            self._stroke_bounds = QRect()
            self._previous = None
            self._stroke(event)

    def mouseMoveEvent(self, event):
        if self._pan_anchor is not None:
            self._pan += event.position() - self._pan_anchor
            self._pan_anchor = event.position()
            self.update()
        elif self._stroke_before is not None and event.buttons() & Qt.LeftButton:
            self._stroke(event)

    def mouseReleaseEvent(self, event):
        self._pan_anchor = None
        self._previous = None
        if event.button() == Qt.LeftButton and self._stroke_before is not None:
            before, self._stroke_before = self._stroke_before, None
            bounds = self._stroke_bounds.intersected(self.overlay.rect())
            if not bounds.isEmpty():
                self.undo_stack.push(MapStroke(self.overlay, before, bounds))


class MapResizeHandle(QWidget):
    MIN_CANVAS_HEIGHT = 140

    def __init__(self, canvas):
        super().__init__()
        self._canvas = canvas
        self._drag_start = None
        self.setObjectName('mapResizeHandle')
        self.setCursor(Qt.SizeVerCursor)
        self.setFixedHeight(14)
        self.setToolTip('拖动调整地图窗口高度')
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        grip = QFrame()
        grip.setObjectName('mapResizeGrip')
        grip.setFixedSize(44, 4)
        grip.setAttribute(Qt.WA_TransparentForMouseEvents)
        layout.addWidget(grip, 0, Qt.AlignCenter)

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self._drag_start = event.globalPosition().y(), self._canvas.height()

    def mouseMoveEvent(self, event):
        if self._drag_start is not None and event.buttons() & Qt.LeftButton:
            start_y, start_height = self._drag_start
            height = start_height + round(event.globalPosition().y() - start_y)
            self._canvas.setFixedHeight(max(self.MIN_CANVAS_HEIGHT, height))

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.LeftButton:
            self._drag_start = None


class MapWorkspaceScroll(QScrollArea):
    def sizeHint(self):
        return self.widget().sizeHint() if self.widget() else super().sizeHint()

    def eventFilter(self, watched, event):
        if watched is self.widget() and event.type() == QEvent.LayoutRequest:
            self.updateGeometry()
        return super().eventFilter(watched, event)


class NavigationPage(QWidget):
    STOP_TIMEOUT_MS = 10000

    def __init__(self, parent, maps_root, translate, launch_error, start_process, make_button):
        super().__init__(parent)
        self.setObjectName('navigationPage')
        self.maps_root = Path(maps_root)
        self._text = translate
        self._launch_error = launch_error
        self._start_process = start_process
        self._proc = None
        self._stage = None
        self._stopping = False
        self._preview = None
        self._preview_source = None
        self._map_visible = True
        self._edit_after_preview = False
        self._export_after_preview = False
        # Last navigation choices, preselected the next time 开启导航 asks.
        self._nav_motion_mode = 'omni'
        self._nav_sensor_mode = 'camera'
        self._make_button = make_button
        self._map_id = None
        self._ready = False

        page_layout = QVBoxLayout(self)
        page_layout.setContentsMargins(0, 0, 0, 0)
        page_layout.setSpacing(18)
        self.map_scroll = MapWorkspaceScroll()
        self.map_scroll.setObjectName('pageScroll')
        self.map_scroll.setWidgetResizable(True)
        self.map_scroll.setFrameShape(QFrame.NoFrame)
        self.map_scroll.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOn)
        map_content = QWidget()
        layout = QVBoxLayout(map_content)
        layout.setContentsMargins(28, 24, 28, 0)
        layout.setSpacing(18)
        title = QLabel('导航')
        title.setObjectName('pageTitle')
        title.setFont(QFont('Sans', 22, QFont.Bold))
        layout.addWidget(title)
        subtitle = QLabel('选择地图，完成建图、编辑、导出，再开启 RViz 导航。')
        subtitle.setObjectName('pageSubtitle')
        subtitle.setWordWrap(True)
        layout.addWidget(subtitle)

        workspace = QFrame()
        workspace.setObjectName('sensorCard')
        panel = QVBoxLayout(workspace)
        panel.setContentsMargins(20, 18, 20, 20)
        panel.setSpacing(12)
        heading = QLabel('地图工作区')
        heading.setObjectName('cardTitle')
        panel.addWidget(heading)
        description = QLabel('选择已有地图，或点 ＋ 新建地图文件夹。')
        description.setObjectName('cardCopy')
        panel.addWidget(description)

        picker = QHBoxLayout()
        self.maps = MapSelector()
        self.maps.setMinimumHeight(36)
        self.maps.setProperty('openflexSkipItemTranslation', True)
        self.maps.setToolTip('点击地图右侧的垃圾桶删除整个地图文件夹')
        self.maps.deleteRequested.connect(self._delete_map)
        self.add_map = make_button('＋', 'secondary')
        self.add_map.setFixedSize(38, 36)
        self.add_map.setToolTip('新建地图文件夹')
        self.add_map.clicked.connect(self._new)
        picker.addWidget(self.maps, 1)
        picker.addWidget(self.add_map)
        panel.addLayout(picker)

        actions = QHBoxLayout()
        self.start_mapping = make_button('建图', 'secondary')
        self.edit_map = make_button('编辑', 'secondary')
        self.export = make_button('导出', 'secondary')
        self.navigate = make_button('开启导航', 'primary')
        self.start_mapping.setToolTip('选择相机模式或雷达模式后开始建图，停止后自动导出地图')
        self.navigate.setToolTip('选择导航模式后打开 RViz 导航')
        for button, handler in (
            (self.start_mapping, self._start_mapping), (self.navigate, self._navigate),
            (self.edit_map, self._edit), (self.export, self._export),
        ):
            button.clicked.connect(handler)
            button.setMinimumWidth(96)
            actions.addWidget(button)
        self.show_map = make_button('显示地图', 'secondary')
        self.show_map.clicked.connect(lambda: self._set_map_visible(True))
        actions.addWidget(self.show_map)
        actions.addStretch()
        self.stop = make_button('停止', 'danger')
        self.stop.clicked.connect(self._stop)
        actions.addWidget(self.stop)
        panel.addLayout(actions)

        self.status = QLabel()
        self.status.setObjectName('statusText')
        self.status.setWordWrap(True)
        self.status.setProperty('openflexManagedTranslation', True)
        panel.addWidget(self.status)
        layout.addWidget(workspace)

        self.preview_card = QFrame()
        self.preview_card.setObjectName('sensorCard')
        review = QVBoxLayout(self.preview_card)
        review.setContentsMargins(20, 18, 20, 6)
        review.setSpacing(10)
        view_tools = QHBoxLayout()
        self.preview_heading = QLabel()
        self.preview_heading.setObjectName('cardTitle')
        self.preview_heading.setProperty('openflexManagedTranslation', True)
        view_tools.addWidget(self.preview_heading, 1)
        self.canvas = MapCanvas()
        for symbol, label, action in (
            ('−', '缩小', lambda: self.canvas.zoom_view(0.8)),
            ('+', '放大', lambda: self.canvas.zoom_view(1.25)),
            ('↶', '向左旋转', lambda: self.canvas.rotate_view(-90)),
            ('↷', '向右旋转', lambda: self.canvas.rotate_view(90)),
        ):
            button = make_button(symbol, 'secondary')
            button.setFixedSize(36, 34)
            button.setToolTip(label)
            button.setAccessibleName(self._text(label))
            button.clicked.connect(action)
            view_tools.addWidget(button)
        reset_view = make_button('', 'secondary')
        reset_view.setFixedSize(36, 34)
        reset_view.setIcon(QIcon.fromTheme(
            'view-refresh', self.style().standardIcon(QStyle.StandardPixmap.SP_BrowserReload)))
        reset_view.setToolTip('重置视图')
        reset_view.setAccessibleName(self._text('重置视图'))
        reset_view.clicked.connect(self.canvas.reset_view)
        view_tools.addWidget(reset_view)
        close_map = make_button('×', 'secondary')
        close_map.setFixedSize(36, 34)
        close_map.setToolTip('关闭地图')
        close_map.setAccessibleName(self._text('关闭地图'))
        close_map.clicked.connect(lambda: self._set_map_visible(False))
        view_tools.addWidget(close_map)
        review.addLayout(view_tools)
        review.addWidget(self.canvas, 1)
        self.edit_controls = QWidget()
        controls = QHBoxLayout(self.edit_controls)
        controls.setContentsMargins(0, 0, 0, 0)
        controls.addWidget(QLabel('画笔标记禁行区'))
        brush = QSpinBox()
        brush.setRange(1, 60)
        brush.setValue(5)
        brush.valueChanged.connect(lambda value: setattr(self.canvas, 'brush_size', value))
        controls.addWidget(brush)
        erase = QCheckBox('橡皮擦')
        erase.setToolTip('将区域设为白色可通行')
        erase.toggled.connect(lambda checked: setattr(self.canvas, 'erase', checked))
        controls.addWidget(erase)
        self.undo_button = make_button('', 'secondary')
        self.undo_button.setFixedSize(36, 34)
        self.undo_button.setIcon(QIcon.fromTheme(
            'edit-undo', self.style().standardIcon(QStyle.StandardPixmap.SP_ArrowBack)))
        self.undo_button.setAccessibleName(self._text('撤销'))
        self.undo_button.setToolTip('撤销上一笔（Ctrl+Z）')
        self.undo_button.clicked.connect(self.canvas.undo_stroke)
        undo_shortcut = QShortcut(QKeySequence.StandardKey.Undo, self)
        undo_shortcut.setContext(Qt.WidgetWithChildrenShortcut)
        undo_shortcut.activated.connect(self.undo_button.click)
        controls.addWidget(self.undo_button)
        controls.addStretch()
        review.addWidget(self.edit_controls)
        review.addWidget(MapResizeHandle(self.canvas))
        layout.addWidget(self.preview_card)
        self.map_scroll.setWidget(map_content)
        page_layout.addWidget(self.map_scroll)

        log_card = QFrame()
        log_card.setObjectName('runtimeLogCard')
        log_layout = QVBoxLayout(log_card)
        log_layout.setContentsMargins(15, 12, 15, 12)
        log_title = QLabel('导航日志')
        log_title.setObjectName('logTitle')
        log_layout.addWidget(log_title)
        self.log = QPlainTextEdit()
        self.log.setObjectName('navigationLog')
        self.log.setReadOnly(True)
        self.log.setMaximumBlockCount(3000)
        self.log.setFont(QFont('Monospace', 13))
        self.log.setMinimumHeight(110)
        log_layout.addWidget(self.log, 1)
        log_row = QHBoxLayout()
        scrollbar_width = self.map_scroll.verticalScrollBar().sizeHint().width()
        log_row.setContentsMargins(28, 0, 28 + scrollbar_width, 0)
        log_row.addWidget(log_card)
        page_layout.addLayout(log_row, 1)
        self.maps.currentTextChanged.connect(self._select)
        self.canvas.undo_stack.indexChanged.connect(self._sync)
        self.refresh_maps(generate_missing=False)

    @property
    def busy(self):
        return self._proc is not None

    @property
    def _dirty(self):
        return not self.canvas.undo_stack.isClean()

    def refresh_maps(self, selected=None, *, generate_missing=True):
        if self.busy:
            return
        names = map_folders(self.maps_root)
        selected = selected or self._map_id
        self.maps.blockSignals(True)
        self.maps.clear()
        self.maps.addItems(names)
        if selected in names:
            self.maps.setCurrentText(selected)
        self.maps.blockSignals(False)
        self._select(self.maps.currentText(), generate_missing=generate_missing)

    def _select(self, name, *, generate_missing=True):
        name = name or None
        if name != self._map_id and self._dirty and not self._discard_changes():
            self.maps.blockSignals(True)
            self.maps.setCurrentText(self._map_id)
            self.maps.blockSignals(False)
            return
        if name != self._map_id:
            self._map_id = name
            self._map_visible = True
            self._preview = None
            self.canvas.editable = False
            self.canvas.clear()
            self.status.setText(self._text('地图目录：{path}', path=str(self.maps_root)))
        self._ready = bool(name and map_ready(self.maps_root, name))
        if name and self._preview is None:
            map_yaml = Path(driving_map_yaml(self.maps_root, name))
            if map_yaml.is_file():
                self._load_preview(map_yaml)
            elif generate_missing and Path(map_paths(self.maps_root, name)['database']).is_file():
                self._generate_preview()
        self._sync()

    def _discard_changes(self):
        return QMessageBox.question(
            self, self._text('编辑地图'),
            self._text('当前标注还没导出。是否放弃这些标注？'),
            QMessageBox.Discard | QMessageBox.Cancel, QMessageBox.Cancel,
        ) == QMessageBox.Discard

    def _set_map_visible(self, visible):
        self._map_visible = visible
        self._sync()

    def _sync(self):
        selected = self._map_id is not None
        busy = self.busy
        has_preview = self._preview is not None
        map_visible = has_preview and self._map_visible
        editing = self.canvas.editable
        database_exists = selected and Path(
            map_paths(self.maps_root, self._map_id)['database']).is_file()
        self.maps.setEnabled(not busy)
        self.add_map.setEnabled(not busy)
        self.show_map.setVisible(has_preview and not map_visible)
        self.start_mapping.setEnabled(selected and not self._ready and not busy and not has_preview)
        self.edit_map.setEnabled(
            (self._stage == 'mapping' and not self._stopping)
            or (not busy and editing)
            or (not busy and not editing and (database_exists or has_preview)))
        edit_label = '退出编辑' if editing and self._stage != 'mapping' else '编辑'
        self.edit_map.setProperty('openflexSourceText', edit_label)
        self.edit_map.setText(self._text(edit_label))
        self.export.setEnabled(has_preview and editing and not busy)
        self.navigate.setEnabled(self._ready and not busy and not self._dirty)
        self.preview_card.setVisible(map_visible)
        self.preview_heading.setText(self._text('编辑地图' if editing else '预览地图'))
        self.edit_controls.setVisible(editing)
        self.undo_button.setEnabled(
            map_visible and editing and not busy and self.canvas.undo_stack.canUndo())
        self.stop.setVisible(busy)
        self.stop.setEnabled(not self._stopping)

    def _new(self):
        if self._dirty and not self._discard_changes():
            return
        try:
            name = reserve_map(self.maps_root)
        except OSError as exc:
            self.status.setText(str(exc))
            return
        self.canvas.undo_stack.clear()
        self.refresh_maps(name)
        self.status.setText(self._text('已创建地图文件夹 {name}。', name=name))

    def _delete_map(self, name):
        target = self.maps_root / str(name)
        if (self.busy or not re.fullmatch(r'[A-Za-z0-9_-]+', str(name)) or target.is_symlink()
                or not target.is_dir() or target.resolve().parent != self.maps_root.resolve()):
            return
        if QMessageBox.question(
                self, self._text('删除地图'), self._text('是否将 {name} 删掉？', name=name),
                QMessageBox.Yes | QMessageBox.Cancel, QMessageBox.Cancel) != QMessageBox.Yes:
            return
        try:
            shutil.rmtree(target)
        except OSError as exc:
            self.status.setText(str(exc))
            return
        if name == self._map_id:
            # The confirmation also covers unexported edits of the deleted map.
            self.canvas.undo_stack.clear()
            self.canvas.editable = False
            self.canvas.clear()
            self._map_id, self._preview, self._preview_source = None, None, None
        self.refresh_maps(self._map_id)
        self.status.setText(self._text('已删除地图 {name}。', name=name))

    def _navigate(self):
        name = self._map_id
        if not name or not map_ready(self.maps_root, name):
            self.status.setText(self._text('找不到可导航的地图。'))
            return
        modes = self._ask_navigation_modes()
        if modes is None:
            return
        mode, sensor = modes
        self._launch('navigation', name, f'motion_mode:={mode}', f'sensor_mode:={sensor}',
                     'exit_with_rviz:=true')

    def _mode_dialog(self, title, heading, rows, start_text, note=''):
        """Modal mode picker shared by 建图 and 开启导航.

        rows: (label, property, current value, options, enabled values or None),
        options: ((text, value, tooltip), (text, value, tooltip)). Returns the
        chosen value of each row, or None when cancelled.
        """
        dialog = QDialog(self)
        dialog.setObjectName('navigationModeDialog')
        dialog.setWindowTitle(self._text(title))
        dialog.setMinimumWidth(420)
        layout = QVBoxLayout(dialog)
        layout.setContentsMargins(24, 20, 24, 20)
        layout.setSpacing(16)
        heading_label = QLabel(self._text(heading))
        heading_label.setObjectName('cardTitle')
        layout.addWidget(heading_label)
        grid = QGridLayout()
        grid.setHorizontalSpacing(16)
        grid.setVerticalSpacing(12)
        layout.addLayout(grid)
        groups = []
        for row, (label_text, prop, current, options, enabled) in enumerate(rows):
            label = QLabel(self._text(label_text))
            label.setObjectName('cardCopy')
            grid.addWidget(label, row, 0)
            group, buttons = QButtonGroup(dialog), QHBoxLayout()
            buttons.setSpacing(0)
            for (text, value, tip), side in zip(options, ('left', 'right')):
                button = self._make_button(self._text(text), 'secondary')
                button.setObjectName('navigationModeButton')
                button.setCheckable(True)
                button.setChecked(value == current)
                button.setEnabled(enabled is None or value in enabled)
                button.setProperty(prop, value)
                button.setProperty('segmentSide', side)
                button.setToolTip(self._text(tip))
                button.setMinimumWidth(96)
                group.addButton(button)
                buttons.addWidget(button)
            buttons.addStretch(1)
            grid.addLayout(buttons, row, 1)
            groups.append((group, prop))
        if note:
            note_label = QLabel(note)
            note_label.setObjectName('cardCopy')
            note_label.setWordWrap(True)
            layout.addWidget(note_label)
        actions = QHBoxLayout()
        actions.addStretch(1)
        start = self._make_button(self._text(start_text), 'primary')
        start.setObjectName('modeDialogStart')
        cancel = self._make_button(self._text('取消'), 'secondary')
        cancel.setObjectName('modeDialogCancel')
        start.setDefault(True)
        start.clicked.connect(dialog.accept)
        cancel.clicked.connect(dialog.reject)
        actions.addWidget(start)
        actions.addWidget(cancel)
        layout.addLayout(actions)
        if dialog.exec() != QDialog.Accepted:
            return None
        return [group.checkedButton().property(prop) for group, prop in groups]

    def _ask_navigation_modes(self):
        """Ask for (motion_mode, sensor_mode) before navigating; None when cancelled."""
        # A lidar map has no camera data, so it only navigates in lidar mode.
        lidar_map = self._map_sensor_mode() == 'lidar'
        chosen = self._mode_dialog('开启导航', '选择导航模式', (
            ('运动方式', 'motionMode', self._nav_motion_mode, (
                ('朝前模式', 'heading_forward', '车头沿着导航路径行驶'),
                ('全向模式', 'omni', '导航时允许底盘横移'),
            ), None),
            ('定位方式', 'sensorMode', 'lidar' if lidar_map else self._nav_sensor_mode, (
                ('相机模式', 'camera', '相机加雷达重定位（当前默认）'),
                ('雷达模式', 'lidar', '只用雷达，不启动相机'),
            ), ('lidar',) if lidar_map else None),
        ), '开启导航', self._text('这张地图是雷达模式建的，只能用雷达模式导航。') if lidar_map else '')
        if chosen is None:
            return None
        self._nav_motion_mode, sensor = chosen
        if not lidar_map:
            self._nav_sensor_mode = sensor
        return self._nav_motion_mode, sensor

    def _map_sensor_mode(self):
        """Sensor mode the selected map was built with; None before it has a database."""
        paths = map_paths(self.maps_root, self._map_id)
        if not Path(paths['database']).is_file():
            return None
        try:
            return read_map_sensor_mode(paths)
        except (OSError, ValueError, yaml.YAMLError):
            return 'camera'

    def _ask_mapping_mode(self):
        """Ask how to build the map: 'camera', 'lidar', or None when cancelled."""
        recorded = self._map_sensor_mode()
        if recorded is None:
            note = self._text('雷达模式不启动相机，建好的地图只能用雷达模式导航。')
        else:
            # An existing database continues only with the sensors it was built with.
            label = '雷达模式' if recorded == 'lidar' else '相机模式'
            note = self._text('这张地图已经用{mode}建过，只能用{mode}继续建图。',
                              mode=self._text(label))
        chosen = self._mode_dialog('建图', '选择建图模式', (
            ('建图方式', 'mappingMode', recorded or 'camera', (
                ('相机模式', 'camera', '相机加雷达，建好的地图两种导航模式都能用'),
                ('雷达模式', 'lidar', '只用雷达，不启动相机；建好的地图只能用雷达模式导航'),
            ), None if recorded is None else (recorded,)),
        ), '开始建图', note)
        return None if chosen is None else chosen[0]

    def _start_mapping(self):
        sensor = self._ask_mapping_mode()
        if sensor is None:
            return
        try:
            check_mapping_sensor_mode(map_paths(self.maps_root, self._map_id), sensor)
        except (OSError, ValueError, RuntimeError, yaml.YAMLError) as exc:
            self.status.setText(str(exc))
            return
        self._preview = None
        self.canvas.clear()
        self._launch('mapping', self._map_id, f'sensor_mode:={sensor}')

    def _launch(self, stage, name, *extra):
        error = self._launch_error()
        if error:
            self.status.setText(error)
            self._sync()
            return
        self._start(stage, ['ros2', 'launch', 'openflex_rtabmap', f'{stage}.launch.py',
                            f'maps_root:={self.maps_root}', f'map_id:={name}', *extra])

    def _edit(self):
        if self._stage == 'mapping':
            self._stop()
        elif self.canvas.editable:
            self._exit_editing()
        elif self._preview is not None:
            self._enable_editing()
            self._sync()
        else:
            self._generate_preview(edit=True)

    def _load_preview(self, map_yaml):
        try:
            image, metadata = image_for_map(map_yaml)
            pixels = read_pgm(str(image))
            mask = load_annotation_mask(self.maps_root, self._map_id, pixels.shape)
            self.canvas.load(image, mask, negate=int(metadata.get('negate', 0)))
            self._preview = pixels, metadata
            self._preview_source = map_yaml
        except (OSError, ValueError, yaml.YAMLError) as exc:
            self.status.setText(str(exc))

    def _exit_editing(self):
        if self._dirty:
            if not self._discard_changes():
                return
            # Drop unexported strokes so the preview shows the map on disk.
            if self._preview_source is not None:
                self._load_preview(self._preview_source)
        self.canvas.editable = False
        self._map_visible = True
        self.status.setText(self._text('地图目录：{path}', path=str(self.maps_root)))
        self._sync()

    def _enable_editing(self):
        self.canvas.editable = True
        self._map_visible = True
        self.status.setText(self._text('用画笔标记未建好的区域，然后导出。'))

    def _generate_preview(self, *, edit=False, export=False):
        paths = map_paths(self.maps_root, self._map_id)
        database = Path(paths['database'])
        if not database.is_file() or not database.stat().st_size:
            self.status.setText(self._text('未生成建图数据库。'))
            return
        preview_directory = Path(paths['root']) / '.preview'
        try:
            preview_directory.mkdir(exist_ok=True)
            for suffix in ('.yaml', '.pgm'):
                (preview_directory / (self._map_id + suffix)).unlink(missing_ok=True)
        except OSError as exc:
            self.status.setText(str(exc))
            return
        paths['export'] = str(preview_directory)
        self._preview_yaml = preview_directory / f'{self._map_id}.yaml'
        self._edit_after_preview = edit
        self._export_after_preview = export
        self._start('preview', export_commands(paths)[0])

    def _export(self):
        try:
            # Reapply edits to the original map so undo can restore cells after export.
            finalize_map(self.maps_root, self._map_id, *self._preview, *self.canvas.edits())
        except (OSError, ValueError, yaml.YAMLError) as exc:
            self.status.setText(str(exc))
            return
        self._ready = True
        self.canvas.undo_stack.setClean()
        self.status.setText(self._text('地图 {name} 已导出，可打开 RViz 导航。', name=self._map_id))
        self._sync()

    def _start(self, stage, command):
        if self._proc is not None:
            return
        proc = QProcess(self)
        self._proc, self._stage = proc, stage
        self._stopping = False
        self._log_decoder = getincrementaldecoder('utf-8')(errors='replace')
        proc.setProcessChannelMode(QProcess.MergedChannels)
        proc.readyReadStandardOutput.connect(lambda: self._read_log(proc))
        proc.finished.connect(lambda code, status: self._finished(proc, code, status))
        proc.errorOccurred.connect(lambda error: self._error(proc, error))
        proc.started.connect(lambda: proc.setProperty('openflexProcessGroup', proc.processId()))
        text = '建图完成后点击停止，地图会自动导出。' if stage == 'mapping' else '正在运行。'
        self.status.setText(self._text(text))
        self._sync()
        self._start_process(proc, '导航', *command)

    def _read_log(self, proc, *, final=False):
        if self._proc is proc:
            text = self._log_decoder.decode(bytes(proc.readAllStandardOutput()), final=final)
            if text:
                scroll = self.log.verticalScrollBar()
                follow_tail = scroll.value() == scroll.maximum()
                cursor = QTextCursor(self.log.document())
                cursor.movePosition(QTextCursor.End)
                cursor.insertText(text)
                if follow_tail:
                    scroll.setValue(scroll.maximum())

    def _error(self, proc, error):
        if error == QProcess.FailedToStart:
            self._finished(proc, -1, QProcess.CrashExit)

    def _finished(self, proc, code, status):
        if self._proc is not proc:
            return
        self._read_log(proc, final=True)
        # A launch exception can exit before ROS cleans up every child.
        if (group := proc.property('openflexProcessGroup')) and group > 1:
            try:
                os.killpg(group, signal.SIGTERM)
            except OSError:
                pass
        stage, stopped = self._stage, self._stopping
        self._proc, self._stage = None, None
        self._stopping = False
        proc.deleteLater()
        succeeded = code == 0 and status == QProcess.NormalExit
        if stage == 'mapping' and (stopped or succeeded):
            # Show the finished map and export it at once, so it is ready for
            # navigation; 编辑 and 导出 are only needed to add annotations.
            self._generate_preview(export=True)
        elif stage == 'preview' and succeeded:
            self.status.setText(self._text('地图目录：{path}', path=str(self.maps_root)))
            self._load_preview(self._preview_yaml)
            if self._preview is not None and self._export_after_preview:
                self._export()
            elif self._preview is not None and self._edit_after_preview:
                self._enable_editing()
        elif succeeded or stopped:
            self.status.setText(self._text('已停止。'))
        else:
            self.status.setText(self._text('运行失败（退出码 {code}）。', code=code))
        self._sync()

    @staticmethod
    def _signal_process(proc, sig):
        pid = proc.processId()
        try:
            if pid > 1:
                if sig == signal.SIGINT:
                    os.kill(pid, sig)  # Let ros2 launch handle its children first.
                    return
                if os.getpgid(pid) == pid:
                    os.killpg(pid, sig)
                    return
        except OSError:
            pass
        proc.kill() if sig == signal.SIGKILL else proc.terminate()

    def _stop(self):
        if self._proc is None or self._stopping:
            return
        proc = self._proc
        self._stopping = True
        self._sync()
        self.status.setText(self._text('正在停止，请等待。'))
        self._signal_process(proc, signal.SIGINT)
        QTimer.singleShot(self.STOP_TIMEOUT_MS, lambda: self._kill_if_running(proc))

    def _kill_if_running(self, proc):
        if self._proc is proc:
            self._signal_process(proc, signal.SIGKILL)

    def shutdown(self):
        proc = self._proc
        if proc is None:
            return
        self._stage = None  # Do not start preview during application shutdown.
        self._stop()
        if self._proc is proc and not proc.waitForFinished(self.STOP_TIMEOUT_MS):
            self._kill_if_running(proc)
            proc.waitForFinished(2000)
