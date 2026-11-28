"""Selectable prose blocks for scene planning, without editing source text."""
from math import ceil

from PySide6.QtCore import Qt, Signal, QTimer
from PySide6.QtGui import QPainter
from PySide6.QtWidgets import (QWidget, QVBoxLayout, QHBoxLayout, QLabel,
                               QPushButton, QScrollArea, QSizePolicy)

from prose_to_video.gui.prose_viewer import ProseViewer


class SceneBlock(ProseViewer):
    clicked = Signal(object)
    scene_selected = False

    def __init__(self):
        super().__init__()
        self._fit_pending = False
        self.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.loaded.connect(self.fit_text)
        self.document().documentLayout().documentSizeChanged.connect(self.schedule_fit)

    def schedule_fit(self, *_):
        if not self._fit_pending:
            self._fit_pending = True
            QTimer.singleShot(0, self.fit_text)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if event.size().width() != event.oldSize().width():
            self.schedule_fit()

    def fit_text(self):
        self._fit_pending = False
        height = 0
        block = self.document().begin()
        while block.isValid():
            height += self.blockBoundingRect(block).height()
            block = block.next()
        target = max(54, ceil(height + 2 * self.document().documentMargin()
                              + 2 * self.frameWidth() + 20))
        if self.minimumHeight() != target or self.maximumHeight() != target:
            self.setFixedHeight(target)

    def mousePressEvent(self, event):
        super().mousePressEvent(event)
        if event.button() == Qt.LeftButton:
            self.clicked.emit(event.modifiers())

    def paintEvent(self, event):
        super().paintEvent(event)
        if self.scene_selected:
            painter = QPainter(self.viewport())
            caret = self.cursorRect()
            caret.setWidth(2)
            painter.fillRect(caret, self.palette().text())


class SceneDivisionEditor(QWidget):
    split_requested = Signal(int, int)
    merge_requested = Signal(object)
    active_block_changed = Signal(object)

    def __init__(self, parent=None):
        super().__init__(parent)
        layout = QVBoxLayout(self)
        self.title = QLabel()
        layout.addWidget(self.title)
        help_text = QLabel('Click consecutive blocks to select them, then Merge Selected. '
                          'Click a selected block to focus it, place the cursor inside the text, '
                          'then Split at Cursor. Ctrl-click a block to deselect it. '
                          'Boundaries save automatically; Analyze Story uses these blocks.')
        help_text.setWordWrap(True)
        layout.addWidget(help_text)
        actions = QHBoxLayout()
        self.merge_button = QPushButton('Merge Selected')
        self.split_button = QPushButton('Split at Cursor')
        self.merge_button.clicked.connect(lambda: self.merge_requested.emit(sorted(self.selected)))
        self.split_button.clicked.connect(self.request_split)
        actions.addWidget(self.merge_button)
        actions.addWidget(self.split_button)
        self.selection_label = QLabel()
        actions.addWidget(self.selection_label)
        layout.addLayout(actions)
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        layout.addWidget(self.scroll)
        self.selected = set()
        self.active_index = None
        self.blocks = []
        self.update_selection()

    def show_division(self, title, body, division):
        self.title.setText(f'{title} · {len(division.ranges)} scenes')
        self.title.setTextFormat(Qt.PlainText)
        self.selected = set()
        self.active_index = None
        self.active_block_changed.emit(None)
        self.blocks = []
        container = QWidget()
        layout = QVBoxLayout(container)
        for index, (start, end) in enumerate(division.ranges):
            block = SceneBlock()
            block.setTextInteractionFlags(Qt.TextSelectableByMouse | Qt.TextSelectableByKeyboard)
            block.show_text(body[start:end])
            block.clicked.connect(lambda modifiers, i=index: self.click_block(i, modifiers))
            block.cursorPositionChanged.connect(self.update_selection)
            layout.addWidget(block)
            self.blocks.append(block)
        layout.addStretch()
        old = self.scroll.takeWidget()
        if old:
            old.deleteLater()
        self.scroll.setWidget(container)
        self.update_selection()

    def click_block(self, index, modifiers):
        if modifiers & Qt.ControlModifier:
            self.select(index, index not in self.selected)
        elif index in self.selected:
            self.selected = {index}
            self.update_selection()
        else:
            self.select(index, True)
        self.active_index = index if index in self.selected else None
        self.active_block_changed.emit(self.active_index)

    def select(self, index, selected):
        if selected:
            self.selected.add(index)
        else:
            self.selected.discard(index)
        self.update_selection()

    def update_selection(self):
        indices = sorted(self.selected)
        self.merge_button.setEnabled(len(indices) >= 2 and indices == list(range(indices[0], indices[-1] + 1)))
        can_split = False
        if len(indices) == 1:
            block = self.blocks[indices[0]]
            cut = block.source_cursor_offset()
            can_split = bool(block._source_text[:cut].strip() and block._source_text[cut:].strip())
        self.split_button.setEnabled(can_split)
        self.selection_label.setText(f'{len(indices)} selected')
        for i, block in enumerate(self.blocks):
            block.scene_selected = len(indices) == 1 and i in self.selected
            block.viewport().update()
            border = 'highlight' if i in self.selected else 'mid'
            style = f'QPlainTextEdit {{ border: 2px solid palette({border}); padding: 8px; }}'
            if block.styleSheet() != style:
                block.setStyleSheet(style)

    def request_split(self):
        if len(self.selected) == 1:
            index = next(iter(self.selected))
            self.split_requested.emit(index, self.blocks[index].source_cursor_offset())
