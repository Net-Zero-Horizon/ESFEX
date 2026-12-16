"""ESFEX as an MCP server (``esfex mcp``), for AI agents.

The tools are the ``--json`` commands (see the "Using ESFEX from Scripts and
Agents" guide); runs and Grid Builder steps are jobs. Needs the optional
dependency ``mcp`` (``pip install "esfex[mcp]"``); importing this package
does not import it, :mod:`esfex.mcp_server.server` does.
"""

MISSING_MCP = ('The MCP server needs the "mcp" package: pip install "esfex[mcp]" '
               '(or pip install "mcp>=2.3").')
