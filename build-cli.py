"""Build the standalone command from the current working tree."""
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile


ROOT = Path(__file__).resolve().parent


def git_files(*options):
    # Set inside git hooks, where they would point git at the outer repository.
    outer = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE")
    env = {key: value for key, value in os.environ.items() if key not in outer}
    listed = subprocess.run(["git", "ls-files", "-z", *options, "--", "lib/*.py",
                             "bin/devflow-cli", "lib/_vendor/tomli/LICENSE", "LICENSE"],
                            cwd=ROOT, env=env, stdout=subprocess.PIPE, check=True).stdout
    return sorted(ROOT / os.fsdecode(name) for name in listed.split(b"\0") if name)


def check_path(path):
    """Check components before reading a file, including Git's stale index paths."""
    current = ROOT
    for part in path.relative_to(ROOT).parts:
        current = current / part
        if current.is_symlink():
            raise SystemExit(f"cannot build: {current.relative_to(ROOT)} is a symlink")


def sources():
    lib = ROOT / "lib"
    files = {
        ROOT / "bin/devflow-cli": "__main__.py",
        lib / "_vendor/tomli/LICENSE": "_vendor/tomli/LICENSE",
        ROOT / "LICENSE": "LICENSE",
    }
    check_path(lib)
    if any((parent / ".git").exists() for parent in (ROOT, *ROOT.parents)):
        tracked = set(git_files())
        for path in files:
            if path not in tracked:
                raise SystemExit(f"cannot build: {path.relative_to(ROOT)} must be tracked by git")
        for path in git_files("--others", "--exclude-standard"):
            print(f"note: not packed, untracked: {path.relative_to(ROOT)}", file=sys.stderr)
        modules = sorted(tracked.difference(files))
    else:
        modules = []
        for path in sorted(lib.rglob("*")):
            if path.is_symlink() and path.is_dir():
                check_path(path)
            if path.name.endswith(".py"):
                modules.append(path)

    for path in modules:
        relative = path.relative_to(lib)
        if not any(part.startswith(".") for part in relative.parts):
            files[path] = relative
    for path in files:
        check_path(path)
        if not path.is_file():
            raise SystemExit(f"cannot build: {path.relative_to(ROOT)} must be a regular file")
    return files


def main():
    files = sources()
    output = ROOT / "dist/devflow-cli"
    check_path(output.parent)
    output.parent.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output.parent) as staging:
        bundle = Path(staging) / "devflow-cli"
        bundle.write_bytes(b"#!/usr/bin/env python3\n")
        with ZipFile(bundle, "a", compression=ZIP_DEFLATED) as archive:
            for path, name in files.items():
                archive.write(path, name)
        bundle.chmod(0o755)
        os.replace(bundle, output)
    print(output)


if __name__ == "__main__":
    main()
