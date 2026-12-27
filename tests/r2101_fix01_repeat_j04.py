#!/usr/bin/env python3
"""Independently repeat frozen J04 + serial FIFO tests, each a fresh pytest process."""
import argparse, hashlib, json, os, platform, subprocess, sys, time
from pathlib import Path

TEST = 'tests/test_r2101_blind.py'
SELECT = 'J04 or J02_fifo'


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repo', required=True, type=Path)
    parser.add_argument('--expect-sha', required=True)
    parser.add_argument('--output', required=True, type=Path)
    parser.add_argument('--repeat', default=50, type=int)
    opts = parser.parse_args()
    if opts.repeat < 50:
        parser.error('at least 50 repetitions required')
    repo = opts.repo.resolve()
    def git(*args):
        return subprocess.check_output(['git', '-C', str(repo), *args], text=True).strip()
    sha, tree = git('rev-parse', 'HEAD'), git('rev-parse', 'HEAD^{tree}')
    if sha != opts.expect_sha or git('status', '--porcelain', '--untracked-files=all'):
        parser.error('checkout must be clean and pinned to the complete expected SHA')
    output = opts.output.resolve()
    if output == repo or repo in output.parents:
        parser.error('output must be outside tested checkout')
    output.mkdir(parents=True, exist_ok=False)
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE='1')
    env.pop('PYTEST_ADDOPTS', None)
    command = [sys.executable, '-m', 'pytest', '-q', '-p', 'no:cacheprovider', TEST, '-k', SELECT]
    collect = subprocess.run(command + ['--collect-only'], cwd=repo, env=env,
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=60)
    (output / 'collect.txt').write_text(collect.stdout, encoding='utf8')
    nodes = [line.strip() for line in collect.stdout.splitlines() if line.startswith(TEST + '::')]
    if collect.returncode or not any('J02_fifo' in node for node in nodes) or len([n for n in nodes if 'J04' in n]) < 1:
        raise SystemExit('failed to collect frozen selection; see collect.txt')
    report = dict(sha=sha, tree=tree, test_sha256=hashlib.sha256((repo / TEST).read_bytes()).hexdigest(),
                  test_nodes=nodes, repetitions=opts.repeat, python=platform.python_version(),
                  pytest=subprocess.check_output([sys.executable, '-m', 'pytest', '--version'], text=True, env=env).strip(),
                  command=command[1:], iterations=[])
    receipt = output / 'receipt.json'
    def save():
        receipt.write_text(json.dumps(report, indent=2) + '\n', encoding='utf8')
    save()
    for i in range(1, opts.repeat+1):
        start = time.monotonic()
        try:
            r = subprocess.run(command, cwd=repo, env=env, stdout=subprocess.PIPE,
                               stderr=subprocess.STDOUT, timeout=60)
            code, log = r.returncode, r.stdout
            error = None
        except subprocess.TimeoutExpired as e:
            code, log, error = None, (e.stdout or b''), 'timeout'
        elapsed = round(time.monotonic() - start, 6)
        log_name = f'{i:03}.log'
        (output / log_name).write_bytes(log)
        report['iterations'].append(dict(index=i, exit_code=code, elapsed_seconds=elapsed,
                                         error=error, log=log_name,
                                         log_sha256=hashlib.sha256(log).hexdigest()))
        save()
        print(f'{i:03}/{opts.repeat} exit={code} {elapsed:.3f}s {error or ""}', flush=True)
    report['passed'] = sum(x['exit_code'] == 0 for x in report['iterations'])
    report['failed'] = opts.repeat - report['passed']
    report['checkout_unchanged'] = (git('rev-parse', 'HEAD') == sha and not git('status', '--porcelain', '--untracked-files=all'))
    save()
    return int(report['failed'] != 0 or not report['checkout_unchanged'])


if __name__ == '__main__':
    raise SystemExit(main())
