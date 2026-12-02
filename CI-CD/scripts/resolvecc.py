#!/usr/bin/env python3
# Copyright (c) 2026 Riverside Research.
# LGPL-3; See LICENSE.txt in the repo root for details.

"""Pipeline stage: compile with resolvecc. Shared by two actions.

`resolvecc` is RESOLVE's clang-18 wrapper. This script runs it for two
actions, which share the compile logic but have different jobs:

  resolvecc-facts       Build a binary with program facts (a `.facts` ELF
                        section) for `get-facts` and `reach` (ART-004 3.1).
                        Never applies CVEAssert.
  resolvecc-cve-assert  Build a remediated binary: CVEAssert (-fcve-assert)
                        inserts runtime checks into each affected function in
                        a vulnerabilities.json (ART-004 3.4). Usually run after
                        reachability analysis has confirmed which findings to
                        fix. With EMBED_FACTS "false", skips the facts by
                        passing resolvecc's -fno-resolve flag.

Which action is running comes from the script's one argument, the mode:

  Mode        Action                Passed by its action.yml as
  facts       resolvecc-facts       "$IMAGE" resolvecc facts
  cve-assert  resolvecc-cve-assert  "$IMAGE" resolvecc cve-assert

start_action.sh runs scripts/<first argument>.py and passes the rest of the
arguments on, so the mode reaches this script as sys.argv[1]. It is fixed in
each action.yml rather than being an input, so a workflow can't run one
action's logic under the other's name. Elsewhere, pass it the same way:
`start_action.sh resolvecc facts` (GitLab, local image) or
`python3 resolvecc.py facts` (directly).

Inputs (ART-001 naming: INPUT_<NAME> on GitHub, <NAME> locally and on GitLab)

  Input          resolvecc-facts   resolvecc-cve-assert
  BINARY         required          required
  SOURCES        one of these two  one of these two
  BUILD_COMMAND  one of these two  one of these two
  COMPILE_FLAGS  sources only      sources only
  COMPILER       sources only      sources only
  CVE_ASSERT     must be empty     required
  EMBED_FACTS    must be "true"    "true" or "false" (default "true";
                                   "false" adds -fno-resolve)

Compile modes (both actions; chosen by which of SOURCES / BUILD_COMMAND is set)

  sources        This script runs one compiler call:
                   <COMPILER> <COMPILE_FLAGS> <SOURCES> -o <BINARY>
                   [-fcve-assert <CVE_ASSERT>] [-fno-resolve]
  build-command  The project's own build commands, one per line, run without
                 a shell, with CC=resolvecc and CXX=resolvecxx. CVEAssert is
                 switched on through RESOLVE_LABEL_CVE and -fno-resolve is
                 added to CFLAGS/CXXFLAGS, because the build, not this
                 script, writes the compiler command lines (see compile_env()).

Logic flow (main)

  1. Check the mode argument and inputs (check_inputs). Nothing runs yet.
  2. resolvecc-cve-assert only: validate the vulnerabilities file
     (load_cve_entries).
  3. Compile (compile_sources or run_build), logging each command's output.
  4. Check BINARY exists and read its `.facts` section (facts_section_size):
       resolvecc-facts                       facts required, or fail
       resolvecc-cve-assert, EMBED_FACTS     facts required, or fail
         "true" (default)
       resolvecc-cve-assert, EMBED_FACTS     facts not expected; a warning if
         "false" (-fno-resolve)              present (build-command mode only)
  5. resolvecc-cve-assert only: check CVEAssert's log lines (check_cve_assert).
  6. Set outputs and the job summary (write_outputs).

Outputs
  binary-path             both actions: BINARY, relative to the workspace
  instrumented-functions  resolvecc-cve-assert only: JSON array of
                          "<affected-file>:<affected-function>" CVEAssert
                          instrumented

Exit codes: 0 success; a failed command's own exit code; 1 any other error.

In the pipeline, the runtime image (CI-CD/docker/pipeline/Dockerfile) runs this
through start_action.sh (see CI-CD/actions/resolvecc-facts/action.yml and
CI-CD/actions/resolvecc-cve-assert/action.yml). Standard library only, so it
also runs locally under any Python 3.10+ with RESOLVE on the PATH. All paths
are relative to the working directory, the shared mount in CI.
"""

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

# Shared CI helpers; they sit in the same folder as this script (scripts/ in
# the repo, /app/actions in the image), so Python finds them without a path change.
import ci_env as env
import logger

# --- inputs ------------------------------------------------------------------
# Read once. Names match the inputs in both action.yml files. Which inputs
# each action accepts is in the module docstring and enforced by check_inputs().

# Binary to produce (sources: passed as -o) or that BUILD_COMMAND produces.
BINARY = env.get_input("BINARY", "")
# Source files to compile, space-separated (shell-style quoting). Selects sources mode.
SOURCES = env.get_input("SOURCES", "")
# Build commands, one per line, run without a shell. Selects build-command mode.
BUILD_COMMAND = env.get_input("BUILD_COMMAND", "")
# Extra clang flags for sources mode, e.g. "-O2 -g -Iinclude".
COMPILE_FLAGS = env.get_input("COMPILE_FLAGS", "")
# Compiler for sources mode: resolvecc (C) or resolvecxx (C++).
COMPILER = env.get_input("COMPILER", "resolvecc")
# resolvecc-cve-assert: vulnerabilities.json to remediate with CVEAssert.
CVE_ASSERT = env.get_input("CVE_ASSERT", "")
# resolvecc-cve-assert: whether to embed program facts. Tied to resolvecc's
# -fno-resolve flag: "false" passes -fno-resolve; "true" (the default) doesn't.
EMBED_FACTS = env.get_input("EMBED_FACTS", "true")
# -----------------------------------------------------------------------------

# Which action is running, from the mode argument its action.yml passes
# ("$IMAGE" resolvecc <mode>). Not an input; see the module docstring.
FACTS_ACTION = "resolvecc-facts"
CVE_ASSERT_ACTION = "resolvecc-cve-assert"
MODES = {"facts": FACTS_ACTION, "cve-assert": CVE_ASSERT_ACTION}
ARGS = sys.argv[1:]
ACTION = MODES.get(ARGS[0], "") if len(ARGS) == 1 else ""

# resolvecc (C) and resolvecxx (C++, a symlink to the same wrapper that runs clang++-18).
COMPILERS = {"resolvecc", "resolvecxx"}

# Flags owned by other inputs or by the choice of action, so compile-flags
# can't set them twice or contradict them.
RESERVED_FLAGS = {
    "-o": "the binary input",
    "-fcve-assert": "the resolvecc-cve-assert action's cve-assert input",
    "-fno-resolve": "the resolvecc-cve-assert action's embed-facts input (\"false\")",
}

# Fields CVEAssert reads from each vulnerabilities.json entry. cve-id is
# required by the schema but not read by CVEAssert (RESOLVE remediation docs).
CVE_ASSERT_KEYS = ("cwe-id", "affected-function", "affected-file")

# Placeholder `resolve sbom` writes when no LLM filled in the location (ART-004 3.5).
UNKNOWN = "UNKNOWN"

# resolvecc reads the CVEAssert config from this variable when -fcve-assert
# isn't on the command line (resolve-cc/bin/resolvecc, v0.1.0). It is the only
# way to reach every compiler call a build system makes. Not in RESOLVE's
# user docs, so recheck it when RESOLVE_VERSION changes.
CVE_ASSERT_ENV_VAR = "RESOLVE_LABEL_CVE"

# Flag variables a build reads when it starts (CMake on its first configure,
# Autotools, Make's built-in rules). resolvecc has no variable for
# -fno-resolve, so in build-command mode it can only arrive through these.
FLAGS_ENV_VARS = ("CFLAGS", "CXXFLAGS")

# CVEAssert's own messages (resolve-cveassert/src/CVEAssert.cpp, v0.1.0), all on stderr.
INSTRUMENTED_RE = re.compile(r"\[CVEAssert\] Inserted vulnerability handler calls in function (\S+)")
CVE_ASSERT_ERROR_RE = re.compile(r"\[CVEAssert\] Error: (.+)")

# A `.facts` row in `readelf -S -W` output: "[18] .facts PROGBITS <addr> <off> <size> ...".
FACTS_SECTION_RE = re.compile(r"\]\s+\.facts\s+\S+\s+[0-9a-fA-F]+\s+[0-9a-fA-F]+\s+([0-9a-fA-F]+)")


# --- input checks ------------------------------------------------------------


def use_fno_resolve() -> bool:
    """True when EMBED_FACTS is "false", which means passing resolvecc's -fno-resolve.

    check_inputs() has already rejected anything but true/false.
    """
    return EMBED_FACTS.lower() == "false"


def inside_workspace(path: Path) -> bool:
    """True if path is under the working directory, the shared mount in CI."""
    return path.resolve().is_relative_to(Path.cwd().resolve())


def check_inputs() -> str:
    """Check the mode argument and inputs before any work. Returns "sources" or "build"."""
    if not ACTION:
        raise RuntimeError(
            f"Expected one argument, the mode: {' or '.join(MODES)} (got {ARGS or 'none'}). "
            "The action.yml passes it after the script name: \"$IMAGE\" resolvecc <mode>."
        )
    if EMBED_FACTS.lower() not in ("true", "false"):
        raise RuntimeError(f"embed-facts must be true or false, not '{EMBED_FACTS}'.")

    # Inputs that belong to one action only.
    if ACTION == FACTS_ACTION:
        if CVE_ASSERT or use_fno_resolve():
            raise RuntimeError(
                f"cve-assert and embed-facts belong to {CVE_ASSERT_ACTION}; {FACTS_ACTION} builds facts only."
            )
    else:
        if not CVE_ASSERT:
            raise RuntimeError(f"The cve-assert input is required for {CVE_ASSERT_ACTION}.")
        if not Path(CVE_ASSERT).is_file():
            raise RuntimeError(f"cve-assert file not found: {CVE_ASSERT}")

    # Inputs both actions share.
    if bool(SOURCES) == bool(BUILD_COMMAND):
        raise RuntimeError("Set exactly one of the sources and build-command inputs.")
    if not BINARY:
        raise RuntimeError("The binary input is required.")
    if not inside_workspace(Path(BINARY)):
        raise RuntimeError(f"binary must be inside the workspace: {BINARY}")

    if SOURCES:
        if COMPILER not in COMPILERS:
            raise RuntimeError(f"Unknown compiler '{COMPILER}' (use resolvecc or resolvecxx).")
        for flag in split_words(COMPILE_FLAGS, "compile-flags"):
            if flag in RESERVED_FLAGS:
                raise RuntimeError(f"Don't pass {flag} in compile-flags; use {RESERVED_FLAGS[flag]}.")
        missing = [s for s in split_words(SOURCES, "sources") if not Path(s).is_file()]
        if missing:
            raise RuntimeError(f"Source files not found: {' '.join(missing)}")
        return "sources"

    # Build-command mode: the compiler and its flags come from the build itself.
    if COMPILE_FLAGS:
        raise RuntimeError(
            "compile-flags applies only with sources. With build-command, pass flags "
            "through the build (for example -DCMAKE_C_FLAGS=...)."
        )
    if COMPILER != "resolvecc":
        raise RuntimeError("compiler applies only with sources. With build-command, CC and CXX are both set.")
    return "build"


def split_words(text: str, input_name: str) -> list[str]:
    """Split an input into words with shell-style quoting, but no shell."""
    try:
        return shlex.split(text)
    except ValueError as exc:
        raise RuntimeError(f"Can't parse the {input_name} input: {exc}") from exc


def build_commands() -> list[list[str]]:
    """BUILD_COMMAND as a list of commands, skipping blank and # comment lines."""
    commands = []
    for line in BUILD_COMMAND.splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            commands.append(split_words(line, "build-command"))
    if not commands:
        raise RuntimeError("build-command has no commands.")
    return commands


def load_cve_entries() -> list[dict]:
    """Entries of the cve-assert file, checked for the fields CVEAssert reads.

    Fails on a missing, empty or UNKNOWN location: CVEAssert matches
    affected-function by substring (an empty name matches every function), so a
    placeholder would silently instrument nothing, or the wrong functions.
    """
    try:
        document = json.loads(Path(CVE_ASSERT).read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"{CVE_ASSERT} is not valid JSON: {exc}") from exc

    entries = document.get("vulnerabilities") if isinstance(document, dict) else None
    if not isinstance(entries, list) or not entries:
        raise RuntimeError(f'{CVE_ASSERT} has no "vulnerabilities" entries.')

    for index, entry in enumerate(entries):
        if "cwe_id" in entry or "affected_function" in entry:
            raise RuntimeError(
                f"vulnerabilities[{index}] uses underscore keys (cwe_id); CVEAssert reads "
                "hyphenated keys (cwe-id). Use the sbom action's output, which converts them."
            )
        missing = [key for key in CVE_ASSERT_KEYS if not str(entry.get(key, "")).strip()]
        if missing:
            raise RuntimeError(f"vulnerabilities[{index}] is missing {missing}.")
        unknown = [key for key in ("affected-function", "affected-file") if entry[key] == UNKNOWN]
        if unknown:
            raise RuntimeError(
                f"vulnerabilities[{index}] ({entry.get('cve-id', 'no cve-id')}) has {UNKNOWN} "
                f"{' and '.join(unknown)}; fill it in before remediating."
            )
    return entries


def expects_instrumentation(entry: dict) -> bool:
    """False for entries with remediation-strategy none, which CVEAssert skips by design."""
    return str(entry.get("remediation-strategy", "continue")).lower() != "none"


# --- running the compile -----------------------------------------------------


def check_tools(names: list[str]) -> None:
    missing = [name for name in names if shutil.which(name) is None]
    if missing:
        raise RuntimeError(f"{', '.join(missing)} not on PATH; run this in the RESOLVE image.")


def compile_env(mode: str) -> dict[str, str]:
    """Environment for the compile, in either mode.

    RESOLVE_LABEL_CVE is always cleared first: resolvecc applies CVEAssert
    whenever it is set, so one inherited from the runner would remediate a
    resolvecc-facts build without anyone asking.

    In build-command mode:
      CC / CXX            point the build at the wrappers. CMake reads them on
                          its first configure; Make's built-in rules and
                          Autotools read them too.
      RESOLVE_LABEL_CVE   (cve-assert) the vulnerabilities file, absolute,
                          since the build may change directory.
      CFLAGS / CXXFLAGS   (embed-facts "false") -fno-resolve appended. Builds that
                          ignore these variables keep the facts; check_facts()
                          warns when that happens.
    In sources mode this script writes the command line, so -fcve-assert and
    -fno-resolve go there instead (compile_sources).
    """
    run_env = dict(os.environ)
    run_env.pop(CVE_ASSERT_ENV_VAR, None)
    if mode == "build":
        run_env["CC"] = "resolvecc"
        run_env["CXX"] = "resolvecxx"
        if ACTION == CVE_ASSERT_ACTION:
            run_env[CVE_ASSERT_ENV_VAR] = str(Path(CVE_ASSERT).resolve())
        if use_fno_resolve():
            for var in FLAGS_ENV_VARS:
                run_env[var] = f"{run_env.get(var, '')} -fno-resolve".strip()
    return run_env


def run_logged(command: list[str], run_env: dict[str, str]) -> str:
    """Run one command in a log group and return its combined output.

    Output is captured so the CVEAssert lines can be checked, then logged, so
    it appears when the command finishes rather than as it runs. On failure the
    output is logged before CalledProcessError propagates.
    """
    with logger.group(shlex.join(command)):
        try:
            result = subprocess.run(
                command, check=True, env=run_env,
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
            )
        except subprocess.CalledProcessError as exc:
            if exc.output:
                logger.info(exc.output.rstrip("\n"))
            raise
        if result.stdout:
            logger.info(result.stdout.rstrip("\n"))
    return result.stdout


def compile_sources(binary: Path) -> str:
    """Sources mode: one compiler call. Returns its output."""
    check_tools([COMPILER])
    command = [COMPILER, *split_words(COMPILE_FLAGS, "compile-flags"), *split_words(SOURCES, "sources"),
               "-o", str(binary)]
    if ACTION == CVE_ASSERT_ACTION:
        command += ["-fcve-assert", CVE_ASSERT]
    if use_fno_resolve():
        command.append("-fno-resolve")
    binary.parent.mkdir(parents=True, exist_ok=True)
    return run_logged(command, compile_env("sources"))


def run_build() -> str:
    """Build-command mode: each command in order, stopping at the first failure."""
    check_tools(["resolvecc", "resolvecxx"])
    run_env = compile_env("build")
    return "\n".join(run_logged(command, run_env) for command in build_commands())


# --- checking the result -----------------------------------------------------


def facts_section_size(binary: Path) -> int | None:
    """Size in bytes of the binary's .facts section, or None if it has none."""
    if not binary.is_file():
        raise RuntimeError(f"The compile finished but did not produce {binary}.")
    try:
        result = subprocess.run(["readelf", "-S", "-W", str(binary)], check=True,
                                capture_output=True, text=True)
    except subprocess.CalledProcessError as exc:
        # Reported here so main() doesn't mistake it for a compile failure.
        raise RuntimeError(f"readelf can't read {binary}; is it an ELF file? {exc.stderr.strip()}") from exc
    match = FACTS_SECTION_RE.search(result.stdout)
    return int(match.group(1), 16) if match else None


def check_facts(binary: Path) -> int | None:
    """Apply step 4 of the logic flow. Returns the facts size, or None without facts."""
    size = facts_section_size(binary)
    if use_fno_resolve():
        if size is not None:
            # Only possible in build-command mode, where -fno-resolve rides on CFLAGS/CXXFLAGS.
            logger.warning(
                f"embed-facts is false (-fno-resolve) but {binary} still has {size:,} bytes of facts: the build "
                "didn't pass CFLAGS/CXXFLAGS to every compile. The binary works; it is only larger.",
                title=ACTION,
            )
        return size
    if size is None:
        raise RuntimeError(
            f"{binary} has no .facts section, so get-facts and reach can't use it. "
            "Check that the build used resolvecc (a CMake build dir configured earlier "
            "with another compiler keeps it)."
        )
    return size


def check_cve_assert(output: str, entries: list[dict]) -> list[str]:
    """What CVEAssert instrumented, from its log lines. Fails if it did nothing.

    Each line names the entry as written in the JSON, "<affected-file>:<affected-function>",
    so entries are matched exactly.
    """
    for message in CVE_ASSERT_ERROR_RE.findall(output):
        logger.warning(f"CVEAssert: {message}", title=ACTION)

    instrumented = list(dict.fromkeys(INSTRUMENTED_RE.findall(output)))  # unique, in order
    expected = [e for e in entries if expects_instrumentation(e)]
    if expected and not instrumented:
        raise RuntimeError(
            "CVEAssert instrumented no functions. Check that each affected-function "
            "is compiled into the binary and spelled as in the source."
        )
    for entry in expected:
        name = f"{entry['affected-file']}:{entry['affected-function']}"
        if name not in instrumented:
            logger.warning(f"CVEAssert did not instrument {name} ({entry.get('cve-id', 'no cve-id')}).",
                           title=ACTION)
    return instrumented


def write_outputs(binary: Path, facts_size: int | None, instrumented: list[str]) -> None:
    env.set_output("binary-path", binary)
    if ACTION == CVE_ASSERT_ACTION:
        env.set_output("instrumented-functions", json.dumps(instrumented))

    if step_summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        lines = [f"## {ACTION}: `{binary}`", ""]
        if facts_size is not None:
            lines.append(f"Embedded **{facts_size:,}** bytes of program facts (`.facts`).")
        else:
            lines.append("Built without program facts (`-fno-resolve`).")
        if ACTION == CVE_ASSERT_ACTION:
            lines += ["", f"CVEAssert (`{CVE_ASSERT}`) instrumented **{len(instrumented)}** function(s):", ""]
            lines += [f"- `{name}`" for name in instrumented]
        with open(step_summary, "a", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")


def main() -> int:
    binary = Path(BINARY)
    title = ACTION or "resolvecc"
    try:
        mode = check_inputs()                                                # 1
        entries = load_cve_entries() if ACTION == CVE_ASSERT_ACTION else []  # 2
        output = compile_sources(binary) if mode == "sources" else run_build()  # 3
        facts_size = check_facts(binary)                                     # 4
        instrumented = check_cve_assert(output, entries) if ACTION == CVE_ASSERT_ACTION else []  # 5
        write_outputs(binary, facts_size, instrumented)                      # 6
    except subprocess.CalledProcessError as exc:
        logger.error(f"{shlex.join(exc.cmd)} failed with exit code {exc.returncode}", title=title)
        return exc.returncode
    except RuntimeError as exc:
        logger.error(str(exc), title=title)
        return 1

    summary = f"Built {binary}"
    summary += f" with {facts_size:,} bytes of facts" if facts_size is not None else " without facts"
    if ACTION == CVE_ASSERT_ACTION:
        summary += f"; CVEAssert instrumented {len(instrumented)} function(s)"
    logger.notice(summary, title=title)
    return 0


if __name__ == "__main__":
    sys.exit(main())