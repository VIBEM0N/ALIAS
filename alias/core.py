"""Builds ALIAS's service graph once, the same way for the server and the worker."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from alias.agent import Agent
from alias.artifacts import ArtifactRegistry
from alias.brain import Brain
from alias.config import Settings
from alias.db import Store
from alias.embeddings import Embedder
from alias.hardware import Hardware
from alias.llm import ModelClient
from alias.modules import ModuleRegistry, Services
from alias.campaigns import Campaigns
from alias.projects import Projects
from alias.rea import Rea
from alias.runtime import Runtime
from alias.skills import SkillLibrary


@dataclass
class Core:
    store: Store
    data_root: Path
    get_settings: Callable[[], Settings]
    client_factory: Callable[[str], ModelClient]
    artifacts: ArtifactRegistry
    embedder: Embedder
    brain: Brain
    registry: ModuleRegistry
    agent: Agent
    projects: Projects
    runtime: Runtime
    rea: Rea
    campaigns: Campaigns | None = None


def build_core(store: Store, data_root: Path, get_settings: Callable[[], Settings],
               client_factory: Callable[[str], ModelClient] = ModelClient, git_exe: str | None = "auto",
               runtime: Runtime | None = None, rea: Rea | None = None) -> Core:
    data_root = Path(data_root)
    runtime = runtime or Runtime(get_settings, Hardware(), client_factory=client_factory)
    rea = rea or Rea(store, data_root, get_settings)
    artifacts = ArtifactRegistry(store, data_root)
    embedder = Embedder(get_settings, client_factory, runtime)
    brain = Brain(data_root / "vault", store, git_exe=git_exe, embedder=embedder)
    services = Services(store, artifacts, brain, get_settings, rea=rea)
    registry = ModuleRegistry(services)
    services.skills = SkillLibrary(brain, module_enabled=registry.is_enabled)
    agent = Agent(store, registry, artifacts, brain, get_settings, client_factory, runtime)
    projects = Projects(store, agent, get_settings, client_factory, rea=rea)
    return Core(store, data_root, get_settings, client_factory, artifacts, embedder, brain, registry, agent,
                projects, runtime, rea, Campaigns(store, projects, rea))
