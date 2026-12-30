"""Domain exceptions for memd (transport-agnostic; translated at the MCP/RPC seam)."""


class MemdError(Exception):
    """A request memd refuses with a caller-facing message."""
