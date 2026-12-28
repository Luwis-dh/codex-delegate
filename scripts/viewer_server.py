#!/usr/bin/env python3
"""Lightweight local web viewer for codex-delegate runs (stdlib only)."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import mimetypes
import os
import re
import tempfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlparse

SKILL_DIR = Path(__file__).resolve().parent.parent
WEB_DIR = SKILL_DIR / "web"
RUNS_DIR = Path(os.environ.get("CODEX_DELEGATE_RUNS_DIR", Path(tempfile.gettempdir()) / "codex-delegate" / "runs"))
SAFE_RUN_ID = re.compile(r"^[A-Za-z0-9._-]+$")
MAX_LOG_BYTES = 512 * 1024  # 512 KB tail cap so browser stays snappy
MAX_TEXT_PREVIEW_BYTES = 512 * 1024
MAX_SCAN_FILES = 10000
MAX_SCAN_DEPTH = 10
MAX_ARTIFACTS = 800
MAX_PROGRESS_ITEMS = 250
SKIP_EXTS = {".pyc", ".pyo", ".tmp"}

IGNORE_DIRS = {
    ".git",
    "node_modules",
    "__pycache__",
    ".venv",
    "venv",
    ".mypy_cache",
    ".pytest_cache",
    ".next",
    ".cache",
    "site-packages",
    ".idea",
    ".vscode",
}

HTML_EXTS = {".html", ".htm"}
IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".ico", ".svg"}
PDF_EXTS = {".pdf"}
MARKDOWN_EXTS = {".md", ".markdown"}
VIDEO_EXTS = {".mp4", ".webm", ".mov", ".m4v"}
AUDIO_EXTS = {".mp3", ".wav", ".m4a", ".ogg", ".flac", ".aac"}
TEXT_EXTS = {
    ".txt", ".log", ".csv", ".tsv", ".xml", ".yaml", ".yml", ".toml", ".ini", ".cfg",
    ".json", ".jsonl", ".py", ".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx",
    ".css", ".scss", ".less", ".ps1", ".psm1", ".sh", ".bat", ".cmd", ".sql",
    ".java", ".go", ".rs", ".c", ".cpp", ".h", ".hpp", ".cs", ".rb", ".php",
    ".vue", ".svelte", ".env", ".gitignore", ".dockerfile",
}
FEATURED_KINDS = {"html", "image", "pdf", "video", "audio", "markdown"}

EXTRA_MIME_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".htm": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".mjs": "application/javascript; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".md": "text/plain; charset=utf-8",
    ".markdown": "text/plain; charset=utf-8",
    ".svg": "image/svg+xml",
    ".webp": "image/webp",
    ".woff2": "font/woff2",
    ".wasm": "application/wasm",
    ".pdf": "application/pdf",
}

PATH_CANDIDATE_RE = re.compile(
    r"""(?:[A-Za-z]:\\[^\r\n"'`<>|*?\t]+|[A-Za-z0-9_.\u4e00-\u9fff-]+(?:[\\/][A-Za-z0-9_.\u4e00-\u9fff-]+)+\.[A-Za-z0-9]{1,8})"""
)


def parse_iso_ts(value: str | None) -> float | None:
    if not value:
        return None
    s = str(value).strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    # Truncate >6 fractional digits (e.g. .NET/PowerShell 7-digit ticks) for Python compatibility
    s = re.sub(r"(\.\d{6})\d+", r"\1", s)
    try:
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except Exception:
        return None


def classify_file(path: Path) -> tuple[str, bool]:
    ext = path.suffix.lower()
    name_lower = path.name.lower()
    if ext in HTML_EXTS:
        kind = "html"
    elif ext in IMAGE_EXTS:
        kind = "image"
    elif ext in PDF_EXTS:
        kind = "pdf"
    elif ext in MARKDOWN_EXTS:
        kind = "markdown"
    elif ext in VIDEO_EXTS:
        kind = "video"
    elif ext in AUDIO_EXTS:
        kind = "audio"
    elif ext in TEXT_EXTS or name_lower in {"dockerfile", "makefile", "license", "readme"}:
        kind = "text"
    else:
        kind = "other"
    return kind, (kind in FEATURED_KINDS)


def guess_content_type(path: Path) -> str:
    ext = path.suffix.lower()
    if ext in EXTRA_MIME_TYPES:
        return EXTRA_MIME_TYPES[ext]
    content_type, _ = mimetypes.guess_type(str(path))
    if not content_type:
        return "application/octet-stream"
    if content_type.startswith("text/") or content_type in ("application/javascript", "application/json", "application/xml"):
        if "charset=" not in content_type:
            content_type += "; charset=utf-8"
    return content_type


def is_within_root(target: Path, root: Path) -> bool:
    try:
        target_res = target.resolve(strict=False)
        root_res = root.resolve(strict=False)
        target_norm = os.path.normcase(str(target_res))
        root_norm = os.path.normcase(str(root_res))
        return os.path.commonpath([target_norm, root_norm]) == root_norm
    except Exception:
        return False


def resolve_workdir_file(workdir_str: str | None, rel_path: str) -> tuple[Path | None, str | None]:
    if not workdir_str:
        return None, None
    workdir = Path(workdir_str)
    if not workdir.is_dir():
        return None, None
    cleaned = rel_path.replace("\\", "/").lstrip("/")
    if not cleaned or "\x00" in cleaned:
        return None, None
    candidate = workdir / Path(*[part for part in cleaned.split("/") if part and part != "."])
    if ".." in cleaned.split("/"):
        return None, None
    if not is_within_root(candidate, workdir):
        return None, None
    try:
        resolved = candidate.resolve(strict=True)
    except Exception:
        return None, None
    if not resolved.is_file() or not is_within_root(resolved, workdir):
        return None, None
    try:
        rel_posix = resolved.relative_to(workdir.resolve(strict=True)).as_posix()
    except Exception:
        # Handle case differences on Windows
        rel_posix = os.path.relpath(str(resolved), str(workdir.resolve(strict=True))).replace("\\", "/")
    return resolved, rel_posix


def extract_mentioned_paths(run_dir: Path, workdir: Path) -> set[str]:
    mentioned: set[str] = set()
    workdir_norm = os.path.normcase(str(workdir.resolve(strict=False)))
    for fname in ("last_message.txt", "output.log"):
        fpath = run_dir / fname
        if not fpath.is_file():
            continue
        text = read_text_utf8(fpath, max_bytes=256 * 1024)
        for match in PATH_CANDIDATE_RE.finditer(text):
            raw = match.group(0).rstrip(".,;:!?)]}）】，。；：")
            try:
                p = Path(raw)
                if not p.is_absolute():
                    p = workdir / p
                if not p.is_file():
                    continue
                resolved = p.resolve(strict=True)
                res_norm = os.path.normcase(str(resolved))
                if os.path.commonpath([res_norm, workdir_norm]) != workdir_norm:
                    continue
                rel_posix = os.path.relpath(str(resolved), str(workdir.resolve(strict=True))).replace("\\", "/")
                mentioned.add(rel_posix)
            except Exception:
                continue
    return mentioned


def make_artifact_record(run_id: str, workdir: Path, file_path: Path, rel_posix: str, stat_res: os.stat_result, source: str) -> dict:
    kind, featured = classify_file(file_path)
    mtime_iso = datetime.fromtimestamp(stat_res.st_mtime, tz=timezone.utc).isoformat()
    encoded_rel = quote(rel_posix, safe="/")
    parent_dir = rel_posix.rsplit("/", 1)[0] if "/" in rel_posix else ""
    return {
        "rel_path": rel_posix,
        "name": file_path.name,
        "dir": parent_dir,
        "ext": file_path.suffix.lower(),
        "kind": kind,
        "featured": featured,
        "size": stat_res.st_size,
        "mtime": mtime_iso,
        "mtime_ms": int(stat_res.st_mtime * 1000),
        "source": source,
        "abs_path": str(file_path),
        "url": f"/api/runs/{quote(run_id, safe='')}/files/{encoded_rel}",
        "text_url": f"/api/runs/{quote(run_id, safe='')}/file-text?path={quote(rel_posix, safe='')}",
    }


def has_chinese(text: str) -> bool:
    return bool(re.search(r"[\u4e00-\u9fff]", text))


def is_diff_or_noise_line(line: str) -> bool:
    t = line.strip()
    if not t:
        return True
    if t == "System.Management.Automation.RemoteException":
        return True
    if t.startswith((
        "diff --git ",
        "index ",
        "@@ ",
        "+++ ",
        "--- ",
        "new file mode ",
        "deleted file mode ",
        "similarity index ",
        "rename from ",
        "rename to ",
        "Binary files ",
        "WARNING: This thread is configured",
        "- To review requests yourself",
        "- To change the thread's saved reviewer",
        "- To disable approval prompts",
        "OpenAI Codex v",
    )):
        return True
    # Unified diff hunks (+/- lines that aren't normal markdown bullets)
    if len(line) > 1 and line[0] in "+-" and not line.startswith(("- ", "* ")):
        return True
    return False


def extract_progress_from_log(log_path: Path) -> dict:
    """Scan full output.log to extract clean Chinese milestones without diff noise."""
    result = {
        "items": [],
        "tokens_used": "",
        "exec_count": 0,
        "codex_count": 0,
        "log_bytes": 0,
        "log_mtime": None,
        "log_mtime_ms": None,
        "raw_truncated": False,
    }
    if not log_path.is_file():
        return result

    try:
        st = log_path.stat()
        result["log_bytes"] = st.st_size
        result["log_mtime"] = datetime.fromtimestamp(st.st_mtime, tz=timezone.utc).isoformat()
        result["log_mtime_ms"] = int(st.st_mtime * 1000)
        result["raw_truncated"] = st.st_size > MAX_LOG_BYTES
    except OSError:
        return result

    try:
        with log_path.open("r", encoding="utf-8", errors="replace") as fh:
            lines = fh.read().splitlines()
    except OSError:
        return result

    items: list[dict] = []
    sec = ""
    in_header = False
    in_noise_block = False
    buf: list[str] = []

    def flush() -> None:
        nonlocal buf
        if not buf:
            return
        if sec in ("codex", "thinking"):
            clean = [x.strip() for x in buf if has_chinese(x) and not is_diff_or_noise_line(x)]
            if clean:
                txt = "\n".join(clean)
                # Skip accidental single-line JSON dumps or giant code blobs
                if len(txt) > 600:
                    txt = txt[:600].rstrip() + "…"
                if not items or items[-1]["text"] != txt:
                    tag = "思考" if sec == "thinking" else "进展"
                    kind = "think" if sec == "thinking" else "reply"
                    items.append({"tag": tag, "kind": kind, "text": txt})
        elif sec == "exec":
            first = buf[0].strip() if buf else ""
            if first and has_chinese(first) and not is_diff_or_noise_line(first):
                txt = first[:140]
                if not items or items[-1]["text"] != txt:
                    items.append({"tag": "执行", "kind": "exec", "text": txt})
        buf = []

    i = 0
    n = len(lines)
    while i < n:
        line = lines[i]
        t = line.strip()
        i += 1
        if t == "--------":
            flush()
            in_header = not in_header
            in_noise_block = False
            sec = "header" if in_header else ""
            continue
        if in_header:
            continue
        if t == "tokens used":
            flush()
            in_noise_block = False
            if i < n and re.match(r"^[\d,]+$", lines[i].strip()):
                result["tokens_used"] = lines[i].strip()
                i += 1
            sec = "after_tokens"
            continue
        if t in ("user", "codex", "thinking", "exec", "file update", "apply patch"):
            flush()
            in_noise_block = False
            sec = t
            if t == "exec":
                result["exec_count"] += 1
            elif t == "codex":
                result["codex_count"] += 1
            continue
        if sec in ("codex", "thinking"):
            if t.startswith(("diff --git ", "succeeded in ", "exited ", "file update:", "M ", "A ", "D ", "?? ")):
                flush()
                in_noise_block = True
                continue
            if in_noise_block:
                continue
            if is_diff_or_noise_line(line):
                continue
            buf.append(line)
        elif sec == "exec":
            if len(buf) < 1 and t and not is_diff_or_noise_line(line):
                buf.append(line)
    flush()

    if len(items) > MAX_PROGRESS_ITEMS:
        items = items[-MAX_PROGRESS_ITEMS:]
    result["items"] = items
    return result


def list_run_artifacts(run_id: str, scope: str = "run") -> dict | None:
    if not SAFE_RUN_ID.match(run_id):
        return None
    run_dir = RUNS_DIR / run_id
    if not run_dir.is_dir():
        return None
    meta = load_meta(run_dir) or {"run_id": run_id, "status": "unknown"}
    workdir_str = meta.get("workdir") or ""
    workdir = Path(workdir_str) if workdir_str else None
    if not workdir or not workdir.is_dir():
        return {
            "run_id": run_id,
            "workdir": workdir_str,
            "workdir_exists": False,
            "scope": scope,
            "total": 0,
            "truncated": False,
            "counts": {"featured": 0, "html": 0, "image": 0, "doc": 0, "all": 0},
            "artifacts": [],
        }

    started_ts = parse_iso_ts(meta.get("started_at"))
    finished_ts = parse_iso_ts(meta.get("finished_at"))
    window_start = (started_ts - 5.0) if started_ts is not None else None
    window_end = (finished_ts + 15.0) if finished_ts is not None else None

    mentioned = extract_mentioned_paths(run_dir, workdir) if scope == "run" else set()
    found: dict[str, dict] = {}
    scanned = 0
    truncated = False
    workdir_resolved = workdir.resolve(strict=True)
    base_parts = len(workdir_resolved.parts)

    for root_str, dirnames, filenames in os.walk(str(workdir_resolved)):
        root_path = Path(root_str)
        depth = len(root_path.parts) - base_parts
        dirnames[:] = [d for d in dirnames if d not in IGNORE_DIRS and not d.startswith(".git")]
        if depth >= MAX_SCAN_DEPTH:
            dirnames[:] = []

        for fname in filenames:
            if Path(fname).suffix.lower() in SKIP_EXTS:
                continue
            scanned += 1
            if scanned > MAX_SCAN_FILES:
                truncated = True
                break
            fpath = root_path / fname
            try:
                st = fpath.stat()
            except OSError:
                continue
            rel_posix = os.path.relpath(str(fpath), str(workdir_resolved)).replace("\\", "/")
            if scope == "run" and window_start is not None:
                in_window = st.st_mtime >= window_start and (window_end is None or st.st_mtime <= window_end)
                in_mentioned = rel_posix in mentioned
                if not in_window and not in_mentioned:
                    continue
                src = "both" if (in_window and in_mentioned) else ("mtime" if in_window else "log")
            else:
                src = "all"
            found[rel_posix] = make_artifact_record(run_id, workdir_resolved, fpath, rel_posix, st, src)
        if truncated:
            break

    # Ensure mentioned files even if scan cap hit
    if scope == "run":
        for rel_posix in mentioned:
            if rel_posix in found:
                continue
            resolved, clean_rel = resolve_workdir_file(str(workdir_resolved), rel_posix)
            if not resolved or not clean_rel:
                continue
            try:
                st = resolved.stat()
            except OSError:
                continue
            found[clean_rel] = make_artifact_record(run_id, workdir_resolved, resolved, clean_rel, st, "log")

    all_artifacts = list(found.values())
    counts = {
        "all": len(all_artifacts),
        "featured": sum(1 for a in all_artifacts if a["featured"]),
        "html": sum(1 for a in all_artifacts if a["kind"] == "html"),
        "image": sum(1 for a in all_artifacts if a["kind"] == "image"),
        "doc": sum(1 for a in all_artifacts if a["kind"] in {"markdown", "pdf", "text"}),
    }

    # Prioritize HTML & featured artifacts so noisy text/call logs never evict key outputs
    def sort_priority(a: dict) -> tuple[int, int, str]:
        if a["kind"] == "html":
            tier = 0
        elif a["featured"]:
            tier = 1
        else:
            tier = 2
        return (tier, -a["mtime_ms"], a["rel_path"])

    all_artifacts.sort(key=sort_priority)
    if len(all_artifacts) > MAX_ARTIFACTS:
        artifacts = all_artifacts[:MAX_ARTIFACTS]
        truncated = True
    else:
        artifacts = all_artifacts
    # Display order: newest first (UI can further group/filter by kind or directory)
    artifacts.sort(key=lambda a: (a["mtime_ms"], a["rel_path"]), reverse=True)

    return {
        "run_id": run_id,
        "workdir": str(workdir_resolved),
        "workdir_exists": True,
        "scope": scope,
        "total": len(all_artifacts),
        "shown": len(artifacts),
        "truncated": truncated,
        "counts": counts,
        "artifacts": artifacts,
    }


def read_text_utf8(path: Path, max_bytes: int | None = None) -> str:
    if not path.is_file():
        return ""
    data = path.read_bytes()
    truncated = False
    if max_bytes is not None and len(data) > max_bytes:
        data = data[-max_bytes:]
        truncated = True
    text = data.decode("utf-8", errors="replace")
    if truncated:
        text = "...(日志较长，已仅显示末尾 512 KB)...\n" + text
    return text


def load_meta(run_dir: Path) -> dict | None:
    meta_path = run_dir / "meta.json"
    if not meta_path.is_file():
        return None
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8-sig"))
    except Exception:
        return None
    if not isinstance(meta, dict):
        return None
    meta.setdefault("run_id", run_dir.name)
    return meta


def list_runs() -> list[dict]:
    if not RUNS_DIR.is_dir():
        return []
    runs: list[dict] = []
    for entry in RUNS_DIR.iterdir():
        if not entry.is_dir():
            continue
        meta = load_meta(entry)
        if meta:
            runs.append(meta)
    runs.sort(key=lambda r: str(r.get("started_at") or r.get("run_id") or ""), reverse=True)
    return runs


def load_run_detail(run_id: str) -> dict | None:
    if not SAFE_RUN_ID.match(run_id):
        return None
    run_dir = RUNS_DIR / run_id
    if not run_dir.is_dir():
        return None
    meta = load_meta(run_dir) or {"run_id": run_id, "status": "unknown"}
    log_path = run_dir / "output.log"
    progress_data = extract_progress_from_log(log_path)
    return {
        "meta": meta,
        "prompt": read_text_utf8(run_dir / "prompt.txt"),
        "last_message": read_text_utf8(run_dir / "last_message.txt"),
        "log": read_text_utf8(log_path, max_bytes=MAX_LOG_BYTES),
        "progress": progress_data["items"],
        "stats": {
            "tokens_used": progress_data["tokens_used"],
            "exec_count": progress_data["exec_count"],
            "codex_count": progress_data["codex_count"],
            "log_bytes": progress_data["log_bytes"],
            "log_mtime": progress_data["log_mtime"],
            "log_mtime_ms": progress_data["log_mtime_ms"],
            "raw_truncated": progress_data["raw_truncated"],
        },
    }


class ViewerHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args) -> None:
        return

    def send_json(self, status: int, payload: object) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def send_file(self, path: Path) -> None:
        if not path.is_file():
            self.send_json(404, {"error": "not_found"})
            return
        body = path.read_bytes()
        content_type = guess_content_type(path)
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
            pass

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        route = parsed.path
        qs = parse_qs(parsed.query)

        if route == "/health":
            self.send_json(200, {"ok": True, "runs_dir": str(RUNS_DIR)})
            return

        if route == "/api/runs":
            self.send_json(200, {"runs": list_runs()})
            return

        if route.startswith("/api/runs/"):
            rest = route[len("/api/runs/") :]
            parts = rest.split("/", 2)
            run_id = unquote(parts[0]).strip()
            if not SAFE_RUN_ID.match(run_id):
                self.send_json(400, {"error": "invalid_run_id"})
                return

            if len(parts) == 1 or (len(parts) == 2 and parts[1] == ""):
                detail = load_run_detail(run_id)
                if detail is None:
                    self.send_json(404, {"error": "run_not_found"})
                    return
                self.send_json(200, detail)
                return

            sub = parts[1]
            if sub == "artifacts":
                scope = (qs.get("scope", ["run"])[0] or "run").lower()
                if scope not in ("run", "all"):
                    scope = "run"
                payload = list_run_artifacts(run_id, scope=scope)
                if payload is None:
                    self.send_json(404, {"error": "run_not_found"})
                    return
                self.send_json(200, payload)
                return

            if sub == "file-text":
                rel_path = qs.get("path", [""])[0]
                run_dir = RUNS_DIR / run_id
                meta = load_meta(run_dir)
                if not meta:
                    self.send_json(404, {"error": "run_not_found"})
                    return
                resolved, clean_rel = resolve_workdir_file(meta.get("workdir"), rel_path)
                if not resolved or not clean_rel:
                    self.send_json(404, {"error": "file_not_found"})
                    return
                data = resolved.read_bytes()
                truncated = False
                if len(data) > MAX_TEXT_PREVIEW_BYTES:
                    data = data[:MAX_TEXT_PREVIEW_BYTES]
                    truncated = True
                text = data.decode("utf-8", errors="replace")
                self.send_json(200, {
                    "rel_path": clean_rel,
                    "name": resolved.name,
                    "size": resolved.stat().st_size,
                    "truncated": truncated,
                    "content": text,
                })
                return

            if sub == "files" and len(parts) >= 3:
                rel_path = unquote(parts[2])
                run_dir = RUNS_DIR / run_id
                meta = load_meta(run_dir)
                if not meta:
                    self.send_json(404, {"error": "run_not_found"})
                    return
                resolved, _ = resolve_workdir_file(meta.get("workdir"), rel_path)
                if not resolved:
                    self.send_json(404, {"error": "file_not_found"})
                    return
                self.send_file(resolved)
                return

            self.send_json(404, {"error": "not_found"})
            return

        if route in ("/", "/index.html"):
            self.send_file(WEB_DIR / "index.html")
            return

        self.send_json(404, {"error": "not_found"})


def main() -> None:
    parser = argparse.ArgumentParser(description="codex-delegate local viewer")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=47391)
    args = parser.parse_args()

    RUNS_DIR.mkdir(parents=True, exist_ok=True)
    server = ThreadingHTTPServer((args.host, args.port), ViewerHandler)
    print(f"codex-delegate viewer listening on http://{args.host}:{args.port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
