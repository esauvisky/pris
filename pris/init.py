import json
import os
import secrets
import shutil
from pathlib import Path

from pris.core import brain

SRC_DIR = Path(__file__).resolve().parents[1]
TEMPLATES_DIR = SRC_DIR / "templates"
STARTER_FILES: tuple[str, ...] = ("SOUL.md", "IDENTITY.md", "USER.md", "MEMORY.md")


def init_root(root: Path) -> None:
    root = root.expanduser().resolve()
    config_path = root / "config.json"
    if config_path.exists():
        raise FileExistsError(f"{config_path} already exists")
    brain_dir = root / "brain"
    if (brain_dir / ".git").exists():
        raise FileExistsError(f"{brain_dir / '.git'} already exists")

    for rel in (
        "brain/prompts",
        "brain/skills",
        "brain/memory",
        "brain/scripts",
        "data",
        "workspace/.claude",
    ):
        (root / rel).mkdir(parents=True, exist_ok=True)

    skills_link = root / "workspace" / ".claude" / "skills"
    # Leave an existing skills symlink or directory alone when initializing into a prepared tree.
    if not skills_link.is_symlink() and not skills_link.exists():
        skills_link.symlink_to("../../brain/skills")

    for name in STARTER_FILES:
        shutil.copyfile(TEMPLATES_DIR / name, brain_dir / name)

    cfg = json.loads((SRC_DIR / "config.example.json").read_text(encoding="utf-8"))
    cfg["web"]["session_secret"] = secrets.token_hex(32)
    config_bytes = (json.dumps(cfg, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
    for path, content in ((config_path, config_bytes), (root / ".env", b"")):
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "wb") as f:
                fd = -1
                f.write(content)
        finally:
            if fd != -1:
                os.close(fd)

    brain.init_repo(brain_dir)

    print(f"Initialized pris root at {root}")
    print("Next steps:")
    print(f"  1. Edit {config_path} (LLM credentials, enabled channels).")
    print(f"  2. Add the first admin: PRIS_ROOT={root} python -m pris useradd alice admin [telegram_id]")
    print(f"  3. Set its admin panel password: PRIS_ROOT={root} python -m pris passwd alice")
    print(f"  4. Add secrets to {root / '.env'} if needed.")
    print(f"  5. Customize persona files in {brain_dir}.")
    print(f"  6. Run: PRIS_ROOT={root} python -m pris")
