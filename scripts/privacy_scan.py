#!/usr/bin/env python3
"""Release privacy scan for the Dispatching-Spawn patch repo.

Checks every git-tracked file (patch email headers and diff bodies
included) plus commit metadata for environment-identifying values
before a release is pushed.

Usage:
    python3 scripts/privacy_scan.py [REPO_ROOT] [--extra FILE]

Exit 0 = clean; exit 1 = findings listed as file:line:category.

Generic values are not findings: ``$HOME``/``~`` paths, ``~/.hermes``
install conventions, ``localhost`` example endpoints, and the repo's
public identity (annipu.com / annipu.local authoring, the repo URL).
Project-specific names (member profiles, internal archive references,
this project's identifiers) are not embedded here — list them as
regexes, one per line, in an untracked ``privacy-patterns.local`` at the
repo root (or pass ``--extra FILE``), so the published check never
republishes what it guards against.
"""
import argparse
import os
import re
import subprocess
import sys

BUILTIN = [
    ('user_path', re.compile(r'/Users/[A-Za-z0-9_.-]+/')),
    ('volume', re.compile(r'/Volumes/[^\\s\'"]+')),
    ('isolated_home', re.compile(r'\\.hermes-acc[/$\\s]')),
    ('host_uid', re.compile(r'\\buid:(?!1000\\b|65534\\b)\\d{3,}\\b')),
    ('real_task', re.compile(r'\\bt_[0-9a-f]{8}\\b')),
    ('real_session', re.compile(r'\\blocal-[0-9a-f]{16,}\\b')),
    ('private_email', re.compile(
        r'[A-Za-z0-9._%+-]+@(?!annipu\\.(?:com|local)\\b|example\\.|noreply\\.github)'
        r'[A-Za-z0-9.-]+\\.[A-Za-z]{2,}')),
]
SELF = 'scripts/privacy_scan.py'


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('root', nargs='?', default='.')
    ap.add_argument('--extra', default='privacy-patterns.local')
    args = ap.parse_args()
    root = os.path.abspath(args.root)
    pats = list(BUILTIN)
    extra = os.path.join(root, args.extra)
    if os.path.isfile(extra):
        for line in open(extra, encoding='utf-8'):
            line = line.strip()
            if line and not line.startswith('#'):
                pats.append(('extra:' + line[:24], re.compile(line)))
    files = subprocess.run(['git', '-C', root, 'ls-files'],
                           capture_output=True, text=True).stdout.split('\\n')
    findings = []
    for f in files:
        if not f or f == SELF or not os.path.isfile(os.path.join(root, f)):
            continue
        try:
            text = open(os.path.join(root, f), encoding='utf-8', errors='ignore').read()
        except OSError:
            continue
        for name, pat in pats:
            for m in pat.finditer(text):
                findings.append('%s:%d:%s' % (f, text.count('\\n', 0, m.start()) + 1, name))
    meta = subprocess.run(['git', '-C', root, 'log', '--all', '--format=%H %s%n%b'],
                          capture_output=True, text=True).stdout
    for name, pat in pats:
        if pat.search(meta):
            findings.append('commit-metadata:' + name)
    if findings:
        print('privacy findings: %d' % len(findings))
        for f in findings[:60]:
            print('  ' + f)
        sys.exit(1)
    print('privacy scan: CLEAN (tracked files + commit metadata)')


if __name__ == '__main__':
    main()
