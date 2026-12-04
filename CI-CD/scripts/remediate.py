#!/usr/bin/env python3
# Copyright (c) 2026 Riverside Research.
# LGPL-3; See LICENSE.txt in the repo root for details.

"""Pipeline stage: remediate.

Turns the CVEAssert protection for one or more CVEs on or off in a binary that
was built with `resolvecc -fcve-assert`, by running `resolve remediate`. The
binary is changed in place unless OUTPUT_PATH is given, in which case a copy is
changed and the original is left alone.

In the pipeline, the runtime image (CI-CD/docker/pipeline/Dockerfile) runs this
through its entrypoint, start_action.sh, when given the action name `remediate`
(see CI-CD/actions/remediate/action.yml). Standard library only, so it also
runs locally under any Python 3.10+.

`resolve remediate` reports some bad input only as a Python traceback, and some
(an --id that matches nothing) not at all, so the inputs are checked here
first and the result is checked afterwards.

Outputs:
  binary-path     the binary that was changed
  patched-count   number of protection flags set
  cve-ids         space-separated CVE IDs whose protection was set
Also, if GITHUB_STEP_SUMMARY is set, writes a results table.
"""

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

# Shared CI helpers; they sit in the same folder as this script.
import ci_env as env
import logger

# Binary built with `resolvecc -fcve-assert <vulnerabilities.json>`.
BINARY_PATH = env.get_input("BINARY_PATH", "")
# The vulnerabilities.json the binary was built with.
VULNERABILITIES_PATH = env.get_input("VULNERABILITIES_PATH", "")
# true turns the protection on, false turns it off.
ENABLE = env.get_input("ENABLE", "true").lower()
# Only these CVE IDs (space-separated); empty means every CVE in the file.
CVE_IDS = env.get_input("CVE_IDS", "").split()
# Write the changed binary here instead of changing BINARY_PATH in place.
OUTPUT_PATH = env.get_input("OUTPUT_PATH", "")

TITLE = "Remediate"

# Keys `resolve remediate` reads from each entry.
REQUIRED_KEYS = ("cve-id", "cwe-id", "affected-function")

# CWEs `resolve remediate` can set a protection for (CWE_PATCHES in
# resolve-cli/src/resolve/remediate.py). CWE 0 sets every protection.
SUPPORTED_CWES = {0, 121, 122, 123, 125, 131, 190, 369, 476, 590, 787, 1335}

# One line per flag set, e.g.
#   [INFO] Patched main.sanmap[1] @ file offset 0x3019: 0x1 -> 0x0
PATCHED_RE = re.compile(r"^\[INFO\] Patched (\S+)\.sanmap\[(\d+)\] .*-> (0x[0-9a-f]+)$")


def parse_enable(value: str) -> int:
    if value in ("true", "1", "yes", "on"):
        return 1
    if value in ("false", "0", "no", "off"):
        return 0
    raise RuntimeError(f"enable must be true or false, not '{value}'.")


def is_skipped(vuln: dict) -> bool:
    """Entries `resolve remediate` ignores: not gated, or not patched inline."""
    return vuln.get("output", "inline") in ("patch", "file") or not vuln.get("gated", True)


def load_targets(vulnerabilities_path: Path, cve_ids: list[str]) -> list[dict]:
    """The entries `resolve remediate` will act on, after checking every one."""
    if not vulnerabilities_path.is_file():
        raise RuntimeError(f"vulnerabilities file not found: {vulnerabilities_path}")
    try:
        document = json.loads(vulnerabilities_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"{vulnerabilities_path} is not valid JSON: {exc}") from exc

    vulnerabilities = document.get("vulnerabilities") if isinstance(document, dict) else None
    if not vulnerabilities:
        raise RuntimeError(f"{vulnerabilities_path} has no 'vulnerabilities' entries.")

    problems = []
    targets = []
    for index, vuln in enumerate(vulnerabilities):
        if is_skipped(vuln):
            continue
        missing = [key for key in REQUIRED_KEYS if not vuln.get(key)]
        if missing:
            problems.append(f"vulnerabilities[{index}] is missing {missing}")
            continue
        try:
            cwe = int(vuln["cwe-id"])
        except (TypeError, ValueError):
            problems.append(f"vulnerabilities[{index}] has a cwe-id that isn't a number: {vuln['cwe-id']!r}")
            continue
        if cwe not in SUPPORTED_CWES:
            problems.append(
                f"vulnerabilities[{index}] ({vuln['cve-id']}) is CWE-{cwe}, which remediate "
                f"doesn't support (supported: {', '.join(str(c) for c in sorted(SUPPORTED_CWES - {0}))})"
            )
            continue
        if not cve_ids or vuln["cve-id"] in cve_ids:
            targets.append(vuln)

    if problems:
        raise RuntimeError(f"{vulnerabilities_path}: " + "; ".join(problems))

    unknown = sorted(set(cve_ids) - {v["cve-id"] for v in targets})
    if unknown:
        raise RuntimeError(f"cve-ids not found in {vulnerabilities_path}: {' '.join(unknown)}")
    if not targets:
        raise RuntimeError(f"{vulnerabilities_path} has no entries remediate can act on.")
    return targets


def prepare_binary(binary_path: Path, output_path: Path | None) -> Path:
    """The binary to change: a copy at output_path, or binary_path itself."""
    if not binary_path.is_file():
        raise RuntimeError(f"binary not found: {binary_path}")
    if output_path is None:
        return binary_path
    output_path.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(binary_path, output_path)  # copy2 keeps the execute bit
    return output_path


def run_remediate(binary: Path, vulnerabilities_path: Path, bit: int, cve_ids: list[str]) -> list[str]:
    """Run `resolve remediate` and return the lines it printed."""
    command = ["resolve", "remediate", str(binary), str(vulnerabilities_path), str(bit)]
    if cve_ids:
        command += ["--id", *cve_ids]

    with logger.group("resolve remediate"):
        logger.info("+ " + " ".join(command))
        result = subprocess.run(command, capture_output=True, text=True)
        logger.info(result.stdout.rstrip())
        if result.stderr.strip():
            logger.info(result.stderr.rstrip())

    if result.returncode != 0:
        hint = ""
        if "not found" in result.stderr and ".sanmap" in result.stderr:
            hint = " Was the binary built with `resolvecc -fcve-assert` using this vulnerabilities file?"
        last_line = (result.stderr.strip().splitlines() or ["(no output)"])[-1]
        raise RuntimeError(f"resolve remediate failed (exit {result.returncode}): {last_line}.{hint}")
    return result.stdout.splitlines()


def check_patched(lines: list[str], bit: int) -> int:
    """Number of flags set; fails if none were, or any ended up with the wrong value."""
    patched = [m for m in (PATCHED_RE.match(line.strip()) for line in lines) if m]
    if not patched:
        raise RuntimeError("resolve remediate finished but set no protection flags.")
    wrong = [m.group(0) for m in patched if int(m.group(3), 16) != bit]
    if wrong:
        raise RuntimeError(f"resolve remediate set unexpected values: {wrong}")
    return len(patched)


def write_github_outputs(binary: Path, targets: list[dict], bit: int, patched_count: int) -> None:
    cve_ids = sorted({v["cve-id"] for v in targets})
    env.set_output("binary-path", binary)
    env.set_output("patched-count", patched_count)
    env.set_output("cve-ids", " ".join(cve_ids))

    if step_summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        state = "on" if bit else "off"
        lines = [
            f"## Remediate: `{binary}`",
            "",
            f"Turned protection **{state}** for **{len(cve_ids)}** CVEs ({patched_count} flags set).",
            "",
            "| CVE ID | CWE | Function | Protection |",
            "|---|---|---|---|",
        ]
        for v in targets:
            lines.append(f"| {v['cve-id']} | CWE-{v['cwe-id']} | `{v['affected-function']}` | {state} |")
        with open(step_summary, "a", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")


def main() -> int:
    try:
        if not BINARY_PATH:
            raise RuntimeError("binary-path is required.")
        if not VULNERABILITIES_PATH:
            raise RuntimeError("vulnerabilities-path is required.")
        bit = parse_enable(ENABLE)
        vulnerabilities_path = Path(VULNERABILITIES_PATH)

        targets = load_targets(vulnerabilities_path, CVE_IDS)
        binary = prepare_binary(Path(BINARY_PATH), Path(OUTPUT_PATH) if OUTPUT_PATH else None)
        lines = run_remediate(binary, vulnerabilities_path, bit, CVE_IDS)
        patched_count = check_patched(lines, bit)
        write_github_outputs(binary, targets, bit, patched_count)
    except RuntimeError as exc:
        logger.error(str(exc), title=TITLE)
        return 1

    state = "on" if bit else "off"
    logger.notice(f"Turned protection {state} for {len(targets)} entries in {binary} ({patched_count} flags set)", title=TITLE)
    return 0


if __name__ == "__main__":
    sys.exit(main())
