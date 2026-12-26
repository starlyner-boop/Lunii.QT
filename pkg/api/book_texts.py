"""
Texts shown or spoken ON THE DEVICE, in the language chosen for the book.
They do not depend on Lunii.QT's interface language (a French book can be built from an English Windows).
"""
from PySide6.QtCore import QLocale

LANGUAGES = [("fr", "Français"), ("en", "English")]

TEXTS = {
    "fr": {
        "chapter_of": "Chapitre %d / %d",        # Lua string.format
        "chapter_at": "Chapitre %d, à %s",
        "resume": "Reprendre la lecture",
        "from_start": "Depuis le début",
        "start": "Commencer l'écoute",
        "chapters": "Chapitres",
        "listened": "Écouté",
        "paused": "Pause",
        "choose_chapter": "Choisis un chapitre",
        "slice_chapter": "Chapitre {} / {}",      # Python format (Lunii pictures)
    },
    "en": {
        "chapter_of": "Chapter %d / %d",
        "chapter_at": "Chapter %d, at %s",
        "resume": "Resume listening",
        "from_start": "From the beginning",
        "start": "Start listening",
        "chapters": "Chapters",
        "listened": "Listened",
        "paused": "Pause",
        "choose_chapter": "Choose a chapter",
        "slice_chapter": "Chapter {} / {}",
    },
}


def default_language() -> str:
    return "fr" if QLocale.system().language() == QLocale.French else "en"


def texts(language: str) -> dict:
    return TEXTS.get(language, TEXTS["fr"])
