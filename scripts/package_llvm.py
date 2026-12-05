#!/usr/bin/env python3
"""Package a pinned LLVM/Clang build tree or relocatable prefix into an optimized archive."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tarfile
import tempfile


def _read_cmake_cache(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for line in path.read_text(encoding='utf-8').splitlines():
        if line and not line.startswith(('#', '//')) and '=' in line:
            key, value = line.split('=', 1)
            values[key.split(':', 1)[0]] = value
    return values


def _verify_source_checkout(source_dir: Path, expected_revision: str) -> None:
    if not source_dir.is_dir():
        raise ValueError(f'Source directory does not exist: {source_dir}')
    env = {**os.environ, 'GIT_OPTIONAL_LOCKS': '0'}
    revision = subprocess.check_output(
        ['git', '-c', 'core.fsmonitor=false', '-C', str(source_dir), 'rev-parse', 'HEAD'],
        text=True,
        env=env,
    ).strip()
    if revision != expected_revision:
        raise ValueError(f'Source revision mismatch: expected {expected_revision}, got {revision}')
    delta = subprocess.check_output(
        ['git', '-c', 'core.fsmonitor=false', '-C', str(source_dir), 'diff', '--no-ext-diff', 'HEAD', '--'],
        env=env,
    )
    untracked = subprocess.check_output(
        ['git', '-c', 'core.fsmonitor=false', '-C', str(source_dir), 'ls-files', '--others', '--exclude-standard', '-z'],
        env=env,
    )
    if delta or untracked:
        raise ValueError(f'Source checkout has uncommitted modifications or untracked files: {source_dir}')


def _verify_build_tree(build_dir: Path, spec: dict) -> dict[str, str]:
    cache_path = build_dir / 'CMakeCache.txt'
    if not cache_path.is_file():
        raise ValueError(f'CMakeCache.txt not found: {cache_path}')
    cache = _read_cmake_cache(cache_path)
    mismatches = {
        key: (expected, cache.get(key))
        for key, expected in spec['requiredCMakeFlags'].items()
        if cache.get(key) != expected
    }
    if mismatches:
        raise ValueError(f'CMakeCache mismatches required flags: {mismatches}')

    llvm_config_cmake = build_dir / 'lib/cmake/llvm/LLVMConfig.cmake'
    if not llvm_config_cmake.is_file():
        raise ValueError(f'Missing LLVMConfig.cmake: {llvm_config_cmake}')
    expected_version = f'set(LLVM_PACKAGE_VERSION {spec["packageVersion"]})'
    if expected_version not in llvm_config_cmake.read_text(encoding='utf-8').splitlines():
        raise ValueError(f'LLVMConfig.cmake does not declare {expected_version}')

    lib_dir = (build_dir / 'lib').resolve()
    for name in spec['libraries']:
        candidate = build_dir / 'lib' / name
        if not candidate.is_file() or candidate.resolve().parent != lib_dir:
            raise ValueError(f'Missing or misplaced static archive: {candidate}')

    bin_dir = (build_dir / 'bin').resolve()
    for name in spec['runtimeTools']:
        candidate = build_dir / 'bin' / name
        if not candidate.is_file() or candidate.resolve().parent != bin_dir:
            raise ValueError(f'Missing or misplaced runtime tool: {candidate}')

    return cache


def _verify_existing_prefix(prefix: Path, spec: dict) -> dict:
    manifest_path = prefix / 'polypatch-llvm-manifest.json'
    if not manifest_path.is_file():
        raise ValueError(f'Manifest not found: {manifest_path}')
    manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
    if (manifest.get('schemaVersion') != 1
            or manifest.get('layout') != 'relocatable-install-prefix'
            or manifest.get('packageVersion') != spec['packageVersion']
            or manifest.get('sourceRevision') != spec['sourceRevision']
            or manifest.get('target') != spec['target']
            or manifest.get('cmakeFlags') != spec['requiredCMakeFlags']):
        raise ValueError(f'Prefix manifest mismatches spec: {manifest_path}')

    for rel in (
        'include/llvm',
        'include/clang',
        'lib/cmake/llvm/LLVMConfig.cmake',
        'lib/cmake/llvm/LLVMExports.cmake',
        'lib/cmake/clang/ClangConfig.cmake',
        'lib/cmake/clang/ClangTargets.cmake',
    ):
        if not (prefix / rel).exists():
            raise ValueError(f'Prefix missing required entry: {prefix / rel}')

    lib_dir = (prefix / 'lib').resolve()
    for name in spec['libraries']:
        candidate = prefix / 'lib' / name
        if not candidate.is_file() or candidate.resolve().parent != lib_dir:
            raise ValueError(f'Missing or misplaced static archive: {candidate}')

    bin_dir = (prefix / 'bin').resolve()
    for name in spec['runtimeTools']:
        candidate = prefix / 'bin' / name
        if not candidate.is_file() or candidate.resolve().parent != bin_dir:
            raise ValueError(f'Missing or misplaced runtime tool: {candidate}')

    return manifest


def _copy_tool_and_internal_symlinks(build_bin: Path, stage_bin: Path, tool_name: str) -> None:
    src_bin = build_bin.resolve()
    current = build_bin / tool_name
    visited: set[Path] = set()
    chain: list[tuple[Path, Path]] = []
    while current.is_symlink():
        if current in visited:
            raise ValueError(f'Symlink loop in bin tool: {current}')
        visited.add(current)
        target_raw = Path(os.readlink(current))
        resolved_next = (current.parent / target_raw).resolve()
        if resolved_next.parent != src_bin:
            raise ValueError(f'Tool symlink escapes {src_bin}: {current} -> {target_raw}')
        chain.append((current, resolved_next))
        current = current.parent / resolved_next.name

    real_src = current.resolve()
    if real_src.parent != src_bin or not real_src.is_file():
        raise ValueError(f'Resolved tool is invalid: {real_src}')
    real_dst = stage_bin / real_src.name
    if not real_dst.exists():
        shutil.copy2(real_src, real_dst)
        real_dst.chmod(0o755)

    for link_src, link_target in reversed(chain):
        link_dst = stage_bin / link_src.name
        if link_dst.exists() or link_dst.is_symlink():
            continue
        link_dst.symlink_to(link_target.name)


def _otool_dependencies(binary: Path) -> list[str]:
    output = subprocess.check_output(['otool', '-L', str(binary)], text=True)
    lines = output.splitlines()[1:]
    deps: list[str] = []
    for line in lines:
        stripped = line.strip()
        if not stripped:
            continue
        path = stripped.split(' (compatibility version', 1)[0]
        deps.append(path)
    return deps


def _is_macho_binary(path: Path) -> bool:
    if path.is_symlink() or not path.is_file():
        return False
    with path.open('rb') as stream:
        magic = stream.read(4)
    return magic in {
        b'\xfe\xed\xfa\xce',
        b'\xce\xfa\xed\xfe',
        b'\xfe\xed\xfa\xcf',
        b'\xcf\xfa\xed\xfe',
        b'\xca\xfe\xba\xbe',
        b'\xbe\xba\xfe\xca',
    }


def _is_allowed_dylib_dep(dep: str) -> bool:
    return dep.startswith(('/usr/lib/', '/System/Library/', '@loader_path/', '@rpath/'))


def _audit_stage_dylibs(stage: Path) -> None:
    candidates = [*sorted((stage / 'bin').iterdir()), *sorted((stage / 'lib').glob('*.dylib'))]
    for candidate in candidates:
        if candidate.is_symlink() or not _is_macho_binary(candidate):
            continue
        for dep in _otool_dependencies(candidate):
            if not _is_allowed_dylib_dep(dep):
                raise ValueError(f'Non-relocatable dylib dependency remains in {candidate}: {dep}')


def _bundle_and_relink_zstd(stage: Path, cache: dict[str, str]) -> list[str]:
    stage_bin = stage / 'bin'
    stage_lib = stage / 'lib'
    stage_include = stage / 'include'

    external_zstd_paths: set[str] = set()
    bin_deps: dict[Path, list[str]] = {}
    for entry in sorted(stage_bin.iterdir()):
        if not _is_macho_binary(entry):
            continue
        deps = _otool_dependencies(entry)
        bin_deps[entry] = deps
        for dep in deps:
            if _is_allowed_dylib_dep(dep):
                continue
            if Path(dep).name.startswith('libzstd') and dep.endswith('.dylib'):
                external_zstd_paths.add(dep)
            else:
                raise ValueError(f'Unsupported external dylib dependency in {entry}: {dep}')

    bundled: list[str] = []
    if not external_zstd_paths:
        return bundled

    resolved_sources = {Path(p).resolve() for p in external_zstd_paths}
    if len(resolved_sources) != 1:
        raise ValueError(f'Expected single libzstd dylib source, got: {sorted(map(str, resolved_sources))}')
    zstd_src = next(iter(resolved_sources))
    if not zstd_src.is_file():
        raise ValueError(f'Referenced libzstd dylib not found: {zstd_src}')

    bundled_dylib = stage_lib / 'libzstd.1.dylib'
    shutil.copy2(zstd_src, bundled_dylib)
    bundled_dylib.chmod(0o755)
    subprocess.run(['install_name_tool', '-id', '@rpath/libzstd.1.dylib', str(bundled_dylib)], check=True)
    subprocess.run(['codesign', '--force', '--sign', '-', str(bundled_dylib)], check=True)

    alias = stage_lib / 'libzstd.dylib'
    if alias.exists() or alias.is_symlink():
        alias.unlink()
    alias.symlink_to('libzstd.1.dylib')
    bundled.append('lib/libzstd.1.dylib')

    zstd_include_dir = Path(cache.get('zstd_INCLUDE_DIR', ''))
    if not zstd_include_dir.is_dir():
        zstd_include_dir = zstd_src.parent.parent / 'include'
    for header in ('zstd.h', 'zstd_errors.h', 'zdict.h'):
        src_header = zstd_include_dir / header
        if src_header.is_file():
            shutil.copy2(src_header, stage_include / header)
    if not (stage_include / 'zstd.h').is_file():
        raise ValueError(f'zstd.h not found in {zstd_include_dir}')

    for binary, deps in bin_deps.items():
        changes = [dep for dep in deps if dep in external_zstd_paths]
        if not changes:
            continue
        binary.chmod(binary.stat().st_mode | 0o200)
        cmd = ['install_name_tool']
        for old_dep in changes:
            cmd.extend(['-change', old_dep, '@loader_path/../lib/libzstd.1.dylib'])
        cmd.append(str(binary))
        subprocess.run(cmd, check=True)
        subprocess.run(['codesign', '--force', '--sign', '-', str(binary)], check=True)

    _audit_stage_dylibs(stage)
    _patch_find_zstd_cmake(stage / 'lib/cmake/llvm/Findzstd.cmake')
    return bundled


def _patch_find_zstd_cmake(path: Path) -> None:
    if not path.is_file():
        raise ValueError(f'Findzstd.cmake missing from stage: {path}')
    original = path.read_text(encoding='utf-8')
    prelude = (
        '# Prefer bundled relocatable zstd from this LLVM prefix.\n'
        'get_filename_component(_polypatch_llvm_prefix "${CMAKE_CURRENT_LIST_DIR}/../../.." ABSOLUTE)\n'
        'if(EXISTS "${_polypatch_llvm_prefix}/include/zstd.h")\n'
        '  set(zstd_INCLUDE_DIR "${_polypatch_llvm_prefix}/include" CACHE PATH "Bundled zstd include dir" FORCE)\n'
        'endif()\n'
        'if(EXISTS "${_polypatch_llvm_prefix}/lib/libzstd.1.dylib")\n'
        '  set(zstd_LIBRARY "${_polypatch_llvm_prefix}/lib/libzstd.1.dylib" CACHE FILEPATH "Bundled zstd library" FORCE)\n'
        'endif()\n'
        'unset(_polypatch_llvm_prefix)\n\n'
    )
    path.write_text(prelude + original, encoding='utf-8')


def _strip_binaries_and_archives(stage: Path) -> None:
    # Preserve exported global symbols on binaries (strip -x) so Clang AST plugins continue resolving.
    for entry in sorted((stage / 'bin').iterdir()):
        if not _is_macho_binary(entry):
            continue
        entry.chmod(entry.stat().st_mode | 0o200)
        subprocess.run(['strip', '-x', str(entry)], check=True)
        subprocess.run(['codesign', '--force', '--sign', '-', str(entry)], check=True, stderr=subprocess.DEVNULL)

    for archive in sorted((stage / 'lib').glob('libLLVM*.a')):
        if archive.is_symlink() or not archive.is_file():
            continue
        archive.chmod(archive.stat().st_mode | 0o200)
        subprocess.run(['strip', '-S', '-x', str(archive)], check=True)

    _audit_stage_dylibs(stage)


def _prune_export_check_files(export_release_path: Path, stage: Path) -> None:
    if not export_release_path.is_file():
        raise ValueError(f'Missing CMake release export file: {export_release_path}')
    lines = export_release_path.read_text(encoding='utf-8').splitlines(keepends=True)

    target_files: dict[str, list[str]] = {}
    file_line_re = re.compile(r'^list\(APPEND _cmake_import_check_files_for_(\S+)\s+(.*)\)\s*$')
    target_line_re = re.compile(r'^list\(APPEND _cmake_import_check_targets\s+(\S+)\s+\)\s*$')
    prefix_path_re = re.compile(r'"\$\{_IMPORT_PREFIX\}/([^"]+)"')

    for line in lines:
        match = file_line_re.match(line)
        if match:
            target = match.group(1)
            paths = prefix_path_re.findall(match.group(2))
            target_files.setdefault(target, []).extend(paths)

    drop_targets: set[str] = set()
    for target, rel_paths in target_files.items():
        if any(not (stage / rel).exists() for rel in rel_paths):
            drop_targets.add(target)

    filtered: list[str] = []
    for line in lines:
        m_target = target_line_re.match(line)
        if m_target and m_target.group(1) in drop_targets:
            continue
        m_file = file_line_re.match(line)
        if m_file and m_file.group(1) in drop_targets:
            continue
        filtered.append(line)

    export_release_path.write_text(''.join(filtered), encoding='utf-8')


def _sanitize_and_audit_cmake(stage: Path, build_dir: Path, source_dir: Path | None) -> None:
    llvm_config_cmake = stage / 'lib/cmake/llvm/LLVMConfig.cmake'
    text = llvm_config_cmake.read_text(encoding='utf-8')
    new_text, count = re.subn(
        r'^set\(LLVM_DEFAULT_EXTERNAL_LIT "[^"]*"\)$',
        'set(LLVM_DEFAULT_EXTERNAL_LIT "${LLVM_TOOLS_BINARY_DIR}/llvm-lit")',
        text,
        flags=re.MULTILINE,
    )
    if count != 1:
        raise ValueError('Failed to rewrite LLVM_DEFAULT_EXTERNAL_LIT in LLVMConfig.cmake')
    llvm_config_cmake.write_text(new_text, encoding='utf-8')

    _prune_export_check_files(stage / 'lib/cmake/llvm/LLVMExports-release.cmake', stage)
    _prune_export_check_files(stage / 'lib/cmake/clang/ClangTargets-release.cmake', stage)

    forbidden_tokens = [str(build_dir), str(build_dir.resolve()), '/Users/', '/opt/homebrew/', '/usr/local/']
    if source_dir is not None:
        forbidden_tokens.extend([str(source_dir), str(source_dir.resolve())])

    for path in sorted((stage / 'lib/cmake').rglob('*')):
        if not path.is_file():
            continue
        content = path.read_text(encoding='utf-8')
        for token in forbidden_tokens:
            if token and token in content:
                raise ValueError(f'Forbidden host path token {token!r} found in {path}')


def _extract_provenance(stage: Path) -> dict[str, str]:
    llvm_config = stage / 'bin/llvm-config'
    otool_out = subprocess.check_output(['otool', '-l', str(llvm_config)], text=True)
    minos = ''
    sdk = ''
    in_build_version = False
    for line in otool_out.splitlines():
        stripped = line.strip()
        if stripped.startswith('cmd LC_BUILD_VERSION'):
            in_build_version = True
            continue
        if in_build_version:
            if stripped.startswith('cmd '):
                break
            if stripped.startswith('minos '):
                minos = stripped.split(None, 1)[1]
            elif stripped.startswith('sdk '):
                sdk = stripped.split(None, 1)[1]

    xcode_lines = subprocess.check_output(['xcodebuild', '-version'], text=True).splitlines()
    xcode_summary = ' '.join(line.strip() for line in xcode_lines if line.strip())
    return {
        'macosMinOS': minos,
        'sdkVersion': sdk,
        'xcode': xcode_summary,
    }


def _smoke_test_stage(stage: Path, spec: dict, scratch_parent: Path) -> None:
    llvm_config = stage / 'bin/llvm-config'
    info = subprocess.check_output(
        [str(llvm_config), '--version', '--includedir', '--libdir', '--cmakedir', '--has-rtti'],
        text=True,
    ).splitlines()
    if len(info) != 5:
        raise ValueError(f'Unexpected llvm-config output: {info}')
    version, includedir, libdir, cmakedir, has_rtti = info
    if version != spec['packageVersion']:
        raise ValueError(f'llvm-config --version mismatch: {version}')
    if Path(includedir).resolve() != (stage / 'include').resolve():
        raise ValueError(f'llvm-config --includedir mismatch: {includedir}')
    if Path(libdir).resolve() != (stage / 'lib').resolve():
        raise ValueError(f'llvm-config --libdir mismatch: {libdir}')
    if Path(cmakedir).resolve() != (stage / 'lib/cmake/llvm').resolve():
        raise ValueError(f'llvm-config --cmakedir mismatch: {cmakedir}')
    expected_rtti = 'YES' if spec['requiredCMakeFlags']['LLVM_ENABLE_RTTI'] == 'ON' else 'NO'
    if has_rtti != expected_rtti:
        raise ValueError(f'llvm-config --has-rtti mismatch: {has_rtti} != {expected_rtti}')

    for tool_name in spec['runtimeTools']:
        tool_path = stage / 'bin' / tool_name
        subprocess.run([str(tool_path), '--version'], check=True, stdout=subprocess.DEVNULL)

    c_compiler = subprocess.check_output(['xcrun', '--find', 'clang'], text=True).strip()
    sdk = subprocess.check_output(['xcrun', '--sdk', 'macosx', '--show-sdk-path'], text=True).strip()
    clang_xx = subprocess.check_output(['xcrun', '--find', 'clang++'], text=True).strip()
    with tempfile.TemporaryDirectory(prefix='polypatch-llvm-smoke-', dir=scratch_parent) as tmp:
        tmp_dir = Path(tmp)
        src_dir = tmp_dir / 'src'
        bld_dir = tmp_dir / 'bld'
        src_dir.mkdir()
        (src_dir / 'main.cpp').write_text(
            '#include "llvm/IR/LLVMContext.h"\n'
            '#include "clang/AST/ASTConsumer.h"\n'
            'int main() { llvm::LLVMContext ctx; (void)ctx; return 0; }\n',
            encoding='utf-8',
        )
        (src_dir / 'CMakeLists.txt').write_text(
            'cmake_minimum_required(VERSION 3.21)\n'
            'project(LLVMStageSmoke LANGUAGES C CXX)\n'
            'set(CMAKE_CXX_STANDARD 17)\n'
            f'find_package(LLVM {spec["packageVersion"]} EXACT CONFIG REQUIRED PATHS "{stage / "lib/cmake/llvm"}" NO_DEFAULT_PATH)\n'
            f'find_package(Clang {spec["packageVersion"]} EXACT CONFIG REQUIRED PATHS "{stage / "lib/cmake/clang"}" NO_DEFAULT_PATH)\n'
            'add_executable(smoke main.cpp)\n'
            'target_include_directories(smoke SYSTEM PRIVATE ${LLVM_INCLUDE_DIRS} ${CLANG_INCLUDE_DIRS})\n'
            'target_compile_options(smoke PRIVATE -fno-rtti)\n'
            'llvm_config(smoke Core Support)\n',
            encoding='utf-8',
        )
        subprocess.run(
            [
                'cmake',
                '-S', str(src_dir),
                '-B', str(bld_dir),
                f'-DCMAKE_C_COMPILER={c_compiler}',
                f'-DCMAKE_CXX_COMPILER={clang_xx}',
                f'-DCMAKE_OSX_SYSROOT={sdk}',
            ],
            check=True,
        )
        subprocess.run(['cmake', '--build', str(bld_dir), '--parallel', '4'], check=True)
        smoke_bin = bld_dir / 'smoke'
        subprocess.run([str(smoke_bin)], check=True)
        for dep in _otool_dependencies(smoke_bin):
            if '/opt/homebrew/' in dep or '/usr/local/' in dep:
                raise ValueError(f'Smoke binary linked non-relocatable dylib: {dep}')


def _ordered_archive_members(work_root: Path, asset_name: str) -> list[str]:
    stage = work_root / asset_name
    all_entries = [stage, *sorted(stage.rglob('*'))]
    all_rel = [entry.relative_to(work_root).as_posix() for entry in all_entries]

    ordered: list[str] = []
    seen: set[str] = set()

    def add(rel: str) -> None:
        if rel not in seen:
            seen.add(rel)
            ordered.append(rel)

    add(asset_name)
    bin_dir = stage / 'bin'
    if bin_dir.is_dir():
        add(f'{asset_name}/bin')
        real_bins = [p for p in bin_dir.iterdir() if not p.is_symlink() and p.is_file()]
        real_bins.sort(key=lambda p: (-p.stat().st_size, p.name))
        for p in real_bins:
            add(p.relative_to(work_root).as_posix())
        for p in sorted(bin_dir.iterdir()):
            add(p.relative_to(work_root).as_posix())

    lib_dir = stage / 'lib'
    if lib_dir.is_dir():
        add(f'{asset_name}/lib')
        for p in sorted(lib_dir.glob('libLLVM*.a')):
            add(p.relative_to(work_root).as_posix())
        zstd_entries = sorted(lib_dir.glob('libzstd*'), key=lambda p: (p.is_symlink(), p.name))
        for p in zstd_entries:
            add(p.relative_to(work_root).as_posix())

    for rel in all_rel:
        add(rel)

    if len(ordered) != len(all_rel) or set(ordered) != set(all_rel):
        raise AssertionError('Ordered archive member list diverges from stage tree')
    return ordered


def _create_optimized_archive(work_root: Path, asset_name: str, archive_path: Path) -> None:
    members = _ordered_archive_members(work_root, asset_name)
    temp_archive = archive_path.with_name(f'.{archive_path.name}.tmp')
    env = {**os.environ, 'COPYFILE_DISABLE': '1'}

    def normalize(info: tarfile.TarInfo) -> tarfile.TarInfo:
        info.uid = 0
        info.gid = 0
        info.uname = 'root'
        info.gname = 'wheel'
        return info

    with temp_archive.open('wb') as out_stream:
        xz_proc = subprocess.Popen(
            ['xz', '--arm64', '--lzma2=preset=9e,dict=128MiB'],
            stdin=subprocess.PIPE,
            stdout=out_stream,
            env=env,
        )
        assert xz_proc.stdin is not None
        try:
            with tarfile.open(fileobj=xz_proc.stdin, mode='w|') as tf:
                for rel in members:
                    tf.add(work_root / rel, arcname=rel, recursive=False, filter=normalize)
        finally:
            xz_proc.stdin.close()
        xz_rc = xz_proc.wait()

    if xz_rc != 0:
        temp_archive.unlink(missing_ok=True)
        raise RuntimeError(f'xz compression failed with exit code {xz_rc}')

    os.replace(temp_archive, archive_path)
    with tarfile.open(archive_path, mode='r:xz') as tf:
        archived_names = [m.name for m in tf.getmembers()]
    if archived_names != members:
        raise RuntimeError('Created archive verification failed: member mismatch')


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open('rb') as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b''):
            digest.update(chunk)
    return digest.hexdigest()


def package_llvm(
    *,
    spec_path: Path,
    build_dir: Path | None,
    source_dir: Path | None,
    from_prefix: Path | None,
    output_dir: Path,
    asset_name: str,
    allow_missing_source: bool,
    keep_work: bool,
) -> dict[str, str]:
    if (build_dir is None) == (from_prefix is None):
        raise ValueError('Specify exactly one of --build-dir or --from-prefix')

    spec = json.loads(spec_path.read_text(encoding='utf-8'))
    output_dir = output_dir.resolve()
    output_dir.mkdir(parents=True, exist_ok=True)

    if build_dir is not None:
        build_dir = build_dir.resolve()
        if source_dir is not None:
            source_dir = source_dir.resolve()
        if not allow_missing_source:
            if source_dir is None:
                raise ValueError('--source-dir is required unless --allow-missing-source is specified')
            _verify_source_checkout(source_dir, spec['sourceRevision'])
        cache = _verify_build_tree(build_dir, spec)
    else:
        assert from_prefix is not None
        from_prefix = from_prefix.resolve()
        _verify_existing_prefix(from_prefix, spec)

    work_ctx = tempfile.TemporaryDirectory(prefix='polypatch-llvm-pack-')
    try:
        work_root = Path(work_ctx.name).resolve()
        stage = work_root / asset_name

        if build_dir is not None:
            stage.mkdir(parents=True, exist_ok=True)
            for component in (
                'llvm-headers',
                'clang-headers',
                'core-resource-headers',
                'arm-common-resource-headers',
                'arm-resource-headers',
                'aarch64-resource-headers',
                'cmake-exports',
                'clang-cmake-exports',
            ):
                subprocess.run(
                    ['cmake', '--install', str(build_dir), '--prefix', str(stage), '--component', component],
                    check=True,
                    stdout=subprocess.DEVNULL,
                )

            stage_lib = stage / 'lib'
            stage_bin = stage / 'bin'
            stage_lib.mkdir(parents=True, exist_ok=True)
            stage_bin.mkdir(parents=True, exist_ok=True)

            for lib_name in spec['libraries']:
                shutil.copy2(build_dir / 'lib' / lib_name, stage_lib / lib_name)

            for tool_name in spec['runtimeTools']:
                _copy_tool_and_internal_symlinks(build_dir / 'bin', stage_bin, tool_name)

            bundled_libs = _bundle_and_relink_zstd(stage, cache)
            _sanitize_and_audit_cmake(stage, build_dir, source_dir)
            _strip_binaries_and_archives(stage)

            manifest = {
                'schemaVersion': 1,
                'layout': 'relocatable-install-prefix',
                'packageVersion': spec['packageVersion'],
                'sourceRepo': spec['upstreamRepo'],
                'sourceRevision': spec['sourceRevision'],
                'target': spec['target'],
                'cmakeFlags': spec['requiredCMakeFlags'],
                'bundledLibraries': bundled_libs,
                'tools': spec['runtimeTools'],
                'libraries': spec['libraries'],
                'buildProvenance': _extract_provenance(stage),
            }
            manifest_path = stage / 'polypatch-llvm-manifest.json'
            manifest_path.write_text(json.dumps(manifest, indent=2) + '\n', encoding='utf-8')
        else:
            assert from_prefix is not None
            shutil.copytree(from_prefix, stage, symlinks=True)
            _strip_binaries_and_archives(stage)
            manifest_path = stage / 'polypatch-llvm-manifest.json'

        _smoke_test_stage(stage, spec, work_root)

        archive_path = output_dir / f'{asset_name}.tar.xz'
        _create_optimized_archive(work_root, asset_name, archive_path)

        sha256_hex = _sha256_file(archive_path)
        sha_path = output_dir / f'{asset_name}.tar.xz.sha256'
        sha_path.write_text(f'{sha256_hex}  {archive_path.name}\n', encoding='utf-8')

        manifest_out = output_dir / f'{asset_name}.manifest.json'
        shutil.copy2(manifest_path, manifest_out)

        return {
            'archive': str(archive_path),
            'sha256File': str(sha_path),
            'manifest': str(manifest_out),
            'sha256': sha256_hex,
            'sizeBytes': str(archive_path.stat().st_size),
        }
    finally:
        if keep_work:
            print(f'Kept work directory: {work_ctx.name}')
            work_ctx._finalizer.detach()
        else:
            work_ctx.cleanup()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--spec', type=Path, required=True)
    parser.add_argument('--build-dir', type=Path)
    parser.add_argument('--source-dir', type=Path)
    parser.add_argument('--from-prefix', type=Path)
    parser.add_argument('--output-dir', type=Path, required=True)
    parser.add_argument('--asset-name', default='polypatch-llvm-21.1.6-fb5f84d903a3-macos-arm64')
    parser.add_argument('--allow-missing-source', action='store_true')
    parser.add_argument('--keep-work', action='store_true')
    args = parser.parse_args(argv)

    result = package_llvm(
        spec_path=args.spec,
        build_dir=args.build_dir,
        source_dir=args.source_dir,
        from_prefix=args.from_prefix,
        output_dir=args.output_dir,
        asset_name=args.asset_name,
        allow_missing_source=args.allow_missing_source,
        keep_work=args.keep_work,
    )
    print(json.dumps(result, indent=2))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
