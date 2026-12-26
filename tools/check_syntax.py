# -*- coding: utf-8 -*-
"""Parse every production Python module; a failed check exits nonzero."""
import ast
from pathlib import Path
import sys


def main(root=None):
    root = Path(root) if root is not None else Path(__file__).resolve().parents[1]
    files = [root / 'main.py', *sorted((root / 'brb02').rglob('*.py'))]
    failures = 0
    for path in files:
        try:
            ast.parse(path.read_text(encoding='utf-8-sig'), filename=str(path))
            print('OK ', path.relative_to(root))
        except (SyntaxError, OSError, UnicodeError) as exc:
            failures += 1
            print('ERR', path.relative_to(root), exc)
    print(f'语法检查: {len(files) - failures}/{len(files)} 通过')
    return 1 if failures else 0


if __name__ == '__main__':
    sys.stdout.reconfigure(encoding='utf-8', errors='replace')
    raise SystemExit(main())
