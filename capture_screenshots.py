"""
Capture screenshots of every DBMigratePro feature for documentation.
Saves PNGs to docs/screenshots/
"""
import sys, os, time
sys.stdout.reconfigure(encoding="utf-8")

os.makedirs(r"D:\Our_Projects\migret\docs\screenshots", exist_ok=True)
SS = r"D:\Our_Projects\migret\docs\screenshots"

from PyQt6.QtWidgets import QApplication
from PyQt6.QtCore import Qt, QTimer, QPointF, QEventLoop
from PyQt6.QtGui import QPixmap

app = QApplication.instance() or QApplication(sys.argv)
app.setStyle("Fusion")

# ── Import and launch main window ────────────────────────────────
from ui.main_window import MainWindow
win = MainWindow()
win.resize(1400, 860)
win.show()
app.processEvents()
time.sleep(0.4)
app.processEvents()

def grab(widget, name, delay=0.2):
    app.processEvents()
    time.sleep(delay)
    app.processEvents()
    px = widget.grab()
    path = os.path.join(SS, f"{name}.png")
    px.save(path)
    print(f"  Saved: {name}.png  ({px.width()}x{px.height()})")
    return path

def grab_region(widget, name, x, y, w, h, delay=0.15):
    app.processEvents()
    time.sleep(delay)
    app.processEvents()
    px = widget.grab().copy(x, y, w, h)
    path = os.path.join(SS, f"{name}.png")
    px.save(path)
    print(f"  Saved: {name}.png  (region {w}x{h})")
    return path

# ────────────────────────────────────────────────────────────────
# 01 — Welcome overlay (shown on fresh launch before clicking)
# ────────────────────────────────────────────────────────────────
print("01 Welcome overlay...")
# Re-show the overlay for screenshot
canvas = win.canvas
if hasattr(canvas, '_overlay') and canvas._overlay:
    canvas._overlay.show()
    canvas._overlay.raise_()
    app.processEvents()
    time.sleep(0.3)
grab(win, "01_welcome_overlay", delay=0.3)

# Dismiss overlay
if hasattr(canvas, '_overlay') and canvas._overlay:
    canvas._overlay.hide()
app.processEvents()

# ────────────────────────────────────────────────────────────────
# 02 — Main canvas (clean — demo nodes)
# ────────────────────────────────────────────────────────────────
print("02 Main canvas...")
grab(win, "02_main_canvas", delay=0.3)

# ────────────────────────────────────────────────────────────────
# 03 — Top bar (Home + Manage Pipeline buttons)
# ────────────────────────────────────────────────────────────────
print("03 Top bar...")
grab_region(win, "03_topbar", 0, 0, win.width(), 50)

# ────────────────────────────────────────────────────────────────
# 04 — Left palette tab (DB type icons)
# ────────────────────────────────────────────────────────────────
print("04 Left palette...")
# Find left panel
from PyQt6.QtWidgets import QSplitter, QTabWidget
splitter = win.findChild(QSplitter)
if splitter:
    left = splitter.widget(0)
    grab(left, "04_left_palette", delay=0.2)

# ────────────────────────────────────────────────────────────────
# 05 — Saved connections tab
# ────────────────────────────────────────────────────────────────
print("05 Saved connections tab...")
if splitter:
    left = splitter.widget(0)
    tabs = left.findChild(QTabWidget)
    if tabs:
        tabs.setCurrentIndex(1)   # SAVED tab
        app.processEvents()
        grab(left, "05_saved_connections", delay=0.2)
        tabs.setCurrentIndex(0)   # back to PALETTE

# ────────────────────────────────────────────────────────────────
# 06 — DB Explorer tab
# ────────────────────────────────────────────────────────────────
print("06 DB Explorer tab...")
if splitter:
    left = splitter.widget(0)
    tabs = left.findChild(QTabWidget)
    if tabs:
        # Find the explorer tab index
        for i in range(tabs.count()):
            if "EXPLORER" in tabs.tabText(i).upper():
                tabs.setCurrentIndex(i)
                app.processEvents()
                time.sleep(0.3)
                grab(left, "06_db_explorer_panel", delay=0.2)
                break
        tabs.setCurrentIndex(0)

# ────────────────────────────────────────────────────────────────
# 07 — Canvas with nodes selected (click a node)
# ────────────────────────────────────────────────────────────────
print("07 Canvas node selected + right panel...")
nodes = canvas.nodes()
if nodes:
    node = nodes[0]
    # Emit node_selected to fill right panel
    canvas.node_selected.emit(node)
    app.processEvents()
    time.sleep(0.2)
grab(win, "07_node_selected_right_panel", delay=0.3)

# ────────────────────────────────────────────────────────────────
# 08 — Right panel close-up
# ────────────────────────────────────────────────────────────────
print("08 Right panel close-up...")
if splitter:
    right = splitter.widget(2)
    grab(right, "08_right_panel", delay=0.2)

# ────────────────────────────────────────────────────────────────
# 09 — Canvas right-click context menu
# ────────────────────────────────────────────────────────────────
print("09 Canvas context menu...")
from PyQt6.QtWidgets import QMenu
from PyQt6.QtCore import QPoint
from PyQt6.QtGui import QContextMenuEvent
# Manually pop the context menu on the canvas and screenshot
menu = QMenu(win)
menu.setStyleSheet("""
    QMenu { background:#1a2035; border:1px solid #2c3547; color:#b8c2d8; font-size:12px; }
    QMenu::item:selected { background:rgba(0,212,255,0.15); color:#00d4ff; }
""")
menu.addAction("⚡  Flash Migrate")
menu.addAction("✏️  Edit Connection")
menu.addAction("🗑  Remove Node")
menu.addSeparator()
menu.addAction("➕  Add Source DB")
menu.addAction("➕  Add Target DB")
menu.addAction("⚡  Add Transform Block")
menu.addSeparator()
menu.addAction("🗑  Clear Canvas")
# Show non-blocking
menu.show()
menu.move(win.x() + 350, win.y() + 280)
app.processEvents()
time.sleep(0.2)
grab(menu, "09_context_menu", delay=0.2)
menu.hide()

# ────────────────────────────────────────────────────────────────
# 10 — Add a Transform node and connect it
# ────────────────────────────────────────────────────────────────
print("10 Transform node on canvas...")
from ui.nodes import TransformNode
tfm_node = canvas.add_transform_node(QPointF(380, 150))
app.processEvents()
grab(win, "10_transform_node", delay=0.3)

# ────────────────────────────────────────────────────────────────
# 11 — Transform dialog (rules editor)
# ────────────────────────────────────────────────────────────────
print("11 Transform rules dialog...")
from ui.main_window import _TransformDialog
dlg = _TransformDialog(win)
dlg.show()
app.processEvents()
time.sleep(0.2)
grab(dlg, "11_transform_dialog", delay=0.2)
dlg.hide()

# ────────────────────────────────────────────────────────────────
# 12 — Manage Pipeline dropdown menu
# ────────────────────────────────────────────────────────────────
print("12 Manage Pipeline menu...")
pipe_menu = win._pipe_menu
pipe_menu.show()
# Position below the manage button
mb = win._manage_btn
gpos = mb.mapToGlobal(mb.rect().bottomLeft())
pipe_menu.move(gpos)
app.processEvents()
time.sleep(0.2)
grab(pipe_menu, "12_manage_pipeline_menu", delay=0.2)
pipe_menu.hide()

# ────────────────────────────────────────────────────────────────
# 13 — Migration progress panel (simulate a running migration)
# ────────────────────────────────────────────────────────────────
print("13 Migration panel...")
from ui.migration_panel import MigrationPanel
# The panel already exists — show it with some demo rows
mp = win._mig_panel
mp.show_panel(["ORDERS", "CUSTOMERS", "PRODUCTS", "INVENTORY", "EMPLOYEES"])
app.processEvents()
time.sleep(0.1)
# Simulate some progress using the actual API
import time as _t
mp.update_table("ORDERS",    1_250_000, 1_250_000, 45000.0, 27.5, "DONE")
mp.update_table("CUSTOMERS",   420_000,   850_000, 32000.0, 13.1, "RUNNING")
mp.update_table("PRODUCTS",          0,    45_000,     0.0,  0.0, "PENDING")
mp.update_table("INVENTORY",         0,   320_000,     0.0,  0.0, "PENDING")
mp.update_table("EMPLOYEES",         0,    15_000,     0.0,  0.0, "FAILED",
                error="ORA-01555: snapshot too old during LOB read")
app.processEvents()
time.sleep(0.2)
grab(mp, "13_migration_panel", delay=0.3)
mp.hide()

# ────────────────────────────────────────────────────────────────
# 14 — CDC panel
# ────────────────────────────────────────────────────────────────
print("14 CDC panel...")
# Navigate right panel to CDC tab
try:
    rt = win._right_tabs
    for i in range(rt.count()):
        if "CDC" in rt.tabText(i).upper():
            rt.setCurrentIndex(i)
            app.processEvents()
            time.sleep(0.2)
            right = splitter.widget(2)
            grab(right, "14_cdc_panel", delay=0.2)
            break
except Exception as e:
    print(f"   CDC panel skip: {e}")

# ────────────────────────────────────────────────────────────────
# 15 — Full window with canvas edges (connected pipeline)
# ────────────────────────────────────────────────────────────────
print("15 Full canvas connected pipeline...")
# Reset right panel to connection tab
try:
    win._right_tabs.setCurrentIndex(0)
except:
    pass
canvas.node_selected.emit(None)
app.processEvents()

# Make sure we have source+target+transform wired
existing_nodes = canvas.nodes()
src_nodes = [n for n in existing_nodes if hasattr(n, 'db_type') and getattr(n,'db_type','') == 'oracle']
tgt_nodes = [n for n in existing_nodes if hasattr(n, 'db_type') and getattr(n,'db_type','') == 'postgres']
tfm_nodes = [n for n in existing_nodes if isinstance(n, TransformNode)]

if src_nodes and tfm_nodes:
    try:
        canvas.connect_nodes(src_nodes[0], tfm_nodes[0])
    except:
        pass
if tfm_nodes and tgt_nodes:
    try:
        canvas.connect_nodes(tfm_nodes[0], tgt_nodes[0])
    except:
        pass

app.processEvents()
time.sleep(0.2)
grab(win, "15_full_pipeline_canvas", delay=0.4)

# ────────────────────────────────────────────────────────────────
# 16 — Home button zoom-to-fit in action
# ────────────────────────────────────────────────────────────────
print("16 Home button / zoom-to-fit...")
win._on_home_clicked()
app.processEvents()
time.sleep(0.3)
grab(win, "16_home_zoom_fit", delay=0.3)

# ────────────────────────────────────────────────────────────────
# 17 — Canvas zoom-out state (for context)
# ────────────────────────────────────────────────────────────────
print("17 Canvas area close-up...")
grab(canvas, "17_canvas_area", delay=0.2)

print("\nAll screenshots captured!")
print(f"Saved to: {SS}")
app.quit()
