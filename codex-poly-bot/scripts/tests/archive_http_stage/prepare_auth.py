"""Copy exact existing auth/audit source and minimal dependencies into test image.

Intentionally do not load the aggregate app.services initializer, which imports
execution services. No modified authentication logic, no production settings.
"""
import shutil
import sys
from pathlib import Path

SOURCE = Path(__file__).resolve().parents[3] / "backend/app"


def prepare(destination):
    target = Path(destination) / "app"
    if target.exists():
        raise FileExistsError("expected a fresh test package")
    target.mkdir(parents=True)
    shutil.copyfile(SOURCE / "__init__.py", target / "__init__.py")
    for name in ("db", "domain"):
        shutil.copytree(SOURCE / name, target / name,
                        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    (target / "services").mkdir()
    (target / "services/__init__.py").write_text(
        '"""Isolated test package: do not import the production service aggregate."""\n')
    for name in ("auth_service.py", "audit_service.py"):
        shutil.copyfile(SOURCE / "services" / name, target / "services" / name)
    assert sorted(p.name for p in (target / "services").iterdir()) == [
        "__init__.py", "audit_service.py", "auth_service.py"]


if __name__ == "__main__":
    prepare(sys.argv[1])
