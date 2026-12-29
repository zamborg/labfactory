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
