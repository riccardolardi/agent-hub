"""stdio MCP server exposing the orchestrator's tools (python -m agent_hub.mcp_server).

Both brain engines start it as a subprocess: Claude via the Agent SDK's mcp_servers, pi via brain_ext.ts.
"""

from mcp.server.mcpserver import MCPServer

from .tools import TOOLS

server = MCPServer("hub", instructions="Agent hub: spawn, drive and inspect coding-agent workers on the ThinkPad.")
for fn in TOOLS:
    server.tool()(fn)


def main() -> None:
    server.run("stdio")


if __name__ == "__main__":
    main()
