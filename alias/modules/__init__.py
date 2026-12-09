"""Module system.

Everything ALIAS can *do* is a module: a folder in ``alias/modules/<id>/`` with

* ``module.json``: manifest (id, version, operations with JSON-schema parameters,
  effects, requirements, user settings, default on/off), and
* ``__init__.py``: one plain function per operation, ``fn(ctx, **args) -> Result``,
  plus an optional ``health(ctx) -> (ok, message)``.

Modules never import each other. They reach shared services (artifact registry,
second brain, store) only through ``ToolContext``. The model only sees operations
of modules that are enabled *and* healthy.
"""

from __future__ import annotations

import importlib
import json
import logging
import traceback
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from pydantic import BaseModel, Field, ValidationError

from alias.artifacts import PathError

log = logging.getLogger("alias.modules")
MODULES_DIR = Path(__file__).parent


# ---------------------------------------------------------------- contracts
@dataclass
class Result:
    """Standard outcome of every operation."""

    ok: bool
    output: str = ""                                    # text the model reads
    artifacts: list[dict[str, Any]] = field(default_factory=list)
    evidence: dict[str, Any] = field(default_factory=dict)
    error: dict[str, str] | None = None                 # {code, message, hint}
    retriable: bool = False
    # Provenance the core records for the Map: (target type, target id, kind),
    # e.g. ("note", "01_Projects/x.md", "recalled"). The source is the conversation.
    links: list[tuple[str, str, str]] = field(default_factory=list)

    @classmethod
    def success(cls, output: str, artifacts: list[dict[str, Any]] | None = None,
                evidence: dict[str, Any] | None = None,
                links: list[tuple[str, str, str]] | None = None) -> "Result":
        return cls(True, output, artifacts or [], evidence or {}, links=links or [])

    @classmethod
    def failure(cls, code: str, message: str, hint: str = "", retriable: bool = False,
                evidence: dict[str, Any] | None = None) -> "Result":
        return cls(False, "", [], evidence or {}, {"code": code, "message": message, "hint": hint}, retriable)

    def to_model_text(self, limit: int = 12000, notes: list[str] | None = None) -> str:
        """Compact JSON the model receives as the tool result (see alias.guard.prepare)."""
        payload: dict[str, Any] = {"ok": self.ok}
        if notes:
            payload["alias_notes"] = notes
        if self.ok:
            payload["output"] = self.output
        else:
            payload["error"] = self.error
            payload["retriable"] = self.retriable
        if self.artifacts:
            payload["files"] = [{"path": a["relpath"], "verification": a["status"],
                                 "detail": a["verification"].get("detail", "")} for a in self.artifacts]
        text = json.dumps(payload, ensure_ascii=False)
        if len(text) > limit:
            text = text[: limit - 40] + '..."} [truncated by ALIAS]'
        return text

    def summary(self) -> dict[str, Any]:
        return {"ok": self.ok, "output": self.output[:4000], "error": self.error,
                "artifacts": [a["id"] for a in self.artifacts], "evidence": self.evidence}


@dataclass
class Services:
    store: Any
    artifacts: Any
    brain: Any
    get_settings: Callable[[], Any]
    skills: Any = None              # alias.skills.SkillLibrary
    rea: Any = None                 # alias.rea.Rea


@dataclass
class ToolContext:
    services: Services
    conversation_id: str
    job_id: str
    workspace: Path
    project_id: str | None = None
    module_settings: dict[str, Any] = field(default_factory=dict)
    # The modules this run may use (a project's own scope, e.g. a rebuild without REA but with Python);
    # None = the modules enabled on the Modules page.
    modules: list[str] | None = None

    def register(self, path: Path) -> dict[str, Any]:
        """Register a produced file as an artifact owned by this conversation/job."""
        return self.services.artifacts.register(self.conversation_id, path, self.job_id, self.project_id)


class OperationSpec(BaseModel):
    name: str = Field(pattern=r"^[a-z][a-z0-9_]{1,40}$")
    description: str
    parameters: dict[str, Any] = Field(default_factory=lambda: {"type": "object", "properties": {}})
    # read/write stay inside the workspace or vault; exec runs code or programs; net uses the internet.
    # Undeclared counts as exec, so a new module asks before it acts (see alias.approvals).
    risk: str = Field(default="exec", pattern="^(read|write|exec|net)$")


class SettingSpec(BaseModel):
    type: str = "string"
    default: Any = None
    label: str = ""


class Manifest(BaseModel):
    id: str = Field(pattern=r"^[a-z][a-z0-9_]{1,40}$")
    name: str
    version: str
    description: str
    kind: str = "capability"
    default_enabled: bool = True
    effects: list[str] = Field(default_factory=list)
    requires: list[str] = Field(default_factory=list)
    warning: str = ""
    settings: dict[str, SettingSpec] = Field(default_factory=dict)
    operations: list[OperationSpec] = Field(default_factory=list)


# ---------------------------------------------------------------- registry
class ModuleRegistry:
    def __init__(self, services: Services, root: Path = MODULES_DIR):
        self.services = services
        self.root = root
        self.manifests: dict[str, Manifest] = {}
        self.broken: dict[str, str] = {}
        self._loaded: dict[str, Any] = {}
        self._op_owner: dict[str, str] = {}
        self.discover()

    def discover(self) -> None:
        self.manifests.clear(); self.broken.clear(); self._op_owner.clear()
        for path in sorted(self.root.glob("*/module.json")):
            mid = path.parent.name
            try:
                manifest = Manifest.model_validate(json.loads(path.read_text(encoding="utf-8")))
                if manifest.id != mid:
                    raise ValueError(f"manifest id '{manifest.id}' does not match folder '{mid}'")
                for op in manifest.operations:
                    if op.name in self._op_owner:
                        raise ValueError(f"operation '{op.name}' already provided by '{self._op_owner[op.name]}'")
                self.manifests[mid] = manifest
                for op in manifest.operations:
                    self._op_owner[op.name] = mid
            except (ValueError, ValidationError, OSError) as exc:
                self.broken[mid] = f"Invalid manifest: {exc}"
                log.error("module %s broken: %s", mid, exc)

    # -- configuration --------------------------------------------------
    def _config(self, mid: str):
        return self.services.get_settings().modules.get(mid)

    def is_enabled(self, mid: str) -> bool:
        if mid not in self.manifests:
            return False
        cfg = self._config(mid)
        return cfg.enabled if cfg and cfg.enabled is not None else self.manifests[mid].default_enabled

    def module_settings(self, mid: str) -> dict[str, Any]:
        values = {k: s.default for k, s in self.manifests[mid].settings.items()}
        cfg = self._config(mid)
        if cfg:
            values.update({k: v for k, v in cfg.settings.items() if k in values})
        return values

    # -- loading and health -------------------------------------------------
    def load(self, mid: str):
        if mid in self._loaded:
            return self._loaded[mid]
        module = importlib.import_module(f"{__name__}.{mid}")
        missing = [op.name for op in self.manifests[mid].operations if not callable(getattr(module, op.name, None))]
        if missing:
            raise ImportError(f"module '{mid}' does not implement: {', '.join(missing)}")
        self._loaded[mid] = module
        return module

    def health(self, mid: str, ctx: ToolContext | None = None) -> tuple[bool, str]:
        if mid in self.broken:
            return False, self.broken[mid]
        try:
            module = self.load(mid)
        except Exception as exc:
            return False, f"Failed to load: {exc}"
        check = getattr(module, "health", None)
        if not callable(check):
            return True, "Ready."
        try:
            ok, message = check(ctx or self._probe_context(mid))
            return bool(ok), str(message)
        except Exception as exc:
            return False, f"Health check crashed: {exc}"

    def _probe_context(self, mid: str) -> ToolContext:
        return ToolContext(self.services, conversation_id="_probe", job_id="_probe",
                           workspace=Path(self.services.artifacts.data_root), module_settings=self.module_settings(mid))

    # -- what the model sees ------------------------------------------------
    def active_modules(self) -> list[str]:
        return [mid for mid in self.manifests if self.is_enabled(mid) and self.health(mid)[0]]

    def scoped(self, include: list[str] | tuple[str, ...] = (), exclude: list[str] | tuple[str, ...] = ()) -> list[str]:
        """Healthy modules for one project: the enabled ones plus ``include`` (turned on for this project
        only), minus ``exclude``."""
        return [mid for mid in self.manifests if (self.is_enabled(mid) or mid in include) and mid not in exclude
                and self.health(mid)[0]]

    def tools(self, modules: list[str] | None = None) -> list[dict[str, Any]]:
        out = []
        for mid in modules if modules is not None else self.active_modules():
            for op in self.manifests[mid].operations:
                out.append({"type": "function", "function": {
                    "name": op.name, "description": op.description, "parameters": op.parameters}})
        return out

    def owner(self, name: str) -> str:
        return self._op_owner.get(name, "")

    def operation(self, name: str) -> OperationSpec | None:
        mid = self._op_owner.get(name)
        return next((o for o in self.manifests[mid].operations if o.name == name), None) if mid else None

    def risky_operations(self, modules: list[str] | None = None) -> list[dict[str, str]]:
        """Operations that need approval, for the plan-approval checklist."""
        return [{"name": op.name, "module": self.manifests[mid].name, "risk": op.risk}
                for mid in (modules if modules is not None else self.active_modules())
                for op in self.manifests[mid].operations if op.risk in ("exec", "net")]

    @staticmethod
    def parse_args(raw_args: str | dict[str, Any]) -> dict[str, Any]:
        if isinstance(raw_args, dict):
            return raw_args
        try:
            value = json.loads(raw_args or "{}")
        except json.JSONDecodeError:
            return {}
        return value if isinstance(value, dict) else {}

    def call(self, name: str, raw_args: str | dict[str, Any], base: ToolContext) -> Result:
        mid = self._op_owner.get(name)
        if not mid:
            return Result.failure("tool.unknown", f"There is no tool named '{name}'.",
                                  "Use only the tools listed in this request.")
        if base.modules is not None:
            if mid not in base.modules:
                return Result.failure("tool.unavailable", f"'{name}' is not available in this project.",
                                      "Use only the tools listed in this request.")
        elif not self.is_enabled(mid):
            return Result.failure("module.disabled", f"The '{mid}' module is turned off.",
                                  "Tell the user they can enable it on the Modules page.")
        ok, why = self.health(mid)
        if not ok:
            return Result.failure("module.unavailable", f"The '{mid}' module is not ready: {why}")

        if isinstance(raw_args, dict):
            args = raw_args
        else:
            try:
                args = json.loads(raw_args or "{}")
            except json.JSONDecodeError as exc:
                return Result.failure("tool.bad_arguments",
                                      f"Arguments for '{name}' are not valid JSON ({exc.msg} at char {exc.pos}).",
                                      "Call the tool again with a valid JSON object.", retriable=True)
            if not isinstance(args, dict):
                return Result.failure("tool.bad_arguments", "Arguments must be a JSON object.", retriable=True)

        op = next(o for o in self.manifests[mid].operations if o.name == name)
        props = op.parameters.get("properties", {})
        missing = [k for k in op.parameters.get("required", []) if k not in args]
        if missing:
            return Result.failure("tool.bad_arguments", f"Missing required argument(s): {', '.join(missing)}.",
                                  f"Expected parameters: {', '.join(props)}.", retriable=True)
        args = {k: v for k, v in args.items() if k in props}  # drop invented arguments

        ctx = ToolContext(base.services, base.conversation_id, base.job_id, base.workspace, base.project_id,
                          self.module_settings(mid))
        try:
            result = getattr(self.load(mid), name)(ctx, **args)
        except PathError as exc:
            return Result.failure("path.invalid", str(exc), "Use a relative path inside the workspace.", retriable=True)
        except TypeError as exc:
            return Result.failure("tool.bad_arguments", f"Bad arguments for '{name}': {exc}", retriable=True)
        except Exception as exc:
            log.error("tool %s crashed: %s", name, traceback.format_exc())
            return Result.failure("tool.crashed", f"{type(exc).__name__}: {exc}", "This is an ALIAS bug; see logs.")
        if not isinstance(result, Result):
            return Result.failure("tool.contract", f"Tool '{name}' returned {type(result).__name__}, not Result.")
        return result

    # -- UI ---------------------------------------------------------------
    def describe(self) -> list[dict[str, Any]]:
        out = []
        for mid, m in self.manifests.items():
            ok, message = self.health(mid)
            out.append({
                "id": mid, "name": m.name, "version": m.version, "description": m.description, "kind": m.kind,
                "enabled": self.is_enabled(mid), "default_enabled": m.default_enabled, "healthy": ok,
                "health": message, "effects": m.effects, "requires": m.requires, "warning": m.warning,
                "settings": {k: {"type": s.type, "label": s.label, "value": self.module_settings(mid)[k]}
                             for k, s in m.settings.items()},
                "operations": [op.name for op in m.operations],
            })
        for mid, why in self.broken.items():
            out.append({"id": mid, "name": mid, "version": "?", "description": "", "enabled": False,
                        "healthy": False, "health": why, "effects": [], "requires": [], "warning": "",
                        "settings": {}, "operations": [], "kind": "broken", "default_enabled": False})
        return out
