import argparse
import json
import os
import sys
import time
from pathlib import Path

import yaml
from openai import OpenAI

from app.runtime import Task, TaskError
from app.tools import Workspace

API_KEY = os.getenv("OPENROUTER_API_KEY")
BASE_URL = os.getenv("OPENROUTER_BASE_URL", default="https://openrouter.ai/api/v1")


def valid_skill_file(path, skills_dir):
    return (
        not any(
            p.is_symlink() or p.is_junction()
            for p in (skills_dir.parent, skills_dir, path.parent, path)
        )
        and path.is_file()
        and path.stat().st_nlink == 1
        and path.stat().st_size <= 32768
    )


def build_skill_system_prompt(skills_dir=Path(".claude/skills")):
    """Advertise skill metadata from the working directory, without the bodies."""
    skills = []
    for skill_file in sorted(skills_dir.glob("*/SKILL.md")):
        try:
            if not valid_skill_file(skill_file, skills_dir):
                continue
            with skill_file.open(encoding="utf-8-sig") as file:
                if file.readline().strip() != "---":
                    continue
                frontmatter = []
                for line in file:
                    if line.strip() == "---":
                        break
                    frontmatter.append(line)
                else:
                    continue

            metadata = yaml.safe_load("".join(frontmatter))
        except OSError, UnicodeError, yaml.YAMLError:
            continue

        if not isinstance(metadata, dict):
            continue
        name = metadata.get("name", skill_file.parent.name)
        description = metadata.get("description")
        if not isinstance(name, str) or not isinstance(description, str):
            continue
        name = name.strip()
        description = " ".join(description.split())
        if name and description:
            skills.append(f"- {name}: {description}")

    if not skills:
        return ""
    return "You have access to the following skills:\n\n" + "\n".join(skills)


def resolve_skill_prompt(prompt, skills_dir=Path(".claude/skills")):
    """Replace a leading /skill-name command with that skill's body."""
    if not prompt.startswith("/"):
        return prompt

    skill_name = prompt.split(maxsplit=1)[0][1:]
    if (
        not skill_name
        or skill_name in {".", ".."}
        or any(character in skill_name for character in "/\\:")
    ):
        raise ValueError(f"Invalid skill name: {skill_name!r}")

    skill_file = skills_dir / skill_name / "SKILL.md"
    if not valid_skill_file(skill_file, skills_dir):
        raise ValueError(f"Unknown skill {skill_name!r}: expected {skill_file}")

    with skill_file.open(encoding="utf-8-sig") as file:
        if file.readline().strip() != "---":
            raise ValueError(f"Skill {skill_name!r} is missing YAML frontmatter")
        for line in file:
            if line.strip() == "---":
                body = file.read().strip()
                parts = prompt.split(maxsplit=1)
                if len(parts) == 1:
                    return body
                return (
                    body.replace("$ARGUMENTS", parts[1])
                    if "$ARGUMENTS" in body
                    else body + "\n\n" + parts[1]
                )

    raise ValueError(f"Skill {skill_name!r} has no closing frontmatter marker")


def main():
    p = argparse.ArgumentParser(description="OpenRouter coding assistant for a trusted project")
    p.add_argument("-p", required=True)
    p.add_argument("--model", default="anthropic/claude-haiku-4.5")
    p.add_argument("--max-requests", type=int, default=8, help="Total attempts, including retries")
    p.add_argument("--seconds", type=int, default=60, help="Task time budget")
    p.add_argument("--stats", action="store_true", help="Print JSON diagnostics to stderr")
    p.add_argument("--allow-write", action="store_true", help="Allow edits in current project")
    p.add_argument(
        "--allow-command", action="append", default=[], help="Exact trusted command, once"
    )
    args = p.parse_args()
    if not 1 <= args.max_requests <= 30 or not 1 <= args.seconds <= 300:
        p.error("Expected --max-requests 1..30 and --seconds 1..300")
    try:
        user_prompt = resolve_skill_prompt(args.p)
    except (ValueError, OSError, UnicodeError) as error:
        p.error(str(error))
    if not API_KEY:
        p.error("OPENROUTER_API_KEY is not set")
    workspace = Workspace(Path.cwd(), write=args.allow_write, commands=args.allow_command)
    messages = []
    skill_system_prompt = build_skill_system_prompt()
    if skill_system_prompt:
        messages.append({"role": "system", "content": skill_system_prompt})
    messages.append({"role": "user", "content": user_prompt})

    # All retries are counted by Task, including rate limits.
    client = OpenAI(api_key=API_KEY, base_url=BASE_URL, max_retries=0)
    task = Task(
        client, workspace, model=args.model, max_requests=args.max_requests, seconds=args.seconds
    )
    outcome = "ok"
    try:
        print(task.run(messages))
    except TaskError as exc:
        outcome = str(exc)
        print(f"Task failed: {outcome}", file=sys.stderr)
        raise SystemExit(1) from None
    finally:
        client.close()
        if args.stats:
            print(
                json.dumps(task.stats.summary(outcome, time.monotonic() - task.started)),
                file=sys.stderr,
            )


if __name__ == "__main__":
    main()
