"""DataQuery-Copilot 只读 MCP Server（OPT-07）。"""

from .server import (
    MCP_MAX_ROWS,
    ask_dataset,
    check_answerable,
    create_mcp_server,
    describe_dataset,
    list_datasets,
)

__all__ = [
    "MCP_MAX_ROWS",
    "ask_dataset",
    "check_answerable",
    "create_mcp_server",
    "describe_dataset",
    "list_datasets",
]
