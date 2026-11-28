#!/usr/bin/env python3
"""Deployment-layer fail-closed check for the Dispatching-Spawn patch.

Verifies a Hermes checkout carries exactly this patch release: every patched
file's SHA-256 against patches/manifest.json, plus source markers at each
insertion point. Exits 0 only on the patched state.

Why this exists: after a `hermes update` overwrites the patched sources, the
stock dispatcher no longer recognises `Session:` headers and routed cards
would silently fall back to the stock fresh-session behaviour. Run this after
any upgrade; a non-zero exit means "patch is gone — stop auto-dispatching
routed cards until re-applied or re-adapted".

No third-party dependencies: runs on any python3.

Usage: python3 verify.py [--hermes-root PATH] [--manifest PATH]
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys

DEFAULT_ROOT = os.path.expanduser('~/.hermes/hermes-agent')

# A string that only exists in a patched file (insertion-point markers).
MARKERS = {
    'hermes_cli/kanban_db_dispatch.py': '_session_route_admission',
    'hermes_cli/kanban_session_route.py': 'def parse_session_header',
    'gateway/session_kanban.py': '_routed_card_target',
    'gateway/session_managed_worker.py': 'routed_kanban_policy',
    'gateway/session_ingress.py': 'managed_policy(authority, ref, row)',
}


def sha256(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, 'rb') as handle:
        for chunk in iter(lambda: handle.read(1 << 16), b''):
            digest.update(chunk)
    return digest.hexdigest()


def main() -> int:
    here = os.path.dirname(os.path.abspath(__file__))
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--hermes-root', default=DEFAULT_ROOT,
                        help='Hermes checkout to verify (default %(default)s)')
    parser.add_argument('--manifest', default=os.path.join(here, '..', 'patches', 'manifest.json'),
                        help='patch manifest (default %(default)s)')
    args = parser.parse_args()

    try:
        with open(args.manifest, encoding='utf-8') as handle:
            manifest = json.load(handle)
    except (OSError, ValueError) as exc:
        print(f'FAIL: cannot read manifest {args.manifest}: {exc}', file=sys.stderr)
        return 2
    print(f"Dispatching-Spawn patch check — {manifest['name']} v{manifest['version']} "
          f"(baseline {manifest['upstream']['base_commit'][:12]}, {manifest['upstream']['version']})")
    print(f'root: {args.hermes_root}')

    failures = []
    for entry in manifest['files']:
        rel = entry['path']
        path = os.path.join(args.hermes_root, rel)
        if not os.path.isfile(path):
            failures.append(f'{rel}: file missing')
            continue
        actual = sha256(path)
        if actual == entry['sha256_after']:
            print(f'  ok    {rel}')
            continue
        if entry['sha256_before'] and actual == entry['sha256_before']:
            failures.append(f'{rel}: STOCK (patch not applied to this file)')
            continue
        failures.append(f'{rel}: HASH MISMATCH (modified or different patch version)')
        marker = MARKERS.get(rel)
        if marker and os.path.isfile(path):
            with open(path, encoding='utf-8', errors='replace') as handle:
                text = handle.read()
            if marker in text:
                print(f'        (marker present: content drifted, not stock)')
    if failures:
        print('\nFAIL — the checkout is not the verified patch state:')
        for failure in failures:
            print(f'  - {failure}')
        print('Stop auto-dispatching Session: cards (the stock dispatcher would silently\n'
              'route them to fresh sessions) until the patch is re-applied or re-adapted.')
        return 1
    print('\nOK — checkout matches the patch manifest exactly.')
    return 0


if __name__ == '__main__':
    sys.exit(main())
