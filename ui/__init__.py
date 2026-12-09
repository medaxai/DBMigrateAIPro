# UI imports are lazy — PyQt6 may not be installed in headless/test environments
__all__ = [
    "MainWindow", "apply_dark_theme",
    "MigrationCanvas", "DBNode", "TransformNode", "PipelineEdge",
]

def __getattr__(name):
    if name in ("MainWindow", "apply_dark_theme"):
        from .main_window import MainWindow, apply_dark_theme
        return {"MainWindow": MainWindow, "apply_dark_theme": apply_dark_theme}[name]
    if name == "MigrationCanvas":
        from .canvas import MigrationCanvas
        return MigrationCanvas
    if name in ("DBNode", "TransformNode"):
        from .nodes import DBNode, TransformNode
        return {"DBNode": DBNode, "TransformNode": TransformNode}[name]
    if name == "PipelineEdge":
        from .edges import PipelineEdge
        return PipelineEdge
    raise AttributeError(f"module 'ui' has no attribute {name!r}")
