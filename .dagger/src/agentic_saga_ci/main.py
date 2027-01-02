"""Closed quality and security execution for Agentic Saga."""

from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable
from dataclasses import dataclass
from typing import Final, Self

import dagger
from dagger import check, dag, field, function, object_type

PYTHON_IMAGES: Final = (
    (
        "python:3.12.12-bookworm@sha256:"
        "c0abd0758831ad99b7a29e0c1a875da9c4abb9a2e3f21e2eeb585dbcadfb6cd0"
    ),
    (
        "python:3.13.14-bookworm@sha256:"
        "8b9a8b28d9cc221c6ab5d40e9cfcd99429959f6a8f5171612a99147975ab043f"
    ),
)
UV_IMAGE: Final = (
    "ghcr.io/astral-sh/uv:0.11.32@sha256:"
    "df4cae8f3a96d175e2e5f992e597550000edbe78fdc2594d5cd8de1a217f504c"
)
NODE_IMAGE: Final = (
    "node:24.6.0-bookworm-slim@sha256:"
    "9b741b28148b0195d62fa456ed84dd6c953c1f17a3761f3e6e6797a754d9edff"
)
#: The run's `github.repository` must be exactly one of these: the canonical gainratio
#: owner, or the pre-transfer identity until the org move finishes. Exact membership,
#: never an owner or suffix pattern. There is deliberately no default to fall back on.
ALLOWED_REPOSITORIES: Final = ("gainratio/agentic-saga", "hseshadr/agentic-saga")
SOURCE_ROOT: Final = "/src"
WEB_ROOT: Final = "/src/web/flight-recorder"
RELEASE_ROOT: Final = "/src/dist/release"
FRONTEND_COVERAGE: Final = "/src/web/flight-recorder/coverage"
WEB_NODE_MODULES: Final = "/src/web/flight-recorder/node_modules"
BROWSER_CACHE: Final = "/root/.cache/ms-playwright"
QUALITY_PROOF: Final = "/src/dist/release/quality-proof.json"
BROWSER_P95: Final = "/src/dist/release/browser-p95-ms.txt"
PYTHON_LOCK_INPUTS: Final = ("pyproject.toml", "uv.lock")
DAGGER_LOCK_INPUTS: Final = (".dagger/pyproject.toml", ".dagger/uv.lock")
PIP_AUDIT_VERSION: Final = "2.10.1"
FRONTEND_LOCK_INPUTS: Final = (
    "web/flight-recorder/package.json",
    "web/flight-recorder/pnpm-lock.yaml",
    "web/flight-recorder/pnpm-workspace.yaml",
)
RUNTIME_WHEELHOUSES: Final = (
    "/src/dist/release/wheelhouses/3.12",
    "/src/dist/release/wheelhouses/3.13",
)
NODE_PATHS: Final = (
    "bin/corepack",
    "bin/node",
    "bin/npm",
    "bin/npx",
    "bin/pnpm",
    "lib/node_modules/**",
)
SHA256_PATTERN: Final = r"[0-9a-f]{64}"
ARTIFACT_NAME_PATTERN: Final = r"[A-Za-z0-9_.+-]+"
MANIFEST_ENTRY_COUNT: Final = 3
SOURCE_IGNORE_PATTERNS: Final = [
    ".git",
    ".env",
    "**/.env",
    ".env.*",
    "**/.env.*",
    "!.env.example",
    "!**/.env.example",
    "**/.netrc",
    "**/.npmrc",
    "**/.pypirc",
    "**/*.key",
    "**/*.jks",
    "**/*.p12",
    "**/*.pfx",
    "**/*.pem",
    "**/*.tfstate",
    "**/*.tfvars",
    "**/*credentials*",
    "**/*secret*",
    ".artifacts",
    ".dagger/.venv",
    ".dagger/sdk",
    ".coverage*",
    "**/.coverage*",
    ".hypothesis",
    "**/.hypothesis",
    ".mypy_cache",
    "**/.mypy_cache",
    ".pytest_cache",
    "**/.pytest_cache",
    ".ruff_cache",
    "**/.ruff_cache",
    "**/__pycache__",
    "**/node_modules",
    "**/coverage",
    "**/test-results",
    "*.tsbuildinfo",
    "**/*.tsbuildinfo",
    ".venv",
    "dist",
    "web/flight-recorder/dist",
]


@dataclass(frozen=True)
class FrontendArtifacts:
    node: dagger.Directory
    packages: dagger.Directory
    browsers: dagger.Directory
    coverage: dagger.Directory


async def _run_bounded[ResultT](
    operation: Awaitable[ResultT], semaphore: asyncio.Semaphore
) -> ResultT:
    async with semaphore:
        return await operation


async def _cancel_tasks[ResultT](tasks: tuple[asyncio.Task[ResultT], ...]) -> None:
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


async def _bounded_gather[ResultT](
    *operations: Awaitable[ResultT], limit: int = 2
) -> tuple[ResultT, ...]:
    semaphore = asyncio.Semaphore(limit)
    tasks = tuple(
        asyncio.create_task(_run_bounded(operation, semaphore)) for operation in operations
    )
    try:
        return tuple(await asyncio.gather(*tasks))
    except (Exception, asyncio.CancelledError):
        await _cancel_tasks(tasks)
        raise


def allowed_repository(repository: str) -> str:
    """Return the run's repository identity only if it is exactly allow-listed."""
    if repository not in ALLOWED_REPOSITORIES:
        allowed = ", ".join(ALLOWED_REPOSITORIES)
        message = f"{repository!r} is not an allowed agentic-saga repository ({allowed})"
        raise ValueError(message)
    return repository


async def _guard(source: dagger.Directory, commit_sha: str, repository: str) -> None:
    guard = dag.foundation().guard(source=source, repository=repository, commit_sha=commit_sha)
    await guard.sync()


async def _release_source(
    source: dagger.Directory, commit_sha: str, repository: str
) -> dagger.Directory:
    identity = allowed_repository(repository)
    await _guard(source, commit_sha, identity)
    remote = dag.git(f"https://github.com/{identity}.git")
    return remote.commit(commit_sha).tree(depth=0, include_tags=True)


async def _dependency_audit(source: dagger.Directory, commit_sha: str, repository: str) -> None:
    audit = dag.python_package().dependency_audit(
        source=source, repository=allowed_repository(repository), commit_sha=commit_sha
    )
    await audit.sync()


def _source_layer(
    base: dagger.Container, source: dagger.Directory, paths: tuple[str, ...]
) -> dagger.Container:
    return base.with_directory(SOURCE_ROOT, source, include=list(paths))


def _python_version(image: str) -> str:
    match = re.match(r"python:(\d+\.\d+)\.", image)
    if match is None:
        raise ValueError("runtime image must pin a Python version")
    return match.group(1)


def _python_dependencies(source: dagger.Directory, image: str) -> dagger.Container:
    uv = dag.container().from_(UV_IMAGE).file("/uv")
    base = dag.container().from_(image).with_file("/usr/local/bin/uv", uv)
    base = _source_layer(base, source, PYTHON_LOCK_INPUTS).with_workdir(SOURCE_ROOT)
    base = base.with_env_variable("UV_PROJECT_ENVIRONMENT", "/opt/venv")
    base = base.with_env_variable("UV_PYTHON", _python_version(image))
    return base.with_exec(
        ["uv", "sync", "--frozen", "--all-groups", "--all-extras", "--no-install-project"]
    )


def _install_project(base: dagger.Container, source: dagger.Directory) -> dagger.Container:
    complete = base.with_directory(SOURCE_ROOT, source).with_workdir(SOURCE_ROOT)
    return complete.with_exec(
        [
            "uv",
            "sync",
            "--frozen",
            "--all-groups",
            "--all-extras",
            "--offline",
            "--no-build-isolation",
            "--no-editable",
        ]
    )


def _python(source: dagger.Directory, image: str) -> dagger.Container:
    return _install_project(_python_dependencies(source, image), source)


def _node_packages(base: dagger.Container, source: dagger.Directory) -> dagger.Container:
    locked = _source_layer(base, source, FRONTEND_LOCK_INPUTS)
    locked = locked.with_workdir(WEB_ROOT).with_env_variable("CI", "1")
    locked = locked.with_exec(["corepack", "enable"])
    return locked.with_exec(["pnpm", "install", "--frozen-lockfile"])


def _with_browsers(base: dagger.Container) -> dagger.Container:
    return base.with_exec(["pnpm", "exec", "playwright", "install", "--with-deps", "chromium"])


def _node(source: dagger.Directory) -> dagger.Container:
    base = _node_packages(dag.container().from_(NODE_IMAGE), source)
    return base.with_directory(SOURCE_ROOT, source).with_workdir(WEB_ROOT)


def _frontend_dependencies(source: dagger.Directory) -> dagger.Container:
    return _with_browsers(_node_packages(dag.container().from_(NODE_IMAGE), source))


def _mount_frontend(base: dagger.Container, artifacts: FrontendArtifacts) -> dagger.Container:
    base = base.with_directory("/usr/local", artifacts.node, include=list(NODE_PATHS))
    base = base.with_directory(WEB_NODE_MODULES, artifacts.packages)
    return base.with_directory(BROWSER_CACHE, artifacts.browsers).with_workdir(WEB_ROOT)


def _release(source: dagger.Directory, image: str, frontend: FrontendArtifacts) -> dagger.Container:
    base = _mount_frontend(_python_dependencies(source, image), frontend)
    base = _source_layer(base, source, FRONTEND_LOCK_INPUTS)
    base = base.with_exec(["pnpm", "exec", "playwright", "install-deps", "chromium"])
    return _install_project(base, source)


def _artifact_builder(source: dagger.Directory) -> dagger.Container:
    return _python(source, PYTHON_IMAGES[-1]).with_exec(["uv", "run", "poe", "artifacts"])


def _frontend_builder(source: dagger.Directory, dependencies: dagger.Container) -> dagger.Container:
    complete = dependencies.with_directory(SOURCE_ROOT, source).with_workdir(WEB_ROOT)
    return complete.with_exec(["pnpm", "gate"])


def _frontend_artifacts(
    dependencies: dagger.Container, proof: dagger.Container
) -> FrontendArtifacts:
    return FrontendArtifacts(
        dependencies.directory("/usr/local"),
        dependencies.directory(WEB_NODE_MODULES),
        dependencies.directory(BROWSER_CACHE),
        proof.directory(FRONTEND_COVERAGE),
    )


def _quality_proof_command() -> list[str]:
    statement = (
        "from pathlib import Path; from scripts.quality_proof import write_quality_proof; "
        f"write_quality_proof(Path('{QUALITY_PROOF}'))"
    )
    return ["uv", "run", "python", "-c", statement]


def _measurement_command() -> list[str]:
    return [
        "uv",
        "run",
        "python",
        "scripts/measure_release.py",
        "--quality-proof",
        QUALITY_PROOF,
    ]


def _valid_manifest_line(digest: str, separator: str, name: str) -> bool:
    valid_digest = re.fullmatch(SHA256_PATTERN, digest)
    valid_name = re.fullmatch(ARTIFACT_NAME_PATTERN, name)
    return separator == "  " and valid_digest is not None and valid_name is not None


def _manifest_name(line: str) -> str:
    digest, separator, name = line.partition("  ")
    if not _valid_manifest_line(digest, separator, name):
        raise ValueError("invalid artifact manifest")
    return name


def _valid_manifest_names(names: tuple[str, ...]) -> bool:
    if len(names) != MANIFEST_ENTRY_COUNT:
        return False
    return (
        names[0].endswith(".whl")
        and names[1].endswith(".tar.gz")
        and names[2] == "runtime-requirements.txt"
    )


def _validated_manifest(contents: str) -> str:
    manifest = contents.strip()
    names = tuple(_manifest_name(line) for line in manifest.splitlines())
    if not _valid_manifest_names(names):
        raise ValueError("invalid artifact manifest")
    return manifest


async def _artifact_manifest(artifacts: dagger.Directory) -> str:
    contents = await artifacts.file("SHA256SUMS").contents()
    return _validated_manifest(contents)


def _proved_candidate(
    source: dagger.Directory,
    image: str,
    artifacts: dagger.Directory,
    frontend: FrontendArtifacts,
) -> dagger.Container:
    gated = _release(source, image, frontend).with_exec(["uv", "run", "poe", "gate"])
    candidate = gated.with_directory(RELEASE_ROOT, artifacts)
    candidate = candidate.with_exec(["uv", "run", "poe", "release-candidate"])
    proved = candidate.with_directory(FRONTEND_COVERAGE, frontend.coverage)
    proved = proved.with_exec(["bash", "scripts/run_packaged_browser_gate.sh", RELEASE_ROOT])
    return proved.with_exec(_quality_proof_command())


async def _prove_runtime(
    source: dagger.Directory,
    image: str,
    artifacts: dagger.Directory,
    frontend: FrontendArtifacts,
) -> dagger.Container:
    proved = _proved_candidate(source, image, artifacts, frontend)
    return await proved.sync()


async def _measure_runtime(proved: dagger.Container, wheelhouse: str) -> None:
    measured = proved.with_env_variable("AGENTIC_SAGA_RELEASE_ARTIFACTS", RELEASE_ROOT)
    measured = measured.with_env_variable("AGENTIC_SAGA_RELEASE_WHEELHOUSE", wheelhouse)
    await measured.with_exec(_measurement_command()).sync()


async def _shared_outputs(
    source: dagger.Directory,
) -> tuple[dagger.Directory, FrontendArtifacts]:
    artifact_builder = _artifact_builder(source)
    dependencies = _frontend_dependencies(source)
    frontend_builder = _frontend_builder(source, dependencies)
    await _bounded_gather(artifact_builder.sync(), frontend_builder.sync())
    artifacts = artifact_builder.directory(RELEASE_ROOT)
    return artifacts, _frontend_artifacts(dependencies, frontend_builder)


async def _browser_p95(candidate: dagger.Container) -> str:
    value = (await candidate.file(BROWSER_P95).contents()).strip()
    if not re.fullmatch(r"\d+\.\d+", value):
        raise ValueError("packaged browser gate produced no valid p95 measurement")
    return value


async def _runtime_matrix(
    source: dagger.Directory, artifacts: dagger.Directory, frontend: FrontendArtifacts
) -> tuple[str, ...]:
    lanes = tuple(zip(PYTHON_IMAGES, RUNTIME_WHEELHOUSES, strict=True))
    operations = (_prove_runtime(source, image, artifacts, frontend) for image, _ in lanes)
    candidates = await _bounded_gather(*operations, limit=2)
    for candidate, (_, wheelhouse) in zip(candidates, lanes, strict=True):
        await _measure_runtime(candidate, wheelhouse)
    measurements = [
        f"{wheelhouse.rsplit('/', 1)[-1]}={await _browser_p95(candidate)}"
        for candidate, (_, wheelhouse) in zip(candidates, lanes, strict=True)
    ]
    return tuple(measurements)


def _dagger_dependency_audit(source: dagger.Directory) -> dagger.Container:
    uv = dag.container().from_(UV_IMAGE).file("/uv")
    base = dag.container().from_(PYTHON_IMAGES[-1]).with_file("/usr/local/bin/uv", uv)
    base = _source_layer(base, source, DAGGER_LOCK_INPUTS).with_workdir(f"{SOURCE_ROOT}/.dagger")
    exported = base.with_exec(
        [
            "uv",
            "export",
            "--frozen",
            "--all-groups",
            "--no-emit-project",
            "--no-emit-local",
            "--no-hashes",
            "--format",
            "requirements.txt",
            "--output-file",
            "/dagger-requirements.txt",
        ]
    )
    return exported.with_exec(
        [
            "uv",
            "tool",
            "run",
            f"pip-audit=={PIP_AUDIT_VERSION}",
            "--requirement",
            "/dagger-requirements.txt",
        ]
    )


def _module_gate(source: dagger.Directory) -> dagger.Container:
    """Run this module's own gate. Its tests need the bindings only the engine generates."""
    sdk = dag.current_module().source().directory("sdk")
    base = _python(source, PYTHON_IMAGES[-1]).with_directory(f"{SOURCE_ROOT}/.dagger/sdk", sdk)
    base = base.with_workdir(f"{SOURCE_ROOT}/.dagger")
    base = base.without_env_variable("UV_PROJECT_ENVIRONMENT")
    return base.with_exec(["uv", "run", "--frozen", "--all-extras", "poe", "gate"])


@object_type
class AgenticSaga:
    """Run Agentic Saga's fixed repository-owned verification commands."""

    source: dagger.Directory = field()

    @classmethod
    def create(cls, workspace: dagger.Workspace) -> Self:
        """Own the source: the engine-detected workspace, never a caller directory."""
        instance = cls.__new__(cls)
        instance.source = workspace.directory("/", exclude=SOURCE_IGNORE_PATTERNS)
        return instance

    @function
    @check
    async def ci(self, commit_sha: str, repository: str) -> str:
        """Run guarded Temporal, frontend, and measured release gates."""
        verified = await _release_source(self.source, commit_sha, repository)
        await _module_gate(verified).sync()
        artifacts, frontend = await _shared_outputs(verified)
        measurements = await _runtime_matrix(verified, artifacts, frontend)
        manifest = await _artifact_manifest(artifacts)
        browsers = ", ".join(measurements)
        return (
            "Agentic Saga canonical Dagger gate passed\n"
            f"packaged browser fresh-navigation p95 ms: {browsers}\n"
            f"SHA256SUMS\n{manifest}"
        )

    @function
    async def security(self, commit_sha: str, repository: str) -> str:
        """Run guarded locked Python and frontend dependency audits."""
        verified = await _release_source(self.source, commit_sha, repository)
        await _dependency_audit(verified, commit_sha, repository)
        await _dagger_dependency_audit(verified).sync()
        await _node(verified).with_exec(["pnpm", "audit"]).sync()
        return "Agentic Saga dependency audits passed (root, Dagger lock, and npm)"
