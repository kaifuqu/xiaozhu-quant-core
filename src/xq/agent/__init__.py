"""Agent 层统一入口。

定位：**只读研究助理**，不参与选股、下单、改参数、改阈值。
所有输出写入独立的 data/agent_reports/ 目录。
"""

from xq.agent.research_assistant import (
    ResearchAssistant,
    ReviewCard,
    build_review_card,
    validate_card,
)

__all__ = ["ResearchAssistant", "ReviewCard", "build_review_card", "validate_card"]
