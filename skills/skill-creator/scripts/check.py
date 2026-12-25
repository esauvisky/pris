"""Checks the mechanical part of a skill: header, cited files, size and test cases. Prints the problems; exit 1 if any.

Usage: check.py <skill folder> [<evals.json>]   without the second, the cases of the skill's name are checked if it has any"""
import re
import sys
from pathlib import Path

import yaml

from pris.core import brain, skill_evals

MAX_LINES = 500
KEYS = {"name", "description", "effort", "model"}
EFFORTS = {"low", "medium", "high", "xhigh", "max"}


def check_header(text: str) -> tuple[list[str], str | None]:
    """The header's problems and the skill's name."""
    found = re.match(r"---\n(.*?)\n---\n", text, re.S)
    if not found:
        return ["SKILL.md must start with a header between two --- lines"], None
    try:
        header = yaml.safe_load(found[1])
    except yaml.YAMLError as error:
        return [f"the header is not valid YAML (a value with ': ' or a quote in it needs quotes around it): {error}"], None
    if not isinstance(header, dict):
        return ["the header must be a list of 'key: value' lines"], None
    problems = [f"unused header key: {key}" for key in header if key not in KEYS]
    name, description = header.get("name"), header.get("description")
    if not isinstance(name, str) or not re.fullmatch(r"[a-z0-9][a-z0-9-]*", name):
        problems.append(f"name must be lowercase letters, digits and dashes, found {name!r}")
        name = None
    if not isinstance(description, str) or not description.strip():
        problems.append("description is missing or not text")
    # The harness reads the header with its own small parser: both have to see the same description.
    elif " ".join((brain._parse_skill_frontmatter(text)["description"] or "").split()) != " ".join(description.split()):
        problems.append("the harness reads a different description than YAML does: write it on one line, in double quotes")
    if "effort" in header and header["effort"] not in EFFORTS:
        problems.append(f"effort must be one of {', '.join(sorted(EFFORTS))}")
    return problems, name


def check_files(folder: Path) -> list[str]:
    problems = []
    cited = set()
    for path in sorted(folder.rglob("*.md")):
        text = path.read_text(encoding="utf-8")
        for rel in re.findall(r"(?<![\w/>.-])((?:references|scripts|assets)/[\w./-]+\.\w+)", text):
            cited.add(rel)
            if not (folder / rel).is_file():
                problems.append(f"{path.relative_to(folder)} cites {rel}, which does not exist")
    main = (folder / "SKILL.md").read_text(encoding="utf-8")
    for path in sorted((folder / "references").rglob("*.md")):
        if str(path.relative_to(folder)) not in cited and path.name not in main:
            problems.append(f"nothing says when to read {path.relative_to(folder)}")
    lines = main.count("\n")
    if lines > MAX_LINES:
        problems.append(f"SKILL.md has {lines} lines: move detail to references/ (limit {MAX_LINES})")
    return problems


def check_cases(name: str | None, path: Path | None) -> list[str]:
    if path is None:
        if name is None or not skill_evals.evals_path(name).is_file():
            return []
        path = skill_evals.evals_path(name)
    try:
        skill_evals.read_cases(path)
    except (ValueError, OSError) as error:
        return [f"test cases: {error}"]
    return []


def main() -> None:
    if len(sys.argv) not in (2, 3):
        sys.exit(__doc__)
    folder = Path(sys.argv[1])
    if not (folder / "SKILL.md").is_file():
        sys.exit(f"no SKILL.md in {folder}")
    problems, name = check_header((folder / "SKILL.md").read_text(encoding="utf-8"))
    problems += check_files(folder)
    problems += check_cases(name, Path(sys.argv[2]) if len(sys.argv) == 3 else None)
    if problems:
        sys.exit("\n".join(problems))
    print("ok")


if __name__ == "__main__":
    main()
