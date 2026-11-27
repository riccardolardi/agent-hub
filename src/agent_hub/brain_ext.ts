// pi extension loaded only by the orchestrator's pi runs (-e): registers the hub's MCP tools for that session,
// so pi workers never see them. HUB_MCP_PYTHON is the hub venv's python, set by brain.py.
export default function (pi: any) {
  pi.registerMcpServer("hub", {
    command: process.env.HUB_MCP_PYTHON,
    args: ["-m", "agent_hub.mcp_server"],
    exposure: "direct",
    description: "Agent hub: spawn, drive and inspect coding-agent workers on the ThinkPad",
  });
}
