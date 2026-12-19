# msgvault

Agent-friendly **unified archive CLI** for three local message sources:

| Channel | Source | Transport |
|---|---|---|
| `mail` | Email inbox | IMAP + authorization code (no browser, no OAuth) |
| `qq` | QQ chats | [QQ Chat Exporter (qce)](https://github.com/shuakami/qq-chat-exporter) local HTTP API |
| `wechat` | WeChat chats | Local SQLCipher DB (decrypt + read + export) |

Everything lands in one normalized JSONL archive, so an LLM agent can use a
single CLI (`msgvault`) or the optional MCP stdio server to list, export and
search messages across channels.

- Python 3.11+, standard library first (optional extras only for WeChat).
- Machine-readable output with `--json` on every command.
- Idempotent exports (UID maps / message ids), secrets never printed.

---

## Install

```bash
pip install -e .                # CLI only (mail + qq)
pip install -e '.[wechat]'      # + zstandard + pycryptodome for WeChat
```

## Configure

Copy `examples/config.toml` to `~/.config/msgvault/config.toml`
(or pass `--config PATH` / set `MSGVAULT_CONFIG`).

```toml
[mail.accounts.school]
host = "imap.exmail.qq.com"
port = 993
cred_file = "~/.config/msgvault/secrets/school.cred"   # line1 = user, line2 = auth code
# user = "you@example.edu"                             # or set user + password_file / password

[qq]
base_url = "http://127.0.0.1:40653"
token_file = "~/.qq-chat-exporter/security.json"       # reads accessToken

[wechat]
decrypted_dir = "~/.local/share/msgvault/wechat/decrypted"
# self_id = "wxid_xxxxxxxxxxxx"                        # optional, for direction=out
```

Archive root defaults to `~/.local/share/msgvault` (`$MSGVAULT_HOME` or `--out`).

### Mail: enable IMAP client service first

Tencent Exmail (and most providers) require the "client service" switch to be
enabled in the mailbox settings, otherwise IMAP login fails with
`Account is abnormal, service is not open`. Use an **authorization code**
instead of the account password when 2FA / app passwords are supported.

### QQ: qce must be running

Start QQ through the qce framework (`napiLoader.bat`), then the WebUI listens on
`http://127.0.0.1:40653`. The bearer token is the `accessToken` field in
`%USERPROFILE%\.qq-chat-exporter\security.json`.

Note on qce filters: passing only `filter.startTime` returns a near-time window,
not a full backfill from that timestamp. For a complete archive, export without
`--since` (full) and use `--incremental` (per-session cursor in
`<archive>/state/qq-cursor.json`) for later runs, then de-duplicate locally by
message id (msgvault does this automatically).

### WeChat: bring your own key file

`msgvault wechat decrypt` expects an `all_keys.json` produced by your own key
extraction step (for example a `Config.Cipher` scanner for your WeChat version),
in either format:

```json
{ "message\\message_0.db": { "enc_key": "<64 hex>", "salt": "<32 hex>" } }
```

or a legacy salt→key map. Pages are decrypted as SQLCipher 4
(AES-256-CBC, page 4096, reserve 80) with page-1 HMAC verification, and
`*.db-wal` frames are replayed onto the decrypted main DB.

Only operate on your own local data and comply with the laws and terms of
service that apply to you.

---

## CLI

Every command accepts `--json` for machine-readable output (top-level or after
the subcommand).

```text
msgvault channels                                     # readiness of all 3 channels
msgvault mail  status|folders|list|export
msgvault qq    status|sessions|export
msgvault wechat status|sessions|decrypt|export
msgvault search <query> [--channel mail|qq|wechat]
msgvault mcp                                          # MCP stdio server
```

### Mail (IMAP)

```bash
msgvault --json mail folders --account school
msgvault mail list --account school --folder INBOX -n 20
msgvault mail export --account school --folder INBOX --out ~/vault
msgvault mail export --folder INBOX --since 2026-01-01
```

- Read-only: `EXAMINE` + `BODY.PEEK[]`, messages are not marked as read.
- Incremental & idempotent: UID→mailid map in
  `<archive>/state/mail-<account>-<folder>-uidmap.json`; already-seen UIDs are
  skipped in a batch.
- Each message produces `<mailid>.eml`, attachments under
  `attachments/<mailid>/`, and one JSONL row.
- `mailid = IMAP-<sha1(Message-ID)[:20]>`, falling back to
  `sha1(NOID|from|date|subject|size)`.

### QQ (qce)

```bash
msgvault --json qq status
msgvault --json qq sessions
msgvault qq export --session 高数 --out ~/vault
msgvault qq export --sessions-file sessions.json --incremental
```

- `qq sessions` reads `/api/friends` + `/api/groups`.
- `qq export` queues `POST /api/messages/export`, polls `GET /api/tasks`, then
  copies/downloads the exported JSON into `<archive>/qq/raw/` and normalizes it
  into `<archive>/qq/<chat>.jsonl`.
- `--sessions-file` accepts a list of `{chatType, peerUid, peerUin, name}` when
  you already maintain a session manifest.

### WeChat (local DB)

```bash
# 1) decrypt db_storage using your own all_keys.json
msgvault wechat decrypt --src "/path/to/db_storage" \
  --keys all_keys.json --decrypted-out ~/vault-dec

# 2) list / export from the decrypted directory
msgvault --json wechat sessions --decrypted ~/vault-dec
msgvault wechat export --decrypted ~/vault-dec --chat 高数 --out ~/vault
```

Or set `[wechat].decrypted_dir` in the config and omit `--decrypted`.

- Message bodies (`message_content`) are zstd-compressed; text messages have
  `local_type & 0xFFFF == 1`.
- `Name2Id` maps `real_sender_id` → username; contacts provide display names.
- Group text content may carry a `<sender wxid>:\n` prefix; it is stripped.
- Idempotent by `id = <session username>:<local_id>`.

---

## Archive layout

```text
<archive>/
  manifest.json                       # per-channel totals
  mail/<account>/<folder>/
    messages.jsonl                    # normalized rows
    raw/<mailid>.eml
    attachments/<mailid>/<file>
  qq/raw/<export>.json
  qq/<chat>.jsonl
  wechat/<chat>.jsonl
  state/
    mail-<account>-<folder>-uidmap.json
    qq-cursor.json
```

Normalized message row (shared across channels):

```json
{
  "channel": "qq",
  "conversation": "高数11班",
  "conversation_id": "1124237571",
  "id": "7698304991459128741",
  "ts": 1792401306,
  "time": "2026-10-19T09:15:06Z",
  "sender": "张三",
  "sender_id": "u_...",
  "direction": "in",
  "type": "text",
  "text": "hello"
}
```

## MCP server

`msgvault mcp` speaks MCP over stdio (newline-delimited JSON-RPC 2.0, no extra
dependencies). Tools:

| Tool | Purpose |
|---|---|
| `msgvault_status` | channel configuration + reachability |
| `msgvault_list` | list mail folders / QQ sessions / WeChat sessions |
| `msgvault_export` | export a channel into the archive |
| `msgvault_search` | search normalized archive rows |

Example client config:

```json
{
  "mcpServers": {
    "msgvault": {
      "command": "msgvault",
      "args": ["mcp", "--config", "/home/me/.config/msgvault/config.toml"]
    }
  }
}
```

## Development

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -v
# optional deps unlock the WeChat decrypt / zstd tests:
PYTHONPATH=src:/path/to/site-packages python3 -m unittest discover -s tests
```

Layout:

```text
src/msgvault/
  cli.py            argparse CLI + dispatch
  config.py         TOML config / secrets / paths
  store.py          JSONL archive, manifest, normalization
  mcp_server.py     minimal MCP stdio server
  adapters/
    mail.py         IMAP batch export
    qq.py           qce HTTP client + normalize
    wechat.py       SQLCipher decrypt + DB reader/export
```

## Security notes

- Secrets are read from files/env and never logged; `--json` output omits them.
- Mail access is read-only (`BODY.PEEK`, `EXAMINE`).
- Exports contain personal messages: keep the archive directory out of version
  control (see `.gitignore`) and restrict filesystem permissions.
- WeChat DB decryption is provided for **your own local data**; the key file is
  supplied by you and is not generated or fetched by this tool.

## License

MIT — see [LICENSE](LICENSE).
