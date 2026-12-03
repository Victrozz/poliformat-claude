"""Entry point of the Claude Desktop extension: the poliformat MCP server."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from poli.mcp_server import main  # noqa: E402

main()
