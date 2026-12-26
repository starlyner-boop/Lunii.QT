"""
"Create an audiobook" dialog : pick MP3 chapters + a cover, build a STUdio pack and import it.
"""
import os
from pathlib import Path
from typing import List, Optional

from PySide6.QtCore import Qt, QObject, QThread, Signal, QUrl
from PySide6.QtGui import QPixmap, QDesktopServices
from PySide6.QtWidgets import (QDialog, QVBoxLayout, QHBoxLayout, QGridLayout, QLabel, QLineEdit, QPushButton,
                               QListWidget, QListWidgetItem, QFileDialog, QCheckBox, QProgressBar, QMessageBox,
                               QAbstractItemView, QGroupBox, QFrame, QComboBox)

from pkg.api.audiobook import (AUDIO_EXT, IMAGE_EXT, DEFAULT_SEEK_STEP, SEEK_STEPS, BuildAborted, Chapter, build_audiobook_pack, default_chapter_name,
                               find_cover, guess_book_title, guess_chapter_name, natural_key, safe_filename,
                               tts_available)
from pkg.api.constants import which_ffmpeg
from pkg.api.book_texts import LANGUAGES, default_language
from pkg.api.flam_audiobook import build_flam_audiobook_pack
from pkg.tutorial_window import load_setting, save_setting

FORMAT_FLAM, FORMAT_LUNII = "flam", "lunii"

ROLE_PATH = Qt.UserRole


class _BuildWorker(QObject):
    progress = Signal(int, int, str)
    finished = Signal(str, str, bool)   # zip path, error message, aborted

    def __init__(self, builder, kwargs):
        super().__init__()
        self.builder = builder
        self.kwargs = kwargs
        self.aborted = False

    def run(self):
        try:
            path = self.builder(progress=lambda a, b, m: self.progress.emit(a, b, m),
                                        abort=lambda: self.aborted, **self.kwargs)
            self.finished.emit(path, "", False)
        except BuildAborted:
            self.finished.emit("", "", True)
        except Exception as e:
            self.finished.emit("", str(e), False)


class ChapterList(QListWidget):
    """Reorderable list that also accepts audio files dropped from the file explorer."""
    files_dropped = Signal(list)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.setDragDropMode(QAbstractItemView.InternalMove)
        self.setAcceptDrops(True)
        self.setEditTriggers(QAbstractItemView.DoubleClicked | QAbstractItemView.EditKeyPressed)
        self.setAlternatingRowColors(True)

    def dragEnterEvent(self, event):
        if event.mimeData().hasUrls():
            event.acceptProposedAction()
        else:
            super().dragEnterEvent(event)

    def dragMoveEvent(self, event):
        if event.mimeData().hasUrls():
            event.acceptProposedAction()
        else:
            super().dragMoveEvent(event)

    def dropEvent(self, event):
        if event.mimeData().hasUrls():
            self.files_dropped.emit([u.toLocalFile() for u in event.mimeData().urls()])
            event.acceptProposedAction()
        else:
            super().dropEvent(event)


class AudiobookDialog(QDialog):
    def __init__(self, parent=None, can_import=False, files: Optional[List[str]] = None, device_is_flam: bool = False):
        super().__init__(parent)
        self.device_is_flam = device_is_flam
        self.setWindowTitle(self.tr("Create an audiobook"))
        self.setMinimumSize(720, 560)
        self.can_import = can_import
        self.cover: Optional[bytes] = None
        self.cover_auto = True
        self.result_zip: Optional[str] = None
        self.thread: Optional[QThread] = None
        self.worker: Optional[_BuildWorker] = None
        self.import_after = False
        self.default_out_dir = str(Path.home() / "Documents" / self.tr("Lunii - Audiobooks"))

        self._build_ui()
        self._update_buttons()
        if files:
            self.add_paths(files)

    # ------------------------------------------------------------------ UI
    def _build_ui(self):
        root = QVBoxLayout(self)

        # title + cover
        top = QHBoxLayout()
        info = QGridLayout()
        info.addWidget(QLabel(self.tr("Book title:")), 0, 0)
        self.le_title = QLineEdit()
        self.le_title.setPlaceholderText(self.tr("e.g. The Little Prince"))
        self.le_title.textChanged.connect(self._update_buttons)
        info.addWidget(self.le_title, 0, 1)
        info.addWidget(QLabel(self.tr("Description:")), 1, 0)
        self.le_desc = QLineEdit()
        self.le_desc.setPlaceholderText(self.tr("(optional)"))
        info.addWidget(self.le_desc, 1, 1)
        info.setRowStretch(2, 1)
        top.addLayout(info, 1)

        cover_box = QVBoxLayout()
        self.lbl_cover = QLabel(self.tr("No\ncover"))
        self.lbl_cover.setFixedSize(160, 120)
        self.lbl_cover.setAlignment(Qt.AlignCenter)
        self.lbl_cover.setFrameShape(QFrame.Box)
        self.lbl_cover.setToolTip(self.tr("Click to choose the cover picture"))
        self.lbl_cover.mousePressEvent = lambda e: self.choose_cover()
        cover_box.addWidget(self.lbl_cover)
        row = QHBoxLayout()
        btn = QPushButton(self.tr("Cover..."))
        btn.clicked.connect(self.choose_cover)
        row.addWidget(btn)
        self.btn_cover_rm = QPushButton("✕")
        self.btn_cover_rm.setFixedWidth(28)
        self.btn_cover_rm.setToolTip(self.tr("Remove the cover"))
        self.btn_cover_rm.clicked.connect(lambda: self.set_cover(None, auto=False))
        row.addWidget(self.btn_cover_rm)
        cover_box.addLayout(row)
        top.addLayout(cover_box)
        root.addLayout(top)

        # chapters
        group = QGroupBox(self.tr("Chapters, in reading order"))
        gl = QHBoxLayout(group)
        self.list = ChapterList()
        self.list.setToolTip(self.tr("Double-click: rename (this name is the one announced)\n"
                                     "Drag: reorder\nYou can also drop MP3 files, a folder or a picture here"))
        self.list.files_dropped.connect(self.add_paths)
        self.list.model().rowsInserted.connect(self._update_buttons)
        self.list.model().rowsRemoved.connect(self._update_buttons)
        self.list.itemSelectionChanged.connect(self._update_buttons)
        gl.addWidget(self.list, 1)

        side = QVBoxLayout()
        for text, slot in [(self.tr("Add MP3 files..."), self.add_files),
                           (self.tr("Add a folder..."), self.add_folder)]:
            b = QPushButton(text)
            b.clicked.connect(slot)
            side.addWidget(b)
        side.addSpacing(10)
        self.btn_up = QPushButton(self.tr("▲ Up"))
        self.btn_up.clicked.connect(lambda: self.move_selected(-1))
        self.btn_down = QPushButton(self.tr("▼ Down"))
        self.btn_down.clicked.connect(lambda: self.move_selected(1))
        self.btn_sort = QPushButton(self.tr("Sort by file name"))
        self.btn_sort.clicked.connect(self.sort_by_filename)
        self.btn_rm = QPushButton(self.tr("Remove"))
        self.btn_rm.clicked.connect(self.remove_selected)
        self.btn_clear = QPushButton(self.tr("Clear all"))
        self.btn_clear.clicked.connect(self.list.clear)
        for b in (self.btn_up, self.btn_down, self.btn_sort, self.btn_rm, self.btn_clear):
            side.addWidget(b)
        side.addStretch(1)
        gl.addLayout(side)
        root.addWidget(group, 1)

        # options
        opts = QGroupBox(self.tr("Options"))
        ol = QGridLayout(opts)
        ol.addWidget(QLabel(self.tr("Format:")), 0, 0)
        self.cb_format = QComboBox()
        self.cb_format.addItem(self.tr("Native Flam (colour screen, free seeking, resume where you stopped)"), FORMAT_FLAM)
        self.cb_format.addItem(self.tr("Lunii (Lunii storyteller and Flam, chapters cut into slices)"), FORMAT_LUNII)
        self.cb_format.setToolTip(self.tr("Native Flam: uses the Flam's own audio player (wheel = rewind / fast forward,\n"
                                          "position saved for each chapter). Only works on the Flam it is imported to.\n"
                                          "Lunii: works on every Lunii storyteller and on the Flam (firmware 2.x)."))
        self.cb_format.setCurrentIndex(0 if self.device_is_flam else 1)
        self.cb_format.currentIndexChanged.connect(self._update_buttons)
        ol.addWidget(self.cb_format, 0, 1, 1, 2)
        ol.addWidget(QLabel(self.tr("Book language:")), 1, 0)
        self.cb_lang = QComboBox()
        for code, name in LANGUAGES:
            self.cb_lang.addItem(name, code)
        self.cb_lang.setToolTip(self.tr("Language of the texts shown on the device and of the synthetic voice"))
        lang = load_setting("book_language", default_language())
        self.cb_lang.setCurrentIndex(max(0, self.cb_lang.findData(lang)))
        self.cb_lang.currentIndexChanged.connect(lambda: save_setting("book_language", self.cb_lang.currentData()))
        ol.addWidget(self.cb_lang, 1, 1, 1, 2)
        self.cb_tts = QCheckBox(self.tr("Announce the title and chapter names with a synthetic voice"))
        self.cb_tts.setChecked(tts_available())
        self.cb_tts.setEnabled(tts_available())
        if not tts_available():
            self.cb_tts.setToolTip(self.tr("Only available on Windows"))
        ol.addWidget(self.cb_tts, 2, 0, 1, 3)
        self.cb_nm = QCheckBox(self.tr("Enable night mode"))
        ol.addWidget(self.cb_nm, 3, 0, 1, 3)
        self.lbl_seek = QLabel(self.tr("Wheel during playback:"))
        ol.addWidget(self.lbl_seek, 4, 0)
        self.cb_seek = QComboBox()
        for step in SEEK_STEPS:
            if step == 0:
                label = self.tr("Disabled (one file per chapter)")
            elif step < 60:
                label = self.tr("Skip {} seconds").format(step)
            else:
                label = self.tr("Skip {} min").format(step // 60)
            self.cb_seek.addItem(label, step)
        self.cb_seek.setCurrentIndex(SEEK_STEPS.index(DEFAULT_SEEK_STEP))
        self.cb_seek.setToolTip(self.tr("Each chapter is cut into slices of this length.\n"
                                        "While listening, turn the wheel to go back or forward by one slice;\n"
                                        "the screen shows the position in the chapter.\n"
                                        "Shorter slices = finer moves, but a bigger pack."))
        ol.addWidget(self.cb_seek, 4, 1, 1, 2)
        ol.addWidget(QLabel(self.tr("Packs folder:")), 5, 0)
        self.le_out = QLineEdit(self.default_out_dir)
        ol.addWidget(self.le_out, 5, 1)
        b = QPushButton("...")
        b.setFixedWidth(28)
        b.clicked.connect(self.choose_out_dir)
        ol.addWidget(b, 5, 2)
        root.addWidget(opts)

        # progress + actions
        self.lbl_status = QLabel("")
        self.pbar = QProgressBar()
        self.pbar.setVisible(False)
        root.addWidget(self.lbl_status)
        root.addWidget(self.pbar)

        bottom = QHBoxLayout()
        if not which_ffmpeg():
            warn = QLabel(self.tr("⚠ FFMPEG is missing (see Tools menu to install it)"))
            warn.setStyleSheet("color: #c0392b")
            bottom.addWidget(warn)
        bottom.addStretch(1)
        self.btn_pack = QPushButton(self.tr("Create pack only"))
        self.btn_pack.clicked.connect(lambda: self.start_build(import_after=False))
        self.btn_import = QPushButton(self.tr("Create and import"))
        self.btn_import.setDefault(True)
        self.btn_import.clicked.connect(lambda: self.start_build(import_after=True))
        if not self.can_import:
            self.btn_import.setToolTip(self.tr("Connect and select your Lunii/Flam to import directly"))
        self.btn_close = QPushButton(self.tr("Close"))
        self.btn_close.clicked.connect(self.reject)
        for b in (self.btn_pack, self.btn_import, self.btn_close):
            bottom.addWidget(b)
        root.addLayout(bottom)

    def _update_buttons(self, *args):
        busy = self.thread is not None
        has_sel = bool(self.list.selectedItems())
        for b in (self.btn_up, self.btn_down, self.btn_rm):
            b.setEnabled(has_sel and not busy)
        ready = self.list.count() > 0 and bool(self.le_title.text().strip()) and bool(which_ffmpeg()) and not busy
        flam = self.is_flam_format()
        for w in (self.cb_nm, self.cb_seek, self.lbl_seek):
            w.setEnabled(not flam and not busy)
        self.cb_format.setEnabled(not busy)
        importable = self.can_import and (self.device_is_flam or not flam)
        self.btn_pack.setEnabled(ready)
        self.btn_import.setEnabled(ready and importable)
        if self.can_import and not importable:
            self.btn_import.setToolTip(self.tr("A native Flam pack can only be imported on a Flam"))
        elif self.can_import:
            self.btn_import.setToolTip("")
        self.btn_cover_rm.setEnabled(self.cover is not None and not busy)
        self.btn_close.setText(self.tr("Cancel") if busy else self.tr("Close"))

    # ------------------------------------------------------------------ chapters
    def add_paths(self, paths: List[str]):
        files, images = [], []
        for p in paths:
            p = Path(p)
            if p.is_dir():
                for f in p.iterdir():
                    if f.suffix.lower() in AUDIO_EXT:
                        files.append(str(f))
            elif p.suffix.lower() in AUDIO_EXT:
                files.append(str(p))
            elif p.suffix.lower() in IMAGE_EXT:
                images.append(str(p))

        if images:
            self.set_cover(Path(images[0]).read_bytes(), auto=False)
        if not files:
            return

        files.sort(key=lambda f: natural_key(Path(f).name))
        was_empty = self.list.count() == 0
        for f in files:
            index = self.list.count() + 1
            item = QListWidgetItem(guess_chapter_name(f, index))
            item.setData(ROLE_PATH, f)
            item.setToolTip(f)
            item.setFlags(item.flags() | Qt.ItemIsEditable)
            self.list.addItem(item)

        if was_empty and not self.le_title.text().strip():
            self.le_title.setText(guess_book_title(files))
        if self.cover is None and self.cover_auto:
            found = find_cover(files)
            if found:
                self.set_cover(found, auto=True)
        self._update_buttons()

    def add_files(self):
        exts = " ".join(f"*{e}" for e in AUDIO_EXT)
        files, _ = QFileDialog.getOpenFileNames(self, self.tr("Choose the chapters"), "",
                                                self.tr("Audio files") + f" ({exts});;" + self.tr("All files") + " (*)")
        if files:
            self.add_paths(files)

    def add_folder(self):
        folder = QFileDialog.getExistingDirectory(self, self.tr("Choose the audiobook folder"))
        if folder:
            self.add_paths([folder])

    def move_selected(self, offset):
        rows = sorted(self.list.row(i) for i in self.list.selectedItems())
        if not rows:
            return
        if (offset < 0 and rows[0] == 0) or (offset > 0 and rows[-1] == self.list.count() - 1):
            return
        for row in (rows if offset < 0 else reversed(rows)):
            item = self.list.takeItem(row)
            self.list.insertItem(row + offset, item)
        self.list.clearSelection()
        for row in rows:
            self.list.item(row + offset).setSelected(True)

    def sort_by_filename(self):
        items = [self.list.takeItem(0) for _ in range(self.list.count())]
        items.sort(key=lambda it: natural_key(Path(it.data(ROLE_PATH)).name))
        for it in items:
            self.list.addItem(it)

    def remove_selected(self):
        for item in self.list.selectedItems():
            self.list.takeItem(self.list.row(item))

    # ------------------------------------------------------------------ cover / output
    def choose_cover(self):
        if self.thread:
            return
        exts = " ".join(f"*{e}" for e in IMAGE_EXT)
        file, _ = QFileDialog.getOpenFileName(self, self.tr("Choose the cover"), "", self.tr("Pictures") + f" ({exts})")
        if file:
            self.set_cover(Path(file).read_bytes(), auto=False)

    def set_cover(self, data: Optional[bytes], auto: bool):
        self.cover_auto = auto
        pix = QPixmap()
        if data and pix.loadFromData(data):
            self.cover = data
            self.lbl_cover.setPixmap(pix.scaled(self.lbl_cover.size(), Qt.KeepAspectRatio, Qt.SmoothTransformation))
        else:
            self.cover = None
            self.lbl_cover.setPixmap(QPixmap())
            self.lbl_cover.setText(self.tr("No\ncover"))
        self._update_buttons()

    def choose_out_dir(self):
        folder = QFileDialog.getExistingDirectory(self, self.tr("Packs folder"), self.le_out.text())
        if folder:
            self.le_out.setText(folder)

    # ------------------------------------------------------------------ build
    def chapters(self) -> List[Chapter]:
        result = []
        for i in range(self.list.count()):
            it = self.list.item(i)
            result.append(Chapter(it.data(ROLE_PATH), it.text().strip() or default_chapter_name(i + 1)))
        return result

    def is_flam_format(self) -> bool:
        return self.cb_format.currentData() == FORMAT_FLAM

    def start_build(self, import_after: bool):
        title = self.le_title.text().strip()
        out_dir = self.le_out.text().strip() or self.default_out_dir
        flam = self.is_flam_format()
        out_zip = os.path.join(out_dir, f"{safe_filename(title)}{'.flam.plain.pk' if flam else '.zip'}")
        if os.path.exists(out_zip):
            answer = QMessageBox.question(self, self.tr("Existing pack"),
                                          self.tr("'{}' already exists in this folder.\nReplace it?").format(Path(out_zip).name))
            if answer != QMessageBox.Yes:
                return

        self.import_after = import_after
        common = dict(title=title, chapters=self.chapters(), cover=self.cover,
                      description=self.le_desc.text().strip(), announce=self.cb_tts.isChecked(),
                      language=self.cb_lang.currentData())
        if flam:
            self.worker = _BuildWorker(build_flam_audiobook_pack, dict(common, out_path=out_zip))
        else:
            self.worker = _BuildWorker(build_audiobook_pack, dict(common, out_zip=out_zip, night_mode=self.cb_nm.isChecked(),
                                                                  seek_step=self.cb_seek.currentData()))
        self.thread = QThread()
        self.worker.moveToThread(self.thread)
        self.thread.started.connect(self.worker.run)
        self.worker.progress.connect(self.on_progress)
        self.worker.finished.connect(self.on_finished)

        self.pbar.setVisible(True)
        self.pbar.setValue(0)
        self.list.setEnabled(False)
        self.thread.start()
        self._update_buttons()

    def on_progress(self, step, total, msg):
        self.pbar.setMaximum(total)
        self.pbar.setValue(step)
        self.lbl_status.setText(msg)

    def on_finished(self, path, error, aborted):
        self.thread.quit()
        self.thread.wait()
        self.worker.deleteLater()
        self.thread.deleteLater()
        self.thread = None
        self.worker = None
        self.pbar.setVisible(False)
        self.list.setEnabled(True)
        self._update_buttons()

        if aborted or error:
            self.lbl_status.setText("")
            if error:
                QMessageBox.critical(self, self.tr("Error"), self.tr("The pack creation failed:") + f"\n\n{error}")
            return

        self.result_zip = path
        if self.import_after:
            self.accept()
            return

        self.lbl_status.setText(self.tr("✅ Pack created: {}").format(path))
        box = QMessageBox(self)
        box.setWindowTitle(self.tr("Pack created"))
        box.setText(self.tr("The pack has been created:\n{}\n\nYou can import it later with Stories > Import, "
                            "or by dropping it on the story list.").format(path))
        open_btn = box.addButton(self.tr("Open folder"), QMessageBox.ActionRole)
        box.addButton(QMessageBox.Ok)
        box.exec()
        if box.clickedButton() == open_btn:
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(Path(path).parent)))

    def reject(self):
        if self.worker:
            self.worker.aborted = True
            self.lbl_status.setText(self.tr("Cancelling..."))
            return
        super().reject()
