# Copilot delivery measurement (2026-12-10)

Goal: find whether the Copilot harness (VS Code 1.149.1, Copilot Chat with the
`vizards.deepseek-v4-for-copilot` model provider) cancels a long MCP tool call, and how long a
`wait_for_event` may block.

Method: a probe MCP server (`D:\WakeyWakey\.tmp\copilot-probe\probe_mcp.py`, outside the repo)
served `wait_for_event(timeout_s)` and logged every JSON-RPC message with UTC timestamps to
`probe-mcp.log`. A throwaway workspace `D:\WakeyWakey\.tmp\copilot-probe` had a workspace-root
`.mcp.json` with the probe as a stdio server; the agent was asked to call `wait_for_event` once
with 120 s, then once with 590 s.

| call | requested | started (UTC) | finished (UTC) | outcome |
|------|-----------|---------------|----------------|---------|
| 1 | 120 s | 05:03:20.509 | 05:05:20.511 | returned normally, no `notifications/cancelled` |
| 2 | 590 s | 05:06:30.105 | 05:16:20.106 | returned normally, no `notifications/cancelled` |

Both calls completed and the tool result reached the agent, so the harness does not cancel a
long MCP tool call at 120 s or 590 s. 590 s is the largest value tested; it equals
`WAKEY_MAX_WAIT` (590 s) and stays under the wakey `toolCallTimeoutMs` default of 600 s, so
`wait_for_event(timeout_s=590)` is safe as the longest single block.

Notes:
- The harness sends `notifications/cancelled` when it abandons a call; the probe logged every
  message, and none appeared in either run.
- Tool-call timeout, if any, is a Copilot-harness/client property, not a DeepSeek-extension
  setting; the extension only provides the model.
- Config paths that worked: workspace-root `.mcp.json` with top-level `mcpServers`; the Copilot
  harness does not read `.vscode/mcp.json` directly.

The monitor's `wait_for_event` blocks for up to the requested timeout and returns a "no monitor
event yet" text when nothing arrived, so a 50 s Stop-hook wait and a 590 s MCP wait both fit
inside this measured limit.
