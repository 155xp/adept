"""Opt-in compact pytest plugin (`ADEPT_PYTEST=1` or `pytest -p adept.pytest_plugin`)."""

from __future__ import annotations

import os
from collections import OrderedDict

import pytest

from adept.cache import save_blob
from adept.core import clip_line


def _is_enabled(config: pytest.Config) -> bool:
    if os.environ.get("ADEPT_PYTEST") == "1":
        return True
    return bool(config.getoption("adept_compact", default=False))


def pytest_addoption(parser: pytest.Parser) -> None:
    group = parser.getgroup("adept")
    group.addoption(
        "--adept",
        action="store_true",
        dest="adept_compact",
        default=False,
        help="Emit token-minimal clustered pytest summary with lossless @id handle",
    )


class AdeptPytestPlugin:
    """Collects test outcomes and emits a single compact clustered summary at session end."""

    def __init__(self) -> None:
        self.passed = 0
        self.skipped = 0
        self.xfailed = 0
        self.xpassed = 0
        self.failures: list[tuple[str, str, str, str]] = []  # (nodeid, loc, msg, full_repr)

    def pytest_runtest_logreport(self, report: pytest.TestReport) -> None:
        if report.when == "call":
            if report.passed:
                if getattr(report, "wasxfail", None):
                    self.xpassed += 1
                else:
                    self.passed += 1
            elif report.skipped:
                if getattr(report, "wasxfail", None):
                    self.xfailed += 1
                else:
                    self.skipped += 1
            elif report.failed:
                self._record_failure(report)
        elif report.when in ("setup", "teardown") and report.failed:
            self._record_failure(report)
        elif report.when == "setup" and report.skipped:
            self.skipped += 1

    def _record_failure(self, report: pytest.TestReport) -> None:
        full_repr = str(report.longrepr) if report.longrepr else ""
        loc = ""
        msg = ""
        crash = getattr(getattr(report, "longrepr", None), "reprcrash", None)
        if crash is not None:
            path = str(getattr(crash, "path", ""))
            cwd = os.getcwd().rstrip(os.sep) + os.sep
            if path.startswith(cwd):
                path = os.path.relpath(path)
            loc = f"{path}:{getattr(crash, 'lineno', '?')}"
            msg = clip_line(" ".join(str(getattr(crash, "message", "")).split()), 200)
        if not msg and full_repr:
            lines = [l.strip() for l in full_repr.splitlines() if l.strip()]
            msg = clip_line(lines[-1] if lines else "failed", 200)
        self.failures.append((report.nodeid, loc, msg, full_repr))

    def pytest_terminal_summary(self, terminalreporter, exitstatus: int) -> None:  # type: ignore
        parts = []
        if self.failures:
            parts.append(f"{len(self.failures)} failed")
        if self.passed:
            parts.append(f"{self.passed} passed")
        if self.skipped:
            parts.append(f"{self.skipped} skipped")
        if self.xfailed:
            parts.append(f"{self.xfailed} xfailed")
        if self.xpassed:
            parts.append(f"{self.xpassed} xpassed")
        summary = ", ".join(parts) or "0 tests"

        if not self.failures:
            terminalreporter.write_line(f"[adept] PASS: {summary}")
            return

        # Cluster failures by (loc, normalized error template)
        from adept.formatters import log_template

        clusters: OrderedDict[tuple[str, str], list[tuple[str, str]]] = OrderedDict()
        full_chunks: list[str] = []
        for nodeid, loc, msg, full_repr in self.failures:
            key = (loc, log_template(msg) if msg else "")
            clusters.setdefault(key, []).append((nodeid, msg))
            full_chunks.append(f"=== {nodeid} ({loc}) ===\n{full_repr}")

        blob_id = save_blob("\n\n".join(full_chunks), meta="pytest failures")
        terminalreporter.write_line(f"[adept] FAIL: {summary} ({len(clusters)} unique) [@{blob_id}]")
        for (loc, _norm), items in list(clusters.items())[:10]:
            first_node, first_msg = items[0]
            prefix = f"{len(items)}x " if len(items) > 1 else ""
            loc_s = f" @ {loc}" if loc else ""
            terminalreporter.write_line(f"  {prefix}{first_node}{loc_s}")
            if first_msg:
                terminalreporter.write_line(f"    {first_msg}")
        if len(clusters) > 10:
            terminalreporter.write_line(f"  ... (+{len(clusters) - 10} more groups; run `ad peek @{blob_id}`)")


def pytest_configure(config: pytest.Config) -> None:
    if _is_enabled(config):
        config.pluginmanager.register(AdeptPytestPlugin(), "adept_compact_reporter")
