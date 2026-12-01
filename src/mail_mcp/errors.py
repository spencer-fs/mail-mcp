"""Error type for anticipated failures.

The MCP SDK only forwards the text of ``ToolError`` to the client; any other
exception is reported as a generic crash. Everything a tool wants Claude to read
must therefore be raised as ``MailError``. Messages must never contain secrets.
"""

from mcp.server.mcpserver.exceptions import ToolError


class MailError(ToolError):
    """A failure whose message is safe and useful to show to the model."""
