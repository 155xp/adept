# adept (`ad`) Command Reference

All commands run with `ad <verb> ...` (or `adept <verb> ...`), plus 1-letter aliases (`r`, `g`, `m`, `s`, `f`, `t`, `d`, `st`, `l`, `j`, `e`, `b`, `p`, `x`, `c`, `k`).
Any unrecognized external command (e.g. `ad cargo build`, `ad npm test`, `ad kubectl get pods`) automatically routes through `ad run` with format-aware semantic compression.

Whenever output is compressed or truncated, `adept` saves 100% of raw bytes to a gzipped cache handle `[@id NL]` and preserves the exact child exit code. Inspect any handle losslessly via `ad peek @id`.

## Code & Navigation
| Command | Alias | Purpose |
| --- | --- | --- |
| `ad ctx [KEYWORDS]` | `ad c` | One-shot repo briefing: git branch/dirty + collapsed large docs/examples dirs + prefix-factored source files + top AST outlines |
| `ad map [PATH ...]` | `ad m` | Multi-language AST/structural outline with line ranges, compact method signatures (`...+N` on long arg lists), TS/JS class methods (`-m TEXT`, `-l`, `-c`, `-d`, `-G REV:FILE`) |
| `ad sym NAME [PATH ...]` | `ad s` | Multi-symbol (`A,B`) definitions + module-level constants + caller references with enclosing caller names (`-s`, `-l`, `-d OLD NEW`, `-e PAT`, `-r N`, `-a`). Fuzzy suggestions on miss |
| `ad trace FILE\|SYM [PATH]` | — | Trace local imports + importers for a file, OR direct callees + callers for a symbol in 1 call |
| `ad routes [PATH ...]` | — | Extract HTTP API routes (FastAPI/Flask/Express/Go/Rust) & CLI subcommands with file:line and handler |
| `ad deps [DIR]` | — | Auto-detect `pyproject.toml`, `requirements*.txt`, `package.json`, `Cargo.toml`, `go.mod`, `Makefile` in 1 compact block |
| `ad read FILE[:RANGES] ...` | `ad r` | Multi-file range reader (`a.py:1-30,-10 b.py:42`), `-s` enclosing symbol, `-e N` head/tail edges, `-C N` context, `-G` git blob, `-W N` clip. Fuzzy path hints on miss |
| `ad grep PAT [PATH ...]` | `ad g` | Path-once grouped search with cross-file identical-line clustering (`125x/25f`), `-S` enclosing symbol, `-C N` merged context, `-f` compact files, `-l`, `-c`, `--terms a,b,c` |
| `ad edit FILE` | `ad e` | Surgical multi-hunk edit (repeatable `-o OLD -n NEW`, `-L START-END`, `--insert LINE`, `--dry-run`, `-v/--diff`) with 1-line receipt, automatic syntax validation + optional `--check CMD` |
| `ad replace OLD NEW [PATH]` | — | Atomic multi-file search-and-replace (`-w` word, `-r` regex, `--dry-run`, `--check CMD`) with full-batch syntax validation & rollback |

## Filesystem & Docs
| Command | Alias | Purpose |
| --- | --- | --- |
| `ad find [PAT] [DIR]` | `ad f` | Prefix & brace-factored file listing (`src/auth/ {login,logout,tokens}.py`), `-e EXT`, `-c`, `-t N` newest |
| `ad tree [DIR]` | — | Path-collapsed directory tree (`-d DEPTH`, `--files`) |
| `ad ls [PATH]` | — | Compact directory listing without owner/permission noise (`-l`, `-a`, `-t`) |
| `ad stat FILE...` | — | Batch size, lines, mode, optional `--hash` |
| `ad wc FILE...` | — | Batch line & byte counts |
| `ad hash FILE...` | — | SHA-256 / MD5 / SHA-1 digests |
| `ad md FILE [HEADING...]` | — | Markdown heading ranges or exact section+subsection extraction |

## Git & GitHub
| Command | Alias | Purpose |
| --- | --- | --- |
| `ad status [DIR]` | `ad st` | One-shot briefing: branch@sha, merged status+diffstat+`-S` changed symbols (1 line per file!), `-p` patch, `-l N` commits |
| `ad diff [REFS...]` | `ad d` | Boilerplate-stripped unified diff, `-L` changed line ranges, `-S` changed symbols, `--staged`, `--stat`, `--names` |
| `ad hist QUERY [PATH...]` | — | Git history archaeology (`git log -G` by default so value edits like `3 -> 0` are always caught; `-S` for count-only pickaxe) |
| `ad git <subcmd>` | — | Compact `root`, `branch`, `branches`, `upstream`, `origin`, `sha`, `log`, `show`, `blame`, `files`, `untracked`, `commit-files`, `divergence`, `count`, `worktrees`, `stash`, `check`, plus compressed passthrough |
| `ad gh <subcmd>` | — | Compact `pr`, `issue`, `checks`, `runs`, `comments`, `files`, `info` (`-R OWNER/REPO`) |

## Logs, Structured Data & SQLite
| Command | Alias | Purpose |
| --- | --- | --- |
| `ad log [FILE]` | `ad l` | Drain-style variable-masked log template clustering (`<TS>`, `<UUID>`, `<IP>`, `<QTY>`, `<N>`) for plain text & JSONL (with inline embedded tracebacks) + multi-lang traceback extractor (`--tb`, `--errors`, `--edges N`, `--exact`, `.gz`/stdin) |
| `ad data <action> FILE` | `ad j` | Unified JSON / JSONL / CSV / TSV / YAML / TOML (`.gz`/stdin): `shape`, `rows` (`-w k=v / k!=v / k>N / k~re`, `const:` column factoring, `^` ditto dedup, `--toon`, `-t`), `tally` (auto-tallies categorical fields when field omitted), `stats` (auto-detects numeric cols, `-g`), `get`, `diff`. Aliases: `json`, `csv`, `yaml`, `toml` |
| `ad sql DB [QUERY]` | — | Read-only SQLite inspector (omit query or pass `.schema`/`.tables` for tables+row counts+columns) or compact TSV query |

## Tests, Linters & Universal Command Proxy
| Command | Alias | Purpose |
| --- | --- | --- |
| `ad check [--fix]` | — | One-shot `git diff --check` + `ad lint` (`--fix` auto-fixes lint) + `ad test` (~15 tokens on pass; inline source snippets when `<= 5` lint issues remain) |
| `ad test [ARGS...]` | `ad t` | Auto-detects `pytest`, `unittest`, `cargo test`, `go test`, `jest`/`vitest` (passes leading flags like `-k`, `--ignore=...` cleanly); clusters parameterized failures (`Nx`) & preserves collection errors with project `file:line`, saves full log to `@id` |
| `ad lint [ARGS...]` | — | Auto-detects `ruff`, `mypy`, `pyright`, `tsc`, `eslint`, `flake8`, `clippy` (passes leading flags like `--fix`, `--select`); brace-factors bulk repeated rules + shows inline source snippet when `<= 5` issues |
| `ad run [-q] CMD...` | `ad x` | Universal semantic compressor for 25+ CLIs (`pip`/`uv`/`npm`/`pnpm`/`yarn`/`bun`/`cargo`/`go`/`make`/`docker`/`kubectl`/`rg`/`find`/`git`/`pytest`/`gh`/JSON stdout) |
| `pytest --adept` / `ADEPT_PYTEST=1` | — | Opt-in compact pytest plugin for bare `pytest` invocations |

## System, Containers, Network & Meta
| Command | Alias | Purpose |
| --- | --- | --- |
| `ad proc [PAT\|PID]` | — | Compact process table sorted by RSS, or Linux `/proc/PID` exe/cwd/cmdline |
| `ad ports [FILTER]` | — | Listening TCP/UDP ports with PID and process name |
| `ad disk [PATH]` | — | Instant disk free/used/total + optional `-d` top-10 largest entries |
| `ad svc [UNIT]` | — | Compact systemd unit status, `--system`, `--host`, `-l N` folded journalctl logs |
| `ad env [PAT]` | — | Filtered environment variables with automatic secret redaction |
| `ad http URL` | — | Compact HTTP probe: status, effective URL, content-type, TOON/clipped body |
| `ad docker <subcmd>` | — | Compact `ps`, `images`, template-folded `logs`, passthrough |
| `ad kube <subcmd>` | `ad k` | Compact `pods`, `events`, `logs`, `get` |
| `ad ssh HOST CMD...` | — | Run remote command over SSH through adept's semantic compressor |
| `ad batch CMD1 :: CMD2` | `ad b` | Execute multiple `ad` commands in one Python process (`--json`, `-q`) |
| `ad peek @ID [SEL]` | `ad p` | Lossless drilldown into cached `@id`: ranges (`50-100`), `/regex/`, `-t N`, `-H N`, `--raw`, `list` |
| `ad tokens FILE...` | — | Exact BPE token counter (`o200k_base`) or session comparator (`before.jsonl :: after.jsonl`) |
| `ad hook <action>` | — | `print`, `install-claude` (chained-command `&&`/`;` aware `PreToolUse` Bash hook), `install-shims` (zero-primer PATH shims for `pytest`, `ruff`, `mypy`, `tsc`, `git`, `docker`, `kubectl`), `test CMD`, `primer` |
