# PolyPatch Prebuilt LLVM Toolchain

Prebuilt, relocatable LLVM/Clang packages for [PolyPatch](https://github.com/devjiangzhou/polypatch) on Apple Silicon macOS (`arm64`).

Binary archives are distributed through **GitHub Releases** (never committed into Git history).

## Locked Specification

- **Package version**: `21.1.6`
- **Upstream source**: `https://github.com/swiftlang/llvm-project.git` @ `fb5f84d903a3b4e7aea15cd5666598a46f56c833`
- **Target**: `macos` / `arm64` (`LLVM_TARGETS_TO_BUILD=AArch64`)
- **Configuration**: `Release`, `LLVM_ENABLE_ASSERTIONS=ON`, `LLVM_ENABLE_PIC=ON`, `LLVM_ENABLE_RTTI=OFF`, `LLVM_ENABLE_EH=OFF`, `LLVM_ENABLE_PLUGINS=ON`, `CLANG_PLUGIN_SUPPORT=ON`, static LLVM/Clang archives (`LLVM_LINK_LLVM_DYLIB=OFF`, `CLANG_LINK_CLANG_DYLIB=OFF`)

## Archive Layout

Each release `.tar.xz` unpacks a self-contained, relocatable install prefix:

- `polypatch-llvm-manifest.json` — machine-readable spec, CMake flags, bundled dylibs, tool/library inventory, and build provenance
- `bin/` — `clang`, `clang++`, `clang-21`, `llc`, `llvm-as`, `llvm-config`, `llvm-dis`, `llvm-extract`, `llvm-link`, `llvm-nm`, `opt`
- `lib/` — 60 required `libLLVM*.a` static archives, bundled `libzstd.1.dylib` (relinked with `@loader_path/../lib` / `@rpath`), `clang/21/include` resource headers, and `cmake/{llvm,clang}/`
- `include/` — installed LLVM, Clang, and zstd headers

## Download & Verify

```sh
TAG="llvm-21.1.6-fb5f84d903a3-r1"
ASSET="polypatch-llvm-21.1.6-fb5f84d903a3-macos-arm64.tar.xz"
BASE="https://github.com/devjiangzhou/polypatch-llvm/releases/download/${TAG}"

curl -fsSL -O "${BASE}/${ASSET}"
curl -fsSL -O "${BASE}/${ASSET}.sha256"
shasum -a 256 -c "${ASSET}.sha256"
tar -xf "${ASSET}"
```

## Build & Package From Source

```sh
DEVELOPER_DIR=/Applications/Xcode-27.2.0.app/Contents/Developer \
  python3 scripts/build_llvm.py \
    --spec config/llvm-21.1.6-macos-arm64.json \
    --output-dir dist
```

Or package an existing pinned build tree:

```sh
DEVELOPER_DIR=/Applications/Xcode-27.2.0.app/Contents/Developer \
  python3 scripts/package_llvm.py \
    --spec config/llvm-21.1.6-macos-arm64.json \
    --build-dir /path/to/llvm-build \
    --source-dir /path/to/llvm-project \
    --output-dir dist
```

Publish verified release assets:

```sh
python3 scripts/publish_release.py --tag llvm-21.1.6-fb5f84d903a3-r1
```
