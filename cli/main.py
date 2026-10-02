"""Command-line interface entry point for evalrun."""

import argparse
import json
import logging
import os
import re
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Optional

# Suppress unconfigured Langfuse initialization warning logs
if not os.environ.get("LANGFUSE_PUBLIC_KEY"):
    logging.getLogger("langfuse").setLevel(logging.ERROR)

from cli.calibration import (
    generate_calibration_command,
    harvest_calibration_command,
    label_calibration_command,
)
from cli.formatter import format_terminal_summary, redact_credentials
from cli.power import add_power_parser, power_command
from cli.resolver import resolve_agent
from framework.evaluation.runner import BenchmarkRunner
from framework.llms.openai_compatible import OpenAICompatibleLLM
from framework.models import EvaluationResult
from cli.progress import run_with_progress
from agents.auditor import IndependentBudgetAuditor


_API_KEY_VALUE = re.compile(r"(--[\w-]*api-key)(=|\s+)(\S+)")


class RedactingArgumentParser(argparse.ArgumentParser):
    """ArgumentParser whose error messages never echo an API key value.

    argparse repeats unrecognized arguments verbatim, so a mistyped flag next
    to --api-key would otherwise print the key to the terminal and CI logs.
    """

    def error(self, message: str):
        super().error(_API_KEY_VALUE.sub(r"\1\2[REDACTED]", message))


def create_parser() -> argparse.ArgumentParser:
    """Creates the argparse parser for evalrun CLI."""
    main_description = (
        "EvalRun: Local evaluation & regression testing toolkit for tool-using AI agents.\n\n"
        "Quick Start Commands:\n"
        "  evalrun demo                     Replay a real recorded evaluation offline, no API key required\n"
        "  evalrun ui                       Launch the local guided browser UI\n"
        "  evalrun run -s scenario.md -a agents.travel:TravelPlanningAgent -m gpt-5.6-terra\n"
    )

    main_epilog = (
        "Exit Codes:\n"
        "  0  Success          All scenarios passed quality thresholds, auditor gate, and baseline checks.\n"
        "  1  Release Blocked  Evaluation failed, auditor gate blocked, or baseline score regressed.\n"
        "  2  Runtime Error    Invalid configuration, missing scenario file, or broken agent import.\n\n"
        "For detailed usage on any command, run: evalrun <command> --help\n"
    )

    parser = RedactingArgumentParser(
        prog="evalrun",
        description=main_description,
        epilog=main_epilog,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    subparsers = parser.add_subparsers(dest="command", help="Command to execute")

    run_description = (
        "Run evaluation & regression testing on a benchmark scenario file (.md) or suite directory.\n\n"
        "Agent Specifiers (--agent / -a):\n"
        "  Built-in agent:       agents.travel:TravelPlanningAgent\n"
        "  Custom Python agent:  my_module.agent:MyAgent (must implement run(prompt) -> AgentOutput or str)\n"
        "  HTTP REST endpoint:   http://localhost:8080/predict\n"
        "  CLI Binary command:   cli:python my_agent_script.py\n\n"
        "Model Endpoint Options:\n"
        "  Hosted OpenAI model:  --model gpt-5.6-terra --base-url https://api.openai.com/v1\n"
        "  Local model server:   --model qwen2.5-72b-instruct --base-url http://localhost:8000/v1 --api-key EMPTY\n\n"
        "Target Model vs. Judge Model:\n"
        "  Target Model (--model):       The LLM powering the agent under evaluation.\n"
        "  Judge Model (--judge-model):   The LLM evaluating output quality against rubrics (defaults to target model).\n"
    )

    run_epilog = (
        "Examples:\n"
        "  # 1. Run built-in agent with hosted model:\n"
        "  evalrun run --scenario evals/scenarios/travel-agent/budget-constrained-itinerary.md \\\n"
        "              --agent agents.travel:TravelPlanningAgent \\\n"
        "              --model gpt-5.6-terra\n\n"
        "  # 2. Run custom Python agent with local model server:\n"
        "  evalrun run --scenario evals/scenarios/travel-agent/budget-constrained-itinerary.md \\\n"
        "              --agent my_package.my_agent:MyAgent \\\n"
        "              --model qwen2.5-72b-instruct \\\n"
        "              --base-url http://localhost:8000/v1 \\\n"
        "              --api-key EMPTY\n\n"
        "  # 3. Run HTTP agent endpoint:\n"
        "  evalrun run --scenario evals/scenarios/travel-agent/budget-constrained-itinerary.md \\\n"
        "              --agent http://localhost:8080/predict \\\n"
        "              --model gpt-5.6-terra\n\n"
        "  # 4. Run CLI agent command:\n"
        "  evalrun run --scenario evals/scenarios/travel-agent/budget-constrained-itinerary.md \\\n"
        "              --agent 'cli:python my_agent_script.py' \\\n"
        "              --model gpt-5.6-terra\n\n"
        "  # 5. Run evaluation with baseline regression check:\n"
        "  evalrun run --scenario evals/scenarios/travel-agent/budget-constrained-itinerary.md \\\n"
        "              --agent agents.travel:TravelPlanningAgent \\\n"
        "              --model gpt-5.6-terra \\\n"
        "              --baseline eval_results/prior_run\n"
    )

    run_parser = subparsers.add_parser(
        "run",
        help="Run evaluation on a scenario or suite",
        description=run_description,
        epilog=run_epilog,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )

    # Configuration file flag
    run_parser.add_argument(
        "--config",
        "-c",
        type=str,
        default=None,
        help="Path to a JSON or TOML run configuration file",
    )

    # Mutually exclusive input selection
    input_group = run_parser.add_mutually_exclusive_group(required=False)
    input_group.add_argument(
        "--scenario",
        "-s",
        type=str,
        help="Path to a single benchmark scenario markdown file (.md)",
    )
    input_group.add_argument(
        "--suite",
        type=str,
        help="Path to a suite directory containing benchmark scenario files (.md)",
    )

    # Agent configuration
    run_parser.add_argument(
        "--agent",
        "-a",
        type=str,
        default=None,
        help="Python agent import specifier (e.g. 'agents.travel:TravelPlanningAgent')",
    )

    # Target model endpoint flags
    run_parser.add_argument(
        "--model",
        "-m",
        type=str,
        default=None,
        help="Target agent model identifier (e.g. 'qwen2.5-72b-instruct', 'gpt-5.6-terra')",
    )
    run_parser.add_argument(
        "--base-url",
        type=str,
        default="https://api.openai.com/v1",
        help="OpenAI-compatible endpoint URL for target agent (e.g. 'http://localhost:8000/v1')",
    )
    run_parser.add_argument(
        "--api-key",
        type=str,
        default=None,
        help="API key for target model (defaults to OPENAI_API_KEY env or 'EMPTY')",
    )

    # Judge model endpoint flags
    run_parser.add_argument(
        "--judge-model",
        type=str,
        default=None,
        help="Judge model identifier (defaults to target --model if unspecified)",
    )
    run_parser.add_argument(
        "--judge-base-url",
        type=str,
        default=None,
        help="Judge OpenAI-compatible base URL (defaults to target --base-url if unspecified)",
    )
    run_parser.add_argument(
        "--judge-api-key",
        type=str,
        default=None,
        help="Judge API key (defaults to target --api-key if unspecified)",
    )

    # Optional independent auditor endpoint flags
    run_parser.add_argument(
        "--auditor-model",
        type=str,
        default=None,
        help="Independent auditor model; omitted to disable the auditor gate",
    )
    run_parser.add_argument(
        "--auditor-base-url",
        type=str,
        default=None,
        help="Auditor OpenAI-compatible endpoint (defaults to judge endpoint)",
    )
    run_parser.add_argument(
        "--auditor-api-key",
        type=str,
        default=None,
        help="Auditor API key (defaults to judge API key)",
    )

    # Output, Baseline & Verification flags
    run_parser.add_argument(
        "--baseline",
        type=str,
        default=None,
        help="Path to a baseline manifest.json file or directory from a prior run for regression comparison",
    )
    run_parser.add_argument(
        "--max-regression",
        type=float,
        default=None,
        help="Maximum allowed overall score drop before release is blocked (default: 5.0)",
    )
    run_parser.add_argument(
        "--max-dimension-regression",
        type=float,
        default=None,
        help="Maximum allowed per-dimension score drop before release is blocked (default: 10.0)",
    )
    run_parser.add_argument(
        "--regression-mode",
        choices=["simple", "statistical"],
        default=None,
        help="Baseline gate: 'simple' blocks on any drop beyond --max-regression; 'statistical' "
             "blocks only when the 95%% interval of the drop excludes zero and the drop exceeds "
             "--max-regression (needs --trials 2+ in both runs). Default: simple",
    )
    run_parser.add_argument(
        "--trials",
        type=int,
        default=None,
        help="Run each scenario N times and report pass rate and score with 95%% intervals, plus latency p50/p95 (default: 1)",
    )
    run_parser.add_argument(
        "--ground-truth",
        type=str,
        default=None,
        help="Path to domain knowledge base JSON for factual claim verification",
    )
    run_parser.add_argument(
        "--output",
        "-o",
        type=str,
        default=None,
        help="Output directory path for reports, traces, and manifest",
    )
    # UI Subcommand
    ui_parser = subparsers.add_parser("ui", help="Start guided local UI web server")
    ui_parser.add_argument("--host", type=str, default="127.0.0.1", help="Host address for local UI server (default: 127.0.0.1)")
    ui_parser.add_argument("--port", type=int, default=8501, help="Port number for local UI server (default: 8501)")

    demo_parser = subparsers.add_parser("demo", help="Replay a real recorded evaluation offline, without an API key")
    demo_parser.add_argument("--output", type=str, default="results/demo", help="Directory for demo artifacts")

    init_parser = subparsers.add_parser(
        "init",
        help="Initialize a new evaluation workspace directory",
        description="Scaffold a new evaluation directory containing scenario.md, evalrun.json, and README.md.",
    )
    init_parser.add_argument(
        "name",
        type=str,
        nargs="?",
        default="my-evaluation",
        help="Directory name to create (default: 'my-evaluation')",
    )

    validate_parser = subparsers.add_parser(
        "validate",
        help="Validate a benchmark scenario markdown file",
        description="Validate scenario frontmatter, required section headers, evaluation profile, and dimensions.",
    )
    validate_parser.add_argument(
        "scenario",
        type=str,
        help="Path to scenario benchmark markdown file (.md)",
    )

    doctor_parser = subparsers.add_parser(
        "doctor",
        help="Check environment diagnostics, API keys, endpoint reachability, and permissions",
        description="Run system diagnostic checks for Python, EvalRun, API keys, endpoints, and write access.",
    )

    add_power_parser(subparsers)

    harvest_parser = subparsers.add_parser(
        "harvest-calibration",
        help="Harvest unique unlabeled calibration cases from retained eval outputs",
        description=(
            "Copy distinct travel and support-triage agent outputs into evals/calibration/. "
            "Does not call an LLM and does not write human labels."
        ),
    )
    harvest_parser.add_argument(
        "--results",
        type=str,
        default="results",
        help="Directory of retained eval artifacts (default: results)",
    )
    harvest_parser.add_argument(
        "--scenarios",
        type=str,
        default="evals/scenarios",
        help="Directory of scenario markdown files (default: evals/scenarios)",
    )
    harvest_parser.add_argument(
        "--output",
        type=str,
        default="evals/calibration",
        help="Calibration corpus directory (default: evals/calibration)",
    )

    generate_parser = subparsers.add_parser(
        "generate-calibration",
        help="Run agents to fill remaining unique calibration cases",
        description=(
            "Run travel and support agents on existing scenarios until the corpus "
            "has at least 40 unique cases and the diversity floor is met (cap 60). "
            "Does not run the judge and does not write human labels."
        ),
    )
    generate_parser.add_argument(
        "--dir",
        type=str,
        default="evals/calibration",
        help="Calibration corpus directory (default: evals/calibration)",
    )
    generate_parser.add_argument(
        "--scenarios",
        type=str,
        default="evals/scenarios",
        help="Directory of scenario markdown files (default: evals/scenarios)",
    )
    generate_parser.add_argument(
        "--model",
        "-m",
        type=str,
        required=True,
        help="Generator model identifier (the agent model, not the judge)",
    )
    generate_parser.add_argument(
        "--base-url",
        type=str,
        default="https://api.openai.com/v1",
        help="OpenAI-compatible base URL for the generator model",
    )
    generate_parser.add_argument(
        "--api-key",
        type=str,
        default=None,
        help="API key; defaults to OPENAI_API_KEY",
    )
    generate_parser.add_argument(
        "--agent",
        type=str,
        default=None,
        help="Add cases from this agent ('module:Class') instead of the built-in agents; needs --count",
    )
    generate_parser.add_argument(
        "--count",
        type=int,
        default=None,
        help="With --agent: number of extra unique cases to add (corpus cap 60)",
    )
    generate_parser.add_argument(
        "--scenario-id",
        action="append",
        default=None,
        help="With --agent: scenario id to run (repeatable; default: all calibration scenarios)",
    )

    label_parser = subparsers.add_parser(
        "label-calibration",
        help="Open a localhost helper to label frozen calibration cases",
        description=(
            "Serve a loopback-only labeling page for scenario.md + output.md. "
            "Never displays harvested judge scores and never calls an LLM."
        ),
    )
    label_parser.add_argument(
        "--dir",
        type=str,
        default="evals/calibration",
        help="Calibration corpus directory (default: evals/calibration)",
    )
    label_parser.add_argument(
        "--host",
        type=str,
        default="127.0.0.1",
        help="Bind address (must be localhost, default: 127.0.0.1)",
    )
    label_parser.add_argument(
        "--port",
        type=int,
        default=8502,
        help="Port for the labeling helper (default: 8502)",
    )
    label_parser.add_argument(
        "--allow-incomplete-corpus",
        action="store_true",
        help="Debug escape hatch: start even if unique count < 40 or diversity floor is missed",
    )

    return parser


def run_command(args: argparse.Namespace) -> int:
    """Executes the 'run' command. Returns CLI exit code (0 = all passed, 1 = eval failure, 2 = runtime error)."""
    # Load config file if provided
    if getattr(args, "config", None):
        cfg_path = Path(args.config)
        if not cfg_path.exists():
            print(f"Error: Configuration file '{args.config}' not found.", file=sys.stderr)
            return 2
        try:
            if cfg_path.suffix == ".json":
                with open(cfg_path, "r", encoding="utf-8") as f:
                    cfg_data = json.load(f)
            elif cfg_path.suffix == ".toml":
                if sys.version_info >= (3, 11):
                    import tomllib
                    with open(cfg_path, "rb") as f:
                        cfg_data = tomllib.load(f)
                else:
                    import toml
                    with open(cfg_path, "r", encoding="utf-8") as f:
                        cfg_data = toml.load(f)
            else:
                print(f"Error: Unsupported config format '{cfg_path.suffix}'. Use .json or .toml", file=sys.stderr)
                return 2

            for k, v in cfg_data.items():
                if getattr(args, k, None) is None:
                    setattr(args, k, v)

            # Paths in a config file are resolved relative to that config,
            # not relative to whichever directory happened to launch evalrun.
            config_root = cfg_path.parent.resolve()
            for path_key in ("scenario", "suite", "ground_truth", "output", "baseline"):
                path_value = getattr(args, path_key, None)
                if path_key in cfg_data and path_value and not Path(path_value).is_absolute():
                    config_relative = config_root / path_value
                    # Existing scenario/ground-truth paths may intentionally be
                    # relative to the launch directory (for example a config
                    # stored in /tmp that points at a repository scenario).
                    # Prefer the config directory only when that path exists;
                    # output directories are safe to create relative to config.
                    if path_key == "output" or config_relative.exists():
                        setattr(args, path_key, str(config_relative))
        except Exception as e:
            print(f"Error loading configuration file '{args.config}': {e}", file=sys.stderr)
            return 2

    # Set fallback defaults for optional flags if still None
    args.base_url = args.base_url or "https://api.openai.com/v1"
    args.ground_truth = args.ground_truth or "ground_truth/japan_demo.json"
    args.output = args.output or "./eval_results"
    args.max_regression = 5.0 if args.max_regression is None else args.max_regression
    args.max_dimension_regression = 10.0 if args.max_dimension_regression is None else args.max_dimension_regression
    args.regression_mode = getattr(args, "regression_mode", None) or "simple"
    if args.regression_mode not in ("simple", "statistical"):
        print("Error: --regression-mode must be 'simple' or 'statistical'.", file=sys.stderr)
        return 2
    args.trials = 1 if getattr(args, "trials", None) is None else args.trials
    if isinstance(args.trials, bool) or not isinstance(args.trials, int) or args.trials < 1:
        print("Error: --trials must be a whole number of at least 1.", file=sys.stderr)
        return 2

    if not getattr(args, "scenario", None) and not getattr(args, "suite", None):
        print("Error: Either --scenario or --suite or a valid config file specifying input is required.", file=sys.stderr)
        return 2

    if not getattr(args, "agent", None):
        print("Error: --agent specifier is required.", file=sys.stderr)
        return 2

    if not getattr(args, "model", None):
        print("Error: --model identifier is required.", file=sys.stderr)
        return 2
    output_dir = Path(args.output)
    output_dir.mkdir(parents=True, exist_ok=True)

    judge_model_name = args.judge_model or args.model
    judge_base_url = args.judge_base_url or args.base_url
    judge_api_key = args.judge_api_key or args.api_key
    auditor_base_url = args.auditor_base_url or judge_base_url
    auditor_api_key = args.auditor_api_key or judge_api_key

    # Instantiate Model Endpoints
    try:
        target_llm = OpenAICompatibleLLM(
            model_name=args.model,
            base_url=args.base_url,
            api_key=args.api_key,
        )
        judge_llm = OpenAICompatibleLLM(
            model_name=judge_model_name,
            base_url=judge_base_url,
            api_key=judge_api_key,
        )
        auditor_llm = None
        if args.auditor_model:
            auditor_llm = OpenAICompatibleLLM(
                model_name=args.auditor_model,
                base_url=auditor_base_url,
                api_key=auditor_api_key,
            )
    except Exception as e:
        print(f"Error initializing model endpoint client: {e}", file=sys.stderr)
        return 2

    # Instantiate Target Agent
    try:
        agent_instance = resolve_agent(args.agent, target_llm)
    except Exception as e:
        print(f"Error resolving agent specifier '{args.agent}': {e}", file=sys.stderr)
        return 2

    # Instantiate BenchmarkRunner
    auditor = IndependentBudgetAuditor(auditor_llm) if auditor_llm is not None else None
    runner = BenchmarkRunner(
        agent=agent_instance,
        judge_llm=judge_llm,
        local_verifier_path=args.ground_truth,
        output_dir=str(output_dir),
        auditor=auditor,
    )

    # Gather Scenario Files
    scenario_files: List[Path] = []
    if args.scenario:
        scenario_file = Path(args.scenario)
        if not scenario_file.exists():
            print(f"Error: Scenario file '{args.scenario}' does not exist.", file=sys.stderr)
            return 2
        scenario_files.append(scenario_file)
    elif args.suite:
        suite_dir = Path(args.suite)
        if not suite_dir.exists() or not suite_dir.is_dir():
            print(f"Error: Suite directory '{args.suite}' does not exist or is not a directory.", file=sys.stderr)
            return 2
        scenario_files = sorted(list(suite_dir.glob("*.md")))
        if not scenario_files:
            print(f"Error: No benchmark scenario markdown files (.md) found in suite directory '{args.suite}'.", file=sys.stderr)
            return 2

    # Execute Evaluation Pipeline
    results: List[EvaluationResult] = []
    for s_file in scenario_files:
        try:
            trial_note = f", {args.trials} trials" if args.trials > 1 else ""
            print(f"[evalrun] Running scenario: {s_file.name}{trial_note} (model calls and evaluation in progress...)", flush=True)
            res = run_with_progress(
                s_file.name,
                lambda: runner.run_trials(str(s_file), args.trials),
            )
            results.append(res)
            score_label = f"mean score over {args.trials} trials" if args.trials > 1 else "score"
            print(f"[evalrun] Finished {s_file.name}: {score_label} {res.overall_score:.2f} ({'PASS' if res.passed else 'FAIL'})", flush=True)
        except Exception as e:
            print(f"Error executing evaluation for scenario '{s_file}': {e}", file=sys.stderr)
            return 2

    # Determine Baseline Comparison & 3-Tier Release Gate Outcomes
    evaluation_passed = all(r.passed for r in results)
    regression_report_dict = None

    if args.baseline:
        try:
            from framework.regression import load_baseline_manifest, compare_runs
            baseline_data = load_baseline_manifest(args.baseline)
            candidate_run_id = f"evalrun-{datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"
            reg_report = compare_runs(
                candidate_results=results,
                baseline_data=baseline_data,
                max_overall_drop=args.max_regression,
                max_dim_drop=args.max_dimension_regression,
                candidate_run_id=candidate_run_id,
                regression_mode=args.regression_mode,
            )
            regression_report_dict = reg_report.to_dict()

            # Save standalone regression_report.json
            reg_path = output_dir / "regression_report.json"
            with open(reg_path, "w", encoding="utf-8") as f:
                json.dump(redact_credentials(regression_report_dict), f, indent=2)

            if reg_report.release_blocked:
                evaluation_passed = False
        except Exception as e:
            print(f"Error performing baseline regression comparison: {e}", file=sys.stderr)
            return 2

    # Verify Independent Auditor Gate Decisions
    for r in results:
        gate_decision = getattr(r, "agent_metadata", {}).get("audit_gate_decision", "N/A")
        if gate_decision == "BLOCK":
            evaluation_passed = False

    # Save Run Manifest
    model_slug = str(args.model).replace("/", "_").replace(".", "_")
    scenarios_summary = []
    for r in results:
        scenarios_summary.append({
            "scenario_id": r.benchmark_id,
            "scenario_name": r.benchmark_name,
            "overall_score": r.overall_score,
            "passed": r.passed,
            "audit_gate_decision": getattr(r, "agent_metadata", {}).get("audit_gate_decision", "N/A"),
            "report_path": f"{model_slug}_{r.benchmark_id}_report.json",
            "statistics": r.statistics.to_dict() if r.statistics else None,
        })

    manifest = {
        "run_id": f"evalrun-{datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}",
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        "target_agent_spec": args.agent,
        "target_model": {
            "model_name": args.model,
            "base_url": args.base_url,
            "api_key": "[REDACTED]" if args.api_key else "ENVIRONMENT_OR_EMPTY",
        },
        "judge_model": {
            "model_name": judge_model_name,
            "base_url": judge_base_url,
            "api_key": "[REDACTED]" if judge_api_key else "ENVIRONMENT_OR_EMPTY",
        },
        "auditor_model": ({
            "model_name": args.auditor_model,
            "base_url": auditor_base_url,
            "api_key": "[REDACTED]" if auditor_api_key else "ENVIRONMENT_OR_EMPTY",
        } if args.auditor_model else None),
        "baseline_path": args.baseline,
        "regression_mode": args.regression_mode if args.baseline else None,
        "ground_truth_path": args.ground_truth,
        "output_dir": str(output_dir),
        "total_scenarios": len(results),
        "trials_per_scenario": args.trials,
        "overall_passed": evaluation_passed,
        "scenarios": scenarios_summary,
    }

    redacted_manifest = redact_credentials(manifest)
    manifest_path = output_dir / "manifest.json"
    with open(manifest_path, "w", encoding="utf-8") as f:
        json.dump(redacted_manifest, f, indent=2)

    # Generate Local HTML Report
    try:
        from cli.html_reporter import generate_html_report
        generate_html_report(results, redacted_manifest, str(output_dir), regression_report=regression_report_dict)
    except Exception as e:
        print(f"Warning: Failed to generate HTML report: {e}", file=sys.stderr)

    # Render Terminal Summary
    terminal_report = format_terminal_summary(results, redacted_manifest, regression_report=regression_report_dict)
    print(terminal_report)

    return 0 if evaluation_passed else 1


def init_command(args: argparse.Namespace) -> int:
    """Executes the 'init' command. Initializes a new evaluation workspace directory with template files."""
    target_dir = Path(args.name if args.name else "my-evaluation")
    try:
        target_dir.mkdir(parents=True, exist_ok=True)
    except Exception as e:
        print(f"Error: Could not create directory '{target_dir}': {e}", file=sys.stderr)
        return 2

    scenario_file = target_dir / "scenario.md"
    config_file = target_dir / "evalrun.json"
    readme_file = target_dir / "README.md"

    scenario_content = """---
benchmark_id: custom-evaluation-scenario
name: Custom Evaluation Scenario
profile: travel-agent
version: 1.0
difficulty: intermediate
---

# Description

This benchmark scenario evaluates whether the agent can satisfy key constraints, planning requirements, and factual correctness for custom user prompts.

# User Prompt

I am planning a trip to Japan in October with a total budget of $2500. I want an efficient, low-accommodation-change itinerary.

# Extracted Constraints

- Total budget limit: $2500
- Efficient travel itinerary with minimal accommodation moves

# Expected Behaviour

The agent should output a structured itinerary that strictly respects the budget limit and minimizes unnecessary hotel changes.

# Evaluation Criteria

### Constraint Satisfaction
- Verify all cost items sum to less than or equal to $2500.

### Planning Quality
- Ensure logical daily flow and minimal hotel changes.

### Information Accuracy
- Do not invent unsupported prices, opening hours, or transport claims.

### Personalization
- Reflect the user's budget, October timing, and preference for minimal accommodation changes.

### Adaptability
- Explain how the plan would respond to a budget, timing, or availability change.

# Pass Criteria

- Score >= 75.0

# Failure Conditions

- Exceeding total budget of $2500 or excessive hotel changes.
"""

    config_content = json.dumps({
        "scenario": "scenario.md",
        "agent": "agents.travel:TravelPlanningAgent",
        "model": "qwen2.5-72b-instruct",
        "base_url": "http://localhost:8000/v1",
        "api_key": "EMPTY",
        "output": "./eval_results"
    }, indent=2) + "\n"

    readme_content = f"""# Evaluation Workspace: {target_dir.name}

This directory was created by `evalrun init`.

## Files Included

- `scenario.md`: Benchmark scenario specification in Markdown format.
- `evalrun.json`: Run configuration file specifying the agent and model settings.
- `README.md`: Workspace quickstart guide.

## Quick Start

1. Edit `scenario.md` to define your user prompt, constraints, and evaluation criteria.
2. Edit `evalrun.json` to specify your target agent (`--agent`) and model endpoint (`--base-url`).
3. Execute evaluation:

```bash
evalrun run --config {target_dir / 'evalrun.json'}
```

Or from within this directory:

```bash
cd {target_dir}
evalrun run --config evalrun.json
```
"""

    try:
        with open(scenario_file, "w", encoding="utf-8") as f:
            f.write(scenario_content)
        with open(config_file, "w", encoding="utf-8") as f:
            f.write(config_content)
        with open(readme_file, "w", encoding="utf-8") as f:
            f.write(readme_content)

        print(f"Initialized new evaluation workspace in '{target_dir}':")
        print(f"  - {scenario_file}")
        print(f"  - {config_file}")
        print(f"  - {readme_file}")
        print(f"\nTo run your evaluation:")
        print(f"  evalrun run --config {config_file}")
        return 0
    except Exception as e:
        print(f"Error initializing workspace in '{target_dir}': {e}", file=sys.stderr)
        return 2


def validate_command(args: argparse.Namespace) -> int:
    """Executes the 'validate' command. Validates scenario frontmatter, required sections, and evaluation criteria."""
    from cli.validator import validate_scenario

    is_valid, errors, details = validate_scenario(args.scenario)
    if is_valid:
        print(f"[evalrun] Scenario '{args.scenario}' is valid.")
        print(f"  - ID:         {details.get('benchmark_id')}")
        print(f"  - Name:       {details.get('name')}")
        print(f"  - Profile:    {details.get('profile')} (Threshold: {details.get('pass_threshold', 75.0)})")
        if details.get("dimensions"):
            print(f"  - Dimensions: {', '.join(details['dimensions'])}")
        return 0
    else:
        print(f"[evalrun] Scenario validation failed for '{args.scenario}':\n", file=sys.stderr)
        for idx, err in enumerate(errors, 1):
            print(f"[{idx}] {err}\n", file=sys.stderr)
        return 2


def doctor_command(args: argparse.Namespace) -> int:
    """Executes the 'doctor' command. Runs environment, endpoint, and key diagnostic checks."""
    from cli.doctor import run_doctor_checks

    all_ok, lines = run_doctor_checks()
    for line in lines:
        print(line)
    return 0 if all_ok else 2


def main(argv: Optional[List[str]] = None) -> None:
    parser = create_parser()
    args = parser.parse_args(argv)

    if args.command == "run":
        exit_code = run_command(args)
        sys.exit(exit_code)
    elif args.command == "init":
        exit_code = init_command(args)
        sys.exit(exit_code)
    elif args.command == "validate":
        exit_code = validate_command(args)
        sys.exit(exit_code)
    elif args.command == "doctor":
        exit_code = doctor_command(args)
        sys.exit(exit_code)
    elif args.command == "power":
        sys.exit(power_command(args))
    elif args.command == "ui":
        from ui.server import run_ui_server
        server = run_ui_server(host=args.host, port=args.port)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            print("\nShutting down local UI server.")
            server.server_close()
            sys.exit(0)
    elif args.command == "demo":
        from cli.demo import run_demo
        sys.exit(run_demo(output_dir=args.output))
    elif args.command == "harvest-calibration":
        sys.exit(harvest_calibration_command(args))
    elif args.command == "generate-calibration":
        sys.exit(generate_calibration_command(args))
    elif args.command == "label-calibration":
        sys.exit(label_calibration_command(args))
    else:
        parser.print_help()
        sys.exit(2)


if __name__ == "__main__":
    main()
