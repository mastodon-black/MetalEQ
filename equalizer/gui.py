"""PyQt6 dark-mode GUI for MetalEQ."""
import math

from PyQt6.QtCore import QPointF, QProcess, QSize, Qt, QTimer
from PyQt6.QtGui import (
    QAction,
    QColor,
    QKeySequence,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
)
from PyQt6.QtWidgets import (
    QApplication,
    QComboBox,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSlider,
    QSystemTrayIcon,
    QVBoxLayout,
    QWidget,
)

from . import presets as preset_store
from . import volume
from .icon import load_app_icon, power_icon, refresh_icon
from .theme import ACCENT, BORDER, TEXT, TEXT_DIM
from .audio_engine import (
    BAND_FREQS,
    BAND_LABELS,
    BAND_MAX_DB,
    BAND_MIN_DB,
    BAND_Q_DEFAULT,
    BAND_Q_MAX,
    BAND_Q_MIN,
    BASS_BOOST_OFFSETS,
    COMPRESSOR_MAX,
    GAIN_MAX_DB,
    GAIN_MIN_DB,
    LOW_CUT_MAX_HZ,
    LIMITER_MAX_DB,
    LOW_CUT_MIN_HZ,
    MAXIMIZER_MAX_DB,
    PREAMP_MAX_DB,
    PREAMP_MIN_DB,
    PUNCH_MAX,
    VIBRANCE_MAX,
    SPECTRUM_DISPLAY_BINS,
    SPECTRUM_FLOOR_DB,
    SPECTRUM_MAX_HZ,
    SPECTRUM_MIN_HZ,
    WIDTH_MAX,
    WIDTH_MIN,
    AudioEngine,
    AudioEngineError,
)

CUSTOM_LABEL = "Custom"
FLAT_LABEL = "Flat"
BAND_GRID_COLUMNS = 10
COLUMN_WIDTH = 58
# App volume rows shown before the list scrolls (keeps the window short).
MAX_VISIBLE_APP_ROWS = 2
# Height of the vertical EQ band sliders.
EQ_SLIDER_HEIGHT = 100


def _format_db(value):
    return f"{value:+.1f}"


def _format_percent(value):
    return f"{int(round(value))}%"


def _format_maximizer(value):
    return "Off" if value <= 0 else f"+{value:.1f} dB"


def _format_limiter(value):
    return "Off" if value <= 0 else f"-{value:.1f} dB"


def _format_compressor(value):
    return "Off" if value <= 0 else f"{int(round(value))}%"


def _format_low_cut(value):
    if value < LOW_CUT_MIN_HZ:
        return "Off"
    return f"{int(round(value))} Hz"


class GainSlider(QWidget):
    """A slider + labels representing one EQ band, the preamp, or an
    effect intensity (0-100%)."""

    def __init__(
        self,
        label,
        min_value,
        max_value,
        on_change,
        orientation="vertical",
        scale=10,
        fmt=_format_db,
        parent=None,
    ):
        super().__init__(parent)
        self._on_change = on_change
        self._suppress = False
        self.orientation = orientation
        self.scale = scale
        self.fmt = fmt

        if orientation == "vertical":
            self._build_vertical(label, min_value, max_value)
        else:
            self._build_horizontal(label, min_value, max_value)

    def _build_vertical(self, label, min_value, max_value):
        self.setFixedWidth(COLUMN_WIDTH)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(2, 2, 2, 2)
        layout.setSpacing(4)

        self.gain_label = QLabel(self.fmt(0))
        self.gain_label.setObjectName("bandGain")
        self.gain_label.setAlignment(Qt.AlignmentFlag.AlignHCenter)
        layout.addWidget(self.gain_label)

        self.slider = QSlider(Qt.Orientation.Vertical)
        self.slider.setMinimum(int(min_value * self.scale))
        self.slider.setMaximum(int(max_value * self.scale))
        self.slider.setValue(0)
        self.slider.setFixedHeight(EQ_SLIDER_HEIGHT)
        self.slider.valueChanged.connect(self._handle_change)
        layout.addWidget(self.slider, alignment=Qt.AlignmentFlag.AlignHCenter)
        # The frequency label lives in its own row/frame below the whole
        # slider grid (see _build_band_panel), not stacked in this widget.

    def _build_horizontal(self, label, min_value, max_value):
        layout = QHBoxLayout(self)
        layout.setContentsMargins(2, 2, 2, 2)
        layout.setSpacing(8)

        name_label = QLabel(label)
        name_label.setObjectName("bandFreq")
        name_label.setMinimumWidth(92)
        layout.addWidget(name_label)
        self.name_label = name_label

        self.slider = QSlider(Qt.Orientation.Horizontal)
        self.slider.setMinimum(int(min_value * self.scale))
        self.slider.setMaximum(int(max_value * self.scale))
        self.slider.setValue(0)
        self.slider.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred
        )
        self.slider.valueChanged.connect(self._handle_change)
        layout.addWidget(self.slider, stretch=1)

        self.gain_label = QLabel(self.fmt(0))
        self.gain_label.setObjectName("bandGain")
        self.gain_label.setMinimumWidth(50)
        layout.addWidget(self.gain_label)

    def _handle_change(self, raw_value):
        value = raw_value / self.scale
        self.gain_label.setText(self.fmt(value))
        if not self._suppress:
            self._on_change(value)

    def set_value(self, value, notify=False):
        self._suppress = not notify
        self.slider.setValue(int(round(value * self.scale)))
        self._suppress = False
        self.gain_label.setText(self.fmt(value))

    # Backwards-compatible alias used by band/preamp sliders.
    set_db = set_value


class FrequencyCurve(QWidget):
    """EQ response curve drawn over a live spectrum analyzer. Both share a
    log frequency axis from SPECTRUM_MIN_HZ to SPECTRUM_MAX_HZ."""

    # Spectrum display range (dBFS per analyzer bin, after the tilt below).
    SPEC_TOP_DB = -10.0
    SPEC_BOTTOM_DB = -85.0
    # Music falls off by roughly 3 dB per octave; tilting the display by the
    # same amount (pivot 1 kHz) makes a balanced mix read as roughly level.
    SPEC_TILT_DB_PER_OCTAVE = 3.0
    # Bars jump up at once but fall at most this much per update (~45 dB/s).
    SPEC_FALL_DB = 1.5

    def __init__(self, band_freqs, min_db, max_db, parent=None):
        super().__init__(parent)
        self.band_freqs = list(band_freqs)
        self.min_db = min_db
        self.max_db = max_db
        self.values = [0.0] * len(self.band_freqs)
        self.spectrum = None
        ratio = SPECTRUM_MAX_HZ / SPECTRUM_MIN_HZ
        self._spectrum_x = [
            (k + 0.5) / SPECTRUM_DISPLAY_BINS for k in range(SPECTRUM_DISPLAY_BINS)
        ]
        self._tilt = [
            self.SPEC_TILT_DB_PER_OCTAVE
            * math.log2(SPECTRUM_MIN_HZ * ratio ** frac / 1000.0)
            for frac in self._spectrum_x
        ]
        self.setMinimumHeight(80)
        self.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed
        )

    def set_values(self, values):
        self.values = list(values)
        self.update()

    def set_spectrum(self, values):
        """values: SPECTRUM_DISPLAY_BINS dB levels, or None to clear."""
        if values is None:
            self.spectrum = None
        else:
            tilted = [
                v + t if v > SPECTRUM_FLOOR_DB else SPECTRUM_FLOOR_DB
                for v, t in zip(values, self._tilt)
            ]
            if self.spectrum is None or len(self.spectrum) != len(tilted):
                self.spectrum = tilted
            else:
                self.spectrum = [
                    max(new, old - self.SPEC_FALL_DB)
                    for new, old in zip(tilted, self.spectrum)
                ]
        self.update()

    def _freq_to_x(self, freq):
        frac = math.log(freq / SPECTRUM_MIN_HZ) / math.log(SPECTRUM_MAX_HZ / SPECTRUM_MIN_HZ)
        return frac * self.width()

    def _value_to_y(self, value):
        span = self.max_db - self.min_db
        frac = (value - self.min_db) / span if span else 0.5
        frac = max(0.0, min(1.0, frac))
        top_pad, bottom_pad = 6, 6
        usable = self.height() - top_pad - bottom_pad
        return self.height() - bottom_pad - frac * usable

    def _spectrum_to_y(self, db):
        span = self.SPEC_TOP_DB - self.SPEC_BOTTOM_DB
        frac = max(0.0, min(1.0, (db - self.SPEC_BOTTOM_DB) / span))
        return self.height() - frac * (self.height() - 4)

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)

        width = self.width()
        height = self.height()
        if len(self.band_freqs) < 2 or width <= 0:
            return

        if self.spectrum:
            spec = QPainterPath()
            spec.moveTo(0, height)
            for frac, db in zip(self._spectrum_x, self.spectrum):
                spec.lineTo(frac * width, self._spectrum_to_y(db))
            spec.lineTo(width, height)
            spec.closeSubpath()
            spec_fill = QColor(TEXT_DIM)
            spec_fill.setAlpha(55)
            spec_line = QColor(TEXT_DIM)
            spec_line.setAlpha(120)
            painter.setPen(QPen(spec_line, 1.0))
            painter.setBrush(spec_fill)
            painter.drawPath(spec)

        zero_y = self._value_to_y(0.0)
        zero_pen = QPen(QColor(BORDER))
        zero_pen.setStyle(Qt.PenStyle.DashLine)
        painter.setPen(zero_pen)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawLine(0, int(zero_y), width, int(zero_y))

        points = [
            QPointF(self._freq_to_x(f), self._value_to_y(v))
            for f, v in zip(self.band_freqs, self.values)
        ]
        # Flat beyond the outermost bands, out to the edges.
        points = [QPointF(0, points[0].y())] + points + [QPointF(width, points[-1].y())]

        curve = QPainterPath()
        curve.moveTo(points[0])
        for i in range(len(points) - 1):
            p0, p1 = points[i], points[i + 1]
            mid_x = (p0.x() + p1.x()) / 2
            curve.cubicTo(QPointF(mid_x, p0.y()), QPointF(mid_x, p1.y()), p1)

        fill = QPainterPath(curve)
        fill.lineTo(points[-1].x(), height)
        fill.lineTo(points[0].x(), height)
        fill.closeSubpath()

        gradient = QLinearGradient(0, 0, 0, height)
        top_color = QColor(ACCENT)
        top_color.setAlpha(80)
        bottom_color = QColor(ACCENT)
        bottom_color.setAlpha(0)
        gradient.setColorAt(0, top_color)
        gradient.setColorAt(1, bottom_color)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(gradient)
        painter.drawPath(fill)

        line_pen = QPen(QColor(ACCENT))
        line_pen.setWidthF(2.0)
        painter.setPen(line_pen)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawPath(curve)


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("MetalEQ")
        self.setMinimumWidth(660)

        self.engine = AudioEngine()
        self.band_values = [0.0] * 10
        self.preamp_value = 0.0
        self.bass_boost_level = 0
        self.vocal_norm_level = 0
        self.low_cut_hz = 0
        self.width_percent = 100
        self.gain_db = 0.0
        self.compressor_percent = 0
        self.maximizer_db = 0.0
        self.limiter_db = 0.0
        self.punch_percent = 0
        self.vibrance_percent = 0
        self.active_preset_name = None
        self._really_quit = False
        self._tray_hint_shown = False

        # Drains the engine's message bus: errors, and ~30 spectrum updates/s.
        self.error_timer = QTimer(self)
        self.error_timer.setInterval(33)
        self.error_timer.timeout.connect(self._poll_engine)

        AudioEngine.recover_stale_state()

        self._build_ui()
        self._build_tray_icon()
        self.resize(700, self.sizeHint().height())

        quit_shortcut = QAction(self)
        quit_shortcut.setShortcut(QKeySequence("Ctrl+Q"))
        quit_shortcut.triggered.connect(self._quit_app)
        self.addAction(quit_shortcut)

        self._refresh_devices()
        self._refresh_volumes()
        self._refresh_presets()
        self._select_preset_by_name(preset_store.get_default_preset())

        if preset_store.get_engine_enabled():
            self.enable_btn.setChecked(True)

    # ------------------------------------------------------------------- UI
    def _build_ui(self):
        root = QWidget()
        root_layout = QVBoxLayout(root)
        root_layout.setContentsMargins(12, 10, 12, 10)
        root_layout.setSpacing(8)

        root_layout.addWidget(self._build_device_panel())
        root_layout.addWidget(self._build_toggle_panel())
        root_layout.addWidget(self._build_band_panel())
        root_layout.addWidget(self._build_preset_panel())

        self.setCentralWidget(root)

    def _build_device_panel(self):
        panel = QFrame()
        panel.setObjectName("panel")
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(12, 8, 12, 8)
        layout.setSpacing(4)

        top_row = QHBoxLayout()
        top_row.setSpacing(8)

        device_header = QLabel("Output:")
        device_header.setObjectName("sectionHeader")
        top_row.addWidget(device_header)

        self.device_combo = QComboBox()
        # Long device names shouldn't force the window wider.
        self.device_combo.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
        )
        self.device_combo.setMinimumContentsLength(16)
        self.device_combo.currentIndexChanged.connect(
            lambda _index: self._refresh_volumes()
        )
        top_row.addWidget(self.device_combo, stretch=1)

        refresh_btn = QPushButton()
        refresh_btn.setIcon(refresh_icon(TEXT))
        refresh_btn.setIconSize(QSize(18, 18))
        refresh_btn.setFixedSize(38, 32)
        refresh_btn.setToolTip("Refresh output devices and apps")
        refresh_btn.clicked.connect(self._refresh_devices)
        refresh_btn.clicked.connect(self._refresh_volumes)
        top_row.addWidget(refresh_btn)

        self.enable_btn = QPushButton()
        self.enable_btn.setObjectName("enableButton")
        self.enable_btn.setCheckable(True)
        self.enable_btn.setIcon(power_icon("#14100f"))
        self.enable_btn.setIconSize(QSize(20, 20))
        self.enable_btn.setFixedSize(48, 32)
        self.enable_btn.toggled.connect(self._on_enable_toggled)
        self._show_enable_state(False)
        top_row.addWidget(self.enable_btn)

        layout.addLayout(top_row)

        # Real system volume: the output device, then each playing app.
        self.master_volume = GainSlider(
            "Master", 0, volume.VOLUME_MAX,
            lambda pct: self._queue_volume(("device", self.device_combo.currentData()), pct),
            orientation="horizontal", scale=1, fmt=_format_percent,
        )
        self.master_volume.setToolTip("Volume of the output device")
        layout.addWidget(self.master_volume)

        self.app_volume_rows = {}  # stream index -> GainSlider
        app_container = QWidget()
        self.app_volume_layout = QVBoxLayout(app_container)
        self.app_volume_layout.setContentsMargins(0, 0, 0, 0)
        self.app_volume_layout.setSpacing(0)
        self.app_volume_scroll = QScrollArea()
        self.app_volume_scroll.setWidget(app_container)
        self.app_volume_scroll.setWidgetResizable(True)
        self.app_volume_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.app_volume_scroll.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )
        # Let the panel colour show through, like the other slider rows.
        self.app_volume_scroll.setStyleSheet("background: transparent;")
        self.app_volume_scroll.hide()
        layout.addWidget(self.app_volume_scroll)

        # Volume changes go to pactl at most every 40 ms while dragging.
        self._pending_volumes = {}
        self._volume_flush = QTimer(self)
        self._volume_flush.setSingleShot(True)
        self._volume_flush.setInterval(40)
        self._volume_flush.timeout.connect(self._flush_volumes)

        # `pactl subscribe` reports apps starting/stopping and volume changes
        # made elsewhere; refresh (debounced) when it does.
        self._volume_refresh = QTimer(self)
        self._volume_refresh.setSingleShot(True)
        self._volume_refresh.setInterval(150)
        self._volume_refresh.timeout.connect(self._refresh_volumes)
        self.volume_watch = QProcess(self)
        self.volume_watch.readyReadStandardOutput.connect(self._on_audio_event)
        self.volume_watch.start("pactl", ["subscribe"])

        return panel

    def _build_toggle_panel(self):
        panel = QFrame()
        panel.setObjectName("panel")
        layout = QGridLayout(panel)
        layout.setContentsMargins(12, 8, 12, 8)
        layout.setHorizontalSpacing(20)
        layout.setVerticalSpacing(6)

        self.bass_boost_slider = GainSlider(
            "Bass Boost", 0, 100, self._on_bass_boost_changed,
            orientation="horizontal", scale=1, fmt=_format_percent,
        )
        self.vocal_norm_slider = GainSlider(
            "Vocal Normalize", 0, 100, self._on_vocal_norm_changed,
            orientation="horizontal", scale=1, fmt=_format_percent,
        )
        # Fully left (one step below LOW_CUT_MIN_HZ) is "Off".
        self.low_cut_slider = GainSlider(
            "Low Cut", LOW_CUT_MIN_HZ - 1, LOW_CUT_MAX_HZ, self._on_low_cut_changed,
            orientation="horizontal", scale=1, fmt=_format_low_cut,
        )
        self.low_cut_slider.setToolTip(
            "Removes rumble below this frequency (24 dB/octave). Fully left = off."
        )
        self.width_slider = GainSlider(
            "Stereo Width", WIDTH_MIN, WIDTH_MAX, self._on_width_changed,
            orientation="horizontal", scale=1, fmt=_format_percent,
        )
        self.width_slider.setToolTip("0% = mono, 100% = unchanged, 200% = extra wide")
        self.gain_slider = GainSlider(
            "Output Gain", GAIN_MIN_DB, GAIN_MAX_DB, self._on_gain_changed,
            orientation="horizontal",
        )
        self.gain_slider.setToolTip(
            "Overall level. Turning it up switches on a safety limiter, so it "
            "gets louder without clipping."
        )

        self.compressor_slider = GainSlider(
            "Compressor", 0, COMPRESSOR_MAX, self._on_compressor_changed,
            orientation="horizontal", scale=1, fmt=_format_compressor,
        )
        self.compressor_slider.setToolTip(
            "Evens out loud and quiet parts for a tighter, denser sound. 0 = off."
        )
        self.maximizer_slider = GainSlider(
            "Maximizer", 0, MAXIMIZER_MAX_DB, self._on_maximizer_changed,
            orientation="horizontal", fmt=_format_maximizer,
        )
        self.maximizer_slider.setToolTip(
            "Makes everything louder while a limiter stops it clipping. 0 = off."
        )

        layout.addWidget(self.bass_boost_slider, 0, 0)
        layout.addWidget(self.vocal_norm_slider, 0, 1)
        layout.addWidget(self.low_cut_slider, 1, 0)
        layout.addWidget(self.width_slider, 1, 1)
        layout.addWidget(self.compressor_slider, 2, 0)
        layout.addWidget(self.maximizer_slider, 2, 1)
        self.limiter_slider = GainSlider(
            "Limiter", 0, LIMITER_MAX_DB, self._on_limiter_changed,
            orientation="horizontal", fmt=_format_limiter,
        )
        self.limiter_slider.setToolTip(
            "Ceiling for peaks: further right holds them lower (more limiting). "
            "Off = no limiter, except a -1 dB safety ceiling while Compressor "
            "or Maximizer is on."
        )
        self.punch_slider = GainSlider(
            "Punch", 0, PUNCH_MAX, self._on_punch_changed,
            orientation="horizontal", scale=1, fmt=_format_compressor,
        )
        self.punch_slider.setToolTip(
            "Makes kick and snare hits snap: the start of each hit stays, the "
            "ring after it is turned down. 0 = off."
        )
        self.vibrance_slider = GainSlider(
            "Vibrance", 0, VIBRANCE_MAX, self._on_vibrance_changed,
            orientation="horizontal", scale=1, fmt=_format_compressor,
        )
        self.vibrance_slider.setToolTip(
            "Adds harmonics to the highs: more sparkle and bite on guitars and "
            "cymbals, without the harshness of a treble boost. 0 = off."
        )
        layout.addWidget(self.punch_slider, 3, 0)
        layout.addWidget(self.vibrance_slider, 3, 1)
        layout.addWidget(self.gain_slider, 4, 0)
        layout.addWidget(self.limiter_slider, 4, 1)
        layout.setColumnStretch(0, 1)
        layout.setColumnStretch(1, 1)

        self.width_slider.set_value(100)
        self.low_cut_slider.set_value(0)
        self.compressor_slider.set_value(0)
        self.maximizer_slider.set_value(0)
        self.limiter_slider.set_value(0)
        self.punch_slider.set_value(0)
        self.vibrance_slider.set_value(0)
        if not AudioEngine.has_dynamics():
            for slider in (self.vocal_norm_slider, self.compressor_slider,
                           self.maximizer_slider, self.limiter_slider,
                           self.punch_slider):
                slider.setEnabled(False)
                slider.setToolTip(
                    "Needs lsp-plugins-lv2 and gstreamer1.0-plugins-bad: run ./install.sh"
                )
        return panel

    def _build_band_panel(self):
        panel = QFrame()
        panel.setObjectName("panel")
        outer = QVBoxLayout(panel)
        outer.setContentsMargins(12, 10, 12, 10)
        outer.setSpacing(10)

        self.preamp_slider = GainSlider(
            "Preamp", PREAMP_MIN_DB, PREAMP_MAX_DB, self._on_preamp_changed,
            orientation="horizontal",
        )
        outer.addWidget(self.preamp_slider)

        divider = QFrame()
        divider.setFrameShape(QFrame.Shape.HLine)
        divider.setStyleSheet("color: #3a3d47;")
        outer.addWidget(divider)

        self.frequency_curve = FrequencyCurve(BAND_FREQS, BAND_MIN_DB, BAND_MAX_DB)
        outer.addWidget(self.frequency_curve)

        grid = QGridLayout()
        grid.setHorizontalSpacing(8)
        grid.setVerticalSpacing(6)

        self.band_sliders = []
        for i, label in enumerate(BAND_LABELS):
            slider = GainSlider(
                f"{label}Hz",
                BAND_MIN_DB,
                BAND_MAX_DB,
                lambda db, idx=i: self._on_band_changed(idx, db),
                orientation="vertical",
            )
            self.band_sliders.append(slider)
            row, col = divmod(i, BAND_GRID_COLUMNS)
            grid.addWidget(slider, row, col)

        outer.addLayout(grid)

        freq_frame = QFrame()
        freq_frame.setObjectName("freqRow")
        freq_layout = QHBoxLayout(freq_frame)
        freq_layout.setContentsMargins(0, 5, 0, 5)
        freq_layout.setSpacing(8)

        self.band_q_sliders = []
        self.band_q_values = [BAND_Q_DEFAULT] * len(BAND_LABELS)
        for i, label in enumerate(BAND_LABELS):
            column = QVBoxLayout()
            column.setSpacing(2)

            freq_label = QLabel(f"{label}Hz")
            freq_label.setObjectName("bandFreq")
            freq_label.setFixedWidth(COLUMN_WIDTH)
            freq_label.setAlignment(Qt.AlignmentFlag.AlignHCenter)
            column.addWidget(freq_label)

            q_slider = QSlider(Qt.Orientation.Horizontal)
            q_slider.setObjectName("qSlider")
            q_slider.setFixedWidth(COLUMN_WIDTH)
            q_slider.setMinimum(int(BAND_Q_MIN * 10))
            q_slider.setMaximum(int(BAND_Q_MAX * 10))
            q_slider.setValue(int(BAND_Q_DEFAULT * 10))
            q_slider.setToolTip(f"Q {BAND_Q_DEFAULT:.1f} (narrow ↔ wide)")
            q_slider.valueChanged.connect(
                lambda raw, idx=i: self._on_band_q_changed(idx, raw / 10.0)
            )
            self.band_q_sliders.append(q_slider)
            column.addWidget(q_slider)

            freq_layout.addLayout(column)
        outer.addWidget(freq_frame)

        return panel

    def _build_preset_panel(self):
        panel = QFrame()
        panel.setObjectName("panel")
        layout = QHBoxLayout(panel)
        layout.setContentsMargins(12, 8, 12, 8)
        layout.setSpacing(6)

        preset_header = QLabel("Preset:")
        preset_header.setObjectName("sectionHeader")
        layout.addWidget(preset_header)

        self.preset_combo = QComboBox()
        self.preset_combo.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
        )
        self.preset_combo.setMinimumContentsLength(8)
        self.preset_combo.activated.connect(self._on_preset_selected)
        layout.addWidget(self.preset_combo, stretch=1)

        for text, tooltip, handler in (
            ("Save", "Save changes to this preset", self._save_current),
            ("Save As…", "Save as a new preset", self._save_preset),
            ("Delete", "Delete this custom preset", self._delete_preset),
            ("Reset", "Set everything back to flat", self._reset_bands),
        ):
            button = QPushButton(text)
            button.setToolTip(tooltip)
            button.clicked.connect(handler)
            layout.addWidget(button)

        self.set_default_btn = QPushButton("Default")
        self.set_default_btn.clicked.connect(self._set_default_preset)
        layout.addWidget(self.set_default_btn)
        self._refresh_default_preset_label()

        return panel

    # ------------------------------------------------------------------ tray
    def _build_tray_icon(self):
        icon = load_app_icon()
        self.tray_icon = QSystemTrayIcon(icon, self)
        self.tray_icon.setToolTip("MetalEQ")

        # Keep a reference: setContextMenu() doesn't take ownership, so a
        # local QMenu gets garbage-collected and right-click shows nothing.
        self.tray_menu = menu = QMenu(self)

        self.tray_show_action = QAction("Show MetalEQ", self)
        self.tray_show_action.triggered.connect(self._show_window)
        menu.addAction(self.tray_show_action)

        menu.addSeparator()

        self.tray_enable_action = QAction("Enable Equalizer", self)
        self.tray_enable_action.setCheckable(True)
        self.tray_enable_action.toggled.connect(self._on_tray_enable_toggled)
        menu.addAction(self.tray_enable_action)

        self.tray_preset_menu = QMenu("Preset", menu)
        menu.addMenu(self.tray_preset_menu)

        menu.addSeparator()

        quit_action = QAction("Quit", self)
        quit_action.triggered.connect(self._quit_app)
        menu.addAction(quit_action)

        self.tray_icon.setContextMenu(menu)
        self.tray_icon.activated.connect(self._on_tray_activated)
        self.tray_icon.show()

    def _refresh_tray_preset_menu(self):
        self.tray_preset_menu.clear()
        names = [FLAT_LABEL] + list(preset_store.BUILTIN_EXTRA_PRESETS)
        reserved_names = {FLAT_LABEL} | set(preset_store.BUILTIN_EXTRA_PRESETS)
        custom_names = sorted(
            n for n in preset_store.load_custom_presets().keys()
            if n not in reserved_names
        )
        for name in names + custom_names:
            action = QAction(name, self)
            action.triggered.connect(lambda checked=False, n=name: self._select_preset_by_name(n))
            self.tray_preset_menu.addAction(action)

    def _show_window(self):
        self.showNormal()
        self.raise_()
        self.activateWindow()

    def _on_tray_activated(self, reason):
        if reason in (
            QSystemTrayIcon.ActivationReason.Trigger,
            QSystemTrayIcon.ActivationReason.DoubleClick,
        ):
            if self.isVisible():
                self.hide()
            else:
                self._show_window()

    def _on_tray_enable_toggled(self, checked):
        if self.enable_btn.isChecked() != checked:
            self.enable_btn.setChecked(checked)

    def _quit_app(self):
        self._really_quit = True
        self.close()

    # --------------------------------------------------------------- devices
    def _refresh_devices(self):
        current = self.device_combo.currentData()
        self.device_combo.clear()
        for name, description in AudioEngine.list_output_sinks():
            self.device_combo.addItem(description, userData=name)

        target = current or AudioEngine.get_system_default_sink()
        if target:
            index = self.device_combo.findData(target)
            if index >= 0:
                self.device_combo.setCurrentIndex(index)

    # --------------------------------------------------------------- presets
    def _refresh_presets(self):
        current_text = self.preset_combo.currentText()
        self.preset_combo.blockSignals(True)
        self.preset_combo.clear()
        self.preset_combo.addItem(CUSTOM_LABEL)
        for name in preset_store.BUILTIN_EXTRA_PRESETS:
            self.preset_combo.addItem(name)
        self.preset_combo.addItem(FLAT_LABEL)
        reserved_names = {FLAT_LABEL} | set(preset_store.BUILTIN_EXTRA_PRESETS)
        custom_names = sorted(
            name
            for name in preset_store.load_custom_presets().keys()
            if name not in reserved_names
        )
        if custom_names:
            self.preset_combo.insertSeparator(self.preset_combo.count())
            for name in custom_names:
                self.preset_combo.addItem(name)
        index = self.preset_combo.findText(current_text)
        self.preset_combo.setCurrentIndex(index if index >= 0 else 0)
        self.preset_combo.blockSignals(False)
        self._refresh_tray_preset_menu()

    def _on_preset_selected(self, index):
        name = self.preset_combo.itemText(index)
        if name == CUSTOM_LABEL:
            self.active_preset_name = None
            return
        self._apply_preset_values(name)

    def _apply_preset_values(self, name):
        if name == CUSTOM_LABEL:
            return
        self.active_preset_name = name
        custom = preset_store.load_custom_presets()
        if name in custom:
            # A saved override always wins over the built-in starting point.
            entry = custom[name]
            bands = entry["bands"]
            q_values = entry["q"]
            bass_boost = entry["bass_boost"]
            vocal_norm = entry["vocal_norm"]
            preamp = entry["preamp"]
            fx = entry["fx"]
        elif name in preset_store.BUILTIN_EXTRA_PRESETS:
            bands = preset_store.BUILTIN_EXTRA_PRESETS[name]
            q_values = [BAND_Q_DEFAULT] * 10
            bass_boost, vocal_norm, preamp = preset_store.builtin_levels(name)
            fx = preset_store.builtin_fx(name)
        else:  # Flat, or a preset that no longer exists
            bands = [0.0] * 10
            q_values = [BAND_Q_DEFAULT] * 10
            bass_boost, vocal_norm, preamp = 0, 0, 0.0
            fx = preset_store.clean_fx(None)
        self._apply_band_values(bands)
        self._apply_band_q_values(q_values)
        self._apply_fx_levels(bass_boost, vocal_norm)
        self._apply_preamp(preamp)
        self._apply_output_fx(fx)

    def _select_preset_by_name(self, name):
        index = self.preset_combo.findText(name)
        if index < 0:
            return
        self.preset_combo.setCurrentIndex(index)
        self._apply_preset_values(name)

    # ------------------------------------------------------------- bands/fx
    def _effective_band_value(self, index):
        frac = self.bass_boost_level / 100.0
        value = self.band_values[index] + BASS_BOOST_OFFSETS[index] * frac
        return max(BAND_MIN_DB, min(BAND_MAX_DB, value))

    def _push_band_to_engine(self, index):
        if self.engine.running:
            self.engine.set_band(index, self._effective_band_value(index))

    def _push_all_bands_to_engine(self):
        for i in range(10):
            self._push_band_to_engine(i)
        self.frequency_curve.set_values(
            [self._effective_band_value(i) for i in range(10)]
        )

    def _apply_band_values(self, values):
        self.band_values = list(values)
        for slider, value in zip(self.band_sliders, values):
            slider.set_db(value)
        self._push_all_bands_to_engine()

    def _on_band_changed(self, index, db_value):
        self.band_values[index] = db_value
        self._push_band_to_engine(index)
        self.frequency_curve.set_values(
            [self._effective_band_value(i) for i in range(10)]
        )

    def _on_band_q_changed(self, index, q_value):
        self.band_q_values[index] = q_value
        self.band_q_sliders[index].setToolTip(f"Q {q_value:.1f} (narrow ↔ wide)")
        if self.engine.running:
            self.engine.set_band_q(index, q_value)

    def _on_preamp_changed(self, db_value):
        self.preamp_value = db_value
        if self.engine.running:
            self.engine.set_preamp_db(db_value)

    def _on_bass_boost_changed(self, level):
        self.bass_boost_level = level
        self._push_all_bands_to_engine()

    def _on_vocal_norm_changed(self, level):
        self.vocal_norm_level = level
        if self.engine.running:
            self.engine.set_vocal_normalization(level)

    def _apply_fx_levels(self, bass_boost, vocal_norm):
        self.bass_boost_level = bass_boost
        self.vocal_norm_level = vocal_norm
        self.bass_boost_slider.set_value(bass_boost)
        self.vocal_norm_slider.set_value(vocal_norm)
        self._push_all_bands_to_engine()
        if self.engine.running:
            self.engine.set_vocal_normalization(vocal_norm)

    def _on_low_cut_changed(self, hz):
        hz = int(round(hz))
        self.low_cut_hz = hz if hz >= LOW_CUT_MIN_HZ else 0
        if self.engine.running:
            self.engine.set_low_cut(self.low_cut_hz)

    def _on_width_changed(self, percent):
        self.width_percent = int(round(percent))
        if self.engine.running:
            self.engine.set_stereo_width(self.width_percent)

    def _on_gain_changed(self, db_value):
        self.gain_db = db_value
        if self.engine.running:
            self.engine.set_gain_db(db_value)

    def _on_compressor_changed(self, percent):
        self.compressor_percent = int(round(percent))
        self._push_dynamics_to_engine()

    def _on_maximizer_changed(self, db_value):
        self.maximizer_db = max(0.0, db_value)
        self._push_dynamics_to_engine()

    def _on_limiter_changed(self, db_value):
        self.limiter_db = max(0.0, db_value)
        self._push_dynamics_to_engine()

    def _on_punch_changed(self, percent):
        self.punch_percent = int(round(percent))
        self._push_dynamics_to_engine()

    def _on_vibrance_changed(self, percent):
        self.vibrance_percent = int(round(percent))
        self.engine.set_vibrance(self.vibrance_percent)

    def _push_dynamics_to_engine(self):
        # Remembered by the engine even while it is stopped.
        self.engine.set_dynamics(
            self.compressor_percent, self.maximizer_db, self.limiter_db,
            self.punch_percent,
        )
        self.engine.set_vibrance(self.vibrance_percent)

    def _current_output_fx(self):
        return {
            "low_cut": self.low_cut_hz,
            "width": self.width_percent,
            "gain": self.gain_db,
            "compressor": self.compressor_percent,
            "maximizer": self.maximizer_db,
            "limiter": self.limiter_db,
            "punch": self.punch_percent,
            "vibrance": self.vibrance_percent,
        }

    def _apply_output_fx(self, fx):
        self.low_cut_hz = fx["low_cut"]
        self.width_percent = fx["width"]
        self.gain_db = fx["gain"]
        self.low_cut_slider.set_value(self.low_cut_hz)
        self.width_slider.set_value(self.width_percent)
        self.gain_slider.set_value(self.gain_db)
        self.compressor_percent = fx["compressor"]
        self.maximizer_db = fx["maximizer"]
        self.compressor_slider.set_value(self.compressor_percent)
        self.maximizer_slider.set_value(self.maximizer_db)
        self.limiter_db = fx["limiter"]
        self.limiter_slider.set_value(self.limiter_db)
        self.punch_percent = fx["punch"]
        self.punch_slider.set_value(self.punch_percent)
        self.vibrance_percent = fx["vibrance"]
        self.vibrance_slider.set_value(self.vibrance_percent)
        self._push_dynamics_to_engine()
        self._push_output_fx_to_engine()

    def _push_output_fx_to_engine(self):
        if self.engine.running:
            self.engine.set_low_cut(self.low_cut_hz)
            self.engine.set_stereo_width(self.width_percent)
            self.engine.set_gain_db(self.gain_db)

    def _apply_preamp(self, db_value):
        self.preamp_value = db_value
        self.preamp_slider.set_db(db_value)
        if self.engine.running:
            self.engine.set_preamp_db(db_value)

    def _apply_band_q_values(self, q_values):
        self.band_q_values = list(q_values)
        for slider, q_value in zip(self.band_q_sliders, q_values):
            slider.blockSignals(True)
            slider.setValue(int(round(q_value * 10)))
            slider.blockSignals(False)
            slider.setToolTip(f"Q {q_value:.1f} (narrow ↔ wide)")
        if self.engine.running:
            for i, q_value in enumerate(q_values):
                self.engine.set_band_q(i, q_value)

    def _reset_bands(self):
        self._apply_band_values([0.0] * 10)
        self._apply_band_q_values([BAND_Q_DEFAULT] * 10)
        self._apply_fx_levels(0, 0)
        self._apply_preamp(0.0)
        self._apply_output_fx(preset_store.clean_fx(None))
        self.active_preset_name = FLAT_LABEL
        self.preset_combo.blockSignals(True)
        self.preset_combo.setCurrentIndex(self.preset_combo.findText(FLAT_LABEL))
        self.preset_combo.blockSignals(False)

    def _save_current(self):
        name = self.active_preset_name
        if not name:
            self._save_preset()
            return
        preset_store.add_preset(
            name,
            self.band_values,
            self.bass_boost_level,
            self.vocal_norm_level,
            self.preamp_value,
            self.band_q_values,
            fx=self._current_output_fx(),
        )
        self._refresh_presets()
        index = self.preset_combo.findText(name)
        if index >= 0:
            self.preset_combo.blockSignals(True)
            self.preset_combo.setCurrentIndex(index)
            self.preset_combo.blockSignals(False)

    def _save_preset(self):
        name, ok = QInputDialog.getText(self, "Save Preset", "Preset name:")
        name = name.strip()
        if not ok or not name:
            return
        reserved = {CUSTOM_LABEL, FLAT_LABEL} | set(preset_store.BUILTIN_EXTRA_PRESETS)
        if name in reserved:
            QMessageBox.warning(self, "Invalid name", "That name is reserved.")
            return
        preset_store.add_preset(
            name,
            self.band_values,
            self.bass_boost_level,
            self.vocal_norm_level,
            self.preamp_value,
            self.band_q_values,
            fx=self._current_output_fx(),
        )
        self._refresh_presets()
        index = self.preset_combo.findText(name)
        if index >= 0:
            self.preset_combo.setCurrentIndex(index)

    def _delete_preset(self):
        name = self.preset_combo.currentText()
        custom = preset_store.load_custom_presets()
        if name not in custom:
            QMessageBox.information(
                self, "Can't delete", "Only custom presets can be deleted."
            )
            return
        preset_store.delete_preset(name)
        self._refresh_presets()
        if self.preset_combo.currentText() == name:
            # Reload now that the override is gone (falls back to the
            # built-in default, Flat, or stays Custom).
            self._apply_preset_values(name)

    def _refresh_default_preset_label(self):
        self.set_default_btn.setToolTip(
            "Load this preset when MetalEQ starts "
            f"(now: {preset_store.get_default_preset()})"
        )

    def _set_default_preset(self):
        name = self.preset_combo.currentText()
        if name == CUSTOM_LABEL:
            QMessageBox.information(
                self,
                "Can't set default",
                "Save this as a named preset first, then set it as default.",
            )
            return
        preset_store.set_default_preset(name)
        self._refresh_default_preset_label()

    # ---------------------------------------------------------------- engine
    def _on_enable_toggled(self, checked):
        if checked:
            self._start_engine()
        else:
            self._stop_engine()
        actually_on = self.enable_btn.isChecked()
        self._show_enable_state(actually_on)
        preset_store.set_engine_enabled(actually_on)
        self._sync_tray_enable(actually_on)

    def _start_engine(self):
        sink_name = self.device_combo.currentData()
        if not sink_name:
            QMessageBox.warning(self, "No device", "No output device selected.")
            self._set_enabled_checked(False)
            return
        # Handed over before start, so the limiter is on from the first buffer.
        self._push_dynamics_to_engine()
        try:
            self.engine.start(sink_name)
        except AudioEngineError as exc:
            QMessageBox.critical(self, "Failed to start", str(exc))
            self._set_enabled_checked(False)
            return

        self._push_all_bands_to_engine()
        for i, q_value in enumerate(self.band_q_values):
            self.engine.set_band_q(i, q_value)
        self.engine.set_preamp_db(self.preamp_value)
        self.engine.set_vocal_normalization(self.vocal_norm_level)
        self._push_output_fx_to_engine()
        self.engine.set_spectrum_enabled(self.isVisible())

        self.device_combo.setEnabled(False)
        self.error_timer.start()

    def _stop_engine(self):
        self.error_timer.stop()
        self.engine.stop()
        self.frequency_curve.set_spectrum(None)
        self.device_combo.setEnabled(True)

    def _set_enabled_checked(self, checked):
        self.enable_btn.blockSignals(True)
        self.enable_btn.setChecked(checked)
        self.enable_btn.blockSignals(False)
        self._show_enable_state(checked)
        preset_store.set_engine_enabled(checked)
        self._sync_tray_enable(checked)

    def _show_enable_state(self, on):
        self.enable_btn.setToolTip(
            "Equalizer is ON - click to turn it off" if on
            else "Equalizer is OFF - click to turn it on"
        )

    # --------------------------------------------------------------- volume
    def _queue_volume(self, target, percent):
        """target: ("device", sink name) or ("app", stream index)."""
        if target[1] is None:
            return
        self._pending_volumes[target] = int(round(percent))
        if not self._volume_flush.isActive():
            self._volume_flush.start()

    def _flush_volumes(self):
        pending, self._pending_volumes = self._pending_volumes, {}
        for (kind, key), percent in pending.items():
            if kind == "device":
                volume.set_device_volume(key, percent)
            else:
                volume.set_app_volume(key, percent)

    def _on_audio_event(self):
        text = bytes(self.volume_watch.readAllStandardOutput()).decode(errors="replace")
        if " on sink-input " in text or " on sink " in text:
            self._volume_refresh.start()

    def _refresh_volumes(self):
        sink = self.device_combo.currentData()
        device_volume = volume.get_device_volume(sink) if sink else None
        self.master_volume.setEnabled(device_volume is not None)
        if device_volume is not None and not self.master_volume.slider.isSliderDown():
            self.master_volume.set_value(device_volume)

        streams = volume.list_app_streams()
        if [index for index, _name, _pct in streams] != list(self.app_volume_rows):
            self._rebuild_app_volume_rows(streams)
        for index, _name, percent in streams:
            row = self.app_volume_rows[index]
            if not row.slider.isSliderDown():
                row.set_value(percent)

    def _rebuild_app_volume_rows(self, streams):
        for row in self.app_volume_rows.values():
            row.setParent(None)
            row.deleteLater()
        self.app_volume_rows = {}
        for index, name, _percent in streams:
            row = GainSlider(
                name, 0, volume.VOLUME_MAX,
                lambda pct, i=index: self._queue_volume(("app", i), pct),
                orientation="horizontal", scale=1, fmt=_format_percent,
            )
            label = row.name_label
            label.setFixedWidth(92)
            label.setText(label.fontMetrics().elidedText(
                name, Qt.TextElideMode.ElideRight, 92
            ))
            label.setToolTip(name)
            self.app_volume_layout.addWidget(row)
            self.app_volume_rows[index] = row
        if streams:
            row_height = next(iter(self.app_volume_rows.values())).sizeHint().height()
            visible = min(len(streams), MAX_VISIBLE_APP_ROWS)
            self.app_volume_scroll.setFixedHeight(row_height * visible)
            self.app_volume_scroll.show()
        else:
            self.app_volume_scroll.hide()

    def _sync_tray_enable(self, checked):
        self.tray_enable_action.blockSignals(True)
        self.tray_enable_action.setChecked(checked)
        self.tray_enable_action.blockSignals(False)
        self.tray_icon.setToolTip(f"MetalEQ — {'On' if checked else 'Off'}")

    def _poll_engine(self):
        self.engine.update_auto_makeup(self.error_timer.interval() / 1000.0)
        error, spectrum = self.engine.poll()
        if error:
            self._stop_engine()
            self._set_enabled_checked(False)
            QMessageBox.critical(self, "Audio Error", error)
            return
        if spectrum is not None:
            self.frequency_curve.set_spectrum(spectrum)

    # The analyzer only runs while the window is on screen.
    def showEvent(self, event):
        super().showEvent(event)
        self.engine.set_spectrum_enabled(True)

    def hideEvent(self, event):
        super().hideEvent(event)
        self.engine.set_spectrum_enabled(False)
        self.frequency_curve.set_spectrum(None)

    def closeEvent(self, event):
        if self._really_quit:
            if self.engine.running:
                self.engine.stop()
            event.accept()
            # The app is set to keep running with no window open (so it can
            # live in the tray), so closing the window alone doesn't exit:
            # take the tray icon down and end the event loop explicitly.
            self.tray_icon.hide()
            self.volume_watch.kill()
            self.volume_watch.waitForFinished(500)
            QApplication.instance().quit()
            return

        event.ignore()
        self.hide()
        if not self._tray_hint_shown:
            self._tray_hint_shown = True
            self.tray_icon.showMessage(
                "MetalEQ",
                "Still running in the tray. Right-click the icon to quit, "
                "or press Ctrl+Q while the window is open.",
                QSystemTrayIcon.MessageIcon.Information,
                3000,
            )
