#!/usr/bin/env python3
"""Build the download site: the page, the installer and the package it installs.

    python scripts/build_site.py https://faustyna.example

The result in dist/site is static and can be hosted anywhere.
"""

import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from factory.engine import WORKFLOW_FILES  # noqa: E402


def build(site: str, target: Path) -> Path:
    # The address ends up in a shell script and in HTML.
    site = site.rstrip("/")
    if not re.fullmatch(r"https?://[A-Za-z0-9.-]+(:\d+)?(/[A-Za-z0-9._/-]+)?", site):
        raise SystemExit(f"Nieprawidłowy adres strony: {site}")
    shutil.rmtree(target, ignore_errors=True)
    target.mkdir(parents=True)
    with tempfile.TemporaryDirectory() as name:
        source = Path(name)
        shutil.copy(ROOT / "pyproject.toml", source)
        shutil.copytree(ROOT / "factory", source / "factory", ignore=shutil.ignore_patterns("__pycache__", "bundle"))
        for relative in WORKFLOW_FILES:
            shutil.copytree(ROOT / relative, source / "factory/bundle" / relative)
        subprocess.run([sys.executable, "-m", "pip", "wheel", "--quiet", "--no-deps", "--wheel-dir", target, source],
                       check=True)
    package = next(target.glob("*.whl")).name
    for file in ("index.html", "install.sh"):
        text = (ROOT / "site" / file).read_text()
        (target / file).write_text(text.replace("__SITE__", site).replace("__PACKAGE__", package))
    return target


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit(__doc__)
    print(build(sys.argv[1], ROOT / "dist/site"))
