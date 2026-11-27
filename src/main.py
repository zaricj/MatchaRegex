import multiprocessing
import sys


def main() -> int:
    # Imported lazily: worker processes (spawn) re-import this module and must
    # not load the whole GUI stack.
    from PySide6.QtGui import QIcon
    from PySide6.QtWidgets import QApplication

    from app_paths import APP_ICON_FILE, APP_NAME
    from gui.main_window import MainWindow

    if sys.platform == "win32":
        # Own taskbar identity, so Windows shows the app icon instead of python.exe's.
        import ctypes

        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(f"Jovan.{APP_NAME}")

    app = QApplication(sys.argv)
    app.setApplicationName(APP_NAME)
    app.setWindowIcon(QIcon(str(APP_ICON_FILE)))
    window = MainWindow()
    window.show()
    return app.exec()


if __name__ == "__main__":
    # Required for the search worker processes in a compiled (Nuitka) build.
    multiprocessing.freeze_support()
    raise SystemExit(main())
