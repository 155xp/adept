<img src="assets/icon.svg" width="56" height="56" alt="adept">

# adept (`ad`)

A fast, zero-dependency Python CLI that cuts shell output tokens for coding agents without losing accuracy.

Inspired by [cops](https://github.com/1337isnot1337/cops), [RTK](https://github.com/rtk-ai/rtk), and [TOON](https://toonformat.dev). Pure Python 3.11+, ~18ms startup, and lossless gzip spillover (`[@id]` → `ad peek @id`) whenever output gets compressed.

## Install

```bash
uv pip install -e .
# or: pip install -e .
```

Use it directly (`ad ...`), or wire it in transparently with zero prompt overhead:

```bash
ad hook install-claude   # Claude Code PreToolUse hook (handles chained && / ; commands)
ad hook install-shims    # PATH shims for pytest, ruff, mypy, tsc, git, docker, kubectl
export ADEPT_PYTEST=1    # compact pytest output for bare `pytest`
```

## Benchmarks

Measured with `o200k_base` across synthetic suites, live **Claude Opus 5.5** / **GPT-6.2 Sol** runs, and a real clone of `pallets/click` (see [`benchmarks/`](benchmarks/)):

| Benchmark | Raw Shell | `cops` | `adept` | Savings vs Raw | Accuracy |
| :--- | ---: | ---: | ---: | ---: | :---: |
| 12-task deterministic suite (11 shared) | 121,317 tok | 5,080 tok | **2,721 tok** | **-97.8%** | 12/12 (`cops` 8/11) |
| Real OSS repo (`pallets/click`, 11 tasks) | 195,626 tok | — | **6,125 tok** | **-96.9%** | 11/11 |
| Live debug suite (Opus 5.5 / GPT-6.2 Sol) | 10.3k / 24.1k | 11.2k / 20.0k | **3.8k / 4.3k** | **-63% / -82%** | 9/9 |
| Live large-repo SWE suite (Opus 5.5) | 21,603 tok | 21,273 tok | **17,999 tok** | **-16.7%** | 12/12 |

## Everyday Commands

- **Code**: `ad ctx [KW]`, `ad map [PATH]`, `ad sym A,B`, `ad trace FILE|SYM`, `ad routes`, `ad read FILE:1-40,-10`, `ad grep PAT`
- **Edit**: `ad edit FILE -o OLD -n NEW`, `ad replace OLD NEW [PATH] -w` (atomic + syntax-checked)
- **Git & Data**: `ad status -S`, `ad diff [-S|-L]`, `ad hist PAT`, `ad log FILE [--tb|--errors]`, `ad data <shape|rows|tally|stats> FILE`, `ad sql DB [SQL]`
- **Test & Run**: `ad check [--fix]`, `ad test`, `ad lint`, `ad batch "C1" :: "C2"`, `ad peek @id`, `ad <any cmd>`

Full reference: [COMMANDS.md](COMMANDS.md) · Agent micro-primer (239 tokens): [llms.txt](llms.txt)
