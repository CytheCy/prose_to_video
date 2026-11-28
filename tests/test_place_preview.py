"""Place selection and imports display the associated reference images."""
import os
import subprocess
import sys


def test_place_reference_preview(tmp_path):
    result = subprocess.run([sys.executable, '-c', """
import sys
from pathlib import Path
from PySide6.QtCore import QCoreApplication, QEvent
from PySide6.QtGui import QImage, QColor
from PySide6.QtWidgets import QApplication, QFileDialog
from prose_to_video.gui.main_window import MainWindow
from prose_to_video.pipeline.stills_workflow import Identity, load_workflow
from prose_to_video.storage.project_files import create_project

app = QApplication([])
window = MainWindow()
session = create_project(Path(sys.argv[1]), 'preview')
window.load(session)
for name, color in [('hall.png', 'red'), ('hall-side.png', 'green'), ('garden.png', 'blue')]:
    image = QImage(200, 100, QImage.Format_RGB32)
    image.fill(QColor(color))
    assert image.save(str(session.root / 'references' / name))
window.state.catalogs = [
    Identity(kind='Place', name='Hall', description='',
        references=['references/hall.png', 'references/hall-side.png']),
    Identity(kind='Place', name='Garden', description='', references=['references/garden.png']),
    Identity(kind='Place', name='No image', description=''),
    Identity(kind='Place', name='Missing image', description='', references=['references/missing.png']),
]
window.state.world_prompt = 'A fantasy world'
window.refresh()
window.workspace_tabs.setCurrentWidget(window.place)
window.show()
app.processEvents()
listing = window.catalog_lists['Place']
preview = window.place_reference_preview
def color():
    return preview.pixmap().toImage().pixelColor(0, 0)
assert listing.currentRow() == 0
assert preview.pixmap().isNull() and 'Select a place' in preview.text()
listing.setCurrentRow(1)
assert color() == QColor('red')
assert window.place_reference_position.text() == '1 / 2'
assert not window.previous_place_reference.isEnabled()
window.next_place_reference.click()
assert color() == QColor('green')
assert window.place_reference_position.text() == '2 / 2'
assert not window.next_place_reference.isEnabled()
window.previous_place_reference.click()
assert color() == QColor('red')
window.next_place_reference.click()
listing.setCurrentRow(2)
assert color() == QColor('blue')
assert window.place_reference_navigation.isHidden()
listing.setCurrentRow(1)
assert color() == QColor('red')
window.resize(1000, 700)
app.processEvents()
assert preview.pixmap().width() <= preview.width()
assert preview.pixmap().height() <= preview.height()
listing.setCurrentRow(3)
assert preview.pixmap().isNull() and 'No reference image' in preview.text()
listing.setCurrentRow(4)
assert preview.pixmap().isNull() and 'missing or unreadable' in preview.text()

# Execute the real import callback synchronously to verify immediate display
# and persistence without timing the background worker.
listing.setCurrentRow(1)
QFileDialog.getOpenFileName = lambda *args: (str(session.root / 'references/garden.png'), '')
window.run = lambda work, done, **kwargs: done(work(None, lambda *_: None))
window.import_reference('Place')
assert color() == QColor('blue')
assert window.place_reference_position.text() == '3 / 3'
assert len(load_workflow(session).catalogs[0].references) == 3
window.refresh()
assert listing.currentRow() == 1 and color() == QColor('blue')
window.state.catalogs = []
window.refresh()
assert preview.pixmap().isNull() and 'Select a place' in preview.text()
window.close()
window.deleteLater()
QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
app.processEvents()
""", str(tmp_path)], capture_output=True, text=True, timeout=30,
        env={**os.environ, 'QT_QPA_PLATFORM': 'offscreen',
             'XDG_CONFIG_HOME': str(tmp_path / 'config')})
    assert result.returncode == 0, result.stderr
