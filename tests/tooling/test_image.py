"""The container image's build rules (issue 2.1; ADR-008).

These read the Dockerfile, the build-context rules and the workflow as text. They do not
build anything: CI builds the image and runs it. What they hold in place is what must
never change by accident: nothing enters the image unless it is named, both base images
are pinned, the container does not run as root, and only a push to ``main`` publishes.
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DOCKERFILE = (ROOT / "Dockerfile").read_text(encoding="utf-8")
IGNORE = (ROOT / ".dockerignore").read_text(encoding="utf-8")
WORKFLOW = (ROOT / ".github" / "workflows" / "image.yml").read_text(encoding="utf-8")

# What the image is built from. Anything else in a working tree stays out.
ALLOWED = {"pyproject.toml", "uv.lock", "README.md", "src", "migrations", "schemas", "config"}


def rules() -> list[str]:
    return [
        line.strip() for line in IGNORE.splitlines() if line.strip() and not line.startswith("#")
    ]


def test_the_build_context_is_an_allowlist() -> None:
    found = rules()
    assert found[0] == "*"  # everything is left out first
    readmitted = {rule[1:] for rule in found if rule.startswith("!")}
    assert readmitted == ALLOWED
    # No data, export, settings, tests or history is let back in.
    for never in ("data", "export", "tests", "docs", ".git", ".env", "scripts", ".claude"):
        assert never not in readmitted


def test_local_settings_and_databases_are_left_out_even_inside_an_allowed_directory() -> None:
    after_allowlist = rules()[len(ALLOWED) + 1 :]
    for pattern in ("**/.env", "**/*.env", "**/*.sqlite3*"):
        assert pattern in after_allowlist


def test_the_dockerfile_copies_only_named_paths() -> None:
    copied = re.findall(r"^COPY (?!--from=)(.+)$", DOCKERFILE, flags=re.MULTILINE)
    sources = {source for line in copied for source in line.split()[:-1]}
    assert sources == ALLOWED
    assert "." not in sources
    assert "ADD " not in DOCKERFILE


def test_both_base_images_are_pinned_by_digest() -> None:
    images = re.findall(r"^ARG \w+_IMAGE=(\S+)$", DOCKERFILE, flags=re.MULTILINE)
    assert len(images) == 2
    for image in images:
        assert re.fullmatch(r"[a-z0-9./-]+@sha256:[0-9a-f]{64}", image), image
    # Every stage starts from one of the two, and from nothing else.
    for origin in re.findall(r"^FROM (\S+)", DOCKERFILE, flags=re.MULTILINE):
        assert origin in ("${PYTHON_IMAGE}", "${UV_IMAGE}")


def test_dependencies_are_installed_exactly_as_locked_and_without_development_tools() -> None:
    installs = re.findall(r"^RUN (uv sync .+)$", DOCKERFILE, flags=re.MULTILINE)
    assert len(installs) == 2
    for install in installs:
        assert "--locked" in install
        assert "--no-dev" in install


def test_the_container_runs_as_a_fixed_unprivileged_user() -> None:
    assert "USER 10001:10001" in DOCKERFILE
    final_stage = DOCKERFILE.rsplit("\nFROM ", 1)[1]
    assert "USER 10001:10001" in final_stage
    assert final_stage.index("USER 10001:10001") < final_stage.index("ENTRYPOINT")
    assert 'ENTRYPOINT ["ai-briefing"]' in final_stage


def test_the_image_says_where_its_files_are_and_holds_no_secret_setting() -> None:
    for setting in (
        "AI_BRIEFING_MIGRATIONS=/app/migrations",
        "AI_BRIEFING_SCHEMAS=/app/schemas",
        "AI_BRIEFING_CONFIG=/app/config",
        "AI_BRIEFING_DATABASE=/data/ai_briefing.sqlite3",
        "AI_BRIEFING_EXPORT_DIR=/export",
    ):
        assert setting in DOCKERFILE
    assert "API_KEY" not in DOCKERFILE
    assert "ENV_FILE" not in DOCKERFILE


def test_the_workflow_publishes_only_from_main_and_only_by_commit() -> None:
    push_steps = [step for step in WORKFLOW.split("\n      - ") if "docker push" in step]
    assert len(push_steps) == 1
    (push,) = push_steps
    assert "if: github.event_name == 'push' && github.ref == 'refs/heads/main'" in push
    assert "docker login" in push
    # The login and the token appear in that step and nowhere else.
    assert WORKFLOW.count("docker login") == 1
    assert WORKFLOW.count("secrets.GITHUB_TOKEN") == 1
    assert ':${REVISION}"' in push
    assert ":latest" not in WORKFLOW
    assert "pull_request_target" not in WORKFLOW


def test_the_workflow_uses_no_action_that_is_not_pinned_to_a_commit() -> None:
    used = re.findall(r"uses: (\S+)", WORKFLOW)
    assert used
    for action in used:
        assert re.fullmatch(r"[\w./-]+@[0-9a-f]{40}", action), action


def test_the_workflow_tests_the_image_offline_and_locked_down() -> None:
    for flag in ("--network none", "--read-only", "--cap-drop ALL", "no-new-privileges"):
        assert flag in WORKFLOW
    assert "linux/arm64" in WORKFLOW
