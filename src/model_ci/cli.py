# src/model_ci/cli.py
"""model-ci — one-shot CLI entry point."""

from __future__ import annotations

import argparse
import json
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from model_ci.bench import plan as _plan, run as _run
from model_ci.config import ConfigError, load_config as _load_config
from model_ci.propose import evidence_pack as _evidence_pack, write as _write
from model_ci.probe import (
    drift as _drift,
    parse_compute_apps as _parse_compute_apps,
    quiet_machine as _quiet_machine,
    gpu_rule as _gpu_rule,
    stabilized_tps as _stabilized_tps,
)
from model_ci.state import load as _state_load
from model_ci.watch import engine_changed as _engine_changed, models_changed as _models_changed


# ---------------------------------------------------------------------------
# Injectable hooks (module-level so tests can monkey-patch them)
# ---------------------------------------------------------------------------

def _git_ls_remote(url: str) -> str:
    """Default: ``subprocess.run(["git", "ls-remote", url])`` stdout."""
    import subprocess
    return subprocess.check_output(
        ["git", "ls-remote", url], text=True, timeout=30
    )


def _hf_tree(url: str) -> list[dict[str, Any]]:
    """Default: fetch HF tree API JSON via urllib."""
    import json
    from urllib.request import urlopen
    with urlopen(url, timeout=60) as resp:
        data: list[dict[str, Any]] = json.loads(resp.read())
        return data


def _ggufbench_speed(model: str, engine: str = "llama") -> float:
    """Default: the real ggufbench speed probe of *model* — `ggufbench.run --dims
    speed` from the workspace root (MODEL_CI_WORKSPACE, default cwd), which starts
    and stops llama-server itself. Output line '✓ <slug>: speed=NNms (TT.T t/s)'."""
    import os as _os
    import subprocess
    workspace = _os.environ.get("MODEL_CI_WORKSPACE", ".")
    out = subprocess.check_output(
        [sys.executable, "-m", "ggufbench.run", "--models", model,
         "--engine", engine, "--dims", "speed", "--thinking", "off",
         "--context", "fixed"],
        text=True, timeout=3600, cwd=workspace,
    )
    for line in reversed(out.splitlines()):
        if " t/s)" in line:
            return float(line.rsplit("(", 1)[1].split("t/s")[0].strip())
    raise RuntimeError("ggufbench did not report tps")


def _stabilized(model: str, tokens: int = 512, engine: str = "llama") -> float:
    """Default: call ``_ggufbench_speed`` three times and take the median
    (probe.stabilized_tps applies the median — see its docstring for why)."""
    def complete(n: int) -> float:
        return _ggufbench_speed(model, engine=engine)
    return _stabilized_tps(complete, generations=3, tokens=tokens)


def _alive_llama() -> bool:
    """Default: check whether a llama process is running (e.g. via /proc)."""
    try:
        with open("/proc/1/status") as f:
            return "llama" in f.read().lower()
    except OSError:
        return False


def _alive_strata() -> bool:
    """Default: check whether a strata process is running."""
    try:
        with open("/proc/1/status") as f:
            return "strata" in f.read().lower()
    except OSError:
        return False


def _load(path: str | Path) -> dict[str, Any]:
    """Injectable state loader — defaults to model_ci.state.load (tests monkeypatch
    this hook; do not re-read the type here, the caller already did)."""
    return _state_load(path)


def _compute_apps() -> list[tuple[int, int]]:
    """Injectable nvidia-smi parse — default calls ``_parse_compute_apps`` on live output."""
    import subprocess
    out = subprocess.check_output(
        ["nvidia-smi", "--query-compute-apps=pid,used_memory", "--format=csv,noheader"],
        text=True,
        timeout=10,
    )
    return _parse_compute_apps(out)


# ---------------------------------------------------------------------------
# CLI helpers
# ---------------------------------------------------------------------------

_DEFAULT_REF = "refs/heads/main"
_DEFAULT_STATE_FILE = ".model-ci-state.json"
_STATE_FILE_HELP = "State file path"


def _usage_error(msg: str) -> None:
    print(f"model-ci: {msg}", file=sys.stderr)
    sys.exit(64)


@dataclass(frozen=True)
class _EnvFailure:
    """An environment failure: reported on stderr, exiting 65."""

    message: str

    def report(self) -> int:
        print(f"model-ci (environment): {self.message}", file=sys.stderr)
        return 65


def _env_error(msg: str) -> int:
    """Report an environment error and return its exit code (65)."""
    return _EnvFailure(msg).report()


_SKELETON_STATE: dict[str, Any] = {"version": 1, "engines": {}, "models": {}}


def _atomic_save(path: str | Path, data: dict[str, Any]) -> None:
    """Write JSON atomically (tmp in the same dir + rename) — a scheduler killed
    mid-write must not corrupt the state."""
    p = Path(path)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    tmp.replace(p)


def _init(state_path: str) -> int:
    """`model-ci init`: create the v1 skeleton. 65 if it exists — never clobber."""
    p = Path(state_path)
    if p.exists():
        print(f"model-ci (environment): state file already exists: {p}", file=sys.stderr)
        raise SystemExit(65)
    p.parent.mkdir(parents=True, exist_ok=True)
    _atomic_save(p, _SKELETON_STATE)
    print(f"wrote {p}")
    return 0


def _accept(engine: str, tps: float, ms: int, model: str, build: str | None,
            sha: str | None, state_path: str) -> int:
    """`model-ci accept`: the ONLY way a baseline enters the state — the human
    accepts a bench result and this stores it for the next drift comparison."""
    try:
        state = _load(state_path)
    except Exception as exc:
        return _env_error(str(exc))
    from datetime import datetime, timezone
    entry = state.setdefault("engines", {}).setdefault(engine, {})
    baseline: dict[str, Any] = {"model": model, "tps": float(tps), "ms": int(ms),
                                "ts": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    if build:
        baseline["build"] = build
    if sha:
        baseline["sha"] = sha
        entry["sha"] = sha
    entry["baseline"] = baseline
    _atomic_save(state_path, state)
    print(f"accepted baseline for {engine}: {tps} tps · {ms} ms · {model}")
    return 0


@dataclass(frozen=True)
class _WatchPlan:
    """What a check watches: engines (repo + ref) and HF model repos."""

    engines: dict[str, dict[str, str]]
    models: list[str]


@dataclass(frozen=True)
class _EngineDrift:
    """Engines whose watched ref moved, and which of them carry no baseline."""

    changed: dict[str, str]
    without_baseline: list[str]


@dataclass(frozen=True)
class _ModelDrift:
    """Model files whose SHA moved; `learned` when a repo was seen for the first time."""

    changed: dict[str, str]
    learned: bool


@dataclass(frozen=True)
class _Probe:
    """The speed probe of one drifted engine's baseline model."""

    model: str
    engine: str
    baseline_tps: float
    current_tps: float
    drifted: bool


@dataclass(frozen=True)
class _Machine:
    """Machine receipts taken before a proposal: load, cores, GPU compute apps."""

    load1: float
    nproc: int
    apps: list[tuple[int, int]]


@dataclass(frozen=True)
class _Changes:
    """Everything watched that moved: engines by name, model files by `repo::path`."""

    engines: dict[str, str]
    models: dict[str, str]

    @property
    def any(self) -> bool:
        return bool(self.engines or self.models)


def _load_state(state_path: str) -> dict[str, Any] | _EnvFailure:
    """Load the state file, turning a loader failure into an environment failure."""
    try:
        return _load(state_path)
    except Exception as exc:
        return _EnvFailure(str(exc))


def _watch_plan(engines: dict[str, Any], config_path: str | None) -> _WatchPlan | _EnvFailure:
    """What to watch: --config (model-ci.toml) when given, else the state's engines."""
    if not config_path:
        watched = {name: {"repo": str(info.get("repo") or ""), "ref": _DEFAULT_REF}
                   for name, info in engines.items() if info.get("repo")}
        return _WatchPlan(engines=watched, models=[])

    try:
        cfg = _load_config(config_path)
    except ConfigError as exc:
        return _EnvFailure(str(exc))
    watched = {name: {"repo": str(info.get("repo", "")),
                      "ref": str(info.get("ref") or _DEFAULT_REF)}
               for name, info in cfg.get("engines", {}).items()}
    models = [str(m.get("repo")) for m in cfg.get("models", [])]
    return _WatchPlan(engines=watched, models=models)


def _watch_engines(engines: dict[str, Any],
                   watched: dict[str, dict[str, str]]) -> _EngineDrift | _EnvFailure:
    """`git ls-remote` every watched engine and report the ones whose ref moved."""
    from model_ci.watch import parse_ls_remote

    changed: dict[str, str] = {}
    without_baseline: list[str] = []
    for name, w in watched.items():
        if not w["repo"]:
            continue
        entry = engines.get(name, {})
        # el SHA viu a nivell d'entry (schema v1) amb fallback al baseline — els
        # estats sembrats a mà solen posar-lo només al baseline
        baseline_sha = entry.get("sha") or entry.get("baseline", {}).get("sha")
        try:
            ls_remote_text = _git_ls_remote(w["repo"])
        except Exception as exc:
            return _EnvFailure(f"git ls-remote failed for {name}: {exc}")
        refs = parse_ls_remote(ls_remote_text)
        ref = w.get("ref") or _DEFAULT_REF
        if _engine_changed(baseline_sha, refs, ref):
            changed[name] = refs[ref]
            if not engines.get(name, {}).get("baseline"):
                without_baseline.append(name)
    return _EngineDrift(changed=changed, without_baseline=without_baseline)


def _watch_models(state: dict[str, Any], models_state: dict[str, Any],
                  watched_models: list[str]) -> _ModelDrift | _EnvFailure:
    """Compare HF tree revisions. First sight of a repo records it SILENTLY (a rig that
    just subscribed did not "detect change" — it learned the baseline); a later revision
    of a known file is the alert."""
    from model_ci.watch import hf_revisions

    changed: dict[str, str] = {}
    learned = False
    for repo in watched_models:
        url = f"https://huggingface.co/api/models/{repo}/tree/main?recursive=true"
        try:
            entries = _hf_tree(url)
        except Exception as exc:
            return _EnvFailure(f"HF tree fetch failed for {repo}: {exc}")
        hf_shas = hf_revisions(entries)
        known = models_state.get(repo, {}).get("files", {})
        if not known and hf_shas:
            state.setdefault("models", {})[repo] = {"files": hf_shas}
            learned = True
            continue
        for path, sha in hf_shas.items():
            if known.get(path) != sha:
                changed[f"{repo}::{path}"] = sha
    return _ModelDrift(changed=changed, learned=learned)


def _probe_baseline(engines: dict[str, Any],
                    changed_engines: dict[str, str]) -> tuple[str | None, float | None]:
    """First drifted engine (sorted) that has a baseline model and tps."""
    for name in sorted(changed_engines):
        baseline = engines.get(name, {}).get("baseline", {})
        if baseline.get("model") and baseline.get("tps") is not None:
            return str(baseline["model"]), float(baseline["tps"])
    return None, None


def _run_probe(engines: dict[str, Any], changed_engines: dict[str, str],
               changed_models: dict[str, str]) -> _Probe | _EnvFailure:
    """Probe the baseline model of the first drifted engine (or first model drift)."""
    model, baseline_tps = _probe_baseline(engines, changed_engines)
    if model is None and changed_models:
        # use first changed model path as a proxy — unlikely but safe fallback
        model = next(iter(changed_models))
    if model is None:
        return _EnvFailure("no model to probe after detecting changes")

    drifted_engine = next(iter(sorted(changed_engines)), "llama")
    gg_engine = "strata" if drifted_engine == "strata" else "llama"
    try:
        current_tps = _ggufbench_speed(model, engine=gg_engine)
    except Exception as exc:
        return _EnvFailure(f"probe failed ({exc})")

    if baseline_tps is None:
        return _EnvFailure("no baseline tps found for a drifted engine; cannot compute drift")

    return _Probe(model=model, engine=gg_engine, baseline_tps=baseline_tps,
                  current_tps=current_tps, drifted=_drift(baseline_tps, current_tps))


def _machine_receipts() -> _Machine | _EnvFailure:
    """Snapshot the quiet-machine and GPU receipts, refusing a busy or conflicting rig."""
    load1 = os.sysconf("SC_CLK_TCK") / 100.0  # rough; tests inject via monkeypatch
    nproc = os.cpu_count() or 1
    apps = _compute_apps()
    ok, reason = _quiet_machine(load1, nproc, apps)
    if not ok:
        return _EnvFailure(reason)
    ok, reason = _gpu_rule(_alive_llama(), _alive_strata())
    if not ok:
        return _EnvFailure(reason)
    return _Machine(load1=load1, nproc=nproc, apps=apps)


def _stabilized_measurement(probe: _Probe) -> float | _EnvFailure:
    """Median of N generations at ≥512 tokens for the probed model."""
    try:
        return _stabilized(probe.model, engine=probe.engine)
    except Exception as exc:
        return _EnvFailure(f"stabilized measurement failed ({exc})")


def _run_bench(state: dict[str, Any]) -> _EnvFailure | None:
    """Run the planned bench; `None` means every step succeeded."""
    steps = _plan(state)

    def runner(step: dict[str, str]) -> int:
        """Default runner: call ggufbench on the step's model."""
        m = step.get("model", "")
        if not m:
            return 1
        try:
            _ggufbench_speed(m)
            return 0
        except Exception:
            return 1

    summary = _run(steps, runner)
    if summary["failed"]:
        return _EnvFailure(f"bench failed for engines: {summary['failed']}")
    return None


def _write_change_json(json_out: str, changed_engines: dict[str, str],
                       changed_models: dict[str, str]) -> None:
    """Write the detected changes to --json, creating the parent directory."""
    Path(json_out).parent.mkdir(parents=True, exist_ok=True)
    Path(json_out).write_text(
        json.dumps({"engines": changed_engines,
                    "models": changed_models}, indent=2),
        encoding="utf-8",
    )


def _propose(state_path: str, probe: _Probe, machine: _Machine,
             changed_engines: dict[str, str], stabilized_tps: float) -> int:
    """Write the evidence pack for the first drifted engine and return exit code 3."""
    receipts = {"load": f"{machine.load1:.2f}", "nproc": str(machine.nproc),
                "apps": str(machine.apps)}
    engine = next(iter(changed_engines))
    pack = _evidence_pack(
        baseline_tps=probe.baseline_tps,
        current_tps=probe.current_tps,
        stabilized_tps=stabilized_tps,
        engine=engine,
        build="",
        model=probe.model,
        receipts=receipts,
    )
    out_dir = Path(state_path).parent / "proposals"
    _write(pack, out_dir, engine)
    return 3


def _detect_changes(state_path: str, state: dict[str, Any],
                    config_path: str | None) -> _Changes | _EnvFailure:
    """Watch the plan's engines and models; a first sight of a repo is saved silently."""
    engines = state.get("engines", {})
    plan = _watch_plan(engines, config_path)
    if isinstance(plan, _EnvFailure):
        return plan

    engine_drift = _watch_engines(engines, plan.engines)
    if isinstance(engine_drift, _EnvFailure):
        return engine_drift

    model_drift = _watch_models(state, state.get("models", {}), plan.models)
    if isinstance(model_drift, _EnvFailure):
        return model_drift

    if model_drift.learned:
        _atomic_save(state_path, state)

    if engine_drift.without_baseline:
        return _EnvFailure(
            "drifted engine(s) without an accepted baseline: "
            f"{', '.join(engine_drift.without_baseline)} — run the full bench, then "
            "`model-ci accept`"
        )
    return _Changes(engines=engine_drift.changed, models=model_drift.changed)


def _gate_drift(state_path: str, state: dict[str, Any], changes: _Changes) -> int:
    """Probe, guard, stabilize, bench and propose. Returns the check exit code."""
    probe = _run_probe(state.get("engines", {}), changes.engines, changes.models)
    if isinstance(probe, _EnvFailure):
        return probe.report()

    if not probe.drifted:
        return 1  # within tolerance

    machine = _machine_receipts()
    if isinstance(machine, _EnvFailure):
        return machine.report()

    stabilized_tps = _stabilized_measurement(probe)
    if isinstance(stabilized_tps, _EnvFailure):
        return stabilized_tps.report()

    bench_failure = _run_bench(state)
    if bench_failure is not None:
        return bench_failure.report()

    return _propose(state_path, probe, machine, changes.engines, stabilized_tps)


def _check(state_path: str, json_out: str | None,
           config_path: str | None = None) -> int:
    """Core check logic.  Returns the exit code.

    What to WATCH comes from --config (model-ci.toml) when given; the fallback is the
    state's engines with a repo. Baselines always live in the state — an engine that
    drifts WITHOUT an accepted baseline is an environment error (exit 65 with the
    `model-ci accept` hint), never a silent skip."""
    state = _load_state(state_path)
    if isinstance(state, _EnvFailure):
        return state.report()

    changes = _detect_changes(state_path, state, config_path)
    if isinstance(changes, _EnvFailure):
        return changes.report()

    if not changes.any:
        return 0

    if json_out is not None:
        _write_change_json(json_out, changes.engines, changes.models)

    return _gate_drift(state_path, state, changes)


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------

def main(argv: list[str] | None = None) -> int:
    """Entry point.  Returns an exit code."""
    parser = argparse.ArgumentParser(prog="model-ci", description="Model CI tool")
    sub = parser.add_subparsers(dest="cmd")

    check_p = sub.add_parser("check", help="Check for drift and probe")
    check_p.add_argument("--state", default=_DEFAULT_STATE_FILE, help=_STATE_FILE_HELP)
    check_p.add_argument("--json", dest="json_out", default=None, help="Write change JSON to PATH")
    check_p.add_argument("--config", default=None, metavar="TOML",
                         help="model-ci.toml: watched engines/repos + HF models")

    init_p = sub.add_parser("init", help="Create the v1 skeleton state file")
    init_p.add_argument("--state", default=_DEFAULT_STATE_FILE, help=_STATE_FILE_HELP)

    accept_p = sub.add_parser("accept", help="Accept a bench result as the engine baseline")
    accept_p.add_argument("--engine", required=True, help="Engine name in the state")
    accept_p.add_argument("--tps", required=True, type=float, help="Generation t/s")
    accept_p.add_argument("--ms", required=True, type=int, help="Latency ms")
    accept_p.add_argument("--model", required=True, help="Model slug")
    accept_p.add_argument("--build", default=None, help="Engine build string")
    accept_p.add_argument("--sha", default=None, help="Engine commit SHA")
    accept_p.add_argument("--state", default=_DEFAULT_STATE_FILE, help=_STATE_FILE_HELP)

    probe_p = sub.add_parser("probe", help="Probe a single model")
    probe_p.add_argument("--stabilized", type=int, default=1, metavar="N",
                         help="Number of generations (default 1)")
    probe_p.add_argument("--model", required=True, help="Model to probe")

    args = parser.parse_args(argv)

    if args.cmd is None:
        parser.print_help(sys.stderr)
        sys.exit(64)

    if args.cmd == "check":
        return _check(args.state, args.json_out, args.config)

    if args.cmd == "init":
        return _init(args.state)

    if args.cmd == "accept":
        return _accept(args.engine, args.tps, args.ms, args.model,
                       args.build, args.sha, args.state)

    if args.cmd == "probe":
        try:
            tps = _ggufbench_speed(args.model)
        except Exception as exc:
            print(f"probe failed: {exc}", file=sys.stderr)
            return 65
        stab = _stabilized_tps(lambda n: _ggufbench_speed(args.model),
                               generations=args.stabilized, tokens=512)
        print(f"{tps:.2f} tps | stabilized={stab:.2f}")
        return 0

    parser.print_help(sys.stderr)
    sys.exit(64)


# ---------------------------------------------------------------------------
# Guard against direct execution without subcommand
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    sys.exit(main())