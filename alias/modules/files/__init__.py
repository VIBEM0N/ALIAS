"""Files module: workspace file operations with verified artifacts."""

from __future__ import annotations

from alias.artifacts import safe_join
from alias.modules import Result, ToolContext

MAX_WRITE = 5 * 1024 * 1024
HIDDEN_PREFIXES = (".alias_run", ".alias/")


def _describe(artifact: dict) -> str:
    v = artifact["verification"]
    return f"{artifact['relpath']} ({artifact['size']} bytes) - verification: {v['status']} ({v['detail']})"


def write_file(ctx: ToolContext, path: str, content: str) -> Result:
    if len(content.encode("utf-8")) > MAX_WRITE:
        return Result.failure("file.too_large", "Content exceeds 5 MB.", "Split it into several files.")
    target = safe_join(ctx.workspace, path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8", newline="")
    artifact = ctx.register(target)
    note = " Fix the problem and write the file again." if artifact["status"] == "failed" else ""
    return Result.success(f"Wrote {_describe(artifact)}.{note}", [artifact])


def edit_file(ctx: ToolContext, path: str, old_text: str, new_text: str) -> Result:
    target = safe_join(ctx.workspace, path)
    if not target.is_file():
        return Result.failure("file.not_found", f"No file '{path}' in the workspace.", "Use write_file to create it.")
    text = target.read_text(encoding="utf-8")
    count = text.count(old_text)
    if count != 1:
        return Result.failure("edit.no_unique_match",
                              f"old_text occurs {count} times in {path}; it must occur exactly once.",
                              "Read the file and include more surrounding text.", retriable=True)
    target.write_text(text.replace(old_text, new_text, 1), encoding="utf-8", newline="")
    artifact = ctx.register(target)
    return Result.success(f"Edited {_describe(artifact)}.", [artifact])


def read_file(ctx: ToolContext, path: str, offset: int = 0, max_chars: int | None = None) -> Result:
    target = safe_join(ctx.workspace, path)
    if not target.is_file():
        return Result.failure("file.not_found", f"No file '{path}' in the workspace.", "Use list_files to see what exists.")
    try:
        text = target.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        return Result.failure("file.binary", f"'{path}' is not a UTF-8 text file.")
    budget = ctx.services.get_settings().tool_output_chars     # one page never exceeds the tool-output budget
    limit = max(200, min(int(max_chars or budget), budget))
    offset = max(0, min(int(offset or 0), len(text)))
    page = text[offset:offset + limit]
    end = offset + len(page)
    if offset == 0 and end >= len(text):
        return Result.success(page)
    note = (f"\n[characters {offset}-{end} of {len(text)}; read more with offset={end}]" if end < len(text)
            else f"\n[characters {offset}-{end} of {len(text)}; end of file]")
    return Result.success(page + note)


def list_files(ctx: ToolContext, path: str = ".") -> Result:
    root = ctx.workspace if path in ("", ".", "./") else safe_join(ctx.workspace, path)
    if not root.is_dir():
        return Result.failure("file.not_found", f"No folder '{path}' in the workspace.")
    lines = []
    for p in sorted(root.rglob("*")):
        rel = p.relative_to(ctx.workspace).as_posix()
        if p.is_file() and not rel.startswith(HIDDEN_PREFIXES):
            lines.append(f"{rel}  ({p.stat().st_size} bytes)")
        if len(lines) >= 300:
            lines.append("[... more files not shown]")
            break
    return Result.success("\n".join(lines) if lines else "(workspace is empty)")
