# ADR-017 — The memory entry: `cortex mcp`, `cortex search`, and where a search goes

- **Status:** Proposed
- **Date:** 2026-12-29 (proposed), 2026-12-30 (the choices of §2 decided)
- **Authors:** Cortex maintainers (initiated by the maintainer, drafted by @Oolon)
- **Affects:** `core/cortex_core/` (the `memory` keys, the resolution of a project's sources), `cli/cortex_cli/` (`mcp`, `server`, `search`, `config`, `init`), `memory/` (its sources read from the core, `cortex-memory start`), `docs/`
- **Relates to:** [ADR-007](ADR-007-cortex-core.md) §3.3 (the core, standard library only) · [ADR-008](ADR-008-cortex-binary.md) (the binary) · [ADR-013](ADR-013-configuration-cascade.md) §3.1 to §3.7 (the tiers, the lock) · [ADR-014](ADR-014-ide-modes.md) §3.5 (an entry Cortex owns in a tool's settings) · [ADR-016](ADR-016-memory-engine.md) §3.8 (the service) · [#431](https://github.com/xod-labs/cortex/issues/431)

## Size

| Criterion | Score | Why |
|---|---|---|
| Phases | M (2) | four phases |
| Public surface | L (3) | `cortex mcp`, its `add` and `remove`, `cortex server`, `cortex search`, seven `memory` keys, `cortex-memory start` |
| User files Cortex writes | L (3) | the MCP settings of four tools, and the machine's `config.toml` |
| Environment matrix | L (3) | four tools and a CLI, three systems, a local service, a server, or both, both workspace flavours |
| Existing ADRs touched | L (3) | ADR-007, ADR-008, ADR-013, ADR-014, ADR-016 |

**14 — L.** Budget: 4 review passes, 2 counter-review rounds each, 100 commits. Split: done before this text was accepted. #431 whole — the entry, with the two points added on 2026-12-27, indexing in the background and vectors read back from a store — scores 15. The maintainer split it on 2026-12-29: the two points are the engine's, and ship first, in 1.12.0, as an amendment of [ADR-016 §9](ADR-016-memory-engine.md#9-amendments); this record is 1.13.0. Leaving Cursor and Codex for later would not change the size: the surface, the files and the matrix stay L.

---

## 1. Context

1.11.0 gave Cortex a memory engine, and no way in. A developer installs `cortex-memory`, declares it by hand in each IDE, and sets its variables where that IDE reads them — which a desktop application often does not. A team that runs a server gives each developer a URL and a token to place there too.

Three facts, checked on 2026-12-29, shape the entry:

- **An IDE starts an MCP server by itself.** Claude Code 2.1.322 started one from the user's settings when it listed its servers, with no question; one from the project's `.mcp.json` waited for an approval. So whatever `cortex mcp` reads in a project, it reads because a folder was opened — a cloned one too. 1.11.1 closed two ways a clone could run a program through `cortex`: the entry must not open one that takes a developer's texts or tokens.
- **The tools do not wait alike.** Codex gives a tool 60 seconds by default. In 1.11.1 a project's first search indexes it first, which takes minutes: about 25 for 8,700 chunks with the default model (#431).
- **A server costs its clients nothing to install, or should not.** The component weighs hundreds of megabytes, its model 0.4 GB. A developer whose team runs a server needs neither: a search is one HTTP request.

## 2. Decision

**`cortex mcp`, in the binary, is the one MCP server an IDE declares. It resolves the project's sources and its `memory` keys through the cascade, and asks the local service, the team's server, or both. `cortex search` takes the same route from a terminal. `cortex mcp add TOOL` declares it, once per tool and per machine; `cortex server add ADDRESS` registers a team's server, once per machine.**

Arbitrated on 2026-11-29, recorded in #431:

1. **`cortex` is the entry point and dispatches**, so that several IDEs run at once: only the service opens the store.
2. **The binary stays standard library only.** It speaks MCP over stdio and never imports the engine.
3. **Local or server is a developer's and a team's setting, and the team wins** by locking it. Sharing never goes through git.
4. **Nothing changes for a project that does not use it**: a minor release.

Decided by the maintainer on 2026-12-29:

- **A — The engine's two points ship first, apart**, in 1.12.0, and this record in 1.13.0. Without background indexing, a project's first search outlasts the 60 seconds Codex allows by default.

Decided by the maintainer on 2026-12-30:

- **B — One entry per tool and per machine**: one command for each tool, in its user settings, never in a file of the project (§3.5).
- **C — A project may name a server, never where a token goes** (§3.3). A server is registered once on the machine, for every project and every tool, by a command or by hand in the machine's file (§3.6).
- **D — The model is the developer's to choose, project by project, or the server's** for what it holds (§3.2). What several models cost is the machine's to bear: the engine serves them side by side since 1.12.0 ([ADR-016 §9](ADR-016-memory-engine.md#9-amendments)).
- **E — `both` merges by rank** (§3.4), and each hit keeps its numbers, its model and its side.

Out of scope: what each model is used for and costs, and reading what a store holds (§7); memories (#39) and their sharing (#430); hooks; a page to browse them (#46); any change to the server's API but what §3.4 names.

## 3. Detailed contract

### 3.1 What runs where

```text
IDE ── stdio ── cortex mcp ─┬─ http, loopback ── cortex-memory, the local service
terminal ── cortex search ──┘└─ https ────────── the team's server
```

- **The sources of a project are resolved by the core.** `cortex_memory.sources` finds them today, on the standard library alone: what resolves them moves to `cortex_core.sources`, and the component and the binary both call it. The core supports Python 3.9, which reads no TOML, and starts no program: its caller gives it the function that parses a file and the one that asks git — the binary's own, with 1.11.1's guards. What reads and splits files stays in the component.
- **The local service** is joined through `service.json`, as every command of the component does. When none answers, the binary runs `cortex-memory start`, a new command that starts the service or joins it, then returns.
- **The component is found, never installed.** `cortex-memory` is looked for on `PATH`, by its whole path, then in the folders `uv tool` and `pipx` install to: an IDE's `PATH` often lacks them. Not found, the tool's answer names the install command. A server alone needs no component.
- **Versions.** The binary knows the range of API versions it speaks. A service or a server outside it is refused, naming which side to update.

### 3.2 The keys

A `[memory]` table, in the files of ADR-013:

| Key | Environment | Local | Project | Team | Machine | Default |
|---|---|---|---|---|---|---|
| `memory.use` | — | ✓ | ✓ | ✓ | ✓ | `local` |
| `memory.server` | `CORTEX_MEMORY_URL` | ✓ | ✓ | ✓ | ✓ | none |
| `memory.sources` | — | — | ✓ | ✓ | — | none |
| `memory.checkouts` | `CORTEX_MEMORY_SOURCES` | ✓ | — | — | — | none |
| `memory.model` | `CORTEX_MEMORY_EMBEDDER_MODEL` | ✓ | — | — | ✓ | the engine's |
| `memory.models` | — | — | — | — | ✓ | none |
| `memory.servers` | — | — | — | — | ✓ | none |

- **`memory.use`** is `local`, `server`, `both` or `off`. `server` and `both` need a `memory.server`. Set in the machine's file, the two are the default of every project of the machine.
- **`memory.model`** is the developer's: in `cortex.local.toml` for one project, in the machine's file for the others. It names a model the engine declares, or one of `memory.models`. Never in a committed file: a model is a program's input downloaded from an address, and an external one receives every indexed text. On a server, the model is the one the server gives each source; the key says nothing there.
- **`memory.models`** declares the machine's external models by name: address, model, window, prefixes, and the name of the variable that holds the key — the settings of ADR-016 §3.6, once per model, since two projects may now use two.
- **`memory.servers`** is what §3.6 registers.
- **`memory.sources`** names repositories by their id — `github.com/acme/guide` —, searched on the server beside the project's own. **`memory.checkouts`** names folders of this machine. Two keys, because a committed path is one machine's.
- **`memory.use`, `memory.server` and `memory.sources` are lockable.** A team that locks `memory.use = "server"` has no developer index its repositories elsewhere; one that locks `"off"` turns it off.
- **The other settings of ADR-016 §3.8 stay variables**.
- **A cortex before this release refuses the table** as an unknown key, and its refusal already leads to `cortex self-update`, as for `copilot_access` (ADR-014 §9).

### 3.3 What a project cannot choose

`cortex mcp` starts because a folder was opened. A cloned project's files are therefore a stranger's until the developer says otherwise:

- **A token belongs to an address, on the machine.** A server is registered there with its address — scheme, host, port — and the file that holds its read token (§3.6). A project's `memory.server` that is not registered is asked nothing: no request leaves, and the answer names the address and the command that registers it.
- **A `cortex.local.toml` that git tracks is the project's, not the developer's**: its `memory` keys that a committed file does not take — `model`, `checkouts` — are refused, naming the file.
- **`CORTEX_MEMORY_TOKEN` goes with `CORTEX_MEMORY_URL` alone**, never to a server a file names.
- **The index token is never read** by `cortex mcp` or `cortex search`: they only search. Pushing stays `cortex-memory index`.
- **https, or http to this machine**, as `releases_url` (ADR-013 §3.7); a redirect is refused.
- **Nothing of a project is run.** The component is never looked for in the project, nor in the current folder.
- **What is read of a project** is what ADR-016 §3.4 lets in: a link git tracks never leads out of it.

### 3.4 The tools, and the route

`cortex mcp` serves two tools, as `cortex-memory mcp` does: `search(query, limit, classes, layers, services)` and `status()`. Neither writes, and both say so in their annotations, which spares a prompt in tools that read them.

| `memory.use` | Shared sources: spec, team, services, docs | The developer's own files |
|---|---|---|
| `local` | the local service | the local service |
| `server` | the server | not searched |
| `both` | the server | the local service |
| `off` | — | — |

- **`both` merges by reciprocal rank**, `k` = 60, as ADR-016 §3.1 merges two lists: the two may run different models, whose cosines do not compare. Each hit keeps its numbers, its model and the side it came from: the gap between two hits of one side stays readable, and only the order between the sides is the ranks'. The first hit of each side thus comes out side by side, even when one side holds nothing good.
- **One side down is said, not hidden**: the other's hits are returned, with a line naming the one that did not answer.
- **A source the server does not hold** is named in the answer.
- **An answer arrives before the tool gives up.** Since 1.12.0 a search does not wait for an index (A): a source read for the first time answers nothing until it is read whole, and the answer says so, with its progress. The agent is told to read the files meanwhile.
- **Outside a project, or with `off`**, `cortex mcp` starts, and lists no tool: an entry of the machine is started in every folder.
- **The project** is found from the folder the server is started in, going up, as every command does; `CLAUDE_PROJECT_DIR` first when it is set.
- **`cortex search QUERY`** takes `--limit`, `--layer`, `--service`, `--class` and `--json`, as `cortex-memory search` does. Exit 0 with or without a hit, 1 when no side answered.

### 3.5 Declaring it: `cortex mcp add`

```text
cortex mcp add claude | copilot | cursor | codex
cortex mcp remove claude | copilot | cursor | codex
```

| Tool | File |
|---|---|
| `claude` | Claude Code's user settings, through `claude mcp add --scope user`: it rewrites that file while it runs |
| `copilot` | `~/.copilot/mcp-config.json`, or `$COPILOT_HOME`'s, read by VS Code's Copilot and Copilot CLI |
| `cursor` | `~/.cursor/mcp.json` |
| `codex` | `~/.codex/config.toml`, or `$CODEX_HOME`'s |

- **The entry** is named `cortex` and holds the binary's whole path and `mcp`, no variable and no token. A whole path, because an application started from a desktop does not read the shell's `PATH`.
- **Asked for, never assumed.** Declaring a server lets a tool start it without asking: it is a permission, which a team never grants on a developer's machine (ADR-013, 25). No key declares it. `cortex init` offers it on a terminal, for the tool it was given.
- **Ownership**: Cortex changes and removes only an entry named `cortex` that runs `cortex mcp`. Another of that name is the developer's: refused, saying so. A file it cannot edit without losing something is left, with the lines to add (ADR-014 §3.5).
- **A team that wants it in the repository** may commit `.mcp.json` by hand, with `cortex` as its command: Claude Code, VS Code's Copilot and Copilot CLI read it, each once the project is trusted. The docs give the file; Cortex does not write it.

### 3.6 Registering a server: `cortex server add`

```text
cortex server add ADDRESS [--token-file FILE] [--default]
cortex server list
cortex server remove ADDRESS
```

It writes the machine's `config.toml`, which can as well be written by hand:

```toml
[memory.servers]
"https://memory.example.com" = "~/.cortex/tokens/memory.example.com"
```

- **Once per machine**: every project that names this address, and every tool, then uses it.
- **The token is asked for on the terminal, without showing it**, and kept in a file of `~/.cortex/tokens/`, mode 0600, in the user's profile on Windows. `--token-file` names a file that exists instead. No flag takes a token: a flag shows in the process list and the shell's history.
- **`add` asks the server its `status`** before it writes, and says its version, its models and the sources it holds. A server that refuses the token, or speaks another API, is not registered.
- **`--default`** makes it the `memory.server` of the machine's file, for the projects that name none. `memory.use` stays as it is.
- **`list`** gives each address, and whether it answers; never a token. **`remove`** takes the entry away, and the token's file when Cortex wrote it.
- **What the developer wrote in `config.toml` is kept**, comments included; a file it cannot edit without losing something is left, with the lines to add.

## 4. Phases

Execution order **1 → 2 → 3 → 4**, in one release, 1.13.0, after the engine's 1.12.0.

### Phase 1 — The sources in the core, and the keys

§3.1's first point, §3.2.

- the component's tests on sources pass unchanged on the core's resolution, on the three systems
- the core starts no program, and its tests pass on Python 3.9
- `cortex config` gives each `memory` key, its origin and its lock; a key in a tier that does not take it is refused, naming the file
- without a `[memory]` table, `cortex config` prints what it printed, but for the new keys' defaults

### Phase 2 — `cortex search`, `cortex mcp` and `cortex server`

§3.1, §3.3, §3.4, §3.6.

- several `cortex mcp` started at once in two projects share one service
- a project whose `memory.server` is not registered on the machine sends nothing: a listening test server receives no connection
- a server registered once is used by two projects that name it; the token shows in no output, no error and no process list
- two projects with two `memory.model` are searched in turn, each by its own
- `CORTEX_MEMORY_TOKEN` never reaches a server a file names
- `both` returns the hits of each side, and one side's when the other is down
- the binary alone, with no component installed, searches a server
- the tools list, a search and an error are what the MCP specification says, replayed from a recorded client of each of the four tools

### Phase 3 — `cortex mcp add`

§3.5.

- for each tool, `add` then `remove` gives back the file, byte for byte; a comment, a byte order mark and the line endings are kept
- an entry named `cortex` the developer wrote is never changed
- each tool, started by its desktop application, lists the tools and answers a search: measured as #137 was, its versions written down

### Phase 4 — Windows, and the docs

- the trials on a real Windows machine: a local service, a server, each tool
- `docs/memory/README.md` starts from `cortex mcp add`; the settings by hand come after
- `docs/getting-started.md` says what a team's server needs from a developer: one command

## 5. Consequences

### Positive

- A developer declares the memory once per tool, and it follows them in every project.
- A team's server needs nothing installed on a developer's machine but `cortex`.
- A server's address is committed, its token never is, and a cloned project gets neither a token nor the text of a search.

### Negative

- **The binary speaks MCP itself**, on the standard library: a protocol to follow, with no SDK to do it.
- **Cortex writes in the settings of four tools**, whose places and forms move. An entry it can no longer place is said, with the lines to add.
- **Two implementations of the relay** live until `cortex-memory mcp` is retired, which this record does not decide.
- **Cortex keeps a token in a file**, readable by its user alone, and not in the system's keychain.
- **Several models cost what they weigh**: each one its memory while it serves, its index on the disk, and the spec embedded once for each.

## 6. Alternatives considered

- **`cortex mcp` runs `cortex-memory mcp`**, the variables set from the keys. Much less to write. Rejected: a developer whose team runs a server would install hundreds of megabytes to send one request.
- **Entries in the project's files**, written by `cortex init`. One `.mcp.json` serves three tools. Rejected (B): it cannot hold a machine's path, each developer approves it in each project, and Cursor and Codex need a file each.
- **A key that has `cortex sync` declare the server**, as `claude_access`. Rejected: the entry is the machine's, not a project's; a command run once says it better than a key read at every sync.
- **One model per machine**, the first proposal. Rejected by the maintainer (D): what a project's texts need, and what the machine can bear, are the developer's to weigh.
- **The model in the project's committed files.** Rejected (D): a clone would choose what a machine downloads, and where its texts are sent.
- **A route per layer**, a table of layers to sides. Rejected: three values cover what was asked, and a table can come later without undoing them.
- **Merging `both` by cosine.** Rejected (E): two models' scores do not compare.

## 7. Follow-ups (out of scope for this record)

1. **Memories** — `remember` and `recall` join the same entry (#39).
2. **What the models are used for and cost, and what a store holds** — a record of its own, decided by the maintainer on 2026-12-30, for 1.14.0: searches, texts and tokens per model, project and server, time, memory and disk, the price of an external model, and a command that lists and shows the chunks a store holds. Counted on the machine or the server, sent nowhere.
3. **Retiring `cortex-memory mcp`**, once the entry is used.

## 8. References

- [ADR-016](ADR-016-memory-engine.md) — the engine, its service and its server
- [ADR-013](ADR-013-configuration-cascade.md) — the tiers and the lock
- [ADR-014](ADR-014-ide-modes.md) — §3.5, the entry Cortex owns in a tool's settings
- [Claude Code's MCP page](https://code.claude.com/docs/en/mcp), [VS Code's](https://code.visualstudio.com/docs/copilot/reference/mcp-configuration), [Copilot CLI's](https://docs.github.com/en/copilot/how-tos/copilot-cli/customize-copilot/add-mcp-servers) and [Codex's](https://developers.openai.com/codex/mcp), read on 2026-12-29. Cursor's could not be read: its files come from its CLI's help, and phase 3 measures them.
