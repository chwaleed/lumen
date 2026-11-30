"""The four nodes under one import, for the graph and for Phase 4.

Re-exports only, and deliberately no logic: `__init__.py` wires the graph and
would otherwise be the only place that knows which module each node lives in,
so a reader following §10's four node kinds has to open four files to find
them. Each node keeps its own module because each is long and each is tested on
its own.
"""
from __future__ import annotations

from src.agent.graph.act import act
from src.agent.graph.finalise import finalise
from src.agent.graph.observe import observe
from src.agent.graph.plan import plan

__all__ = ["act", "finalise", "observe", "plan"]
