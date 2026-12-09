"""Double-clicking the Log tab opens the live log in its own window and back."""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402


@pytest.fixture(scope="module")
def win():
    """The real log tab and full-screen methods on a light shell. (A full
    MainWindow loads the user's saved state and background services; the
    real window was checked by hand with the same round trip.)"""
    from PyQt6.QtWidgets import QApplication, QMainWindow, QTabWidget, QWidget
    # Keep the reference: an unreferenced QApplication is collected at once
    # and the next widget aborts the process.
    app = QApplication.instance() or QApplication([])  # noqa: F841
    from ui.main_window import MainWindow
    w = MainWindow.__new__(MainWindow)
    QMainWindow.__init__(w)
    w._right_tabs = QTabWidget()
    w.setCentralWidget(w._right_tabs)
    for name in ("Actions", "📋 Tables", "📊 Perf"):
        w._right_tabs.addTab(QWidget(), name)
    w._log_tab_widget = w._build_log_tab()
    w._right_tabs.addTab(w._log_tab_widget, "📝 Log")
    w._right_tabs.tabBarDoubleClicked.connect(w._on_right_tab_double_clicked)
    yield w
    w.close()


def _log_idx(w):
    return w._right_tabs.indexOf(w._log_tab_widget)


def test_double_click_opens_and_returns_the_same_live_log(win):
    idx = _log_idx(win)
    assert idx >= 0
    win._on_right_tab_double_clicked(idx)
    dlg = win._log_full_dlg
    assert dlg is not None and dlg.isVisible()
    assert win._log_tab_widget.window() is dlg              # the real widget moved
    assert win._right_tabs.tabText(idx) == "📝 Log"         # tab bar unchanged
    assert "13px" in win._log_view.styleSheet()             # larger text

    win.log_line_test = "migration line while full screen"
    win._log("OK", win.log_line_test)                        # writes still land
    assert win.log_line_test in win._log_view.toPlainText()

    win._on_right_tab_double_clicked(idx)                    # double-click placeholder → back
    assert win._log_full_dlg is None
    assert win._right_tabs.indexOf(win._log_tab_widget) == idx
    assert win._log_tab_widget.window() is win
    assert "9px" in win._log_view.styleSheet()
    assert win.log_line_test in win._log_view.toPlainText()


def test_button_and_close_also_return_it(win):
    win._toggle_log_fullscreen()
    dlg = win._log_full_dlg
    dlg.reject()                                             # what Esc / the X button do
    assert win._log_full_dlg is None
    assert win._right_tabs.indexOf(win._log_tab_widget) >= 0


def test_other_tabs_ignore_double_click(win):
    win._on_right_tab_double_clicked(0)
    assert win._log_full_dlg is None


def test_warning_switches_to_the_log_tab_not_perf(win):
    win._right_tabs.setCurrentIndex(0)
    win._log("WARN", "something to look at")
    assert win._right_tabs.currentWidget() is win._log_tab_widget
