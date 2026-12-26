import sys

from PySide6.QtWidgets import QApplication
from PySide6.QtCore import QTranslator, QLocale, Qt

from pkg.main_window import MainWindow


if __name__ == "__main__":
    app = QApplication([])
    app.setStyle("WindowsVista")   # ou "fusion", "Windows", "macos", "gtk"
    app.setAttribute(Qt.AA_DontShowIconsInMenus, False)

    translator = QTranslator(app)
    locale = QLocale.system().name()  # e.g., 'fr_FR'
    # locale = "fr_FR"
    path = ':/translations/locales'
    # exact locale first, then the main one of the language (ex: fr_CA -> fr_FR)
    language = locale.split("_")[0]
    for name in (locale, f"{language}_{language.upper()}"):
        if translator.load(f"{path}/{name}.qm"):
            app.installTranslator(translator)
            break

    window = MainWindow(app)
    window.show()

    sys.exit(app.exec())
