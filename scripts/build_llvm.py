#!/usr/bin/env python3
"""Clone, configure, build, and package the pinned LLVM/Clang toolchain from source."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys


def _xcrun(*args: str) -> Path:
    return Path(subprocess.check_output(['/usr/bin/xcrun', *args], text=True).strip())


def _checkout(source_dir: Path, repo_url: str, revision: str) -> None:
    if source_dir.exists():
        shutil.rmtree(source_dir)
    source_dir.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(['git', 'init', str(source_dir)], check=True)
    subprocess.run(
        ['git', 'fetch', '--depth=1', '--no-tags', repo_url, revision],
        cwd=source_dir,
        check=True,
    )
    subprocess.run(['git', 'checkout', '--detach', revision], cwd=source_dir, check=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--spec', type=Path, required=True)
    parser.add_argument('--work-dir', type=Path, default=Path('work'))
    parser.add_argument('--output-dir', type=Path, default=Path('dist'))
    parser.add_argument('--jobs', type=int, default=os.cpu_count() or 4)
    parser.add_argument('--asset-name', default='polypatch-llvm-21.1.6-fb5f84d903a3-macos-arm64')
    parser.add_argument('--enable-zstd', choices=('ON', 'OFF'), default='ON')
    args = parser.parse_args(argv)

    spec = json.loads(args.spec.read_text(encoding='utf-8'))
    work_dir = args.work_dir.resolve()
    source_dir = work_dir / 'sources/llvm-project'
    build_dir = work_dir / 'build/backend'

    if not (source_dir / '.git').exists():
        _checkout(source_dir, spec['upstreamRepo'], spec['sourceRevision'])

    c_compiler = _xcrun('--find', 'clang')
    cxx_compiler = _xcrun('--find', 'clang++')
    sdk_root = _xcrun('--sdk', 'macosx', '--show-sdk-path')

    settings = {
        **spec['requiredCMakeFlags'],
        'CMAKE_C_COMPILER': str(c_compiler),
        'CMAKE_CXX_COMPILER': str(cxx_compiler),
        'CMAKE_OSX_SYSROOT': str(sdk_root),
        'CMAKE_EXPORT_COMPILE_COMMANDS': 'ON',
        'LLVM_ENABLE_PROJECTS': 'clang',
        'LLVM_ENABLE_ZSTD': args.enable_zstd,
        'LLVM_INCLUDE_TESTS': 'OFF',
        'LLVM_INCLUDE_EXAMPLES': 'OFF',
        'LLVM_INCLUDE_BENCHMARKS': 'OFF',
    }
    subprocess.run(
        [
            'cmake',
            '-S', str(source_dir / 'llvm'),
            '-B', str(build_dir),
            *[f'-D{k}={v}' for k, v in settings.items()],
        ],
        check=True,
    )

    targets = [name.removeprefix('lib').removesuffix('.a') for name in spec['libraries']]
    for tool in spec['runtimeTools']:
        if tool == 'clang++':
            continue
        targets.append(tool)
    subprocess.run(
        ['cmake', '--build', str(build_dir), '--parallel', str(args.jobs), '--target', *sorted(set(targets))],
        check=True,
    )

    package_script = Path(__file__).resolve().with_name('package_llvm.py')
    subprocess.run(
        [
            sys.executable,
            str(package_script),
            '--spec', str(args.spec),
            '--build-dir', str(build_dir),
            '--source-dir', str(source_dir),
            '--output-dir', str(args.output_dir),
            '--asset-name', args.asset_name,
        ],
        check=True,
    )
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
