"""Selectable prose blocks for scene planning, without editing source text."""
from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QPainter
from PySide6.QtWidgets import (QWidget, QVBoxLayout, QHBoxLayout, QLabel,
                               QPushButton, QScrollArea, QFrame)

from prose_to_video.gui.prose_viewer import ProseViewer


class SceneBlock(ProseViewer):
    clicked = Signal()
    scene_selected = False

    def mousePressEvent(self, event):
        super().mousePressEvent(event)
        if event.button() == Qt.LeftButton:
            self.clicked.emit()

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

    def __init__(self, parent=None):
        super().__init__(parent)
        layout = QVBoxLayout(self)
        self.title = QLabel()
        layout.addWidget(self.title)
        help_text = QLabel('Click two neighboring blocks to select them, then Merge Selected. '
                          'For a split, select one block, click inside its text to place the cursor, '
                          'then Split at Cursor. Click a scene heading to select or deselect it. '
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
        self.blocks = []
        self.headings = []
        self.update_selection()

    def show_division(self, title, body, division):
        self.title.setText(f'{title} · {len(division.ranges)} scenes')
        self.title.setTextFormat(Qt.PlainText)
        self.selected = set()
        self.blocks = []
        self.headings = []
        container = QWidget()
        layout = QVBoxLayout(container)
        for index, (start, end) in enumerate(division.ranges):
            frame = QFrame()
            frame.setFrameShape(QFrame.StyledPanel)
            card = QVBoxLayout(frame)
            heading = QPushButton(f'Scene {index + 1}')
            heading.setCheckable(True)
            heading.clicked.connect(lambda checked, i=index: self.select(i, checked))
            block = SceneBlock()
            block.setMinimumHeight(110)
            block.setMaximumHeight(260)
            block.setTextInteractionFlags(Qt.TextSelectableByMouse | Qt.TextSelectableByKeyboard)
            block.show_text(body[start:end])
            block.clicked.connect(lambda i=index: self.select(i, True))
            block.cursorPositionChanged.connect(self.update_selection)
            card.addWidget(heading)
            card.addWidget(block)
            layout.addWidget(frame)
            self.blocks.append(block)
            self.headings.append(heading)
        layout.addStretch()
        old = self.scroll.takeWidget()
        if old:
            old.deleteLater()
        self.scroll.setWidget(container)
        self.update_selection()

    def select(self, index, selected):
        if selected:
            self.selected.add(index)
        else:
            self.selected.discard(index)
        self.update_selection()

    def update_selection(self):
        indices = sorted(self.selected)
        self.merge_button.setEnabled(len(indices) == 2 and indices[1] == indices[0] + 1)
        can_split = False
        if len(indices) == 1:
            block = self.blocks[indices[0]]
            cut = block.source_cursor_offset()
            can_split = bool(block._source_text[:cut].strip() and block._source_text[cut:].strip())
        self.split_button.setEnabled(can_split)
        self.selection_label.setText(f'{len(indices)} selected')
        for i, heading in enumerate(self.headings):
            heading.setChecked(i in self.selected)
            self.blocks[i].scene_selected = i in self.selected
            self.blocks[i].viewport().update()
            self.blocks[i].setStyleSheet('QPlainTextEdit { border: 2px solid palette(highlight); }'
                                         if i in self.selected else '')

    def request_split(self):
        if len(self.selected) == 1:
            index = next(iter(self.selected))
            self.split_requested.emit(index, self.blocks[index].source_cursor_offset())
