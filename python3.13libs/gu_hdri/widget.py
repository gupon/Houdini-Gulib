"""Generic PySide6 HDRI browser widget. No DCC imports, never writes to the library.

    from gu_hdri import widget
    w = widget.HdriBrowser(on_apply=lambda item, path: print(path))

`on_apply(item, path)` is called on click; `path` is low or full per the
"Use Full" toggle. A DCC adapter may pass `target_text()` -> str to show
where the texture will go.
"""

import os
import subprocess
import sys
import threading

from PySide6 import QtCore, QtGui, QtWidgets

from . import core

Qt = QtCore.Qt
ItemRole = Qt.UserRole + 1
ALL_LIBRARIES = "All Libraries"

SORT_KEYS = (
    ("Name", "name"),
    ("Temperature", "cct"),
    ("Dynamic Range", "dynamic_range"),
    ("Mean EV", "ev_mean"),
    ("Key Light", "sun_ratio"),
    ("Resolution", "width"),
)

# filter fields: key, label, unit, min, max, step, decimals
FILTERS = (
    ("cct", "Temperature", "K", 1000, 20000, 100, 0),
    ("dynamic_range", "Dynamic Range", "EV", 0, 40, 0.5, 1),
    ("ev_mean", "Mean", "EV", -20, 20, 0.5, 1),
    ("sun_ratio", "Key Light", "%", 0, 100, 1, 0),
    ("width", "Width", "px", 0, 32768, 1024, 0),
)


def display_name(name):
    return name.replace("_", " ")


def cct_swatch_color(kelvin):
    """Exaggerated warm/cool color for small swatches: hue by side of 6500K, saturation by mired distance."""
    delta = 1e6 / kelvin - 1e6 / 6500.0          # mired: + warm, - cool
    reach = 150.0 if delta > 0 else 100.0         # cool side has less mired range
    sat = min(1.0, abs(delta) / reach) ** 0.7 * 0.9
    hue = 30.0 if delta > 0 else 210.0
    return QtGui.QColor.fromHsvF(hue / 360.0, sat, 1.0)


def kelvin_to_qcolor(kelvin):
    """Rough blackbody color for a swatch (Tanner Helland approximation)."""
    import math
    t = max(1000.0, min(40000.0, kelvin)) / 100.0
    if t <= 66:
        r = 255.0
        g = 99.4708025861 * math.log(t) - 161.1195681661
        b = 0.0 if t <= 19 else 138.5177312231 * math.log(t - 10) - 305.0447927307
    else:
        r = 329.698727446 * ((t - 60) ** -0.1332047592)
        g = 288.1221695283 * ((t - 60) ** -0.0755148492)
        b = 255.0
    clamp = lambda v: int(max(0, min(255, v)))
    return QtGui.QColor(clamp(r), clamp(g), clamp(b))


def reveal_in_explorer(path):
    if sys.platform == "win32":
        subprocess.Popen(["explorer", "/select,", os.path.normpath(path)])
    elif sys.platform == "darwin":
        subprocess.Popen(["open", "-R", path])
    else:
        subprocess.Popen(["xdg-open", os.path.dirname(path)])


# ---------------------------------------------------------------- thumbnail loader

class ThumbLoader(QtCore.QObject):
    """Loads thumbnail QImages on a Python thread (files may sit on a NAS)."""

    loaded = QtCore.Signal(str, QtGui.QImage)

    def __init__(self, paths):
        super().__init__()
        self.paths = paths
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()

    def _run(self):
        for path in self.paths:
            if self._stop.is_set():
                return
            image = QtGui.QImage(path)
            if not self._stop.is_set():
                self.loaded.emit(path, image)


# ---------------------------------------------------------------- model

class Header(object):
    """Section row that starts a library group in the grid."""
    __slots__ = ("library",)

    def __init__(self, library):
        self.library = library

    @property
    def name(self):
        return self.library


def is_header(obj):
    return isinstance(obj, Header)


class ItemModel(QtCore.QAbstractListModel):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.items = []       # core.Item rows followed by Header rows
        self._rows = {}

    def set_items(self, items):
        self.beginResetModel()
        libraries = sorted({it.library for it in items}, key=str.lower)
        self.items = list(items) + [Header(lib) for lib in libraries]
        self._rows = {}
        for i, item in enumerate(self.items):
            if not is_header(item) and item.thumb:
                self._rows.setdefault(item.thumb, []).append(i)
        self.endResetModel()

    def flags(self, index):
        if index.isValid() and is_header(self.items[index.row()]):
            return Qt.ItemIsEnabled
        return super().flags(index)

    def refresh_thumb(self, thumb_path):
        for row in self._rows.get(thumb_path, ()):
            idx = self.index(row)
            self.dataChanged.emit(idx, idx)

    def rowCount(self, parent=QtCore.QModelIndex()):
        return 0 if parent.isValid() else len(self.items)

    def data(self, index, role=Qt.DisplayRole):
        if not index.isValid():
            return None
        item = self.items[index.row()]
        if role == Qt.DisplayRole:
            return display_name(item.name)
        if role == ItemRole:
            return item
        if role == Qt.ToolTipRole and not is_header(item):
            return tooltip_for(item)
        return None


def tooltip_for(item):
    lines = ["<b>{}</b>  <span style='color:#999'>{}</span>".format(display_name(item.name), item.library)]
    if item.meta:
        lines.append("{} x {}".format(item.get("width"), item.get("height")))
        for key, label, unit, fmt in core.FIELDS:
            value = item.get(key)
            if key != "width" and value is not None:
                lines.append("{}: {} {}".format(label, fmt.format(value), unit))
    else:
        lines.append("<span style='color:#c96'>no metadata (run gu_hdri.build)</span>")
    missing = [role for role in (core.LOW, core.FULL) if not getattr(item, role)]
    if missing:
        lines.append("<span style='color:#c96'>missing: {}</span>".format(", ".join(missing)))
    return "<br>".join(lines)


class FilterProxy(QtCore.QSortFilterProxyModel):
    """Filters items; when showing all libraries, groups them under Header rows.

    Always sorted ascending by Qt; `desc` flips only the in-group order.
    """

    def __init__(self, parent=None):
        super().__init__(parent)
        self.words = []
        self.library = None
        self.ranges = {}          # key -> (lo, hi)
        self.sort_key = "name"
        self.desc = False
        self.counts = {}          # library -> visible item count
        self.setDynamicSortFilter(False)

    group = True              # group by library when showing all libraries

    @property
    def grouped(self):
        return self.group and self.library is None

    @property
    def item_count(self):
        return sum(self.counts.values())

    def update_filter(self, text, library, ranges):
        self.words = text.lower().split()
        self.library = library
        self.ranges = ranges
        counts = {}
        for item in self.sourceModel().items:
            if not is_header(item) and self._accept_item(item):
                counts[item.library] = counts.get(item.library, 0) + 1
        self.counts = counts
        self.invalidate()
        self.sort(0, Qt.AscendingOrder)

    def filterAcceptsRow(self, row, parent):
        item = self.sourceModel().items[row]
        if is_header(item):
            return self.grouped and self.counts.get(item.library, 0) > 0
        return self._accept_item(item)

    def _accept_item(self, item):
        if self.library and item.library != self.library:
            return False
        if self.words:
            hay = (item.name + " " + display_name(item.name) + " " + item.library).lower()
            if not all(w in hay for w in self.words):
                return False
        for key, (lo, hi) in self.ranges.items():
            value = item.get(key)
            if value is None or value < lo or value > hi:
                return False
        return True

    def lessThan(self, left, right):
        a = left.data(ItemRole)
        b = right.data(ItemRole)
        if self.grouped:
            la, lb = a.library.lower(), b.library.lower()
            if la != lb:
                return la < lb            # groups always A-Z
            if is_header(a) or is_header(b):
                return is_header(a) and not is_header(b)
        return self._item_less(a, b)

    def _item_less(self, a, b):
        key = self.sort_key
        if key in ("name", "library"):
            ka = (a.library.lower(), a.name.lower()) if key == "library" else a.name.lower()
            kb = (b.library.lower(), b.name.lower()) if key == "library" else b.name.lower()
        else:
            ka, kb = a.get(key), b.get(key)
            if ka is None or kb is None:  # unknown values last
                return ka is not None and kb is None
        return kb < ka if self.desc else ka < kb


# ---------------------------------------------------------------- delegate

class ThumbDelegate(QtWidgets.QStyledItemDelegate):
    PAD = 4

    def __init__(self, parent=None):
        super().__init__(parent)
        self.thumb_width = 192
        self.line_h = 16
        self.images = {}      # thumb path -> QImage (from loader)
        self._pixmaps = {}    # thumb path -> QPixmap (made on paint, GUI thread)

    def clear(self):
        self.images.clear()
        self._pixmaps.clear()

    def size_for(self):
        return QtCore.QSize(self.thumb_width + self.PAD * 2, self.thumb_width // 2 + self.line_h * 2 + 4 + self.PAD * 2)

    def sizeHint(self, option, index):
        if is_header(index.data(ItemRole)):
            # full row width so the next item wraps to a new line
            view = self.parent().view
            width = view.viewport().width() - view.spacing() * 2 - 1
            return QtCore.QSize(max(width, 50), int(self.line_h * 1.8))
        return self.size_for()

    def _paint_header(self, painter, option, index, header):
        rect = option.rect.adjusted(self.PAD, 0, -self.PAD, 0)
        pal = option.palette
        font = QtGui.QFont(painter.font())
        font.setBold(True)
        painter.setFont(font)
        painter.setPen(pal.color(QtGui.QPalette.Text))
        fm = painter.fontMetrics()
        text_rect = rect.adjusted(0, 0, 0, -2)
        painter.drawText(text_rect, Qt.AlignLeft | Qt.AlignBottom, header.library)
        x = rect.left() + fm.horizontalAdvance(header.library) + 8

        count = index.model().counts.get(header.library, 0)
        font.setBold(False)
        painter.setFont(font)
        dim = QtGui.QColor(pal.color(QtGui.QPalette.Text))
        dim.setAlpha(120)
        painter.setPen(dim)
        count_text = str(count)
        painter.drawText(QtCore.QRect(x, text_rect.top(), rect.right() - x, text_rect.height()),
                         Qt.AlignLeft | Qt.AlignBottom, count_text)
        x += painter.fontMetrics().horizontalAdvance(count_text) + 10

        y = text_rect.bottom() - fm.descent() - fm.xHeight() // 2
        painter.setPen(QtGui.QPen(dim, 1))
        painter.drawLine(x, y, rect.right(), y)

    def _pixmap(self, item):
        if not item.thumb:
            return None
        pm = self._pixmaps.get(item.thumb)
        if pm is None:
            image = self.images.get(item.thumb)
            if image is None:
                return None
            pm = QtGui.QPixmap.fromImage(image)
            self._pixmaps[item.thumb] = pm
        return pm

    def paint(self, painter, option, index):
        item = index.data(ItemRole)
        painter.save()
        if is_header(item):
            self._paint_header(painter, option, index, item)
            painter.restore()
            return
        painter.setRenderHint(QtGui.QPainter.SmoothPixmapTransform)
        rect = option.rect.adjusted(self.PAD, self.PAD, -self.PAD, -self.PAD)
        pal = option.palette

        selected = option.state & QtWidgets.QStyle.State_Selected
        if selected:
            painter.fillRect(option.rect, pal.highlight())
        elif option.state & QtWidgets.QStyle.State_MouseOver:
            painter.fillRect(option.rect, pal.midlight())

        img_rect = QtCore.QRect(rect.left(), rect.top(), rect.width(), rect.width() // 2)
        pm = self._pixmap(item)
        if pm is not None and not pm.isNull():
            scaled = pm.size().scaled(img_rect.size(), Qt.KeepAspectRatio)
            target = QtCore.QRect(QtCore.QPoint(0, 0), scaled)
            target.moveCenter(img_rect.center())
            painter.drawPixmap(target, pm)
        else:
            painter.fillRect(img_rect, QtGui.QColor(40, 40, 40))
            painter.setPen(pal.color(QtGui.QPalette.Mid))
            painter.drawText(img_rect, Qt.AlignCenter, "..." if item.thumb else "no thumb")

        text_color = pal.color(QtGui.QPalette.HighlightedText if selected else QtGui.QPalette.Text)
        painter.setPen(text_color)
        name_rect = QtCore.QRect(rect.left(), img_rect.bottom() + 2, rect.width(), self.line_h)
        painter.drawText(name_rect, Qt.AlignLeft | Qt.AlignVCenter,
                         painter.fontMetrics().elidedText(display_name(item.name), Qt.ElideMiddle, rect.width()))

        if item.meta:
            info_rect = QtCore.QRect(rect.left(), name_rect.bottom() + 1, rect.width(), self.line_h)
            cct = item.get("cct")
            x = info_rect.left()
            if cct:
                dot = max(7, int(self.line_h * 0.45))
                color = cct_swatch_color(cct)
                painter.setRenderHint(QtGui.QPainter.Antialiasing)
                painter.setBrush(color)
                painter.setPen(QtGui.QPen(color.darker(170), 1))
                painter.drawEllipse(QtCore.QRect(x, info_rect.center().y() - dot // 2, dot, dot))
                x += dot + 7
            small = QtGui.QFont(painter.font())
            if small.pointSizeF() > 0:
                small.setPointSizeF(small.pointSizeF() * 0.85)
            elif small.pixelSize() > 0:
                small.setPixelSize(max(8, int(small.pixelSize() * 0.85)))
            painter.setFont(small)
            dim = QtGui.QColor(text_color)
            dim.setAlpha(160)
            painter.setPen(dim)
            parts = []
            if cct:
                parts.append("{:.0f}K".format(cct))
            parts.append("{:.1f}EV".format(item.get("dynamic_range", 0.0)))
            if item.get("sun_ratio", 0) >= 10:
                parts.append("key {:.0f}%".format(item.get("sun_ratio")))
            text_w = info_rect.right() - x
            painter.drawText(QtCore.QRect(x, info_rect.top(), text_w, info_rect.height()), Qt.AlignLeft | Qt.AlignVCenter,
                             painter.fontMetrics().elidedText("  ".join(parts), Qt.ElideRight, text_w))
        painter.restore()


# ---------------------------------------------------------------- view

class GridView(QtWidgets.QListView):
    """Icon grid that re-lays out on resize (header rows track the width)."""

    resized = QtCore.Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setViewMode(QtWidgets.QListView.IconMode)
        self.setResizeMode(QtWidgets.QListView.Adjust)
        self.setMovement(QtWidgets.QListView.Static)
        self.setUniformItemSizes(False)
        self.setSpacing(3)
        self.setMouseTracking(True)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOn)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.setSelectionMode(QtWidgets.QAbstractItemView.SingleSelection)

    left_margin = 0

    def set_left_margin(self, px):
        # shifts the viewport; the widget size stays, so no resize loop
        if px != self.left_margin:
            self.left_margin = px
            self.setViewportMargins(px, 0, 0, 0)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.resized.emit()


# ---------------------------------------------------------------- roots dialog

class RootsDialog(QtWidgets.QDialog):
    def __init__(self, roots, parent=None):
        super().__init__(parent)
        self.setWindowTitle("HDRI Library Roots")
        self.resize(560, 260)

        self.list = QtWidgets.QListWidget()
        self.list.addItems([r.replace("/", os.sep) for r in roots])
        add_btn = QtWidgets.QPushButton("Add...")
        remove_btn = QtWidgets.QPushButton("Remove")
        add_btn.clicked.connect(self._add)
        remove_btn.clicked.connect(lambda: [self.list.takeItem(self.list.row(i)) for i in self.list.selectedItems()])

        note = QtWidgets.QLabel("Each root holds libraries laid out as  <Library>/full · low · thumb")
        note.setEnabled(False)

        side = QtWidgets.QVBoxLayout()
        side.addWidget(add_btn)
        side.addWidget(remove_btn)
        side.addStretch()
        top = QtWidgets.QHBoxLayout()
        top.addWidget(self.list, 1)
        top.addLayout(side)

        buttons = QtWidgets.QDialogButtonBox(QtWidgets.QDialogButtonBox.Ok | QtWidgets.QDialogButtonBox.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)

        lay = QtWidgets.QVBoxLayout(self)
        lay.addLayout(top, 1)
        lay.addWidget(note)
        lay.addWidget(buttons)

    def _add(self):
        path = QtWidgets.QFileDialog.getExistingDirectory(self, "Add HDRI library root")
        if path:
            self.list.addItem(os.path.normpath(path))

    def roots(self):
        return [self.list.item(i).text() for i in range(self.list.count())]


# ---------------------------------------------------------------- range filter row

class RangeFilter(QtWidgets.QWidget):
    changed = QtCore.Signal()

    def __init__(self, key, label, unit, lo, hi, step, decimals, parent=None):
        super().__init__(parent)
        self.key = key
        self.enable = QtWidgets.QCheckBox(label)
        self.lo = QtWidgets.QDoubleSpinBox()
        self.hi = QtWidgets.QDoubleSpinBox()
        for box, value in ((self.lo, lo), (self.hi, hi)):
            box.setRange(lo, hi)
            box.setSingleStep(step)
            box.setDecimals(decimals)
            box.setValue(value)
            box.setSuffix(" " + unit)
            box.setEnabled(False)
            box.valueChanged.connect(self.changed)
        self.enable.toggled.connect(self._toggled)
        lay = QtWidgets.QHBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.addWidget(self.enable)   # width and gap after it are set by the panel
        lay.addWidget(self.lo)
        lay.addWidget(QtWidgets.QLabel("–"))
        lay.addWidget(self.hi)
        lay.addStretch(1)   # keep values next to their label

    def _toggled(self, on):
        self.lo.setEnabled(on)
        self.hi.setEnabled(on)
        self.changed.emit()

    def value(self):
        if not self.enable.isChecked():
            return None
        return self.lo.value(), self.hi.value()

    def set_from(self, lo, hi):
        self.lo.setValue(lo)
        self.hi.setValue(hi)


# ---------------------------------------------------------------- main widget

class HdriBrowser(QtWidgets.QWidget):
    def __init__(self, config=None, on_apply=None, target_text=None, parent=None):
        super().__init__(parent)
        self.config = config or core.Config()
        self.on_apply = on_apply
        self.target_text = target_text
        self.loader = None
        self._settings = QtCore.QSettings("gupon", "gu_hdri_browser")
        # the host style puts a wide gap between box and label; keep its look, narrow the gap
        indicator = self.style().pixelMetric(QtWidgets.QStyle.PM_IndicatorWidth, None, self)
        self.setStyleSheet("QCheckBox {{ spacing: {}px; }}".format(max(4, indicator // 4)))

        # toolbar
        roots_btn = QtWidgets.QToolButton()
        roots_btn.setText("Add Library")
        roots_btn.setToolTip("Add or remove library root folders")
        roots_btn.clicked.connect(self.edit_roots)
        rescan_btn = QtWidgets.QToolButton()
        rescan_btn.setText("Rescan")
        rescan_btn.clicked.connect(self.rescan)

        self.library_combo = QtWidgets.QComboBox()
        self.library_combo.setSizeAdjustPolicy(QtWidgets.QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.library_combo.setMinimumContentsLength(8)
        self.library_combo.currentIndexChanged.connect(self._apply_sort)

        self.search = QtWidgets.QLineEdit()
        self.search.setPlaceholderText("Filter by name")
        self.search.setClearButtonEnabled(True)
        self.search.textChanged.connect(self._apply_filter)

        self.filters_btn = QtWidgets.QToolButton()
        self.filters_btn.setText("Filters")
        self.filters_btn.setCheckable(True)

        self.use_full = QtWidgets.QCheckBox("Use Full Size")
        self.use_full.setToolTip("Click applies the full-size file instead of the low one")
        self.use_full.setChecked(bool(self.config.data.get("use_full")))
        self.use_full.toggled.connect(self._use_full_changed)

        self.sort_combo = QtWidgets.QComboBox()
        for label, key in SORT_KEYS:
            self.sort_combo.addItem(label, key)
        self.sort_desc = QtWidgets.QToolButton()
        self.sort_desc.setCheckable(True)
        self.sort_desc.setToolTip("Descending")
        self.group_btn = QtWidgets.QCheckBox("Group by Library")
        self.group_btn.setChecked(True)
        self.group_btn.setToolTip("Group by library (All Libraries only). "
                                  "Turns on for Name sort, off for value sorts.")
        self.sort_combo.currentIndexChanged.connect(self._sort_key_changed)
        self.sort_desc.toggled.connect(self._apply_sort)
        self.group_btn.toggled.connect(self._apply_sort)

        self.size_slider = QtWidgets.QSlider(Qt.Horizontal)
        self.size_slider.setRange(96, 512)
        self.size_slider.setMinimumWidth(80)
        self.size_slider.setMaximumWidth(250)
        self.size_slider.setToolTip("Thumbnail size (snaps so columns fill the width)")
        self.size_slider.valueChanged.connect(self._fit_columns)

        # row 1: library roots / row 2: browse (left) + view toggles (right)
        # combo and search share their space 2:3 by stretch, each with a cap
        self.library_combo.setSizePolicy(QtWidgets.QSizePolicy.Ignored, QtWidgets.QSizePolicy.Fixed)
        self.library_combo.setMinimumWidth(150)
        self.library_combo.setMaximumWidth(280)
        self.search.setSizePolicy(QtWidgets.QSizePolicy.Ignored, QtWidgets.QSizePolicy.Fixed)
        self.search.setMinimumWidth(120)
        self.search.setMaximumWidth(420)
        self.sort_combo.setMaximumWidth(170)
        bar = QtWidgets.QHBoxLayout()
        bar.addWidget(roots_btn)
        bar.addWidget(rescan_btn)
        bar.addStretch(1)
        bar2 = QtWidgets.QHBoxLayout()
        bar2.addWidget(self.library_combo, 2)
        bar2.addWidget(self.search, 3)
        bar2.addWidget(self.filters_btn)
        bar2.addSpacing(12)
        bar2.addWidget(self.group_btn)
        bar2.addStretch(0)   # takes space only after combo/search reach their max width
        bar2.addSpacing(12)
        bar2.addWidget(QtWidgets.QLabel("Sort"))
        bar2.addWidget(self.sort_combo)
        bar2.addWidget(self.sort_desc)

        # filters panel
        self.filter_panel = QtWidgets.QWidget()
        grid = QtWidgets.QGridLayout(self.filter_panel)
        grid.setContentsMargins(indicator, 4, indicator, 4)   # one checkbox wide
        grid.setHorizontalSpacing(24)
        self.range_filters = []
        for i, spec in enumerate(FILTERS):
            rf = RangeFilter(*spec)
            rf.changed.connect(self._apply_filter)
            grid.addWidget(rf, i // 2, i % 2)
            self.range_filters.append(rf)
        # align columns: every label and value box gets the widest one's width
        label_w = max(rf.enable.sizeHint().width() for rf in self.range_filters)
        box_w = max(box.sizeHint().width() for rf in self.range_filters for box in (rf.lo, rf.hi))
        for rf in self.range_filters:
            rf.enable.setMinimumWidth(label_w)
            rf.layout().insertSpacing(1, indicator * 3)
            rf.lo.setMinimumWidth(box_w)
            rf.hi.setMinimumWidth(box_w)
        presets = QtWidgets.QHBoxLayout()
        presets.addWidget(QtWidgets.QLabel("Presets:"))
        for label, fn in (("Warm", lambda: self._preset("cct", 1000, 4500)),
                          ("Neutral", lambda: self._preset("cct", 4500, 7000)),
                          ("Cool", lambda: self._preset("cct", 7000, 20000)),
                          ("Strong key", lambda: self._preset("sun_ratio", 20, 100)),
                          ("Soft", lambda: self._preset("sun_ratio", 0, 5)),
                          ("Clear", self._clear_filters)):
            b = QtWidgets.QPushButton(label)
            b.setFlat(True)
            b.clicked.connect(fn)
            presets.addWidget(b)
        presets.addStretch()
        grid.addLayout(presets, (len(FILTERS) + 1) // 2, 0, 1, 2)
        self.filter_panel.setVisible(False)
        self.filters_btn.toggled.connect(self.filter_panel.setVisible)

        # grid view
        self.model = ItemModel(self)
        self.proxy = FilterProxy(self)
        self.proxy.setSourceModel(self.model)
        self.delegate = ThumbDelegate(self)
        self.view = GridView()
        self.view.setModel(self.proxy)
        self.view.setItemDelegate(self.delegate)
        self.view.clicked.connect(self._clicked)
        self.view.doubleClicked.connect(self._double_clicked)
        self.view.setContextMenuPolicy(Qt.CustomContextMenu)
        self.view.customContextMenuRequested.connect(self._context_menu)
        self.view.resized.connect(self._fit_columns)

        # status
        self.status = QtWidgets.QLabel()
        self.target_label = QtWidgets.QLabel()
        self.target_label.setAlignment(Qt.AlignCenter)
        self.target_label.setSizePolicy(QtWidgets.QSizePolicy.Ignored, QtWidgets.QSizePolicy.Preferred)
        # three equal columns so the target sits at the true center:
        # count + toggle (left) | target (center) | size slider (right)
        left = QtWidgets.QHBoxLayout()
        left.addWidget(self.status)
        left.addSpacing(self.fontMetrics().averageCharWidth() * 2)
        left.addWidget(self.use_full)
        left.addStretch(1)
        right = QtWidgets.QHBoxLayout()
        right.addStretch(1)
        right.addWidget(self.size_slider, 100)   # grows to its max width first
        status_bar = QtWidgets.QGridLayout()
        status_bar.addLayout(left, 0, 0)
        status_bar.addWidget(self.target_label, 0, 1)
        status_bar.addLayout(right, 0, 2)
        for col in range(3):
            status_bar.setColumnStretch(col, 1)

        lay = QtWidgets.QVBoxLayout(self)
        lay.setContentsMargins(4, 4, 4, 4)
        lay.addLayout(bar)
        lay.addLayout(bar2)
        lay.addWidget(self.filter_panel)
        lay.addWidget(self.view, 1)
        lay.addLayout(status_bar)

        self._target_timer = QtCore.QTimer(self)
        self._target_timer.timeout.connect(self._update_target)
        if target_text:
            self._target_timer.start(500)

        self._restore_settings()
        QtCore.QTimer.singleShot(0, self.rescan)

    # -- settings

    def _restore_settings(self):
        s = self._settings
        self.size_slider.setValue(int(s.value("thumb_size", 192)))
        self._fit_columns()
        idx = self.sort_combo.findData(s.value("sort_key", "name"))
        self.sort_combo.setCurrentIndex(max(0, idx))
        self.sort_desc.setChecked(s.value("sort_desc", "false") in (True, "true"))
        self.group_btn.setChecked(True)   # always start grouped
        self._last_library = s.value("library", ALL_LIBRARIES)

    def _save_settings(self):
        s = self._settings
        s.setValue("thumb_size", self.size_slider.value())
        s.setValue("sort_key", self.sort_combo.currentData())
        s.setValue("sort_desc", self.sort_desc.isChecked())
        s.setValue("library", self.library_combo.currentText())

    def _use_full_changed(self, on):
        self.config.data["use_full"] = bool(on)
        self.config.save()
        self._update_status()

    # -- actions

    def edit_roots(self):
        dlg = RootsDialog(self.config.roots, self)
        if dlg.exec():
            self.config.roots = dlg.roots()
            self.config.save()
            self.rescan()

    def rescan(self):
        if self.loader is not None:
            self.loader.stop()
        items = core.scan(self.config.roots)
        self.delegate.clear()
        self.model.set_items(items)

        current = self.library_combo.currentText() or self._last_library
        libs = sorted({it.library for it in items}, key=str.lower)
        self.library_combo.blockSignals(True)
        self.library_combo.clear()
        self.library_combo.addItem(ALL_LIBRARIES)
        self.library_combo.addItems(libs)
        self.library_combo.setCurrentIndex(max(0, self.library_combo.findText(current)))
        self.library_combo.blockSignals(False)

        self._apply_sort()

        # load thumbnails in display order so visible ones arrive first
        ordered = [self.proxy.index(r, 0).data(ItemRole) for r in range(self.proxy.rowCount())]
        ordered += items
        paths = list(dict.fromkeys(it.thumb for it in ordered if not is_header(it) and it.thumb))
        self.loader = ThumbLoader(paths)
        self.loader.loaded.connect(self._on_thumb, Qt.QueuedConnection)

        if not self.config.roots:
            self.status.setText("No library roots yet. Click 'Roots...' to add one.")

    def _on_thumb(self, path, image):
        self.delegate.images[path] = image
        self.model.refresh_thumb(path)

    def _apply_filter(self, *args):
        ranges = {}
        for rf in self.range_filters:
            value = rf.value()
            if value is not None:
                ranges[rf.key] = value
        lib = self.library_combo.currentText()
        self.proxy.update_filter(self.search.text(), None if lib in ("", ALL_LIBRARIES) else lib, ranges)
        self.view.doItemsLayout()
        self._update_status()

    def _sort_key_changed(self, *args):
        # name sort reads best in groups; value sorts compare across libraries
        self.group_btn.blockSignals(True)
        self.group_btn.setChecked(self.sort_combo.currentData() == "name")
        self.group_btn.blockSignals(False)
        self._apply_sort()

    def _apply_sort(self, *args):
        self.proxy.group = self.group_btn.isChecked()
        self.group_btn.setEnabled(self.library_combo.currentText() in ("", ALL_LIBRARIES))
        self.proxy.sort_key = self.sort_combo.currentData()
        self.proxy.desc = self.sort_desc.isChecked()
        self.sort_desc.setText("↓" if self.proxy.desc else "↑")
        self._apply_filter()

    def _preset(self, key, lo, hi):
        self.filters_btn.setChecked(True)
        for rf in self.range_filters:
            if rf.key == key:
                rf.set_from(lo, hi)
                rf.enable.setChecked(True)
        self._apply_filter()

    def _clear_filters(self):
        for rf in self.range_filters:
            rf.enable.setChecked(False)
        self.search.clear()

    def _fit_columns(self, *args):
        """Snap the cell width so a whole number of columns fills the view (slider = wanted size)."""
        pad = ThumbDelegate.PAD
        avail = self.view.viewport().width() + self.view.left_margin - 1
        columns = max(1, int(round((avail - 3) / float(self.size_slider.value() + pad * 2 + 3))))
        # pick the spacing that leaves the smallest leftover, so left/right margins match
        best = None
        for spacing in range(2, 7):
            cell = (avail - (columns + 1) * spacing) // columns
            rest = avail - (columns + 1) * spacing - columns * cell
            if best is None or rest < best[0]:
                best = (rest, spacing, cell)
        rest, spacing, cell = best
        if self.view.spacing() != spacing:
            self.view.setSpacing(spacing)
        self.view.set_left_margin(rest // 2)   # split the leftover pixels between both sides
        self.delegate.thumb_width = max(32, cell - pad * 2)
        self.delegate.line_h = self.view.fontMetrics().height() + 2
        self.view.doItemsLayout()

    def _update_status(self, extra=None):
        total = sum(1 for it in self.model.items if not is_header(it))
        text = "{} / {} HDRIs".format(self.proxy.item_count, total)
        if extra:
            text += "  ·  " + extra
        self.status.setText(text)

    def _update_target(self):
        try:
            text = self.target_text() or ""
        except Exception as exc:
            text = str(exc)
        self.target_label.setToolTip(text)
        fm = self.target_label.fontMetrics()
        self.target_label.setText(fm.elidedText(text, Qt.ElideMiddle, max(0, self.target_label.width())))

    def apply(self, item, use_full=None):
        if item is None or is_header(item) or self.on_apply is None:
            return
        full = self.use_full.isChecked() if use_full is None else use_full
        path = item.path(full)
        try:
            message = self.on_apply(item, path)
            self._update_status(message or "applied " + item.name)
        except Exception as exc:
            self._update_status("error: {}".format(exc))
        self._update_target()

    def _double_clicked(self, index):
        # double-click a library header -> show only that library
        obj = index.data(ItemRole)
        if is_header(obj):
            self.library_combo.setCurrentIndex(max(0, self.library_combo.findText(obj.library)))
            self.view.scrollToTop()

    def _clicked(self, index):
        self.apply(index.data(ItemRole))

    def _context_menu(self, pos):
        index = self.view.indexAt(pos)
        if not index.isValid():
            return
        item = index.data(ItemRole)
        if is_header(item):
            return
        menu = QtWidgets.QMenu(self)
        menu.addAction("Apply Low", lambda: self.apply(item, False)).setEnabled(bool(item.low))
        menu.addAction("Apply Full", lambda: self.apply(item, True)).setEnabled(bool(item.full))
        menu.addSeparator()
        path = item.path(self.use_full.isChecked())
        menu.addAction("Copy Path", lambda: QtWidgets.QApplication.clipboard().setText(path))
        menu.addAction("Show in Explorer", lambda: reveal_in_explorer(path))
        menu.exec(self.view.viewport().mapToGlobal(pos))

    # -- lifetime

    def shutdown(self):
        self._save_settings()
        self._target_timer.stop()
        if self.loader is not None:
            self.loader.stop()

    def closeEvent(self, event):
        self.shutdown()
        super().closeEvent(event)


def run_standalone():
    """Open the browser without a DCC (prints the picked path)."""
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication(sys.argv)
    w = HdriBrowser(on_apply=lambda item, path: print(path) or "picked " + item.name)
    w.resize(1000, 700)
    w.show()
    app.exec()


if __name__ == "__main__":
    run_standalone()
