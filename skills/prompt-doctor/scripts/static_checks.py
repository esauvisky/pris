"""Mechanical checks of the prompt-doctor skill (checks 1-10 and the grep half of 25). Prints one JSON object:
{"findings": [{"check", "severity", "file", "line", "message"}], "budget", "leak_terms", "skills", "brain", "src", "db"}.

Run with the harness python: `python <this file>` (PRIS_ROOT comes from the turn's environment). Read-only, except
the token-budget history in $PRIS_ROOT/data/prompt-doctor/budget.json that check 7 compares against."""
import ast
import json
import re
import sqlite3
import subprocess
import time
from pathlib import Path

from pris.core import brain
from pris.core.config import BRAIN_DIR, DATA_DIR, DB_PATH, PROMPTS_DIR, SHIPPED_PROMPTS_DIR, load_config

SRC_DIR = SHIPPED_PROMPTS_DIR.parent
SCRIPTS_DIR = BRAIN_DIR / "scripts"
HISTORY = DATA_DIR / "prompt-doctor" / "budget.json"
PLACEHOLDER = re.compile(r"\{\{(\w+)\}\}")
# Files that are loaded into every turn of their channel; the skill descriptions are added separately.
ALWAYS_LOADED = ("SOUL.md", "IDENTITY.md", "MEMORY.md")
ALWAYS_LOADED_PROMPTS = ("harness", "voice", "cron", "non-admin", "worker")

findings: list[dict] = []


def add(check: int, severity: str, path: Path | None, line: int | None, message: str) -> None:
    findings.append({"check": check, "severity": severity, "file": None if path is None else rel(path), "line": line,
                     "message": message})


def rel(path: Path) -> str:
    for base, label in ((BRAIN_DIR, "brain"), (SRC_DIR, "src")):
        if path.is_relative_to(base):
            return f"{label}/{path.relative_to(base).as_posix()}"
    return str(path)


def line_of(text: str, index: int) -> int:
    return text.count("\n", 0, index) + 1


def git_time(repo: Path, path: Path) -> float:
    out = subprocess.run(["git", "-C", str(repo), "log", "-1", "--format=%ct", "--", str(path)],
                         capture_output=True, text=True, check=True).stdout.strip()
    # An uncommitted file has no log: its modification time is when it last changed.
    return float(out) if out else path.stat().st_mtime


def strip_code(text: str) -> str:
    """Blanks fenced blocks, inline code and quoted lines, keeping offsets, so prose checks skip literal payloads."""
    blank = lambda m: re.sub(r"[^\n]", " ", m.group(0))
    text = re.sub(r"```.*?```", blank, text, flags=re.S)
    text = re.sub(r"`[^`\n]*`", blank, text)
    return re.sub(r"(?m)^>.*$", blank, text)


def md_files() -> list[Path]:
    brain_md = [BRAIN_DIR / name for name in ALWAYS_LOADED if (BRAIN_DIR / name).is_file()]
    brain_md += sorted((BRAIN_DIR / "users").glob("*.md")) + sorted(PROMPTS_DIR.glob("*.md"))
    skill_md = [p for _, d, _ in brain.skill_dirs() for p in sorted(d.rglob("*")) if p.suffix in (".md", ".disabled")]
    return brain_md + sorted(SHIPPED_PROMPTS_DIR.glob("*.md")) + skill_md


# ---------------------------------------------------------------- checks 1 and 3: placeholders and orphan prompts
def name_patterns(paths: list[Path]) -> list[tuple[re.Pattern, set[str] | None, Path, int]]:
    """(name regex, keyword names passed or None when **kwargs hides them, file, line) for every load_prompt call
    and, in brain scripts, every string that builds a prompt file name."""
    out = []
    for path in paths:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and getattr(node.func, "id", getattr(node.func, "attr", None)) == "load_prompt":
                arg = node.args[0]
                kwargs = None if any(k.arg is None for k in node.keywords) else {k.arg for k in node.keywords}
                out.append((to_regex(arg), kwargs, path, node.lineno))
            elif path.is_relative_to(SCRIPTS_DIR) and isinstance(node, ast.JoinedStr) and re.fullmatch(r"\w[\w\\-]*\.\+\\\.md", to_regex(node).pattern):
                out.append((re.compile(to_regex(node).pattern.removesuffix(r"\.md")), None, path, node.lineno))
    return out


def to_regex(node: ast.expr) -> re.Pattern:
    if isinstance(node, ast.Constant):
        return re.compile(re.escape(node.value))
    if isinstance(node, ast.JoinedStr):
        return re.compile("".join(re.escape(v.value) if isinstance(v, ast.Constant) else ".+" for v in node.values))
    # A name computed some other way matches nothing, so every prompt it may load is reported as an orphan.
    return re.compile(r"(?!)")


def check_prompts() -> None:
    shipped = {p.stem: p for p in SHIPPED_PROMPTS_DIR.glob("*.md")}
    # <name>.extra.md is an addition to prompt <name>, not a prompt of its own.
    override = {p.stem: p for p in PROMPTS_DIR.glob("*.md") if "." not in p.stem}
    code = sorted((SRC_DIR / "pris").rglob("*.py")) + sorted(SCRIPTS_DIR.rglob("*.py"))
    calls = name_patterns(code)
    for regex, kwargs, path, line in calls:
        names = [n for n in shipped.keys() | override.keys() if regex.fullmatch(n)]
        if not names and regex.pattern != "(?!)" and path.is_relative_to(SRC_DIR):
            add(3, "error", path, line, f"load_prompt({regex.pattern!r}) matches no prompt file")
        for name in names:
            effective = override.get(name, shipped.get(name))
            extra = PROMPTS_DIR / f"{name}.extra.md"
            for file in {effective, shipped.get(name), extra if extra.is_file() else None} - {None}:
                keys = set(PLACEHOLDER.findall(file.read_text(encoding="utf-8")))
                if kwargs is None:
                    continue
                for key in sorted(keys - kwargs):
                    severity = "error" if file in (effective, extra) else "warn"
                    add(1, severity, file, None, f"{{{{{key}}}}} has no value at {rel(path)}:{line} (KeyError at load)")
                if file == effective:
                    for key in sorted(kwargs - keys):
                        add(1, "warn", path, line, f"value {key}= is passed but {rel(file)} has no {{{{{key}}}}}")
    # A name handed to a helper that calls load_prompt with a variable is still a string literal somewhere.
    nodes = [n for path in code for n in ast.walk(ast.parse(path.read_text(encoding="utf-8")))]
    literals = {n.value for n in nodes if isinstance(n, ast.Constant) and isinstance(n.value, str)}
    # f"effort-{level}" and the like: only templates with a literal head, so f"{x}" does not match everything.
    templates = [to_regex(n) for n in nodes if isinstance(n, ast.JoinedStr) and re.match(r"\w", to_regex(n).pattern)]
    for name, file in sorted((shipped | override).items()):
        if name not in literals and not any(r.fullmatch(name) for r in templates + [c[0] for c in calls]):
            add(3, "warn", file, None, "no code loads this prompt")


# ---------------------------------------------------------------- check 2: overrides that hide shipped changes
def check_overrides() -> None:
    for file in sorted(PROMPTS_DIR.glob("*.md")):
        shipped = SHIPPED_PROMPTS_DIR / file.name
        if not shipped.is_file() or not shipped.read_text(encoding="utf-8").strip():
            continue
        if git_time(SRC_DIR, shipped) > git_time(BRAIN_DIR, file):
            add(2, "warn", file, None, f"shipped {rel(shipped)} changed after this override: the change never loads")
        else:
            add(2, "info", file, None, f"replaces all of {rel(shipped)}: later shipped fixes will not load")


# ---------------------------------------------------------------- check 4: broken references
PATH_SPAN = re.compile(r"`((?:/|~/|\$PRIS_ROOT/|\$PRIS_BRAIN/)[^`\s]+|(?:references|scripts|templates)/[^`\s]+|(?:users|prompts|scripts|memory|skills)/[^`\s]+\.(?:md|py|sh|json))`")
SKILL_REF = re.compile(r"`([a-z0-9]+(?:-[a-z0-9]+)+)` skill|skill `([a-z0-9]+(?:-[a-z0-9]+)+)`|load `([a-z0-9]+(?:-[a-z0-9]+)+)`")


def check_references(skills: set[str]) -> None:
    for file in md_files():
        text = file.read_text(encoding="utf-8")
        skill_dir = next((d for _, d, _ in brain.skill_dirs() if file.is_relative_to(d)), None)
        for m in PATH_SPAN.finditer(text):
            ref = m.group(1).rstrip(".,:;)")
            if re.search(r"[<>*{}\[\]$]", ref.replace("$PRIS_ROOT", "").replace("$PRIS_BRAIN", "")):
                continue
            target = expand(ref, skill_dir)
            if target is not None and not target.exists():
                add(4, "warn", file, line_of(text, m.start()), f"`{ref}` does not exist")
        for m in SKILL_REF.finditer(text):
            name = next(g for g in m.groups() if g)
            if name not in skills:
                add(4, "warn", file, line_of(text, m.start()), f"skill `{name}` does not exist")
        for m in re.finditer(r"related_skills:\s*\[([^\]]*)\]", text):
            for name in filter(None, (n.strip() for n in m.group(1).split(","))):
                if name not in skills:
                    add(4, "warn", file, line_of(text, m.start()), f"related skill `{name}` does not exist")


def expand(ref: str, skill_dir: Path | None) -> Path | None:
    root = BRAIN_DIR.parent
    if ref.startswith("$PRIS_ROOT/"):
        return root / ref.removeprefix("$PRIS_ROOT/")
    if ref.startswith("$PRIS_BRAIN/"):
        return BRAIN_DIR / ref.removeprefix("$PRIS_BRAIN/")
    if ref.startswith("~/"):
        return Path.home() / ref.removeprefix("~/")
    if ref.startswith("/"):
        top = Path("/", ref.split("/")[1])
        return Path(ref) if top.is_dir() and top != Path("/") else None
    if ref.split("/")[0] in ("references", "scripts", "templates"):
        # Only meaningful inside a skill; elsewhere these words name something else.
        return None if skill_dir is None else skill_dir / ref
    return BRAIN_DIR / ref


# ---------------------------------------------------------------- check 6: skill frontmatter
def check_frontmatter() -> None:
    for name, directory, _ in brain.skill_dirs():
        file = directory / "SKILL.md" if (directory / "SKILL.md").is_file() else directory / "SKILL.md.disabled"
        text = file.read_text(encoding="utf-8")
        m = re.match(r"---\n(.*?)\n---\n", text, re.S)
        if m is None:
            add(6, "error", file, 1, "no frontmatter")
            continue
        front = m.group(1)
        declared = re.search(r"(?m)^name:\s*(.+)$", front)
        if declared is None or declared.group(1).strip().strip("\"'") != name:
            add(6, "error", file, 2, f"frontmatter name does not match the directory `{name}`")
        description = re.search(r"(?m)^description:\s*(.+)$", front)
        if description is None:
            add(6, "error", file, 1, "no description: the skill never triggers")
            continue
        value = description.group(1).strip().strip("\"'")
        if not value.startswith("Use when"):
            add(6, "info", file, line_of(text, description.start()), "description does not start with `Use when`")
        if len(value) > 1024:
            add(6, "warn", file, line_of(text, description.start()), f"description is {len(value)} chars (limit 1024)")


# ---------------------------------------------------------------- check 7: always-loaded token budget
def check_budget() -> dict:
    files = [BRAIN_DIR / n for n in ALWAYS_LOADED] + sorted((BRAIN_DIR / "users").glob("*.md"))
    files += [PROMPTS_DIR / f"{n}.md" if (PROMPTS_DIR / f"{n}.md").is_file() else SHIPPED_PROMPTS_DIR / f"{n}.md"
              for n in ALWAYS_LOADED_PROMPTS]
    # A .extra.md is always loaded with its prompt; a .extra.sh's output is generated at load and not counted here.
    files += [PROMPTS_DIR / f"{n}.extra.md" for n in ALWAYS_LOADED_PROMPTS]
    current = {rel(f): len(f.read_text(encoding="utf-8")) // 4 for f in files if f.is_file()}
    descriptions = 0
    for _, directory, _ in brain.skill_dirs():
        file = directory / "SKILL.md"
        if file.is_file():
            m = re.search(r"(?m)^description:\s*(.+)$", file.read_text(encoding="utf-8"))
            descriptions += 0 if m is None else len(m.group(1)) // 4
    current["skill descriptions"] = descriptions
    previous = json.loads(HISTORY.read_text(encoding="utf-8"))["tokens"] if HISTORY.is_file() else {}
    for name, tokens in current.items():
        if tokens > 4000:
            add(7, "warn", None, None, f"{name} is ~{tokens} tokens, loaded on every turn of its channel")
        if name in previous and previous[name] and tokens > previous[name] * 1.2:
            add(7, "warn", None, None, f"{name} grew from ~{previous[name]} to ~{tokens} tokens since the last run")
    HISTORY.parent.mkdir(parents=True, exist_ok=True)
    HISTORY.write_text(json.dumps({"at": time.time(), "tokens": current}, indent=1), encoding="utf-8")
    return {"tokens": current, "previous": previous}


# ---------------------------------------------------------------- check 8: secrets and personal data
PII = {
    "CPF": re.compile(r"\b\d{3}\.\d{3}\.\d{3}-\d{2}\b"),
    "CNPJ": re.compile(r"\b\d{2}\.\d{3}\.\d{3}/\d{4}-\d{2}\b"),
    "API key": re.compile(r"\b(?:sk-[A-Za-z0-9_-]{20,}|ghp_[A-Za-z0-9]{30,}|AIza[0-9A-Za-z_-]{30,}|xox[abpr]-[A-Za-z0-9-]{10,})"),
    "private key": re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    "password": re.compile(r"(?i)\b(?:password|passwd|senha)\b\s*[:=]\s*\S{4,}"),
}


def check_secrets() -> None:
    # secret_values() also holds every .env value (URLs, host names); only credential-shaped ones count here.
    secrets = [s for s in load_config().secret_values()
               if len(s) >= 12 and "://" not in s and re.search(r"\d", s) and re.search(r"[A-Za-z]", s)]
    files = [p for p in BRAIN_DIR.rglob("*") if p.is_file() and ".git" not in p.parts and p.suffix in (".md", ".py", ".sh", ".json", ".yaml", ".js", ".txt", ".disabled")]
    files += [p for p in SRC_DIR.joinpath("prompts").glob("*.md")] + [p for p in SRC_DIR.joinpath("skills").rglob("*") if p.is_file()]
    for file in files:
        text = file.read_text(encoding="utf-8", errors="replace")
        for secret in secrets:
            if secret in text:
                add(8, "error", file, line_of(text, text.index(secret)), "contains a configured secret value in plain text")
        for label, regex in PII.items():
            for m in regex.finditer(text):
                add(8, "warn", file, line_of(text, m.start()), f"{label} in plain text: {m.group(0)[:6]}...")


# ---------------------------------------------------------------- check 9: language and typography
PT_WORDS = re.compile(r"(?i)\b(?:não|você|está|também|então|porque|quando|sempre|nunca|pra|com|para|uma|que|isso)\b")
EN_WORDS = re.compile(r"(?i)\b(?:the|and|to|of|is|when|with|for|never|always|this|that)\b")


def check_language() -> None:
    for file in md_files():
        text = file.read_text(encoding="utf-8")
        dashes = text.count("—") + text.count("–")
        if dashes:
            add(9, "info", file, line_of(text, min(i for i in (text.find("—"), text.find("–")) if i >= 0)), f"{dashes} em/en dashes")
        prose = strip_code(text)
        hits = [m for m in re.finditer(r"[^\n]+(?:\n[^\n]+)*", prose)
                if len(PT_WORDS.findall(m.group(0))) >= 3 and len(PT_WORDS.findall(m.group(0))) > len(EN_WORDS.findall(m.group(0)))]
        if hits:
            add(9, "info", file, line_of(text, hits[0].start()), f"{len(hits)} paragraphs read as Portuguese prose outside code and quotes")


# ---------------------------------------------------------------- check 10: cron job prompts
def check_cron(skills: set[str]) -> None:
    db = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    topics = {(str(r["chat_id"]), str(r["topic_id"])): r["deleted_at"] for r in db.execute("SELECT * FROM telegram_topics")}
    for job in db.execute("SELECT * FROM cron_jobs WHERE enabled = 1"):
        where = f"cron job {job['name']!r}"
        for m in SKILL_REF.finditer(job["prompt"]):
            name = next(g for g in m.groups() if g)
            if name not in skills:
                add(10, "error", None, None, f"{where} loads skill `{name}`, which does not exist")
        if job["last_status"] not in (None, "ok"):
            add(10, "warn", None, None, f"{where} last ran with status {job['last_status']!r}")
        chat, _, topic = job["deliver_chat_id"].partition(":")
        if topic and (chat, topic) not in topics:
            add(10, "warn", None, None, f"{where} delivers to topic {topic}, which was never seen")
        elif topic and topics[(chat, topic)] is not None:
            add(10, "error", None, None, f"{where} delivers to topic {topic}, which was deleted")


# ---------------------------------------------------------------- check 25: household terms in src
def check_leaks() -> list[str]:
    household = [p for p in [BRAIN_DIR / n for n in ALWAYS_LOADED] if p.is_file()]
    household += sorted((BRAIN_DIR / "users").glob("*.md")) + sorted(PROMPTS_DIR.glob("*.md"))
    corpus = "\n".join(p.read_text(encoding="utf-8") for p in household)
    terms = {p.stem for p in (BRAIN_DIR / "users").glob("*.md") if len(p.stem) >= 3}
    terms |= set(re.findall(r"\b(?:10|192\.168|172\.(?:1[6-9]|2\d|3[01]))(?:\.\d{1,3}){2,3}\b", corpus))
    terms |= set(re.findall(r"\b[a-z0-9-]+\.(?:casa|lan|home|internal|local)\b", corpus))
    terms |= set(re.findall(r"\b(?:light|switch|sensor|binary_sensor|media_player|cover|climate|button|lock|fan|camera)\.[a-z0-9_]{3,}\b", corpus))
    targets = sorted(SRC_DIR.joinpath("prompts").glob("*.md")) + sorted(p for p in SRC_DIR.joinpath("skills").rglob("*") if p.is_file())
    targets += [SRC_DIR / "AGENTS.md", SRC_DIR / "config.example.json"] + sorted(SRC_DIR.joinpath("templates").glob("*"))
    for file in targets:
        text = file.read_text(encoding="utf-8", errors="replace")
        for term in sorted(terms):
            for m in re.finditer(rf"(?i)\b{re.escape(term)}\b", text):
                add(25, "error", file, line_of(text, m.start()), f"household term `{term}` in shipped source")
    return sorted(terms)


def main() -> None:
    skills = {name for name, _, _ in brain.skill_dirs()}
    check_prompts()
    check_overrides()
    check_references(skills)
    check_frontmatter()
    budget = check_budget()
    check_secrets()
    check_language()
    check_cron(skills)
    leak_terms = check_leaks()
    skill_list = [{"name": name, "dir": str(directory), "shipped": shipped} for name, directory, shipped in brain.skill_dirs()]
    print(json.dumps({"findings": findings, "budget": budget, "leak_terms": leak_terms, "skills": skill_list,
                      "brain": str(BRAIN_DIR), "src": str(SRC_DIR), "db": str(DB_PATH)}, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
