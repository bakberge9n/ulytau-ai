"""Native launcher. Load a private KEY=VALUE file without shell evaluation."""
from __future__ import annotations

import argparse
import os
from pathlib import Path
import re
import runpy
import sys

ROOT = Path(__file__).resolve().parents[1]


def load_env(path: Path) -> None:
    values = {}
    for line_number, line in enumerate(path.read_text(encoding='utf-8-sig').splitlines(), 1):
        line = line.strip()
        if not line or line.startswith('#'):
            continue
        key, sep, value = line.partition('=')
        key = key.strip()
        if not sep or not re.fullmatch(r'[A-Z][A-Z0-9_]*', key):
            raise ValueError(f'Invalid environment-file line {line_number}')
        if key in values:
            raise ValueError(f'Duplicate environment name on line {line_number}')
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {'"', "'"}:
            value = value[1:-1]
        if '\x00' in value:
            raise ValueError(f'Invalid environment-file value on line {line_number}')
        # Values are literal. No ${...}, command substitution or escape evaluation.
        values[key] = value
    os.environ.update(values)


def main(argv=None) -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument('--env-file', type=Path, default=Path('.env'))
    parser.add_argument('service', choices=['api', 'worker', 'fleet', 'monitor', 'notifier', 'preflight', 'backup', 'restore'])
    args, remaining = parser.parse_known_args(argv)
    environment_path = args.env_file.resolve()
    try:
        load_env(environment_path)
    except (OSError, ValueError) as exc:
        parser.error(f'Cannot load private environment: {type(exc).__name__}')
    os.chdir(environment_path.parent)
    sys.path.insert(0, str(ROOT))
    modules = {'api': 'uvicorn', 'worker': 'backend.worker', 'notifier': 'backend.notifier',
               'fleet': 'backend.fleet', 'monitor': 'backend.monitor',
               'preflight': 'scripts.preflight', 'backup': 'scripts.backup_instance',
               'restore': 'scripts.restore_instance'}
    if args.service == 'api':
        remaining = ['backend.app.main:app', '--host', '127.0.0.1', '--port', '8000', *remaining]
    sys.argv = [modules[args.service], *remaining]
    runpy.run_module(modules[args.service], run_name='__main__')


if __name__ == '__main__':
    main()
