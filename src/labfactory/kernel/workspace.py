import json
import logging
import re
import shutil
import subprocess
import tomllib
from pathlib import Path


from labfactory.docs import CORE_DOCS


logger = logging.getLogger(__name__)


class Workspace:
    def __init__(self, path: Path):
        self.path = Path(path).resolve()

    @staticmethod
    def _identifier(name):
        if not re.fullmatch(r"[A-Za-z0-9_-]+", name):
            raise ValueError(f"Invalid workspace identifier: {name!r}")
        return name

    def _git(self, *args):
        return subprocess.run(
            ["git", "-c", "user.name=Lab Factory", "-c", "user.email=labfactory@localhost",
             "-c", "commit.gpgsign=false", *args],
            cwd=self.path, check=True, capture_output=True, text=True,
        ).stdout

    def initialize(self, docs=None):
        self.path.mkdir(parents=True, exist_ok=False)
        (self.path / "agents").mkdir()
        (self.path / "modules").mkdir()
        docs_dir = self.path / "docs"
        docs_dir.mkdir()
        for name, content in (CORE_DOCS | (docs or {})).items():
            relative = Path(name)
            if relative.is_absolute() or ".." in relative.parts:
                raise ValueError(f"Invalid documentation path: {name!r}")
            doc = docs_dir / relative
            doc.parent.mkdir(parents=True, exist_ok=True)
            doc.write_text(content, encoding="utf-8")
            doc.chmod(0o444)
        self._git("init", "--quiet")
        self.add_module("home", title="Home", kind="static")

    def agent_dir(self, agent_id):
        return self.path / "agents" / self._identifier(agent_id)

    def create_agent(self, agent_id, role):
        path = self.agent_dir(agent_id)
        path.mkdir()
        (path / "BOT.md").write_text(role, encoding="utf-8")
        memory = path / "memory"
        memory.mkdir()
        (memory / ".gitkeep").touch()
        (path / "transcript.jsonl").touch()
        return path

    def append_event(self, agent_id, event):
        with (self.agent_dir(agent_id) / "transcript.jsonl").open("a", encoding="utf-8") as file:
            file.write(json.dumps(event, ensure_ascii=False) + "\n")

    def commit(self, message):
        self._git("add", "-A")
        self._git("commit", "--quiet", "--allow-empty", "-m", message)
        return self._git("rev-parse", "HEAD").strip()

    def module_dir(self, name):
        return self.path / "modules" / self._identifier(name)

    def add_module(self, name, *, title, kind, entry=None, url=None, description=None, owner=None):
        if kind == "static" and url is None:
            entry = entry or "index.html"
            if Path(entry).is_absolute() or ".." in Path(entry).parts or entry in (".", "module.toml"):
                raise ValueError("Invalid static entry")
            source = {"entry": entry}
        elif kind == "url" and url and entry is None:
            source = {"url": url}
        else:
            raise ValueError("Expected a static or URL module with a matching source")
        values = {"title": title, "kind": kind, **source}
        values.update({k: v for k, v in {"description": description, "owner": owner}.items() if v is not None})
        path = self.module_dir(name)
        path.mkdir()
        (path / "module.toml").write_text(
            "".join(f"{key} = {json.dumps(value, ensure_ascii=False)}\n" for key, value in values.items()),
            encoding="utf-8",
        )
        if kind == "static":
            page = path / entry
            page.parent.mkdir(parents=True, exist_ok=True)
            page.write_text("<!doctype html>\n<meta charset=\"utf-8\">\n", encoding="utf-8")
        return {"name": name, **values}

    def modules(self):
        items = []
        for manifest in sorted((self.path / "modules").glob("*/module.toml")):
            try:
                data = tomllib.loads(manifest.read_text(encoding="utf-8"))
            except (tomllib.TOMLDecodeError, OSError, UnicodeDecodeError) as error:
                logger.warning("Skipping malformed module manifest %s: %s", manifest, error)
                continue
            items.append({**data, "name": manifest.parent.name})
        return items

    def module_revision(self, name):
        directory = self.module_dir(name)
        mtimes = [
            item.stat().st_mtime_ns
            for item in directory.rglob("*")
            if item.is_file() and not any(part.startswith(".") for part in item.relative_to(directory).parts)
        ]
        return max(mtimes, default=0)

    def remove_module(self, name):
        if name == "home":
            raise ValueError("Cannot remove the home module")
        path = self.module_dir(name)
        if not (path / "module.toml").is_file():
            raise FileNotFoundError(name)
        shutil.rmtree(path)

    @staticmethod
    def _file_kind(path: Path) -> str:
        ext = path.suffix.lower()
        if ext in {".md", ".markdown"}:
            return "markdown"
        if ext in {".html", ".htm"}:
            return "html"
        if ext in {".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg"}:
            return "image"
        if ext in {
            ".txt", ".py", ".js", ".ts", ".jsx", ".tsx", ".json", ".jsonl", ".toml", ".yaml", ".yml",
            ".csv", ".tsv", ".sh", ".bash", ".css", ".sql", ".xml", ".ini", ".cfg", ".log", ".env",
            ".rs", ".go", ".c", ".h", ".cpp", ".java", ".rb", ".r", ".tex", ".bib",
        } or path.name in {"Makefile", "Dockerfile", "README", "LICENSE"}:
            return "text"
        return "binary"

    def list_files(self):
        items = []
        for item in sorted(self.path.rglob("*")):
            rel = item.relative_to(self.path)
            if ".git" in rel.parts or item.name == ".gitkeep":
                continue
            try:
                resolved = item.resolve()
                if not resolved.is_relative_to(self.path) or not resolved.is_file():
                    continue
                stat = resolved.stat()
            except OSError:
                continue
            items.append({
                "path": rel.as_posix(),
                "size": stat.st_size,
                "mtime": stat.st_mtime_ns,
                "kind": self._file_kind(item),
            })
        return items

    def read_file(self, rel_path: str) -> Path:
        if not rel_path or "\x00" in rel_path:
            raise ValueError("Invalid file path")
        relative = Path(rel_path)
        if relative.is_absolute() or ".." in relative.parts or ".git" in relative.parts:
            raise ValueError("Invalid file path")
        target = self.path / relative
        resolved = target.resolve()
        if not resolved.is_relative_to(self.path):
            raise ValueError("Path escapes workspace")
        if ".git" in resolved.relative_to(self.path).parts:
            raise ValueError("Cannot access git internals")
        if not resolved.is_file():
            raise FileNotFoundError(rel_path)
        return resolved

    def activity(self, limit: int = 30):
        limit = max(1, min(int(limit), 100))
        try:
            raw = self._git("log", f"-n{limit}", "--format=%x1e%H%x1f%ct%x1f%s", "--numstat")
        except subprocess.CalledProcessError:
            return []
        commits = []
        for block in raw.split("\x1e"):
            block = block.strip()
            if not block:
                continue
            lines = block.splitlines()
            parts = lines[0].split("\x1f", 2)
            if len(parts) != 3:
                continue
            full_hash, ts, subject = parts
            files = []
            for stat_line in lines[1:]:
                cols = stat_line.split("\t", 2)
                if len(cols) == 3:
                    added, removed, filepath = cols
                    files.append({
                        "path": filepath,
                        "added": None if added == "-" else int(added),
                        "removed": None if removed == "-" else int(removed),
                    })
            commits.append({
                "hash": full_hash[:12],
                "full_hash": full_hash,
                "timestamp": int(ts),
                "subject": subject,
                "files": files,
            })
        return commits
