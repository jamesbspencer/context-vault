# Server-side MCP prompts instead of local skill files

Agent workflows such as **Daydream** evolve alongside `memd`'s tools, schemas, and safety rules. We ship them as unprefixed MCP prompts (`@mcp.prompt` in `memd/server.py`, exposed as `/mcp__memd__<name>`) rather than local client skill files, so every connected client automatically runs the version matching the server.

## Consequences

Per-client local customization is limited compared to loose skill files, and prompt names stay unprefixed because clients already namespace them with the MCP server name.
