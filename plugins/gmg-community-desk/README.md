# GMG Community Desk

Ask your agent to find a GMG website profile or LinkedIn contact by full name, look for expertise in English or Marathi,
or explore GMG programs and upcoming events. Try “Who in the Bay Area knows startup funding?”
or “पुण्यात हिशेब आणि करासाठी कोण मदत करू शकेल?”

## Connect your own account

Extract the private pilot ZIP first and open the extracted GMG folder in your terminal.
Use one connection method per agent. Check the agent's data retention policy before connecting.
When it opens GMG, sign in with LinkedIn using an email on your GMG profile. Review the app
and return address. Choose **Allow read access** only if you started the request and recognize
the destination. Never paste login codes, passwords or tokens into a chat or plugin file.

- For **Codex**, use the [local plugin guide](https://developers.openai.com/plugins/build/plugins)
  or run the following commands from the extracted folder containing the hidden `.agents` directory.
  Keep the extracted folder for future updates.

  ```sh
  codex plugin marketplace add "$PWD"
  codex plugin add gmg-community-desk --marketplace gmg-member-pilot
  ```

  For direct server access **instead** of the plugin, use the
  [Codex MCP CLI](https://developers.openai.com/codex/mcp).

  ```sh
  codex mcp add gmg --url https://gmg-mcp-4dbcc4d1.azurewebsites.net/mcp
  codex mcp login gmg --scopes gmg:member:read
  ```

- For **Claude Code**, run this from the same extracted folder for a
  [session-only preview](https://code.claude.com/docs/en/plugins).

  ```sh
  claude --plugin-dir ./plugins/gmg-community-desk
  ```

  Open
  [`/mcp`](https://code.claude.com/docs/en/mcp) and authenticate the GMG server.
- For **other agents** supporting remote Streamable HTTP, OAuth with PKCE and dynamic
  client registration, enter `https://gmg-mcp-4dbcc4d1.azurewebsites.net/mcp` as its server URL.
  Direct connections supply tools only. Support in Dot, Dots and Muse has not been verified.

## Keep access private

Name and expertise searches return up to ten records per page. Ask for the next page to see
more. Location filters include only recorded places. The LinkedIn contacts import provides
companies and links but lacks reliable titles and locations.

Only run targeted searches at a member's request. Do not use background polling or bulk
directory collection. The read-only connection cannot send messages or register anyone.
Access expires after seven days. To revoke all agents sooner, open
[Connected apps](https://gmg-agent-auth-flex-4dbcc4d1.azurewebsites.net/api/desk/agents)
and choose **Disconnect all apps**. Agents may retain earlier results.

This pilot bundle contains a portable Agent Plugins manifest, Codex and Claude Code compatibility
files, and one skill. No marketplace listing is required for the direct server option.
Local package checks do not establish live sign-in or tool compatibility with any particular agent.

The portable [Agent Plugins package](https://developers.openai.com/plugins/build/plugins)
and [Claude Code manifest](https://code.claude.com/docs/en/plugins/manifest-reference)
use the same skill and server. The agent discovers OAuth from the server, with no credentials
in this folder. This bundle is for local distribution. Public release
would require separate publisher review, licensing, listing assets and vendor-specific OAuth metadata.
