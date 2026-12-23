"""Command-line interface for analyzing and comparing Python ecosystems."""

import json
import logging
import sys
from pathlib import Path

import click
from mypy_primer.model import Project

from .diagnostic import DiagnosticsParser
from .diff import DiagnosticDiff
from .ecosystem_report import generate
from .git import get_latest_ty_commits, resolve_ty_repo
from .manager import Manager, get_ecosystem_projects
from .schema import (
    CliContext,
    CommitStatistics,
    ExitStatus,
    HistoryData,
    OutputVariant,
    RunData,
    RunOutput,
)

logger = logging.getLogger(__name__)


def _context(ctx: click.Context) -> CliContext:
    return ctx.obj  # ty: ignore[unsound-return]


def setup_logging(verbose: bool = False) -> None:
    """Configure logging for the application."""
    level = logging.DEBUG if verbose else logging.INFO
    logging.basicConfig(
        level=level,
        format="%(asctime)s - %(levelname)s - %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )


def get_all_project_names(ecosystem_projects: dict[str, Project]) -> list[str]:
    """Return every available ecosystem project name in sorted order."""

    project_names = sorted(ecosystem_projects)
    logger.info("Analyzing all %d mypy_primer projects", len(project_names))
    return project_names


def shard_projects(
    project_names: list[str],
    shard: int,
    num_shards: int,
    ecosystem_projects: dict[str, Project],
    flaky_projects: set[str] | None = None,
    flaky_runs: int = 1,
) -> list[str]:
    """Filter projects to only include those belonging to this shard.

    Uses greedy bin-packing based on mypy_primer cost estimates so that
    expensive projects are spread across shards rather than clustered.
    """
    all_names = sorted(set(project_names))

    # Sort by cost descending (with name as tiebreaker for determinism),
    # then greedily assign each project to the lightest shard.
    costs: dict[str, int] = {}
    for name in all_names:
        project = ecosystem_projects.get(name)
        cost = project.cost_for_type_checker("ty") if project is not None else 5
        if flaky_projects is not None and name in flaky_projects:
            cost *= flaky_runs
        costs[name] = cost

    sorted_by_cost = sorted(all_names, key=lambda n: (-costs[n], n))

    shard_costs = [0] * num_shards
    shard_sets: list[set[str]] = [set() for _ in range(num_shards)]
    for name in sorted_by_cost:
        min_shard = min(range(num_shards), key=lambda i: shard_costs[i])
        shard_costs[min_shard] += costs[name]
        shard_sets[min_shard].add(name)

    target = shard_sets[shard]
    return [name for name in project_names if name in target]


@click.group(context_settings={"help_option_names": ["-h", "--help"]})
@click.option(
    "--repository",
    help="Path to the ty repository",
    type=click.Path(exists=True, dir_okay=True, readable=True),
    required=False,
)
@click.option(
    "--target",
    help="Custom Rust target directory to use",
    type=click.Path(file_okay=False, dir_okay=True, readable=True, path_type=Path),
    required=False,
)
@click.option(
    "--verbose",
    "-v",
    is_flag=True,
    help="Enable verbose logging",
)
@click.option(
    "--flaky-runs",
    help="Number of times to run ty for flaky detection (1 = no detection)",
    type=int,
    default=1,
)
@click.option(
    "--sync-script-dependencies",
    is_flag=True,
    help="Preinstall PEP 723 script dependencies with uv before timing and enable script synchronization in ty.",
)
@click.pass_context
def cli(
    ctx: click.Context,
    repository: str | None,
    target: Path | None,
    verbose: bool,
    flaky_runs: int,
    sync_script_dependencies: bool,
) -> None:
    """Command-line interface for analyzing Python projects with ty."""
    ctx.ensure_object(dict)
    context = _context(ctx)
    context["repository"] = resolve_ty_repo(repository) if repository else None
    context["target"] = target
    context["verbose"] = verbose
    context["flaky_runs"] = flaky_runs
    context["sync_script_dependencies"] = sync_script_dependencies
    setup_logging(verbose)


@cli.command()
@click.option(
    "--project-name",
    help="Name of the project to analyze",
    type=str,
    required=True,
)
@click.option(
    "--commit",
    help="ty commit",
    type=str,
    default="origin/main",
)
@click.option(
    "--output",
    "-o",
    default="project-diagnostics.json",
    help="Output JSON file with collected diagnostics",
    type=click.Path(),
)
@click.option(
    "--profile",
    help="Cargo profile to use for building ty (e.g., 'dev', 'release')",
    type=str,
    default="dev",
)
@click.pass_context
def run(
    ctx: click.Context, project_name: str, commit: str, output: str, profile: str
) -> None:
    """Run ty on a specific project."""
    context = _context(ctx)
    if context["repository"] is None:
        click.echo("Error: --repository is required for this command", err=True)
        ctx.exit(1)

    manager = Manager(
        ty_repo=context["repository"],
        target_dir=context["target"],
        project_names=[project_name],
        profile=profile,
        flaky_runs=context["flaky_runs"],
        sync_script_dependencies=context["sync_script_dependencies"],
    )
    run_outputs = manager.run_for_commit(commit)
    manager.write_run_outputs(run_outputs, output)


@cli.command()
@click.option(
    "--commit",
    help="ty commit",
    type=str,
    default="origin/main",
)
@click.option(
    "--output",
    "-o",
    default="ecosystem-diagnostics.json",
    help="Output JSON file with collected diagnostics",
    type=click.Path(),
)
@click.option(
    "--profile",
    help="Cargo profile to use for building ty (e.g., 'dev', 'release')",
    type=str,
    default="dev",
)
@click.option(
    "--projects-flaky",
    help="File with list of projects to run with flaky detection (if omitted, all projects use --flaky-runs)",
    type=click.Path(exists=True, dir_okay=False, readable=True),
    required=False,
)
@click.option(
    "--exclude-newer",
    help="ISO 8601 timestamp cutoff for reproducibility: pin git repos to the latest commit "
    "at or before this time, and pass --exclude-newer to uv pip install",
    type=str,
    required=False,
)
@click.pass_context
def analyze(
    ctx: click.Context,
    commit: str,
    output: str,
    profile: str,
    projects_flaky: str | None,
    exclude_newer: str | None,
) -> None:
    """Analyze Python ecosystem projects with ty and collect diagnostics."""
    context = _context(ctx)
    if context["repository"] is None:
        click.echo("Error: --repository is required for this command", err=True)
        ctx.exit(1)

    ecosystem_projects = get_ecosystem_projects()
    project_names = get_all_project_names(ecosystem_projects)

    flaky_project_names = (
        set(Path(projects_flaky).read_text(encoding="utf-8").splitlines())
        if projects_flaky
        else None
    )

    manager = Manager(
        ty_repo=context["repository"],
        target_dir=context["target"],
        project_names=project_names,
        profile=profile,
        flaky_runs=context["flaky_runs"],
        sync_script_dependencies=context["sync_script_dependencies"],
        flaky_projects=flaky_project_names,
        exclude_newer=exclude_newer,
        ecosystem_projects=ecosystem_projects,
    )
    run_outputs = manager.run_for_commit(commit)
    manager.write_run_outputs(run_outputs, output)


@cli.command()
@click.option(
    "--old",
    help="The old commit",
    type=str,
    required=True,
)
@click.option(
    "--new",
    help="The new commit",
    type=str,
    required=True,
)
@click.option(
    "--output-old",
    help="Output filename for old commit diagnostics",
    type=str,
    default="diagnostics-old.json",
)
@click.option(
    "--output-new",
    help="Output filename for new commit diagnostics",
    type=str,
    default="diagnostics-new.json",
)
@click.option(
    "--profile",
    help="Cargo profile to use for building ty (e.g., 'dev', 'release')",
    type=str,
    default="dev",
)
@click.option(
    "--projects-flaky",
    help="File with list of projects to run with flaky detection (if omitted, all projects use --flaky-runs)",
    type=click.Path(exists=True, dir_okay=False, readable=True),
    required=False,
)
@click.option(
    "--exclude-newer",
    help="ISO 8601 timestamp cutoff for reproducibility: pin git repos to the latest commit "
    "at or before this time, and pass --exclude-newer to uv pip install",
    type=str,
    required=False,
)
@click.option(
    "--shard",
    help="Shard index (0-based) for splitting the project list across workers",
    type=int,
    required=False,
)
@click.option(
    "--num-shards",
    help="Total number of shards for splitting the project list",
    type=int,
    required=False,
)
@click.option(
    "--ty-binary-old",
    help="Path to a pre-built ty binary for the old commit (skips building)",
    type=click.Path(exists=True, dir_okay=False, readable=True, path_type=Path),
    required=False,
)
@click.option(
    "--ty-binary-new",
    help="Path to a pre-built ty binary for the new commit (skips building)",
    type=click.Path(exists=True, dir_okay=False, readable=True, path_type=Path),
    required=False,
)
@click.pass_context
def diff(
    ctx: click.Context,
    old: str,
    new: str,
    output_old: str,
    output_new: str,
    profile: str,
    projects_flaky: str | None,
    exclude_newer: str | None,
    shard: int | None,
    num_shards: int | None,
    ty_binary_old: Path | None,
    ty_binary_new: Path | None,
) -> None:
    """Compare diagnostics between two commits."""
    context = _context(ctx)
    using_prebuilt = ty_binary_old is not None and ty_binary_new is not None
    if context["repository"] is None and not using_prebuilt:
        click.echo(
            "Error: --repository is required unless both --ty-binary-old and"
            " --ty-binary-new are provided",
            err=True,
        )
        ctx.exit(1)

    if (shard is None) != (num_shards is None):
        raise click.UsageError("--shard and --num-shards must be used together")

    if (
        shard is not None
        and num_shards is not None
        and (shard < 0 or shard >= num_shards)
    ):
        raise click.UsageError(f"--shard must be in range [0, {num_shards})")

    ecosystem_projects = get_ecosystem_projects()
    project_names = get_all_project_names(ecosystem_projects)

    flaky_project_names = (
        set(Path(projects_flaky).read_text(encoding="utf-8").splitlines())
        if projects_flaky
        else None
    )

    if num_shards is not None:
        assert shard is not None
        project_names = shard_projects(
            project_names,
            shard,
            num_shards,
            ecosystem_projects,
            flaky_projects=flaky_project_names,
            flaky_runs=context["flaky_runs"],
        )
        logger.info(f"Shard {shard}/{num_shards}: {len(project_names)} projects")

    manager = Manager(
        ty_repo=context["repository"],
        target_dir=context["target"],
        project_names=project_names,
        profile=profile,
        flaky_runs=context["flaky_runs"],
        sync_script_dependencies=context["sync_script_dependencies"],
        flaky_projects=flaky_project_names,
        exclude_newer=exclude_newer,
        ecosystem_projects=ecosystem_projects,
    )

    # Build (or use pre-built) old ty — building overlaps with background
    # project installation
    if ty_binary_old is not None:
        manager.use_prebuilt(ty_binary_old, old)
    else:
        manager.build(old)

    # Run for old commit
    run_outputs_old = manager.run_projects()
    manager.write_run_outputs(run_outputs_old, output_old)

    # Build (or use pre-built) new ty — incremental build is near-instant
    if ty_binary_new is not None:
        manager.use_prebuilt(ty_binary_new, new)
    else:
        manager.build(new)
    run_outputs_new = manager.run_projects()
    manager.write_run_outputs(run_outputs_new, output_new)


@cli.command()
@click.argument(
    "old_file",
    type=click.Path(exists=True, dir_okay=False, readable=True),
    required=True,
)
@click.argument(
    "new_file",
    type=click.Path(exists=True, dir_okay=False, readable=True),
    required=True,
)
@click.option(
    "--output-html",
    type=click.Path(writable=True),
    default="diff.html",
    help="Path for the standalone HTML diff report",
)
@click.option(
    "--output-json",
    type=click.Path(writable=True),
    help="Path to save the JSON diff data",
)
@click.option(
    "--old-name",
    type=str,
    help="Label for the old version (e.g., branch name, commit, or description)",
)
@click.option(
    "--new-name",
    type=str,
    help="Label for the new version (e.g., branch name, commit, or description)",
)
def generate_diff(
    old_file: str,
    new_file: str,
    output_html: str,
    output_json: str | None,
    old_name: str | None,
    new_name: str | None,
) -> None:
    """Generate a diff report of diagnostic data between two JSON files.

    OLD_FILE: Path to the old JSON file.
    NEW_FILE: Path to the new JSON file.
    """
    diff_tool = DiagnosticDiff(old_file, new_file, old_name=old_name, new_name=new_name)
    diff_tool.generate_html_report(output_html)
    if output_json:
        diff_tool.save_json_diff(output_json)


@cli.command()
@click.option(
    "--num-commits",
    help="Number of recent commits to analyze",
    type=int,
    default=10,
)
@click.option(
    "output",
    "--output",
    help="Output JSON file with statistics",
    type=click.Path(),
    default="history-statistics.json",
)
@click.option(
    "--profile",
    help="Cargo profile to use for building ty (e.g., 'dev', 'release')",
    type=str,
    default="release",
)
@click.option(
    "--projects-flaky",
    help="File with list of projects to run with flaky detection (if omitted, all projects use --flaky-runs)",
    type=click.Path(exists=True, dir_okay=False, readable=True),
    required=False,
)
@click.pass_context
def history(
    ctx: click.Context,
    num_commits: int,
    output: str,
    profile: str,
    projects_flaky: str | None,
) -> None:
    """Analyze diagnostics across a range of commits."""
    context = _context(ctx)
    if context["repository"] is None:
        click.echo("Error: --repository is required for this command", err=True)
        ctx.exit(1)

    repository = context["repository"]

    last_commits = get_latest_ty_commits(repository, num_commits)

    for _, message in last_commits:
        logger.debug(f"Found commit: {message}")

    ecosystem_projects = get_ecosystem_projects()
    project_names = get_all_project_names(ecosystem_projects)

    flaky_project_names = (
        set(Path(projects_flaky).read_text(encoding="utf-8").splitlines())
        if projects_flaky
        else None
    )

    manager = Manager(
        ty_repo=repository,
        target_dir=context["target"],
        project_names=project_names,
        profile=profile,
        flaky_runs=context["flaky_runs"],
        sync_script_dependencies=context["sync_script_dependencies"],
        flaky_projects=flaky_project_names,
        ecosystem_projects=ecosystem_projects,
    )

    statistics: list[CommitStatistics] = []

    for idx, (commit, message) in enumerate(last_commits):
        sha = commit[:7]
        logger.debug(f"Analyzing commit: {message}")

        run_outputs = manager.run_for_commit(commit)
        manager.write_run_outputs(run_outputs, f"history-diagnostics-{idx}-{sha}.json")

        total_diagnostics = sum(len(output["diagnostics"]) for output in run_outputs)

        logger.info(f"Total diagnostics for commit '{sha}': {total_diagnostics}")

        statistics.append({
            "commit": sha,
            "commit_message": message,
            "total_diagnostics": total_diagnostics,
        })

    with Path(output).open("w", encoding="utf-8") as json_file:
        json.dump(HistoryData(statistics=statistics), json_file)


@cli.command()
@click.argument(
    "old_file",
    type=click.Path(exists=True, dir_okay=False, readable=True),
    required=True,
)
@click.argument(
    "new_file",
    type=click.Path(exists=True, dir_okay=False, readable=True),
    required=True,
)
@click.option(
    "--output-html",
    type=click.Path(writable=True),
    default="timing-diff.html",
    help="Path for the HTML timing diff report",
)
@click.option(
    "--old-name",
    type=str,
    help="Label for the old version (e.g., branch name, commit, or description)",
)
@click.option(
    "--new-name",
    type=str,
    help="Label for the new version (e.g., branch name, commit, or description)",
)
def generate_timing_diff(
    old_file: str,
    new_file: str,
    output_html: str,
    old_name: str | None,
    new_name: str | None,
) -> None:
    """Generate a timing diff report comparing execution times between two JSON files.

    OLD_FILE: Path to the old JSON file.
    NEW_FILE: Path to the new JSON file.
    """
    diff_tool = DiagnosticDiff(old_file, new_file, old_name=old_name, new_name=new_name)
    diff_tool.generate_timing_html_report(output_html)


@cli.command()
@click.argument(
    "old_file",
    type=click.Path(exists=True, dir_okay=False, readable=True),
    required=True,
)
@click.argument(
    "new_file",
    type=click.Path(exists=True, dir_okay=False, readable=True),
    required=True,
)
@click.option(
    "--output",
    type=click.Path(writable=True),
    default="diff-statistics.md",
    help="Path for the Markdown statistics file",
)
@click.option(
    "--inline-threshold",
    type=int,
    default=15,
    show_default=True,
    help="Show the raw diff inline when it has fewer than this many changes",
)
@click.option(
    "--old-name",
    type=str,
    help="Label for the old version (e.g., branch name, commit, or description)",
)
@click.option(
    "--new-name",
    type=str,
    help="Label for the new version (e.g., branch name, commit, or description)",
)
@click.option(
    "--fail-on-new-abnormal-exits/--no-fail-on-new-abnormal-exits",
    default=False,
    show_default=True,
    help="Exit with a non-zero status if a project regresses from exit code 0/1 to another exit code or a timeout.",
)
def generate_diff_statistics(
    old_file: str,
    new_file: str,
    output: str,
    inline_threshold: int,
    old_name: str | None,
    new_name: str | None,
    fail_on_new_abnormal_exits: bool,
) -> None:
    """Generate a Markdown statistics report of diagnostic differences between two JSON files.

    OLD_FILE: Path to the old JSON file.
    NEW_FILE: Path to the new JSON file.
    """
    diff = DiagnosticDiff(old_file, new_file, old_name=old_name, new_name=new_name)
    markdown_content = diff.render_statistics_markdown(
        inline_threshold=inline_threshold,
    )

    Path(output).write_text(markdown_content, encoding="utf-8")

    print(f"Markdown statistics report generated at: {output}")

    if fail_on_new_abnormal_exits:
        introduced_failures = diff.introduced_project_failures()
        if introduced_failures:
            projects = ", ".join(introduced_failures)
            raise click.ClickException(
                f"New project failures introduced in: {projects}"
            )


@cli.command()
@click.argument(
    "diagnostics",
    type=click.Path(exists=True, dir_okay=False, readable=True),
)
@click.option(
    "--output",
    help="Path to the output HTML file",
    type=click.Path(),
    default="ecosystem-report.html",
)
@click.option(
    "--max-diagnostics-per-project",
    help="Maximum number of diagnostics per project to include (unlimited by default)",
    type=int,
    default=None,
)
def generate_report(
    diagnostics: str, output: str, max_diagnostics_per_project: int | None
) -> None:
    """Generate an HTML report from the diagnostics JSON file."""

    generate(diagnostics, output, max_diagnostics_per_project)


@cli.command()
@click.option(
    "--output",
    "-o",
    default="parsed-diagnostics.json",
    help="Output JSON file with parsed diagnostics",
    type=click.Path(),
)
@click.option(
    "--project-name",
    default="stdin",
    help="Project name for the output",
    type=str,
)
@click.option(
    "--project-location",
    help="GitHub URL for the project (for GitHub links)",
    type=str,
)
@click.option(
    "--commit",
    help="Commit hash for GitHub links",
    type=str,
)
@click.option(
    "--return-code",
    type=int,
    required=True,
    help="Exit code from the ty process that produced the diagnostic output",
)
def parse_diagnostics(
    output: str,
    project_name: str,
    project_location: str | None,
    commit: str | None,
    return_code: int,
) -> None:
    """Parse ty diagnostic output from stdin and generate a JSON file."""
    # Read diagnostic output from stdin
    diagnostic_content = sys.stdin.read()

    # Create a parser with the provided information
    parser = DiagnosticsParser(
        repo_location=project_location,
        repo_commit=commit,
        repo_working_dir=Path.cwd(),
    )

    # Parse diagnostics and panic output (the parser conditionally includes
    # github_ref for regular diagnostics).
    diagnostics = parser.parse(diagnostic_content)
    panic_messages = parser.parse_panic_messages(diagnostic_content)

    exit_status: ExitStatus = {
        "return_code": return_code,
        "count": 1,
        "panic_messages": [
            OutputVariant(message=message, count=1) for message in panic_messages
        ],
    }

    # Include every required field in the output structure.
    run_output: RunOutput = {
        "project": project_name,
        "strict_settings": False,
        "diagnostics": diagnostics,
        "exit_statuses": [exit_status],
        "median_time_s": None,
        "flaky_runs": 0,
        "flaky_diagnostics": [],
    }

    # Only include optional fields if they're provided
    if project_location:
        run_output["project_location"] = project_location
    if commit:
        run_output["ty_commit"] = commit

    # Write to JSON file in the same format as Manager.write_run_outputs
    output_data = RunData(outputs=[run_output])

    output_path = Path(output)
    with output_path.open("w", encoding="utf-8") as json_file:
        json.dump(output_data, json_file, indent=4)

    logger.info(f"Parsed {len(diagnostics)} diagnostics and wrote to {output_path}")
    click.echo(f"Parsed {len(diagnostics)} diagnostics and wrote to {output_path}")


if __name__ == "__main__":
    cli()
