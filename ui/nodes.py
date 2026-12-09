"""
Canvas Node Widgets — represent DB connections and transform blocks on the canvas.
Built with PyQt6 QGraphicsItem for drag-drop support.
"""
from PyQt6.QtCore import QPointF, QRectF, Qt
from PyQt6.QtGui import (QBrush, QColor, QFont, QPainter, QPen, QRadialGradient)
from PyQt6.QtWidgets import QGraphicsItem, QGraphicsTextItem

DB_ICONS = {
    "oracle":     "🔶",
    "postgres":   "🐘",
    "mysql":      "🐬",
    "mssql":      "🪟",
    "sybase":     "🔸",
    "mongodb":    "🍃",
    "snowflake":  "❄️",
    "bigquery":   "☁️",
    "redshift":   "🔴",
    "cassandra":  "🟢",
    "db2":        "🔷",
    "hana":       "🔵",
    # Cloud
    "aws_rds_pg":       "🐘",
    "aws_rds_mysql":    "🐬",
    "aws_rds_oracle":   "🔶",
    "aws_rds_mssql":    "🪟",
    "aws_aurora_pg":    "🐘",
    "aws_aurora_mysql": "🐬",
    "azure_sql":        "🪟",
    "azure_pg":         "🐘",
    "azure_mysql":      "🐬",
    "gcp_cloudsql_pg":  "🐘",
    "gcp_cloudsql_mysql":"🐬",
    "oci_oracle":       "🔶",
    "oci_mysql":        "🐬",
    "oci_pg":           "🐘",
}

DB_COLORS = {
    "oracle":     "#c0622d",
    "postgres":   "#336791",
    "mysql":      "#00758f",
    "mssql":      "#cc2222",
    "sybase":     "#e07020",
    "mongodb":    "#47a248",
    "snowflake":  "#29b5e8",
    "bigquery":   "#4285f4",
    "redshift":   "#8c4fff",
    "cassandra":  "#1287b1",
    "db2":        "#1f70c1",
    "hana":       "#0070f2",
    # Cloud
    "aws_rds_pg":       "#ff9900",
    "aws_rds_mysql":    "#ff9900",
    "aws_rds_oracle":   "#ff9900",
    "aws_rds_mssql":    "#ff9900",
    "aws_aurora_pg":    "#ff9900",
    "aws_aurora_mysql": "#ff9900",
    "azure_sql":        "#0078d4",
    "azure_pg":         "#0078d4",
    "azure_mysql":      "#0078d4",
    "gcp_cloudsql_pg":  "#4285f4",
    "gcp_cloudsql_mysql":"#4285f4",
    "oci_oracle":       "#f80000",
    "oci_mysql":        "#f80000",
    "oci_pg":           "#f80000",
}


class DBNode(QGraphicsItem):
    """
    A draggable database node on the migration canvas.
    Shows: DB type icon, connection name, table list.
    Has connector ports (left/right) for drawing pipeline arrows.
    """

    WIDTH = 200
    HEIGHT = 140
    PORT_RADIUS = 7
    CORNER_RADIUS = 12

    # Default ports per DB type
    _DEFAULT_PORTS = {
        "oracle": "1521", "postgres": "5432", "mysql": "3306",
        "mssql": "1433", "sybase": "5000", "mongodb": "27017",
        "snowflake": "", "bigquery": "", "redshift": "5439",
        "cassandra": "9042", "db2": "50000", "hana": "30015",
        # Cloud — same as engine ports
        "aws_rds_pg": "5432", "aws_rds_mysql": "3306",
        "aws_rds_oracle": "1521", "aws_rds_mssql": "1433",
        "aws_aurora_pg": "5432", "aws_aurora_mysql": "3306",
        "azure_sql": "1433", "azure_pg": "5432", "azure_mysql": "3306",
        "gcp_cloudsql_pg": "5432", "gcp_cloudsql_mysql": "3306",
        "oci_oracle": "1521", "oci_mysql": "3306", "oci_pg": "5432",
    }

    def __init__(self, db_type: str, conn_name: str, tables: list[str] = None):
        super().__init__()
        self.db_type = db_type
        self.conn_name = conn_name
        self.tables = tables or []
        self.selected_tables: list[str] = list(tables) if tables else []
        self._color = QColor(DB_COLORS.get(db_type, "#334466"))  # vendor colours: kept by the light theme (see bottom)
        self._icon = DB_ICONS.get(db_type, "🗄")
        self._edges: list = []   # FIX #20: track connected edges

        # Connection config — populated via right panel
        self.config: dict = {
            "host":     "",
            "port":     self._DEFAULT_PORTS.get(db_type, ""),
            "database": "",
            "username": "",
            "password": "",
            "schema":   "public" if db_type == "postgres" else "",
        }

        self.setFlag(QGraphicsItem.GraphicsItemFlag.ItemIsMovable, True)
        self.setFlag(QGraphicsItem.GraphicsItemFlag.ItemIsSelectable, True)
        self.setFlag(QGraphicsItem.GraphicsItemFlag.ItemSendsGeometryChanges, True)
        self.setCacheMode(QGraphicsItem.CacheMode.DeviceCoordinateCache)
        self.setZValue(1)

    def boundingRect(self) -> QRectF:
        return QRectF(0, 0, self.WIDTH, self.HEIGHT)

    def paint(self, painter: QPainter, option, widget=None) -> None:
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)

        # Background
        bg = QColor("#1a2035")
        border_color = self._color if self.isSelected() else QColor("#2c3547")

        painter.setBrush(QBrush(bg))
        painter.setPen(QPen(border_color, 2 if self.isSelected() else 1))
        painter.drawRoundedRect(
            QRectF(1, 1, self.WIDTH - 2, self.HEIGHT - 2),
            self.CORNER_RADIUS, self.CORNER_RADIUS
        )

        # Color header bar
        painter.setBrush(QBrush(self._color))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.drawRoundedRect(
            QRectF(1, 1, self.WIDTH - 2, 44),
            self.CORNER_RADIUS, self.CORNER_RADIUS
        )
        painter.drawRect(QRectF(1, 33, self.WIDTH - 2, 12))  # square off bottom of header

        # Brand logo, white on the header, in a soft tile (was an emoji)
        from .db_logos import logo_pixmap
        painter.setBrush(QBrush(QColor(255, 255, 255, 46)))
        painter.drawRoundedRect(QRectF(10, 7, 32, 32), 8, 8)
        painter.drawPixmap(QRectF(15, 12, 22, 22),
                           logo_pixmap(self.db_type, 22, "#FFFFFF"),
                           QRectF(0, 0, 44, 44))

        # Connection name
        name_font = QFont("JetBrains Mono", 9, QFont.Weight.Bold)
        painter.setFont(name_font)
        painter.setPen(QPen(QColor("white")))
        painter.drawText(QRectF(50, 8, self.WIDTH - 60, 16), Qt.AlignmentFlag.AlignVCenter, self.conn_name)

        # DB type label
        small_font = QFont("JetBrains Mono", 8)
        painter.setFont(small_font)
        painter.setPen(QPen(QColor("#ffffff88")))
        painter.drawText(QRectF(50, 24, self.WIDTH - 60, 14), Qt.AlignmentFlag.AlignVCenter, self.db_type.upper())

        # Tables list
        table_font = QFont("JetBrains Mono", 8)
        painter.setFont(table_font)
        y = 54
        for tbl in self.selected_tables[:4]:
            painter.setPen(QPen(QColor("#8e9ab5")))
            painter.drawText(QRectF(12, y, 14, 14), Qt.AlignmentFlag.AlignCenter, "📋")
            painter.setPen(QPen(QColor("#b8c2d8")))
            painter.drawText(QRectF(30, y, self.WIDTH - 40, 14), Qt.AlignmentFlag.AlignVCenter, tbl)
            y += 18
        if len(self.selected_tables) > 4:
            painter.setPen(QPen(QColor("#6b7591")))
            painter.drawText(
                QRectF(12, y, self.WIDTH - 20, 14),
                Qt.AlignmentFlag.AlignVCenter,
                f"  +{len(self.selected_tables) - 4} more tables"
            )

        # Right connector port (output)
        painter.setBrush(QBrush(self._color))
        painter.setPen(QPen(QColor("#1a2035"), 2))
        painter.drawEllipse(
            QPointF(self.WIDTH, self.HEIGHT / 2),
            self.PORT_RADIUS, self.PORT_RADIUS
        )

        # Left connector port (input)
        painter.setBrush(QBrush(QColor("#2c3547")))
        painter.setPen(QPen(self._color, 2))
        painter.drawEllipse(
            QPointF(0, self.HEIGHT / 2),
            self.PORT_RADIUS, self.PORT_RADIUS
        )

    def output_port_pos(self) -> QPointF:
        return self.scenePos() + QPointF(self.WIDTH, self.HEIGHT / 2)

    def input_port_pos(self) -> QPointF:
        return self.scenePos() + QPointF(0, self.HEIGHT / 2)

    def add_edge(self, edge) -> None:
        """FIX #20: register an edge so it redraws when this node moves."""
        if edge not in self._edges:
            self._edges.append(edge)

    def itemChange(self, change, value):
        """FIX #20: notify all connected edges to redraw on position change."""
        if change == QGraphicsItem.GraphicsItemChange.ItemPositionHasChanged:
            for edge in self._edges:
                edge.update()
        return super().itemChange(change, value)


class TransformNode(QGraphicsItem):
    """
    Optional transform block between source and target.
    Supports: filter rows, rename columns, cast types, add constants.
    """

    WIDTH = 140
    HEIGHT = 90

    def __init__(self, transforms: list[str] = None):
        super().__init__()
        self.transforms = transforms or ["Filter rows", "Rename cols", "Cast types"]
        self._edges: list = []   # track connected edges so they redraw on move
        self.setFlag(QGraphicsItem.GraphicsItemFlag.ItemIsMovable, True)
        self.setFlag(QGraphicsItem.GraphicsItemFlag.ItemIsSelectable, True)
        self.setFlag(QGraphicsItem.GraphicsItemFlag.ItemSendsGeometryChanges, True)
        self.setCacheMode(QGraphicsItem.CacheMode.DeviceCoordinateCache)
        self.setZValue(1)

    def add_edge(self, edge) -> None:
        """Register an edge so it redraws when this node moves."""
        if edge not in self._edges:
            self._edges.append(edge)

    def itemChange(self, change, value):
        """Notify all connected edges to redraw on position change."""
        if change == QGraphicsItem.GraphicsItemChange.ItemPositionHasChanged:
            for edge in self._edges:
                edge.update()
        return super().itemChange(change, value)

    def boundingRect(self) -> QRectF:
        return QRectF(0, 0, self.WIDTH, self.HEIGHT)

    def paint(self, painter: QPainter, option, widget=None) -> None:
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)

        accent = QColor("#ffb520")
        bg = QColor("#1a2035")
        border = accent if self.isSelected() else QColor("#2c3547")

        painter.setBrush(QBrush(bg))
        painter.setPen(QPen(border, 2 if self.isSelected() else 1))
        painter.drawRoundedRect(QRectF(1, 1, self.WIDTH - 2, self.HEIGHT - 2), 10, 10)

        # Header
        painter.setBrush(QBrush(accent))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.drawRoundedRect(QRectF(1, 1, self.WIDTH - 2, 28), 10, 10)
        painter.drawRect(QRectF(1, 18, self.WIDTH - 2, 11))

        font = QFont("JetBrains Mono", 9, QFont.Weight.Bold)
        painter.setFont(font)
        painter.setPen(QPen(QColor("#1a2035")))
        painter.drawText(QRectF(0, 4, self.WIDTH, 20), Qt.AlignmentFlag.AlignCenter, "⚡ TRANSFORM")

        small = QFont("JetBrains Mono", 8)
        painter.setFont(small)
        y = 36
        for t in self.transforms[:3]:
            painter.setPen(QPen(QColor("#8e9ab5")))
            painter.drawText(QRectF(12, y, self.WIDTH - 20, 14), Qt.AlignmentFlag.AlignVCenter, f"• {t}")
            y += 16

        # Ports
        for pos in [QPointF(0, self.HEIGHT / 2), QPointF(self.WIDTH, self.HEIGHT / 2)]:
            painter.setBrush(QBrush(accent))
            painter.setPen(QPen(QColor("#1a2035"), 2))
            painter.drawEllipse(pos, 6, 6)

    def mouseDoubleClickEvent(self, event):
        """Emit edit request — main window opens the Transform dialog."""
        scene = self.scene()
        if scene:
            # Use a dynamic signal via the scene's parent (the QGraphicsView)
            view = scene.views()[0] if scene.views() else None
            if view and hasattr(view, 'transform_edit_requested'):
                view.transform_edit_requested.emit(self)
        super().mouseDoubleClickEvent(event)

    def input_port_pos(self) -> QPointF:
        return self.scenePos() + QPointF(0, self.HEIGHT / 2)

    def output_port_pos(self) -> QPointF:
        return self.scenePos() + QPointF(self.WIDTH, self.HEIGHT / 2)


# Vendor brand colours stay true under the light theme: they identify the
# database at a glance and already read on white.
from .theme_light import keep as _keep_colours  # noqa: E402

_keep_colours(*DB_COLORS.values())
