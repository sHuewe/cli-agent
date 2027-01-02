"""Jinja2 rendering of the built-in browser UI and a single project override."""
from __future__ import annotations

from collections import Counter
from dataclasses import asdict
import json
import os
from pathlib import Path
import subprocess  # nosec B404 - fixed, isolated UI render worker
import sys
from html.parser import HTMLParser
from importlib.resources import files
from re import findall

from cli_agent.settings.config import UiConfig, UiButtonsConfig, UiCommandButtonsConfig

MAX_UI_RENDERED_BYTES = 512 * 1024
MAX_UI_RENDER_REQUEST_BYTES = 1024 * 1024
UI_RENDER_TIMEOUT_SECONDS = 10.0


class _UiStructure(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.ids: Counter[str] = Counter()
        self.commands: Counter[str] = Counter()
        self.scripts: Counter[str] = Counter()

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = dict(attrs)
        if values.get("id"):
            self.ids[values["id"]] += 1
        if values.get("data-command"):
            self.commands[values["data-command"]] += 1
        if tag == "script" and values.get("src"):
            self.scripts[values["src"]] += 1


def _validate_rendered_ui(html: str) -> None:
    """Fail closed if a project override removes JavaScript-owned elements."""
    js = files("cli_agent.interfaces").joinpath("static", "app.js").read_text(encoding="utf-8")
    required_ids = set(findall(r'getElementById\("([^"]+)"\)', js))
    required_ids.update({"language-select", "commands", "session-meta"})
    dom = _UiStructure()
    dom.feed(html)
    for name in required_ids:
        if dom.ids[name] != 1:
            raise ValueError(f"UI template must render exactly one element with id={name!r}.")
    for name in ("tokens", "add_web_context", "clear_web_context", "enable", "disable"):
        if dom.commands[name] != 1:
            raise ValueError(f"UI template must retain data-command={name!r}.")
    for asset in ("/assets/i18n.js", "/assets/app.js"):
        if dom.scripts[asset] != 1:
            raise ValueError(f"UI template must retain the script {asset}.")


def _render_ui_template(config: UiConfig, *, project_template: str | None = None) -> str:
    """Restrict Jinja loading to packaged templates and one validated local file."""
    from jinja2 import DictLoader, PackageLoader, PrefixLoader, StrictUndefined
    from jinja2.sandbox import SandboxedEnvironment

    class BoundedEnvironment(SandboxedEnvironment):
        # Reject huge direct string/list repetition before allocation. The
        # separate worker enforces a wall-clock budget for loops/macros.
        intercepted_binops = frozenset({"*", "**"})

        def call_binop(self, context, operator, left, right):
            if operator == "*":
                sequence, multiplier = (left, right) if isinstance(right, int) else (right, left)
                if isinstance(sequence, (str, list, tuple)) and isinstance(multiplier, int):
                    if len(sequence) * max(multiplier, 0) > MAX_UI_RENDERED_BYTES:
                        raise ValueError("UI template repetition exceeds output limit.")
            elif isinstance(right, (int, float)) and abs(right) > 1024:
                raise ValueError("UI template exponent exceeds limit.")
            return super().call_binop(context, operator, left, right)

    loaders = {"cli_agent": PackageLoader("cli_agent.interfaces", "templates/cli_agent")}
    if project_template is not None:
        loaders["project"] = DictLoader({"index.html": project_template})
    environment = BoundedEnvironment(
        loader=PrefixLoader(loaders),
        autoescape=True,
        undefined=StrictUndefined,
        auto_reload=False,
    )
    template = "project/index.html" if project_template is not None else "cli_agent/index.html"
    chunks = []
    size = 0
    for chunk in environment.get_template(template).generate(ui=config):
        size += len(chunk.encode("utf-8"))
        if size > MAX_UI_RENDERED_BYTES:
            raise ValueError("UI template output exceeds the size limit.")
        chunks.append(chunk)
    rendered = "".join(chunks)
    _validate_rendered_ui(rendered)
    return rendered


def _worker_main() -> int:
    try:
        raw = sys.stdin.buffer.read(MAX_UI_RENDER_REQUEST_BYTES + 1)
        if len(raw) > MAX_UI_RENDER_REQUEST_BYTES:
            return 1
        request = json.loads(raw)
        config = request["config"]
        buttons = config.pop("buttons")
        commands = UiCommandButtonsConfig(**buttons.pop("commands"))
        config["buttons"] = UiButtonsConfig(**buttons, commands=commands)
        config["stylesheets"] = tuple(config["stylesheets"])
        rendered = _render_ui_template(UiConfig(**config), project_template=request["template"])
        sys.stdout.buffer.write(rendered.encode("utf-8"))
        return 0
    except Exception:
        # Do not expose project content or renderer internals in diagnostics.
        return 1


def render_ui_template(config: UiConfig, *, project_template: str | None = None) -> str:
    """Render project templates once in a disposable, deadline-bounded process."""
    if project_template is None:
        return _render_ui_template(config)
    raw = json.dumps({"config": asdict(config), "template": project_template}, ensure_ascii=False).encode("utf-8")
    if len(raw) > MAX_UI_RENDER_REQUEST_BYTES:
        raise ValueError("UI template request exceeds the size limit.")
    # Use the product's actual source/install root, not cwd or a project-set
    # PYTHONPATH. The renderer does not need model/API credentials.
    package_root = str(Path(__file__).resolve().parents[2])
    bootstrap = "import sys; sys.path.insert(0, sys.argv[1]); from cli_agent.interfaces.ui_templates import _worker_main; raise SystemExit(_worker_main())"
    env = {name: os.environ[name] for name in (
        "PATH", "HOME", "USERPROFILE", "SYSTEMROOT", "TEMP", "TMP", "LANG", "LC_ALL",
    ) if name in os.environ}
    try:
        result = subprocess.run(  # nosec B603 - fixed product bootstrap, no shell
            [sys.executable, "-I", "-c", bootstrap, package_root], input=raw,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env,
            cwd=package_root, timeout=UI_RENDER_TIMEOUT_SECONDS, check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ValueError("UI template worker exceeded its time budget or could not start.") from exc
    if result.returncode or len(result.stdout) > MAX_UI_RENDERED_BYTES:
        raise ValueError("UI template failed validation or exceeded its output budget.")
    return result.stdout.decode("utf-8")
