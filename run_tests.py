"""Run Python integration/unit and frontend contract tests concurrently from one entry."""
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parent
# Tests that bind fixed loopback ports run sequentially in one dedicated worker.
SERIAL_PY = {
    'test_background.py', 'test_launcher.py', 'test_launcher_background.py',
    'test_reliability.py', 'test_web_routes.py', 'test_windows_integration.py',
}


def _run(command, env):
    return subprocess.run(command, cwd=ROOT, env=env, capture_output=True, text=True, encoding='utf-8', errors='replace')


def _run_py_group(files, env):
    modules = [f.stem for f in files]
    cmd = [sys.executable, '-X', 'utf8', '-m', 'unittest', *modules]
    return ','.join(modules), _run(cmd, env)


def main():
    started = time.monotonic()
    python_tests = ROOT / 'tests/python'
    frontend = ROOT / 'tests/frontend'
    node = shutil.which('node')
    if not node:
        print('Frontend tests require Node.js; cannot report a complete test run.')
        return 2
    env = {**os.environ, 'PYTHONPATH': f'{ROOT}{os.pathsep}{python_tests}', 'PYTHONUTF8': '1'}
    all_py = sorted(python_tests.glob('test_*.py'))
    serial = [f for f in all_py if f.name in SERIAL_PY]
    parallel = [f for f in all_py if f.name not in SERIAL_PY]
    workers = min(8, max(2, os.cpu_count() or 4))
    buckets = [[] for _ in range(max(1, workers - 1))]
    for idx, f in enumerate(parallel):
        buckets[idx % len(buckets)].append(f)
    groups = ([serial] if serial else []) + [b for b in buckets if b]

    futures = []
    with ThreadPoolExecutor(max_workers=len(groups) + 2) as pool:
        for grp in groups:
            futures.append(pool.submit(_run_py_group, grp, env))
        for name in ('test_app_ui.js', 'test_gallery.js'):
            futures.append(pool.submit(lambda n=name: (n, _run([node, str(frontend / n)], env))))
        failed = 0
        for fut in futures:
            label, res = fut.result()
            if res.returncode:
                failed = res.returncode
                print(f'=== FAILED: {label} ===')
                if res.stdout:
                    print(res.stdout)
                if res.stderr:
                    print(res.stderr)
            else:
                summary = next((line for line in reversed((res.stderr + '\n' + res.stdout).splitlines())
                                if line.startswith(('Ran ', 'ℹ pass', 'OK'))), 'OK')
                print(f'PASS {label[:60]}: {summary}')
    print(f'All test suites finished in {time.monotonic() - started:.1f}s')
    return failed


if __name__ == '__main__':
    raise SystemExit(main())
