"""The tools the agent calls.

Nothing here talks to a model or to the network: a tool takes a `ToolContext`,
reads or stages against the database, and returns a plain dataclass. That is
what keeps the whole surface testable without an API key.
"""
