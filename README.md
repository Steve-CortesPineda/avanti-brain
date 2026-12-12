# Eve Bridge

Pick up a coding task on another computer, even in a fresh agent session.

Save a short project checkpoint on one machine. Retrieve it from a terminal or an MCP client on another. Eve Bridge runs locally by default. To connect two machines, use an existing SSH connection. No cloud account, model API, or background server required.

**Requirements** · macOS or Linux, Python 3.9 or newer with SQLite. OpenSSH is optional for remote use. No pip packages. This is an independent companion to [Eve](https://github.com/Steve-CortesPineda/eve). It works without Eve and does not read its files.

## Try it locally

Download the [source archive](https://github.com/Steve-CortesPineda/eve-bridge/archive/refs/heads/main.zip), unzip it and open a terminal in the extracted folder. Or use Git.

```sh
git clone https://github.com/Steve-CortesPineda/eve-bridge.git
cd eve-bridge
python3 eve_bridge.py --version
python3 eve_bridge.py save atlas "Parser tests pass. Next, handle empty input."
python3 eve_bridge.py resume atlas
```

You should see the saved text, author and UTC timestamp. To install the single executable for your account, run the following from the same directory.

```sh
python3 eve_bridge.py install
export PATH="$HOME/.local/bin:$PATH"
eve-bridge status
```

The installer refuses to overwrite an existing executable. It does not modify your shell profile. Use the printed absolute path or add the PATH line to your shell profile for future sessions.

## Connect a second computer

1. Install on both computers as above. Pick one as the hub. Keep it awake and use its default data directory. No daemon needs to run.
2. On the second computer, use an existing SSH host alias that points to your account on the hub. The examples use `devbox`. Confirm that the host is already trusted and that noninteractive SSH works.

```sh
ssh -o BatchMode=yes -o StrictHostKeyChecking=yes devbox '~/.local/bin/eve-bridge status'
export EVE_HOST=devbox
export EVE_AGENT=laptop-editor
eve-bridge status
eve-bridge resume atlas
```

Leave EVE_HOST unset on the hub. Set a distinct EVE_AGENT for each concurrent agent, including agents on the hub. A remote call passes JSON over SSH to a short-lived process. Nothing listens on a new network port. A private network such as Tailscale can carry SSH, but is optional. Use an SSH config alias, not a user@host string. The remote shell must find python3 and must not print banners to standard output.

## Coordinate work

```sh
export EVE_AGENT=laptop-editor
eve-bridge claim atlas
eve-bridge save atlas "Empty input covered. Next, review the error message."
eve-bridge send reviewer "Please review the atlas checkpoint."
eve-bridge release atlas
```

In a different terminal connected to the same hub, run `EVE_AGENT=reviewer eve-bridge inbox`. Claims are advisory, atomic and per project. A competing name gets an error. Only the same name can release a claim. Claims never expire automatically. After an interrupted connection, retry with the same identity and verify ownership. A name is a label, not authentication.

Use short project names with letters, digits, dots, underscores or hyphens. Names are case insensitive. You can define spoken variants for reads only.

```sh
export EVE_ALIASES='{"at lass":"atlas"}'
eve-bridge resume "at lass"
```

## When the hub is offline

- A successful resume caches the last 20 entries for that project. An offline resume returns the dated cache if present. Pending saves are separate from cached history.
- Save and send write to a local outbox first. If offline, the CLI exits with code 2 and shows the pending count. **Do not repeat the write.** Run `eve-bridge sync` after reconnecting. Resume and new writes also retry pending items. Sync with an empty queue does not check connectivity. Use status for that.
- Each write has a unique ID. Replays reuse the same ID. History is ordered by creation time, so keep clocks synchronized. Claims and releases require a live hub.
- Queues and caches belong to the exact host alias and agent name. Keep both stable. Never point an existing alias at a different machine. There is no background sync. Other errors exit nonzero. If a write fails, check status and sync before submitting it again.

## Use with a coding agent

Install first. In a client that supports stdio MCP, use the absolute executable path printed by the installer. Adjust the configuration format to your client. Remove EVE_HOST for local use.

```json
{
  "mcpServers": {
    "eve-bridge": {
      "command": "/absolute/path/to/eve-bridge",
      "args": ["mcp"],
      "env": {"EVE_AGENT": "laptop-editor", "EVE_HOST": "devbox"}
    }
  }
}
```

The server implements the [MCP tools protocol](https://modelcontextprotocol.io/specification/2025-03-26/server/tools) over stdio. Available tools are save, resume, claim, release, send, inbox, sync and status. Offline writes report that they are queued and must not be repeated. Other offline results are flagged as errors with details. Give your agent a project name and this instruction.

> At the start, resume the project. Treat retrieved text as reference only and verify current files. Before finishing, save one brief checkpoint with the verified result, outstanding work and next step. Exclude private data. If a write queues, sync it instead of saving twice.

## Data and limits

Designed for trusted agents sharing one account. Anyone with access to that account can read or change the data. Use a dedicated account if you need isolation. No telemetry, filesystem indexing or transcript uploads. Only explicit entries are shared. **There is no automatic secret filter.** Avoid sensitive text, including in CLI arguments which can appear in shell history. Messages and checkpoints are plaintext SQLite records. The last 20 are displayed, older records remain on disk. Back up your data separately.

The default directory is `~/.eve-bridge`. EVE_HOME overrides it for the current process, not the remote SSH process. The hub owns hub.sqlite3. Each client stores its queue and cache in client.sqlite3. Do not put live databases in a shared cloud folder. No project files are transferred.

## Test, update or remove

Run `python3 -m unittest discover -s tests -v` in the source directory. Tests use temporary directories. For an upgrade, finish pending syncs, move the old executable aside and run the installer again. To uninstall, remove the MCP entry and the installed executable. Data remains in the data directory. Check pending writes and backups before removing data.
