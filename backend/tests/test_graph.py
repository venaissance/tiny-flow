# backend/tests/test_graph.py
"""Tests for the agent graph."""
from unittest.mock import MagicMock
from langchain_core.messages import HumanMessage

from core.graph.state import GraphState
from core.graph.nodes.router import router_node


class TestRouterNode:
    def test_fallback_to_direct(self):
        """When model fails, should fallback to direct."""
        model = MagicMock()
        model.bind_tools.side_effect = Exception("mock error")

        state: GraphState = {
            "messages": [HumanMessage(content="hello")],
            "route": None,
            "pending_tasks": [],
            "completed_tasks": [],
            "previous_round_output": "",
            "iteration": 0,
            "memory_context": "",
            "metadata": {},
        }
        result = router_node(state, model)
        assert result["route"] == "direct"
