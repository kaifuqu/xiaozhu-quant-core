"""模拟盘模块：复用回测引擎，只落盘状态，不接实盘。"""

from xq.paper.engine import PaperEngine, PaperState

__all__ = ["PaperEngine", "PaperState"]
