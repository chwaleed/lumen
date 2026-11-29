"""The tools the agent calls.

Nothing here talks to a model or to the network: a tool takes a `ToolContext`,
reads or stages against the database, and returns a plain dataclass. That is
what keeps the whole surface testable without an API key.

Phase 3 imports every tool from here, so the graph never needs to know which
module a tool happens to live in. Later tasks append to `__all__`.
"""
from src.agent.tools.files import list_files, read_file

__all__ = ["list_files", "read_file"]
