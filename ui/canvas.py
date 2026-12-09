"""
Migration Canvas — the drag & drop visual pipeline builder.
Built on QGraphicsScene + QGraphicsView.
"""
from PyQt6.QtCore import QLineF, QPointF, Qt, pyqtSignal
from PyQt6.QtGui import QBrush, QColor, QCursor, QKeyEvent, QPainter, QPen, QWheelEvent
from PyQt6.QtWidgets import (
    QGraphicsLineItem, QGraphicsScene, QGraphicsView, QMenu,
)

from .edges import PipelineEdge
from .nodes import DBNode, TransformNode
from .welcome_overlay import WelcomeOverlay


# How close (px in scene coords) the cursor must be to a port to snap
_PORT_SNAP_DIST = 18


class MigrationCanvas(QGraphicsView):
    """
    Interactive drag-and-drop canvas for building migration pipelines.

    Features:
    - Drag DB nodes from sidebar, drop onto canvas
    - Click node output port (right circle) → drag to target input port (left circle)
    - Right-click node for context menu (edit, delete, flash migrate)
    - Zoom with scroll wheel, pan with middle mouse / Space+drag
    - Animated arrows when migration is running
    - Clicking a node emits node_selected so the right panel can update
    """

    migration_requested      = pyqtSignal(object, object)   # source_node, target_node
    node_selected            = pyqtSignal(object)           # DBNode (or None)
    transform_edit_requested = pyqtSignal(object)           # TransformNode

    def __init__(self, parent=None):
        super().__init__(parent)
        self._scene = QGraphicsScene(self)
        self._scene.setSceneRect(-2000, -2000, 4000, 4000)
        self.setScene(self._scene)

        # Visual style
        self.setBackgroundBrush(QBrush(QColor("#080b11")))
        self.setRenderHint(QPainter.RenderHint.Antialiasing)
        self.setDragMode(QGraphicsView.DragMode.RubberBandDrag)
        self.setTransformationAnchor(QGraphicsView.ViewportAnchor.AnchorUnderMouse)
        self.setResizeAnchor(QGraphicsView.ViewportAnchor.AnchorUnderMouse)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)

        self._draw_grid()

        # State for drawing new edge by port-drag
        self._connecting        = False
        self._connect_source:   DBNode = None
        self._temp_line:        QGraphicsLineItem = None

        # Pan-with-space
        self._panning           = False
        self._pan_start         = QPointF()

        self._nodes: list[DBNode] = []
        self._edges: list[PipelineEdge] = []

        # ── Welcome overlay (shown until first interaction) ────────────────────
        self._overlay = WelcomeOverlay(self)
        self._overlay.dismissed.connect(self._dismiss_overlay)
        self._overlay.raise_()
        self._overlay.show()

    # ────────────────────────────────────────────────
    # Overlay management
    # ────────────────────────────────────────────────
    def _dismiss_overlay(self):
        """Called when user clicks the welcome overlay."""
        if self._overlay:
            self._overlay.hide()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if self._overlay and self._overlay.isVisible():
            self._overlay.setGeometry(self.rect())

    # ────────────────────────────────────────────────
    # Grid background
    # ────────────────────────────────────────────────
    def _draw_grid(self) -> None:
        """Draw a subtle dot-grid background."""
        grid_color = QColor("#1a2035")
        pen = QPen(grid_color, 1)
        step = 30
        for x in range(-2000, 2001, step):
            for y in range(-2000, 2001, step):
                self._scene.addEllipse(x - 1, y - 1, 2, 2, pen, QBrush(grid_color))

    # ────────────────────────────────────────────────
    # Node management
    # ────────────────────────────────────────────────
    def add_db_node(
        self,
        db_type: str,
        conn_name: str,
        tables: list[str] = None,
        pos: QPointF = None,
    ) -> DBNode:
        self._dismiss_overlay()          # first node dismisses welcome screen
        node = DBNode(db_type, conn_name, tables)
        if pos:
            node.setPos(pos)
        else:
            offset = len(self._nodes) * 240
            node.setPos(QPointF(offset, 100))
        self._scene.addItem(node)
        self._nodes.append(node)
        return node

    def add_transform_node(self, pos: QPointF = None) -> TransformNode:
        node = TransformNode()
        if pos:
            node.setPos(pos)
        self._scene.addItem(node)
        self._nodes.append(node)   # FIX: include in port hit-test + edge tracking
        return node

    def connect_nodes(self, source: DBNode, target) -> PipelineEdge:
        # Avoid duplicate edges between same pair
        for e in self._edges:
            if e.source == source and e.target == target:
                return e
        edge = PipelineEdge(source, target)
        self._scene.addItem(edge)
        self._edges.append(edge)
        if hasattr(source, "add_edge"):
            source.add_edge(edge)
        if hasattr(target, "add_edge"):
            target.add_edge(edge)
        return edge

    # ── Public read-only accessors ────────────────────────────────
    def nodes(self) -> list:
        """Return a shallow copy of the current node list."""
        return list(self._nodes)

    def edges(self) -> list:
        """Return a shallow copy of the current edge list."""
        return list(self._edges)

    def clear_canvas(self) -> None:
        self._scene.clear()
        self._nodes.clear()
        self._edges.clear()
        self._connecting = False
        self._connect_source = None
        self._temp_line = None
        self._draw_grid()

    # ── Shared node-removal helper ────────────────────────────────────────────
    def _remove_node(self, item) -> None:
        """
        Remove one node AND every edge that touches it from both the scene
        and the internal lists.  This is the single correct place to do it —
        all other deletion paths call this method so nothing is ever orphaned.
        """
        # 1. Collect edges that touch this node
        dead_edges = [
            e for e in self._edges
            if e.source is item or e.target is item
        ]
        # 2. Remove each edge from the scene first
        for e in dead_edges:
            self._scene.removeItem(e)
        # 3. Drop them from the tracking list
        self._edges = [e for e in self._edges if e not in dead_edges]
        # 4. Remove the node itself from scene + list
        self._scene.removeItem(item)
        if item in self._nodes:
            self._nodes.remove(item)

    def remove_selected_nodes(self) -> list:
        """
        Remove every currently-selected node (and any edges touching it).
        Returns the list of removed node names so callers can log them.
        """
        from .nodes import TransformNode
        selected = [
            item for item in self._scene.selectedItems()
            if isinstance(item, (DBNode, TransformNode))
        ]
        removed_names = []
        for item in selected:
            name = getattr(item, "conn_name", getattr(item, "db_type", "node"))
            self._remove_node(item)
            removed_names.append(name)
        return removed_names

    # ────────────────────────────────────────────────
    # Mouse events — port-drag edge drawing + node selection
    # ────────────────────────────────────────────────
    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            pos = self.mapToScene(event.position().toPoint())

            # 1️⃣  Check if clicking near an OUTPUT port of any node
            for node in self._nodes:
                out = node.output_port_pos()
                if (pos - out).manhattanLength() <= _PORT_SNAP_DIST:
                    # Start drawing a new edge
                    self._connecting = True
                    self._connect_source = node
                    pen = QPen(QColor("#f97316"), 2, Qt.PenStyle.DashLine)
                    self._temp_line = QGraphicsLineItem(
                        QLineF(out.x(), out.y(), pos.x(), pos.y())
                    )
                    self._temp_line.setPen(pen)
                    self._temp_line.setZValue(100)
                    self._scene.addItem(self._temp_line)
                    self.setCursor(QCursor(Qt.CursorShape.CrossCursor))
                    event.accept()
                    return

            # 2️⃣  Emit node_selected when clicking a node body
            item = self._scene.itemAt(pos, self.transform())
            if isinstance(item, DBNode):
                self.node_selected.emit(item)
            else:
                self.node_selected.emit(None)

        # 3️⃣  Middle-mouse pan
        elif event.button() == Qt.MouseButton.MiddleButton:
            self._panning = True
            self._pan_start = event.position()
            self.setCursor(QCursor(Qt.CursorShape.ClosedHandCursor))
            event.accept()
            return

        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:
        if self._connecting and self._temp_line:
            pos = self.mapToScene(event.position().toPoint())
            line = self._temp_line.line()
            self._temp_line.setLine(line.x1(), line.y1(), pos.x(), pos.y())

            # Highlight nearest input port as snap target
            snap = self._nearest_input_port(pos)
            if snap:
                self.setCursor(QCursor(Qt.CursorShape.CrossCursor))
            event.accept()
            return

        if self._panning:
            delta = event.position() - self._pan_start
            self._pan_start = event.position()
            self.horizontalScrollBar().setValue(
                self.horizontalScrollBar().value() - int(delta.x())
            )
            self.verticalScrollBar().setValue(
                self.verticalScrollBar().value() - int(delta.y())
            )
            event.accept()
            return

        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:
        if self._connecting and event.button() == Qt.MouseButton.LeftButton:
            pos = self.mapToScene(event.position().toPoint())

            # Check for snap to an INPUT port
            target = self._nearest_input_port(pos)
            if target and target != self._connect_source:
                self.connect_nodes(self._connect_source, target)

            # Clean up temp line
            if self._temp_line:
                self._scene.removeItem(self._temp_line)
                self._temp_line = None

            self._connecting = False
            self._connect_source = None
            self.setCursor(QCursor(Qt.CursorShape.ArrowCursor))
            event.accept()
            return

        if self._panning and event.button() == Qt.MouseButton.MiddleButton:
            self._panning = False
            self.setCursor(QCursor(Qt.CursorShape.ArrowCursor))
            event.accept()
            return

        super().mouseReleaseEvent(event)

    def _nearest_input_port(self, pos: QPointF):
        """Return the DBNode whose INPUT port is within snap distance, or None."""
        for node in self._nodes:
            inp = node.input_port_pos()
            if (pos - inp).manhattanLength() <= _PORT_SNAP_DIST:
                return node
        return None

    # ────────────────────────────────────────────────
    # Context menu
    # ────────────────────────────────────────────────
    def contextMenuEvent(self, event) -> None:
        scene_pos = self.mapToScene(event.pos())
        item = self._scene.itemAt(scene_pos, self.transform())

        menu = QMenu(self)
        menu.setStyleSheet("""
            QMenu { background:#1a2035; border:1px solid #2c3547; color:#b8c2d8; font-size:12px; }
            QMenu::item:selected { background:rgba(249, 115, 22,0.15); color:#f97316; }
        """)

        if isinstance(item, DBNode):
            flash_act = menu.addAction("⚡  Flash Migrate")
            edit_act  = menu.addAction("✏️  Edit Connection")
            del_act   = menu.addAction("🗑  Remove Node")
            menu.addSeparator()
            menu.addAction(f"📊  {len(item.selected_tables)} table(s) selected")

            chosen = menu.exec(event.globalPos())
            if chosen == flash_act:
                self._trigger_flash(item)
            elif chosen == edit_act:
                self.node_selected.emit(item)
            elif chosen == del_act:
                self._remove_node(item)

        elif item is None:
            add_src  = menu.addAction("➕  Add Source DB")
            add_tgt  = menu.addAction("➕  Add Target DB")
            add_tfm  = menu.addAction("⚡  Add Transform Block")
            menu.addSeparator()
            clear_act = menu.addAction("🗑  Clear Canvas")

            chosen = menu.exec(event.globalPos())
            if chosen == add_src:
                n = self.add_db_node("oracle", "New Source", ["TABLE_A", "TABLE_B"], scene_pos)
                self.node_selected.emit(n)
            elif chosen == add_tgt:
                n = self.add_db_node("postgres", "New Target", [], scene_pos)
                self.node_selected.emit(n)
            elif chosen == add_tfm:
                self.add_transform_node(scene_pos)
            elif chosen == clear_act:
                self.clear_canvas()
        else:
            menu.exec(event.globalPos())

    def _trigger_flash(self, source_node: DBNode) -> None:
        for edge in self._edges:
            if edge.source == source_node:
                self.migration_requested.emit(source_node, edge.target)
                edge.set_active(True)
                return

    # ────────────────────────────────────────────────
    # Zoom & keyboard
    # ────────────────────────────────────────────────
    def wheelEvent(self, event: QWheelEvent) -> None:
        factor = 1.15 if event.angleDelta().y() > 0 else 1 / 1.15
        self.scale(factor, factor)

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if event.key() == Qt.Key.Key_Delete:
            from .nodes import TransformNode
            for item in list(self._scene.selectedItems()):
                if isinstance(item, (DBNode, TransformNode)):
                    self._remove_node(item)   # removes node + all its edges
                elif item in self._edges:
                    # Edge itself was selected — remove just the edge
                    self._scene.removeItem(item)
                    self._edges.remove(item)
        elif event.key() == Qt.Key.Key_Space:
            self.resetTransform()
        super().keyPressEvent(event)

    # ── Drag-from-sidebar support ──────────────────
    def dragEnterEvent(self, event) -> None:
        if event.mimeData().hasText():
            event.acceptProposedAction()

    def dragMoveEvent(self, event) -> None:
        event.acceptProposedAction()

    def dropEvent(self, event) -> None:
        """Handle drop of DB type from sidebar panel."""
        if event.mimeData().hasText():
            db_type = event.mimeData().text()
            pos = self.mapToScene(event.position().toPoint())
            node = self.add_db_node(db_type, db_type.upper() + "_DB", [], pos)
            self.node_selected.emit(node)
            event.acceptProposedAction()

    def set_edge_active(self, active: bool) -> None:
        for edge in self._edges:
            edge.set_active(active)

    # ────────────────────────────────────────────────
    # Session serialization / deserialization
    # ────────────────────────────────────────────────
    def serialize(self) -> dict:
        """
        Return a JSON-serialisable dict representing the complete canvas state:
        all nodes (type, name, config, tables, position) and all edges.
        """
        node_list = []
        for node in self._nodes:
            pos = node.pos()
            if isinstance(node, TransformNode):
                node_list.append({
                    "kind":       "transform",
                    "transforms": list(node.transforms),
                    "x": pos.x(),
                    "y": pos.y(),
                })
            else:
                node_list.append({
                    "kind":            "db",
                    "db_type":         node.db_type,
                    "conn_name":       node.conn_name,
                    "tables":          list(node.tables),
                    "selected_tables": list(node.selected_tables),
                    "config":          dict(node.config),
                    "x": pos.x(),
                    "y": pos.y(),
                })

        edge_list = []
        for edge in self._edges:
            try:
                si = self._nodes.index(edge.source)
                ti = self._nodes.index(edge.target)
                edge_list.append({"source": si, "target": ti})
            except ValueError:
                pass  # node was deleted, skip

        return {"version": 1, "nodes": node_list, "edges": edge_list}

    def deserialize(self, data: dict) -> None:
        """
        Restore canvas state from a serialised dict produced by serialize().
        Replaces the current canvas content entirely.
        """
        self.clear_canvas()

        for nd in data.get("nodes", []):
            pos = QPointF(nd.get("x", 0.0), nd.get("y", 0.0))
            if nd.get("kind") == "transform":
                node = self.add_transform_node(pos)
                if nd.get("transforms"):
                    node.transforms = list(nd["transforms"])
                    node.update()
            else:
                node = self.add_db_node(
                    nd.get("db_type", "postgres"),
                    nd.get("conn_name", "DB"),
                    nd.get("tables", []),
                    pos,
                )
                node.selected_tables = list(nd.get("selected_tables", []))
                cfg = nd.get("config", {})
                if cfg:
                    node.config.update(cfg)
                node.update()

        nodes = self._nodes
        for ed in data.get("edges", []):
            si = ed.get("source", -1)
            ti = ed.get("target", -1)
            if 0 <= si < len(nodes) and 0 <= ti < len(nodes) and si != ti:
                self.connect_nodes(nodes[si], nodes[ti])
