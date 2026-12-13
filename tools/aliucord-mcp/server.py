#!/usr/bin/env python3
"""aliucord-mcp — a dependency-free Model Context Protocol server for Aliucord.

Everything here is hand-rolled: JSON-RPC 2.0 over stdio (newline-delimited
messages), stdlib only, no MCP SDK, no build step. Point any MCP client at it
and it will answer questions about this checkout: smali patches, runtime hook
sites, the plugin API, and the core plugin set.

Usage:
    python3 tools/aliucord-mcp/server.py            # speak MCP on stdio
    python3 tools/aliucord-mcp/server.py --check    # print root + tool list, exit
    ALIUCORD_ROOT=/path/to/checkout python3 ...     # override repo discovery
"""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path
from typing import Any, Callable, Iterator
from urllib.parse import unquote

# --------------------------------------------------------------------------- #
# constants
# --------------------------------------------------------------------------- #

SERVER_NAME = "aliucord-mcp"
SERVER_TITLE = "Aliucord Repository MCP"
SERVER_VERSION = "1.0.0"

# Newest first. The first entry is what we answer with when the client asks for
# a version we do not implement.
PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")
DEFAULT_PROTOCOL = PROTOCOL_VERSIONS[0]

DENY_DIRS = {
    ".git", ".gradle", ".idea", ".vscode", "build", "node_modules",
    "__pycache__", ".venv", "out", "dist", ".arena", ".pytest_cache",
}

MAX_OUTPUT_CHARS = 24_000
MAX_FILE_BYTES = 1_000_000
MAX_READ_LINES = 400

# Directories that hold the interesting material.
PATCH_ROOT = "patches/src"
SOURCE_ROOT = "Aliucord/src/main/java"
API_ROOT = "Aliucord/src/main/java/com/aliucord"
COREPLUGIN_ROOT = "Aliucord/src/main/java/com/aliucord/coreplugins"

HOOK_CALL_RE = re.compile(
    r"\.(?:patch|instead|before|after|preHook|hook)\s*[(<]|\baddPatch\s*\("
)
KDOC_START_RE = re.compile(r"^\s*/\*\*")
DECL_RE = re.compile(
    r"^\s*(?:@[\w.]+(?:\([^)]*\))?\s+)*"
    r"(?P<mods>(?:(?:public|internal|protected|private|open|abstract|sealed|data|enum|"
    r"annotation|final|static|inner|value|fun)\s+)*)"
    r"(?P<kind>class|interface|object|typealias)\s+(?P<name>\w+)"
)
KT_FUN_RE = re.compile(
    r"^(?P<indent>\s*)(?P<sig>(?:(?:public|internal|protected|private|open|override|"
    r"suspend|inline|operator|infix|abstract|external|tailrec|@\w+(?:\([^)]*\))?)\s+)*"
    r"fun\s+(?:<[^>]+>\s*)?(?:[\w.<>?]+\s*\.\s*)?(?P<name>\w+)\s*\()"
)
JAVA_METHOD_RE = re.compile(
    r"^(?P<indent>\s{0,8})(?P<sig>(?:public|protected)\s+"
    r"[\w<>\[\],.?\s]+?\s+(?P<name>\w+)\s*\()"
)


# --------------------------------------------------------------------------- #
# repo discovery / logging
# --------------------------------------------------------------------------- #

def _repo_root() -> Path:
    env = os.environ.get("ALIUCORD_ROOT", "").strip()
    if env:
        p = Path(env).expanduser().resolve()
        if not p.is_dir():
            raise SystemExit(f"ALIUCORD_ROOT is not a directory: {p}")
        return p
    here = Path(__file__).resolve().parent
    for cand in (here, *here.parents):
        if (cand / "settings.gradle.kts").is_file() and (cand / "patches").is_dir():
            return cand
    raise SystemExit(
        "Could not locate the Aliucord repository root. "
        "Set ALIUCORD_ROOT to the checkout and try again."
    )


ROOT = _repo_root()
_LOG_LEVELS = {"debug": 10, "info": 20, "warn": 30, "error": 40}
_LOG_AT = _LOG_LEVELS.get(os.environ.get("ALIUCORD_MCP_LOG", "warn").lower(), 30)


def log(level: str, message: str) -> None:
    """Log to stderr only — stdout belongs to the protocol."""
    if _LOG_LEVELS.get(level, 30) >= _LOG_AT:
        print(f"[{SERVER_NAME}] {level}: {message}", file=sys.stderr, flush=True)


# --------------------------------------------------------------------------- #
# errors
# --------------------------------------------------------------------------- #

class ToolError(Exception):
    """A problem with the *tool's input or target*, reported as isError content."""


class RpcError(Exception):
    """A protocol-level failure, reported as a JSON-RPC error object."""

    def __init__(self, code: int, message: str, data: Any = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.data = data


# --------------------------------------------------------------------------- #
# filesystem helpers
# --------------------------------------------------------------------------- #

def resolve_path(rel: str) -> Path:
    """Resolve a repo-relative path, refusing to escape the checkout."""
    rel = (rel or "").strip()
    if rel in ("", ".", "./"):
        return ROOT
    if len(rel) > 512:
        raise ToolError("path is too long")
    p = Path(rel)
    full = (p if p.is_absolute() else ROOT / p).resolve()
    if full != ROOT and ROOT not in full.parents:
        raise ToolError(f"refusing to access a path outside the repository: {rel}")
    if full != ROOT:
        for part in full.relative_to(ROOT).parts:
            if part in DENY_DIRS:
                raise ToolError(f"{rel} is inside an ignored directory ({part}/)")
    return full


def rel_to_root(path: Path) -> str:
    try:
        return str(path.relative_to(ROOT))
    except ValueError:
        return str(path)


def read_text_file(path: Path, rel: str) -> str:
    if not path.exists():
        raise ToolError(f"no such path: {rel}")
    if path.is_dir():
        raise ToolError(f"{rel} is a directory; use list_files")
    try:
        size = path.stat().st_size
    except OSError as exc:
        raise ToolError(f"cannot stat {rel}: {exc}") from exc
    if size > MAX_FILE_BYTES:
        raise ToolError(f"{rel} is too large to read whole ({size} bytes); pick a smaller window")
    try:
        data = path.read_bytes()
    except OSError as exc:
        raise ToolError(f"cannot read {rel}: {exc}") from exc
    if b"\x00" in data[:4096]:
        raise ToolError(f"{rel} looks like a binary file")
    return data.decode("utf-8", "replace")


def iter_repo_files(base: Path) -> Iterator[Path]:
    """Walk `base`, skipping ignored directories and anything non-file."""
    for dirpath, dirnames, filenames in os.walk(base):
        dirnames[:] = sorted(d for d in dirnames if d not in DENY_DIRS)
        for name in sorted(filenames):
            yield Path(dirpath) / name


def truncate(text: str, limit: int = MAX_OUTPUT_CHARS) -> str:
    if len(text) <= limit:
        return text
    head = text[: limit - 200]
    return head + f"\n\n… output truncated ({len(text) - len(head)} more characters)"


def clamp(value: Any, low: int, high: int, default: int, label: str) -> int:
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ToolError(f"{label} must be an integer")
    return max(low, min(high, int(value)))


def arg_str(args: dict, key: str, *, required: bool = False, default: str = "") -> str:
    value = args.get(key, None)
    if value is None:
        if required:
            raise ToolError(f"missing required argument: {key}")
        return default
    if not isinstance(value, str):
        raise ToolError(f"{key} must be a string")
    value = value.strip()
    if required and not value:
        raise ToolError(f"{key} must not be empty")
    return value


def arg_bool(args: dict, key: str, default: bool = False) -> bool:
    value = args.get(key, default)
    if not isinstance(value, bool):
        raise ToolError(f"{key} must be a boolean")
    return value


# --------------------------------------------------------------------------- #
# gradle / doc parsing helpers
# --------------------------------------------------------------------------- #

def module_version(module: str) -> str | None:
    for candidate in (ROOT / module / "build.gradle.kts", ROOT / module / "build.gradle"):
        if candidate.is_file():
            text = candidate.read_text(encoding="utf-8", errors="replace")
            m = re.search(r"^\s*version\s*=\s*[\"']([^\"']+)[\"']", text, re.MULTILINE)
            if m:
                return m.group(1)
            m = re.search(r"^\s*versionName\s*=\s*[\"']([^\"']+)[\"']", text, re.MULTILINE)
            if m:
                return m.group(1)
    return None


def settings_modules() -> list[str]:
    settings = ROOT / "settings.gradle.kts"
    if not settings.is_file():
        return []
    text = settings.read_text(encoding="utf-8", errors="replace")
    return re.findall(r'include\(\s*":([\w\-.]+)"\s*\)', text)


def enclosing_symbol(lines: list[str], index: int) -> str | None:
    """Best-effort: walk up to name the function a line belongs to."""
    for i in range(index, max(-1, index - 60), -1):
        line = lines[i]
        m = re.search(r"\bfun\s+(?:<[^>]+>\s*)?(\w+)\s*\(", line)
        if m:
            return m.group(1)
        m = re.search(
            r"^\s*(?:public|private|protected|internal|override|open|static|final|"
            r"synchronized|\s)*[\w<>\[\],.?]+\s+(\w+)\s*\([^;]*\)\s*\{?\s*$",
            line,
        )
        if m and m.group(1) not in {"if", "for", "while", "switch", "catch", "return"}:
            return m.group(1)
    return None


# --------------------------------------------------------------------------- #
# tool: repo_overview
# --------------------------------------------------------------------------- #

def tool_repo_overview(args: dict) -> str:
    out: list[str] = []
    out.append("# Aliucord repository overview")
    out.append(f"root: {ROOT}")
    out.append("")
    out.append("## Gradle modules")
    for module in settings_modules():
        version = module_version(module)
        suffix = f" — version {version}" if version else ""
        out.append(f"- {module}{suffix}")
    if not settings_modules():
        out.append("- (no include() entries found in settings.gradle.kts)")
    out.append("")
    out.append("## Top level")
    for entry in sorted(ROOT.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower())):
        if entry.name in DENY_DIRS or entry.name.startswith(".git"):
            continue
        if entry.is_dir():
            count = sum(1 for _ in iter_repo_files(entry))
            out.append(f"- {entry.name}/  ({count} files)")
        else:
            out.append(f"- {entry.name}")
    out.append("")
    out.append("## Documents worth reading")
    for doc, why in (
        ("AGENTS.md", "project policy for contributions"),
        ("README.md", "what Aliucord is, build prerequisites"),
        ("patches/README.md", "smali patch format and Gradle tasks"),
        ("Aliucord/src/main/java/com/discord/README.md", "Discord-side notes"),
    ):
        if (ROOT / doc).is_file():
            out.append(f"- {doc} — {why}")
    out.append("")
    patch_count = len(_patch_entries())
    out.append("## Shape of the code")
    out.append(f"- {patch_count} smali patches under {PATCH_ROOT}/ (one class per patch)")
    out.append(f"- runtime patching helpers in {API_ROOT}/patcher")
    out.append(f"- plugin API in  {API_ROOT}/api")
    out.append(f"- built-in features in {COREPLUGIN_ROOT}/")
    out.append("")
    out.append("## Next tools to call")
    out.append("- list_patches / read_patch — smali-level changes")
    out.append("- find_hooks — where runtime hooks are installed")
    out.append("- api_reference — signatures for Plugin, PatcherAPI, SettingsAPI, …")
    out.append("- search_code, read_file, list_files — anything else")
    agents = ROOT / "AGENTS.md"
    if agents.is_file():
        out.append("")
        out.append("## Policy note")
        out.append("AGENTS.md states that AI-generated code is not accepted upstream. "
                   "Use this server to read and understand the codebase; do not treat "
                   "generated code as upstream-ready.")
    return truncate("\n".join(out))


# --------------------------------------------------------------------------- #
# tool: list_files
# --------------------------------------------------------------------------- #

def tool_list_files(args: dict) -> str:
    base = resolve_path(arg_str(args, "path"))
    depth = clamp(args.get("depth"), 1, 4, 2, "depth")
    max_entries = clamp(args.get("max_entries"), 1, 2000, 300, "max_entries")
    if not base.exists():
        raise ToolError(f"no such path: {rel_to_root(base)}")
    if base.is_file():
        raise ToolError(f"{rel_to_root(base)} is a file; use read_file")

    lines: list[str] = [f"{rel_to_root(base) or '.'}/"]
    shown = 0
    truncated = False

    def walk(directory: Path, level: int) -> None:
        nonlocal shown, truncated
        if level > depth or truncated:
            return
        entries = sorted(directory.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower()))
        for entry in entries:
            if entry.name in DENY_DIRS:
                continue
            if shown >= max_entries:
                truncated = True
                return
            indent = "  " * level
            if entry.is_dir():
                lines.append(f"{indent}{entry.name}/")
                shown += 1
                walk(entry, level + 1)
            else:
                try:
                    size = entry.stat().st_size
                    lines.append(f"{indent}{entry.name}  ({size:,} B)")
                except OSError:
                    lines.append(f"{indent}{entry.name}")
                shown += 1

    walk(base, 1)
    if truncated:
        lines.append(f"… stopped at {max_entries} entries (raise max_entries for more)")
    return truncate("\n".join(lines))


# --------------------------------------------------------------------------- #
# tool: read_file
# --------------------------------------------------------------------------- #

def tool_read_file(args: dict) -> str:
    rel = arg_str(args, "path", required=True)
    path = resolve_path(rel)
    text = read_text_file(path, rel)
    lines = text.splitlines()
    total = len(lines)
    if total == 0:
        return f"# {rel}\n(empty file)"
    start = clamp(args.get("start_line"), 1, max(1, total), 1, "start_line")
    end = clamp(args.get("end_line"), start, total, min(total, start + MAX_READ_LINES - 1), "end_line")
    if end - start + 1 > MAX_READ_LINES:
        end = start + MAX_READ_LINES - 1
    width = len(str(end))
    body: list[str] = []
    used = 0
    for number in range(start, end + 1):
        entry = f"{number:>{width}}  {lines[number - 1]}"
        if body and used + len(entry) + 1 > MAX_OUTPUT_CHARS - 400:
            break
        body.append(entry)
        used += len(entry) + 1
    last = start + len(body) - 1
    header = f"# {rel} (lines {start}-{last} of {total})"
    tail = ""
    if last < total:
        tail = f"\n… {total - last} more lines; call read_file with start_line={last + 1}"
    return "\n".join([header, *body]) + tail


# --------------------------------------------------------------------------- #
# tool: search_code
# --------------------------------------------------------------------------- #

def tool_search_code(args: dict) -> str:
    query = arg_str(args, "query", required=True)
    base = resolve_path(arg_str(args, "path"))
    use_regex = arg_bool(args, "regex", False)
    case_sensitive = arg_bool(args, "case_sensitive", False)
    max_results = clamp(args.get("max_results"), 1, 200, 40, "max_results")

    flags = 0 if case_sensitive else re.IGNORECASE
    try:
        pattern = re.compile(query if use_regex else re.escape(query), flags)
    except re.error as exc:
        raise ToolError(f"invalid regular expression: {exc}") from exc

    if not base.exists():
        raise ToolError(f"no such path: {rel_to_root(base)}")
    files = [base] if base.is_file() else list(iter_repo_files(base))

    hits: list[str] = []
    scanned = 0
    for path in files:
        try:
            if path.stat().st_size > MAX_FILE_BYTES:
                continue
            data = path.read_bytes()
        except OSError:
            continue
        if b"\x00" in data[:4096]:
            continue
        scanned += 1
        rel = path.is_relative_to(ROOT) and str(path.relative_to(ROOT)) or str(path)
        for number, line in enumerate(data.decode("utf-8", "replace").splitlines(), 1):
            if pattern.search(line):
                hits.append(f"{rel}:{number}: {line.strip()[:240]}")
                if len(hits) >= max_results:
                    break
        if len(hits) >= max_results:
            break

    scope = rel_to_root(base) or "."
    if not hits:
        return f"No matches for {query!r} under {scope} ({scanned} text files scanned)."
    header = f"{len(hits)} match(es) for {query!r} under {scope} ({scanned} text files scanned)"
    if len(hits) >= max_results:
        header += f" — capped at max_results={max_results}"
    return truncate(header + "\n" + "\n".join(hits))


# --------------------------------------------------------------------------- #
# tool: list_patches
# --------------------------------------------------------------------------- #

def _patch_stats(path: Path) -> tuple[int, int, int]:
    hunks = added = removed = 0
    text = path.read_text(encoding="utf-8", errors="replace")
    for line in text.splitlines():
        if line.startswith("@@"):
            hunks += 1
        elif line.startswith("+") and not line.startswith("+++"):
            added += 1
        elif line.startswith("-") and not line.startswith("---"):
            removed += 1
    return hunks, added, removed


def _patch_entries() -> list[tuple[str, Path, int, int, int]]:
    root = ROOT / PATCH_ROOT
    if not root.is_dir():
        return []
    entries = []
    for path in sorted(root.rglob("*.patch")):
        target = str(path.relative_to(root).with_suffix("")).replace(os.sep, ".")
        hunks, added, removed = _patch_stats(path)
        entries.append((target, path, hunks, added, removed))
    return entries


def tool_list_patches(args: dict) -> str:
    needle = arg_str(args, "filter").lower()
    entries = _patch_entries()
    if needle:
        entries = [e for e in entries if needle in e[0].lower()]
    if not entries:
        scope = f" matching {needle!r}" if needle else ""
        return f"No patches found in {PATCH_ROOT}/{scope}."
    width = min(max(len(e[0]) for e in entries), 80)
    out = [f"{len(entries)} patch(es) in {PATCH_ROOT}/ — one class each", ""]
    out.append(f"{'target class'.ljust(width)}  hunks  added  removed")
    for target, path, hunks, added, removed in entries:
        out.append(f"{target.ljust(width)}  {hunks:>5}  {added:>5}  {removed:>7}")
    out.append("")
    out.append("Read one with read_patch(target). Patches are unified diffs against "
               "smali assembled by google/smali 3.0.7 — apktool output will not apply.")
    return truncate("\n".join(out))


# --------------------------------------------------------------------------- #
# tool: read_patch
# --------------------------------------------------------------------------- #

def tool_read_patch(args: dict) -> str:
    target = arg_str(args, "target", required=True)
    max_lines = clamp(args.get("max_lines"), 1, 2000, 300, "max_lines")
    root = ROOT / PATCH_ROOT

    candidates: list[Path] = []
    direct = resolve_path(target) if target.endswith(".patch") else None
    if direct is not None and direct.is_file():
        candidates = [direct]
    else:
        dotted = (root / target.replace(".", os.sep)).with_suffix(".patch")
        if dotted.is_file():
            candidates = [dotted]
        elif root.is_dir():
            wanted = target.lower()
            for path in sorted(root.rglob("*.patch")):
                stem = str(path.relative_to(root).with_suffix("")).replace(os.sep, ".")
                if wanted in stem.lower():
                    candidates.append(path)

    if not candidates:
        raise ToolError(
            f"no patch matches {target!r}; call list_patches to see the available targets"
        )
    if len(candidates) > 1:
        listing = "\n".join(f"- {rel_to_root(p)}" for p in candidates[:40])
        return (f"{len(candidates)} patches match {target!r}; pass a more specific target:\n"
                f"{listing}")

    path = candidates[0]
    rel = rel_to_root(path)
    text = path.read_text(encoding="utf-8", errors="replace")
    lines = text.splitlines()
    total = len(lines)
    shown = lines[:max_lines]
    body = "\n".join(f"{i:>4}  {line}" for i, line in enumerate(shown, 1))
    header = f"# {rel} ({total} lines)"
    tail = f"\n… {total - len(shown)} more lines; raise max_lines" if total > len(shown) else ""
    return truncate(f"{header}\n{body}{tail}")


# --------------------------------------------------------------------------- #
# tool: find_hooks
# --------------------------------------------------------------------------- #

def tool_find_hooks(args: dict) -> str:
    symbol = arg_str(args, "symbol", required=True)
    base = resolve_path(arg_str(args, "path", default=SOURCE_ROOT))
    max_results = clamp(args.get("max_results"), 1, 200, 50, "max_results")
    if not base.exists():
        raise ToolError(f"no such path: {rel_to_root(base)}")
    files = [base] if base.is_file() else list(iter_repo_files(base))
    needle = symbol.lower()

    hits: list[str] = []
    for path in files:
        if path.suffix not in {".kt", ".java"}:
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        lines = text.splitlines()
        rel = rel_to_root(path)
        for index, line in enumerate(lines):
            if needle not in line.lower() or not HOOK_CALL_RE.search(line):
                continue
            owner = enclosing_symbol(lines, index)
            where = f"{rel}:{index + 1}"
            if owner:
                where += f"  in {owner}()"
            hits.append(f"{where}\n    {line.strip()[:220]}")
            if len(hits) >= max_results:
                break
        if len(hits) >= max_results:
            break

    if not hits:
        return (f"No hook call sites mention {symbol!r} under {rel_to_root(base) or '.'}.\n"
                "Searched for .patch( / .before( / .after( / .instead( / .preHook( / .hook( / addPatch(.\n"
                "Try search_code for the method or class name instead.")
    header = (f"{len(hits)} hook site(s) mentioning {symbol!r} under "
              f"{rel_to_root(base) or '.'}")
    if len(hits) >= max_results:
        header += f" — capped at max_results={max_results}"
    return truncate(header + "\n\n" + "\n\n".join(hits))


# --------------------------------------------------------------------------- #
# tool: api_reference
# --------------------------------------------------------------------------- #

def _signature(lines: list[str], index: int) -> str:
    """Fold a possibly multi-line `fun`/method declaration into one line."""
    parts: list[str] = []
    depth = 0
    for offset in range(8):
        if index + offset >= len(lines):
            break
        piece = lines[index + offset].strip()
        parts.append(piece)
        depth += piece.count("(") - piece.count(")")
        if "(" in " ".join(parts) and depth <= 0:
            break
    signature = re.sub(r"\s+", " ", " ".join(parts)).strip()
    signature = re.sub(r"\(\s+", "(", signature)
    signature = re.sub(r"\s+\)", ")", signature)
    signature = re.sub(r",\s+", ", ", signature)
    return signature.rstrip("{ ")[:200]


def _kdoc_summary(lines: list[str], index: int) -> str | None:
    """Look backwards for a KDoc block ending just above `index`."""
    i = index - 1
    while i >= 0 and not lines[i].strip():
        i -= 1
    if i < 0 or not lines[i].strip().endswith("*/"):
        return None
    block: list[str] = []
    while i >= 0:
        stripped = lines[i].strip()
        block.append(stripped)
        if KDOC_START_RE.match(lines[i]):
            break
        i -= 1
    for stripped in reversed(block):
        cleaned = stripped.lstrip("/*").lstrip("*").strip()
        if cleaned and not cleaned.startswith("@"):
            return cleaned[:160]
    return None


def tool_api_reference(args: dict) -> str:
    symbol = arg_str(args, "symbol").lower()
    base = resolve_path(arg_str(args, "path", default=API_ROOT))
    max_lines = clamp(args.get("max_lines"), 10, 2000, 400, "max_lines")
    if not base.exists():
        raise ToolError(f"no such path: {rel_to_root(base)}")
    files = [base] if base.is_file() else list(iter_repo_files(base))

    out: list[str] = []
    for path in files:
        if path.suffix not in {".kt", ".java"}:
            continue
        rel = rel_to_root(path)
        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        found: list[str] = []
        seen_sigs: set[str] = set()
        for index, line in enumerate(lines):
            if any(tok in line for tok in ("private ", "internal fun", "protected ")):
                continue
            decl = DECL_RE.match(line)
            if decl and decl.group("kind") in {"class", "interface", "object"}:
                summary = _kdoc_summary(lines, index)
                entry = f"  {decl.group('kind')} {decl.group('name')}"
                if summary:
                    entry += f" — {summary}"
                found.append(entry)
                continue
            fun = KT_FUN_RE.match(line) or JAVA_METHOD_RE.match(line)
            if fun:
                signature = _signature(lines, index)
                if signature in seen_sigs:
                    continue
                seen_sigs.add(signature)
                entry = f"    {signature}"
                summary = _kdoc_summary(lines, index)
                if summary:
                    entry += f"  // {summary}"
                found.append(entry)
        if not found:
            continue
        if symbol and symbol not in rel.lower() and not any(symbol in f.lower() for f in found):
            continue
        out.append(rel)
        out.extend(found)
        out.append("")
        if len(out) >= max_lines:
            out.append(f"… truncated at {max_lines} lines; narrow with symbol/path")
            break

    if not out:
        return (f"No public API declarations found for {symbol!r} under "
                f"{rel_to_root(base) or '.'}. Try a shorter symbol or a different path.")
    return truncate("\n".join(out))


# --------------------------------------------------------------------------- #
# tool: list_core_plugins
# --------------------------------------------------------------------------- #

CORE_DECL_RE = re.compile(
    r"class\s+(?P<cls>\w+)\s*:\s*CorePlugin\s*\(\s*Manifest\s*\(\s*(?:\"(?P<name>[^\"]*)\")?"
)


def tool_list_core_plugins(args: dict) -> str:
    include_hidden = arg_bool(args, "include_hidden", True)
    base = ROOT / COREPLUGIN_ROOT
    if not base.is_dir():
        raise ToolError(f"{COREPLUGIN_ROOT} does not exist in this checkout")

    rows: list[tuple[str, str, str, int, int]] = []
    for path in sorted(base.glob("*.kt")) + sorted(base.glob("*.java")):
        text = path.read_text(encoding="utf-8", errors="replace")
        match = CORE_DECL_RE.search(text)
        if not match:
            continue
        name = match.group("name") or match.group("cls")
        hidden = bool(re.search(r"override\s+val\s+isHidden\s*(?::\s*Boolean\s*)?=\s*true", text))
        required = bool(re.search(r"override\s+val\s+isRequired\s*(?::\s*Boolean\s*)?=\s*true", text))
        if hidden and not include_hidden:
            continue
        hooks = len(HOOK_CALL_RE.findall(text))
        settings = 1 if re.search(r"PluginSettings|settings\s*=\s*", text) else 0
        flags = ",".join(f for f, on in (("hidden", hidden), ("required", required)) if on) or "-"
        rows.append((name, path.name, flags, hooks, settings))

    if not rows:
        return f"No CorePlugin subclasses found in {COREPLUGIN_ROOT}/"
    width = max(len(r[0]) for r in rows)
    flag_width = max(5, max(len(r[2]) for r in rows))
    out = [f"{len(rows)} core plugins in {COREPLUGIN_ROOT}/", ""]
    out.append(f"{'name'.ljust(width)}  {'file'.ljust(28)}  {'flags'.ljust(flag_width)}  "
               f"hookCalls  hasSettings")
    for name, filename, flags, hooks, settings in rows:
        out.append(f"{name.ljust(width)}  {filename.ljust(28)}  {flags.ljust(flag_width)}  "
                   f"{hooks:>9}  {'yes' if settings else 'no':>11}")
    out.append("")
    out.append("hookCalls counts .patch(/.before(/.after(/.instead(/.preHook(/.hook(/addPatch( occurrences.")
    return truncate("\n".join(out))


# --------------------------------------------------------------------------- #
# tool schemas
# --------------------------------------------------------------------------- #

def _schema(props: dict[str, dict], required: list[str] | None = None) -> dict:
    schema: dict[str, Any] = {"type": "object", "properties": props}
    if required:
        schema["required"] = required
    schema["additionalProperties"] = False
    return schema


TOOLS: list[dict] = [
    {
        "name": "repo_overview",
        "title": "Repository overview",
        "description": (
            "Map of the checkout: Gradle modules and their versions, top-level layout, "
            "where patches/API/core plugins live, and the documents to read first. "
            "Call this before exploring anything else."
        ),
        "inputSchema": _schema({}),
        "annotations": {"readOnlyHint": True, "idempotentHint": True},
    },
    {
        "name": "list_files",
        "title": "List files",
        "description": "Browse a directory tree inside the repository (ignores build/.git).",
        "inputSchema": _schema(
            {
                "path": {"type": "string", "description": "Repo-relative directory (default: root)."},
                "depth": {"type": "integer", "minimum": 1, "maximum": 4, "default": 2},
                "max_entries": {"type": "integer", "minimum": 1, "maximum": 2000, "default": 300},
            }
        ),
        "annotations": {"readOnlyHint": True, "idempotentHint": True},
    },
    {
        "name": "read_file",
        "title": "Read file",
        "description": "Read a text file with line numbers. Windows larger files with start_line/end_line.",
        "inputSchema": _schema(
            {
                "path": {"type": "string", "description": "Repo-relative file path."},
                "start_line": {"type": "integer", "minimum": 1},
                "end_line": {"type": "integer", "minimum": 1},
            },
            required=["path"],
        ),
        "annotations": {"readOnlyHint": True, "idempotentHint": True},
    },
    {
        "name": "search_code",
        "title": "Search code",
        "description": (
            "Case-insensitive substring or regex search across the checkout. Returns "
            "'path:line: text' results — the fastest way to find a class, setting, or string."
        ),
        "inputSchema": _schema(
            {
                "query": {"type": "string", "description": "Text or regular expression to find."},
                "path": {"type": "string", "description": "Restrict to this directory or file."},
                "regex": {"type": "boolean", "default": False},
                "case_sensitive": {"type": "boolean", "default": False},
                "max_results": {"type": "integer", "minimum": 1, "maximum": 200, "default": 40},
            },
            required=["query"],
        ),
        "annotations": {"readOnlyHint": True, "idempotentHint": True},
    },
    {
        "name": "list_patches",
        "title": "List smali patches",
        "description": (
            "Every patch under patches/src as target class plus hunk/added/removed counts. "
            "One patch per class, keyed by the fully-qualified class name."
        ),
        "inputSchema": _schema(
            {"filter": {"type": "string", "description": "Substring filter on the target class."}}
        ),
        "annotations": {"readOnlyHint": True, "idempotentHint": True},
    },
    {
        "name": "read_patch",
        "title": "Read smali patch",
        "description": (
            "Read one patch. Accepts a dotted class name (com.discord.api.message.Message), "
            "a path, or a fragment to search for."
        ),
        "inputSchema": _schema(
            {
                "target": {"type": "string", "description": "Class name, path, or fragment."},
                "max_lines": {"type": "integer", "minimum": 1, "maximum": 2000, "default": 300},
            },
            required=["target"],
        ),
        "annotations": {"readOnlyHint": True, "idempotentHint": True},
    },
    {
        "name": "find_hooks",
        "title": "Find runtime hook sites",
        "description": (
            "Locate where Aliucord hooks Discord at runtime: lines calling .patch(, .before(, "
            ".after(, .instead(, .preHook(, .hook( or addPatch( that mention a symbol, with "
            "the enclosing function."
        ),
        "inputSchema": _schema(
            {
                "symbol": {"type": "string", "description": "Class or method name to look for."},
                "path": {"type": "string", "description": f"Search root (default: {SOURCE_ROOT})."},
                "max_results": {"type": "integer", "minimum": 1, "maximum": 200, "default": 50},
            },
            required=["symbol"],
        ),
        "annotations": {"readOnlyHint": True, "idempotentHint": True},
    },
    {
        "name": "api_reference",
        "title": "Aliucord API reference",
        "description": (
            "Public declarations (classes, interfaces, objects, functions) with their KDoc "
            "summaries, extracted from com/aliucord. Use it to learn Plugin, PatcherAPI, "
            "SettingsAPI, Utils and friends without dumping whole files."
        ),
        "inputSchema": _schema(
            {
                "symbol": {"type": "string", "description": "Filter by symbol or file substring."},
                "path": {"type": "string", "description": f"Search root (default: {API_ROOT})."},
                "max_lines": {"type": "integer", "minimum": 10, "maximum": 2000, "default": 400},
            }
        ),
        "annotations": {"readOnlyHint": True, "idempotentHint": True},
    },
    {
        "name": "list_core_plugins",
        "title": "List core plugins",
        "description": (
            "The built-in plugins Aliucord ships: name, file, hidden/required flags, "
            "number of hook call sites, and whether they expose settings."
        ),
        "inputSchema": _schema({"include_hidden": {"type": "boolean", "default": True}}),
        "annotations": {"readOnlyHint": True, "idempotentHint": True},
    },
]

TOOL_IMPLS: dict[str, Callable[[dict], str]] = {
    "repo_overview": tool_repo_overview,
    "list_files": tool_list_files,
    "read_file": tool_read_file,
    "search_code": tool_search_code,
    "list_patches": tool_list_patches,
    "read_patch": tool_read_patch,
    "find_hooks": tool_find_hooks,
    "api_reference": tool_api_reference,
    "list_core_plugins": tool_list_core_plugins,
}

TOOL_NAMES = frozenset(TOOL_IMPLS)

INSTRUCTIONS = (
    "Tools for reading the Aliucord Android mod in this checkout. Start with "
    "repo_overview, then use list_patches/read_patch for smali-level changes, "
    "find_hooks to see where Discord is hooked at runtime, and api_reference for "
    "the plugin-facing API. Prefer search_code over guessing file paths. Note: "
    "AGENTS.md says upstream does not accept AI-generated code, so treat these "
    "tools as a way to understand the codebase rather than to produce patches to "
    "submit."
)


# --------------------------------------------------------------------------- #
# resources
# --------------------------------------------------------------------------- #

RESOURCE_FILES: list[tuple[str, str, str, str]] = [
    ("aliucord://docs/agents", "AGENTS.md", "Project policy for contributions.", "text/markdown"),
    ("aliucord://docs/readme", "README.md", "What Aliucord is, build prerequisites.", "text/markdown"),
    ("aliucord://docs/patches", "patches/README.md", "Smali patch format and Gradle tasks.", "text/markdown"),
    ("aliucord://docs/discord", "Aliucord/src/main/java/com/discord/README.md",
     "Notes about the Discord client side.", "text/markdown"),
]

RESOURCE_TEMPLATES = [
    {
        "uriTemplate": "aliucord://file/{path}",
        "name": "Repository file",
        "description": "Any text file in the checkout, e.g. aliucord://file/README.md",
        "mimeType": "text/plain",
    },
]

FILE_URI_PREFIX = "aliucord://file/"


def list_resources() -> dict:
    resources = []
    for uri, rel, description, mime in RESOURCE_FILES:
        if (ROOT / rel).is_file():
            resources.append({"uri": uri, "name": rel, "description": description, "mimeType": mime})
    resources.append({
        "uri": "aliucord://repo/overview",
        "name": "Repository overview",
        "description": "Generated module/layout summary (same as the repo_overview tool).",
        "mimeType": "text/markdown",
    })
    resources.append({
        "uri": "aliucord://repo/patch-index",
        "name": "Smali patch index",
        "description": "Generated list of every patch and its target class.",
        "mimeType": "text/plain",
    })
    return {"resources": resources}


def read_resource(uri: str) -> dict:
    for known_uri, rel, _description, mime in RESOURCE_FILES:
        if uri == known_uri:
            path = ROOT / rel
            if not path.is_file():
                raise RpcError(-32002, f"Resource not found: {uri}")
            return {"contents": [{"uri": uri, "mimeType": mime,
                                  "text": read_text_file(path, rel)}]}
    if uri == "aliucord://repo/overview":
        return {"contents": [{"uri": uri, "mimeType": "text/markdown",
                              "text": tool_repo_overview({})}]}
    if uri == "aliucord://repo/patch-index":
        return {"contents": [{"uri": uri, "mimeType": "text/plain",
                              "text": tool_list_patches({})}]}
    if uri.startswith(FILE_URI_PREFIX):
        rel = unquote(uri[len(FILE_URI_PREFIX):])
        path = resolve_path(rel)
        return {"contents": [{"uri": uri, "mimeType": "text/plain",
                              "text": read_text_file(path, rel)}]}
    raise RpcError(-32002, f"Resource not found: {uri}")


# --------------------------------------------------------------------------- #
# prompts
# --------------------------------------------------------------------------- #

PROMPTS = [
    {
        "name": "onboard",
        "title": "Onboard to this checkout",
        "description": "Orientation pass: layout, patches, hook sites, API surface.",
        "arguments": [],
    },
    {
        "name": "explain_core_plugin",
        "title": "Explain a core plugin",
        "description": "Walk through one built-in plugin: its hooks, settings, and purpose.",
        "arguments": [{"name": "name", "description": "Core plugin name, e.g. CoreFixes", "required": True}],
    },
    {
        "name": "trace_behavior",
        "title": "Trace a behavior to its hook",
        "description": "Find which class/plugin implements a piece of Discord behavior.",
        "arguments": [{"name": "behavior", "description": "A phrase, class, or method to trace", "required": True}],
    },
    {
        "name": "prepare_smali_patch",
        "title": "Prepare a smali patch",
        "description": "Gather the rules and existing patch context for a class before editing smali.",
        "arguments": [{"name": "class_name", "description": "Fully-qualified target class", "required": True}],
    },
]


def _prompt_text(text: str) -> dict:
    return {"messages": [{"role": "user", "content": {"type": "text", "text": text}}]}


def get_prompt(name: str, arguments: dict) -> dict:
    arguments = arguments or {}

    if name == "onboard":
        text = (
            "You are getting oriented in the Aliucord checkout at "
            f"{ROOT}.\n\n{tool_repo_overview({})}\n\n"
            "Next, look at the core plugins and the hook sites:\n\n"
            f"{tool_list_core_plugins({})}\n\n"
            "Then summarise: how Aliucord hooks Discord at runtime, where features live, "
            "and what the patch pipeline does. Call find_hooks, api_reference, or read_patch "
            "for detail as needed."
        )
        return _prompt_text(text)

    if name == "explain_core_plugin":
        plugin = (arguments.get("name") or "").strip()
        if not plugin:
            raise RpcError(-32602, "explain_core_plugin requires the 'name' argument")
        hits = tool_search_code({"query": f"class {plugin}", "path": COREPLUGIN_ROOT, "max_results": 5})
        hooks = tool_find_hooks({"symbol": plugin, "path": COREPLUGIN_ROOT, "max_results": 30})
        text = (
            f"Explain the core plugin {plugin!r} in this Aliucord checkout.\n\n"
            f"Declaration lookup:\n{hits}\n\n"
            f"Hook call sites mentioning it:\n{hooks}\n\n"
            "Read the file with read_file, then explain: what Discord behavior it changes, "
            "which methods it hooks and when, what settings it exposes, and any "
            "hidden/required characteristics. Quote real line numbers."
        )
        return _prompt_text(text)

    if name == "trace_behavior":
        behavior = (arguments.get("behavior") or "").strip()
        if not behavior:
            raise RpcError(-32602, "trace_behavior requires the 'behavior' argument")
        hits = tool_search_code({"query": behavior, "max_results": 25})
        hooks = tool_find_hooks({"symbol": behavior, "max_results": 20})
        text = (
            f"Trace this behavior through the Aliucord checkout: {behavior!r}.\n\n"
            f"Code matches:\n{hits}\n\n"
            f"Hook sites:\n{hooks}\n\n"
            "Identify the entry point, the hook that implements the behavior, and the "
            "surrounding flow. If nothing matches, say so and propose narrower search terms."
        )
        return _prompt_text(text)

    if name == "prepare_smali_patch":
        target = (arguments.get("class_name") or "").strip()
        if not target:
            raise RpcError(-32602, "prepare_smali_patch requires the 'class_name' argument")
        rules = ""
        rules_path = ROOT / "patches/README.md"
        if rules_path.is_file():
            rules = rules_path.read_text(encoding="utf-8", errors="replace")[:4000]
        existing = tool_list_patches({"filter": target})
        patch = None
        try:
            patch = tool_read_patch({"target": target, "max_lines": 120})
        except ToolError:
            patch = f"(no existing patch for {target})"
        text = (
            f"Prepare to modify the smali patch for {target}.\n\n"
            f"Rules from patches/README.md:\n{rules}\n\n"
            f"Existing patches matching this target:\n{existing}\n\n"
            f"Current patch content (first ~120 lines):\n{patch}\n\n"
            "Reminder from AGENTS.md: upstream does not accept AI-generated code. Work "
            "through the smali by hand via :patches:disassembleWithPatches and "
            ":patches:writePatches; use this context only to understand the change."
        )
        return _prompt_text(text)

    raise RpcError(-32602, f"Unknown prompt: {name}")


# --------------------------------------------------------------------------- #
# JSON-RPC plumbing
# --------------------------------------------------------------------------- #

_MISSING = object()


def _error(mid: Any, code: int, message: str, data: Any = None) -> dict:
    err: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        err["data"] = data
    return {"jsonrpc": "2.0", "id": mid, "error": err}


def _result(mid: Any, result: Any) -> dict:
    return {"jsonrpc": "2.0", "id": mid, "result": result}


def _negotiate_version(requested: Any) -> str:
    if isinstance(requested, str) and requested in PROTOCOL_VERSIONS:
        return requested
    return DEFAULT_PROTOCOL


def _tool_call(params: dict) -> dict:
    name = params.get("name")
    if not isinstance(name, str) or not name:
        raise RpcError(-32602, "tools/call requires a tool 'name'")
    impl = TOOL_IMPLS.get(name)
    if impl is None:
        raise RpcError(-32602, f"Unknown tool: {name}")
    arguments = params.get("arguments") or {}
    if not isinstance(arguments, dict):
        raise RpcError(-32602, "tool 'arguments' must be an object")
    try:
        text = impl(arguments)
    except ToolError as exc:
        log("debug", f"tool {name} rejected input: {exc}")
        return {"content": [{"type": "text", "text": f"{name}: {exc}"}], "isError": True}
    except RpcError:
        raise
    except Exception as exc:  # noqa: BLE001 — never kill the session over a tool bug
        log("error", f"tool {name} failed: {exc!r}")
        return {
            "content": [{"type": "text", "text": f"{name} failed unexpectedly: {exc}"}],
            "isError": True,
        }
    return {"content": [{"type": "text", "text": text}], "isError": False}


class Server:
    def __init__(self, stdout=None) -> None:
        self.stdout = stdout or sys.stdout
        self.initialized = False

    # -- transport ---------------------------------------------------------- #

    def send(self, message: dict) -> None:
        self.stdout.write(json.dumps(message, ensure_ascii=False) + "\n")
        self.stdout.flush()

    def serve(self, stdin=None) -> None:
        stdin = stdin or sys.stdin
        log("info", f"serving {ROOT} (protocol {DEFAULT_PROTOCOL})")
        for raw in stdin:
            line = raw.strip()
            if not line:
                continue
            try:
                payload = json.loads(line)
            except json.JSONDecodeError as exc:
                self.send(_error(None, -32700, f"Parse error: {exc.msg}"))
                continue
            for response in self._dispatch(payload):
                self.send(response)

    # -- dispatch ----------------------------------------------------------- #

    def _dispatch(self, payload: Any) -> list[dict]:
        if isinstance(payload, list):
            if not payload:
                return [_error(None, -32600, "Invalid Request: empty batch")]
            out = [r for r in (self._handle_one(item) for item in payload) if r is not None]
            return out
        single = self._handle_one(payload)
        return [single] if single is not None else []

    def _handle_one(self, message: Any) -> dict | None:
        if not isinstance(message, dict):
            return _error(None, -32600, "Invalid Request: expected an object")
        if message.get("jsonrpc") != "2.0":
            return _error(message.get("id"), -32600, "Invalid Request: jsonrpc must be '2.0'")
        if "method" not in message:
            # A response to something we never sent — ignore it.
            return None

        method = message.get("method")
        params = message.get("params") or {}
        mid = message.get("id", _MISSING)
        is_notification = mid is _MISSING

        if not isinstance(method, str):
            return None if is_notification else _error(mid, -32600, "Invalid Request: bad method")
        if not isinstance(params, dict):
            if params == []:
                params = {}
            else:
                return None if is_notification else _error(mid, -32602, "params must be an object")

        try:
            result = self._call(method, params)
        except RpcError as exc:
            if is_notification:
                log("debug", f"notification {method} failed: {exc.message}")
                return None
            return _error(mid, exc.code, exc.message, exc.data)
        except Exception as exc:  # noqa: BLE001
            log("error", f"method {method} crashed: {exc!r}")
            if is_notification:
                return None
            return _error(mid, -32603, f"Internal error: {exc}")

        if is_notification:
            return None
        if mid is _MISSING:
            return None
        return _result(mid, result)

    def _call(self, method: str, params: dict) -> Any:
        if method == "initialize":
            self.initialized = True
            requested = params.get("protocolVersion")
            version = _negotiate_version(requested)
            log("info", f"initialize: client={params.get('clientInfo')} version={version}")
            return {
                "protocolVersion": version,
                "capabilities": {
                    "tools": {"listChanged": False},
                    "resources": {"subscribe": False, "listChanged": False},
                    "prompts": {"listChanged": False},
                    "logging": {},
                },
                "serverInfo": {
                    "name": SERVER_NAME,
                    "title": SERVER_TITLE,
                    "version": SERVER_VERSION,
                },
                "instructions": INSTRUCTIONS,
            }

        if method == "ping":
            return {}

        if method == "tools/list":
            return {"tools": TOOLS}

        if method == "tools/call":
            return _tool_call(params)

        if method == "resources/list":
            return list_resources()

        if method == "resources/templates/list":
            return {"resourceTemplates": RESOURCE_TEMPLATES}

        if method == "resources/read":
            uri = params.get("uri")
            if not isinstance(uri, str) or not uri:
                raise RpcError(-32602, "resources/read requires a 'uri'")
            return read_resource(uri)

        if method == "prompts/list":
            return {"prompts": PROMPTS}

        if method == "prompts/get":
            name = params.get("name")
            if not isinstance(name, str) or not name:
                raise RpcError(-32602, "prompts/get requires a 'name'")
            arguments = params.get("arguments") or {}
            if not isinstance(arguments, dict):
                raise RpcError(-32602, "prompt 'arguments' must be an object")
            return get_prompt(name, arguments)

        if method == "logging/setLevel":
            level = params.get("level")
            if not isinstance(level, str):
                raise RpcError(-32602, "logging/setLevel requires a 'level'")
            return {}

        if method in {"completion/complete"}:
            return {"completion": {"values": [], "hasMore": False}}

        if method.startswith("notifications/"):
            return {}

        raise RpcError(-32601, f"Method not found: {method}")


# --------------------------------------------------------------------------- #
# entry point
# --------------------------------------------------------------------------- #

def _check() -> int:
    print(f"root:        {ROOT}")
    print(f"server:      {SERVER_NAME} {SERVER_VERSION}")
    print(f"protocols:   {', '.join(PROTOCOL_VERSIONS)}")
    print(f"tools:       {len(TOOLS)}")
    for tool in TOOLS:
        print(f"  - {tool['name']}")
    print(f"resources:   {len(list_resources()['resources'])}")
    print(f"prompts:     {len(PROMPTS)}")
    missing = [name for name in TOOL_NAMES if name not in TOOL_IMPLS]
    if missing:
        print(f"ERROR: schemas without implementations: {missing}", file=sys.stderr)
        return 1
    return 0


def main(argv: list[str]) -> int:
    if "--check" in argv:
        return _check()
    if any(arg in {"-h", "--help"} for arg in argv):
        print(__doc__)
        return 0
    server = Server()
    try:
        server.serve()
    except KeyboardInterrupt:
        return 0
    except BrokenPipeError:
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
