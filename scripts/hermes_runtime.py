"""Resolve the environment committed for a Hermes checkout by its package manager."""
import hashlib
import json
import os
from pathlib import Path


def installed_runtime(root, home=None):
    # Mirror pm.environments.install_key without importing Hermes in Afterwords.
    key = hashlib.sha256(str(Path(root).resolve()).encode()).hexdigest()[:16]
    store = (home or Path.home()/'.hermes')/'installs'/key
    facts = store/'facts.json'
    if not facts.is_file():
        return None
    location = json.loads(facts.read_text())['packages']['venv']['environment']
    venv = Path(location)
    if not venv.is_absolute() or not venv.resolve().is_relative_to((store/'environments').resolve()):
        raise ValueError(f'Unexpected Hermes environment in {facts}')
    python = venv/'bin/python'
    sites = list((venv/'lib').glob('python3.*/site-packages'))
    if not python.is_file() or not os.access(python, os.X_OK) or len(sites) != 1 or not sites[0].is_dir():
        raise ValueError(f'Incomplete or ambiguous Hermes environment: {venv}')
    return python, sites[0]


def use_installed_python(root):
    """Enter the committed venv before importing Hermes in a standalone probe."""
    import sys
    runtime = installed_runtime(root)
    if runtime and Path(sys.prefix).resolve() != runtime[0].parent.parent.resolve():
        python = runtime[0]
        if Path(sys.executable) == python:
            raise RuntimeError(f'Hermes interpreter did not activate its environment: {python}')
        os.execv(python, [str(python), *sys.argv])
