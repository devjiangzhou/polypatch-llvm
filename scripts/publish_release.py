#!/usr/bin/env python3
"""Verify packaged LLVM release assets and publish them to GitHub Releases."""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import subprocess


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open('rb') as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b''):
            digest.update(chunk)
    return digest.hexdigest()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repo', default='devjiangzhou/polypatch-llvm')
    parser.add_argument('--tag', required=True)
    parser.add_argument('--title')
    parser.add_argument('--dist-dir', type=Path, default=Path('dist'))
    parser.add_argument('--asset-name', default='polypatch-llvm-21.1.6-fb5f84d903a3-macos-arm64')
    parser.add_argument('--notes-file', type=Path)
    args = parser.parse_args(argv)

    dist = args.dist_dir.resolve()
    archive = dist / f'{args.asset_name}.tar.xz'
    sha_file = dist / f'{args.asset_name}.tar.xz.sha256'
    manifest_file = dist / f'{args.asset_name}.manifest.json'

    for path in (archive, sha_file, manifest_file):
        if not path.is_file():
            raise FileNotFoundError(f'Missing release asset: {path}')

    recorded_sha, _, recorded_name = sha_file.read_text(encoding='utf-8').strip().partition('  ')
    actual_sha = _sha256(archive)
    if recorded_name != archive.name or recorded_sha != actual_sha:
        raise ValueError(f'SHA256 mismatch for {archive}: expected {recorded_sha}, actual {actual_sha}')

    manifest = json.loads(manifest_file.read_text(encoding='utf-8'))
    title = args.title or f'LLVM {manifest["packageVersion"]} ({manifest["sourceRevision"][:12]}, macOS arm64)'

    cmd = ['gh', 'release', 'create', args.tag, '--repo', args.repo, '--title', title]
    if args.notes_file is not None:
        cmd.extend(['--notes-file', str(args.notes_file)])
    else:
        provenance = manifest.get('buildProvenance', {})
        notes = (
            f'Prebuilt relocatable LLVM/Clang `{manifest["packageVersion"]}` for PolyPatch.\n\n'
            f'- Upstream: `{manifest["sourceRepo"]}` @ `{manifest["sourceRevision"]}`\n'
            f'- Target: `{manifest["target"]["os"]}/{manifest["target"]["arch"]}`\n'
            f'- Provenance: `{provenance.get("xcode", "")}` (SDK `{provenance.get("sdkVersion", "")}`, minOS `{provenance.get("macosMinOS", "")}`)\n'
            f'- Asset SHA256: `{actual_sha}`\n'
        )
        cmd.extend(['--notes', notes])
    cmd.extend([str(archive), str(sha_file), str(manifest_file)])
    subprocess.run(cmd, check=True)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
