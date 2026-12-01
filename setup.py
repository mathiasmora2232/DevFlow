"""Build hook: bundle the canonical skills into the wheel as devflow/_bundled/skills.

The source of truth stays in ./skills; the copy only exists inside build artifacts so a pipx/wheel
install can run `devflow skills instalar` without the repository checkout.
"""
import shutil
from pathlib import Path

from setuptools import setup
from setuptools.command.build_py import build_py

ROOT = Path(__file__).resolve().parent


class BuildWithSkills(build_py):
    def run(self):
        super().run()
        src = ROOT / "skills"
        if src.is_dir():
            dest = Path(self.build_lib) / "devflow" / "_bundled" / "skills"
            if dest.exists():
                shutil.rmtree(dest)
            shutil.copytree(src, dest, ignore=shutil.ignore_patterns("__pycache__"))


setup(cmdclass={"build_py": BuildWithSkills})
