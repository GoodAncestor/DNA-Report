"""Generate/verify Python 3.12 Linux constraints from a clean installed environment.

Pass web or worker to print a lock, and --verify PATH to require an exact
transitive inventory. Git dependencies are pinned by SHA in pyproject.toml.
"""
import argparse
import sys
from importlib.metadata import distribution
from pathlib import Path

from packaging.markers import default_environment
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

GIT_PINS = {"dna-report", "geneask", "methylask", "biocore"}


def closure(mode):
    env = default_environment()
    env.update(sys_platform="linux", platform_system="Linux", python_version="3.12",
               python_full_version="3.12.0", os_name="posix")
    roots = ["dna-report[web]"] if mode == "web" else ["dna-report", "redis", "boto3"]
    pending = list(map(Requirement, roots))
    visited = set()
    versions = {}
    while pending:
        req = pending.pop()
        package = canonicalize_name(req.name)
        extras = req.extras or {""}
        fresh = set(extras) - {extra for name, extra in visited if name == package}
        if not fresh:
            continue
        visited.update((package, extra) for extra in fresh)
        info = distribution(package)
        if req.specifier and not req.specifier.contains(info.version, prereleases=True):
            raise ValueError(f"{package} {info.version} does not satisfy {req.specifier}")
        if package not in GIT_PINS:
            versions[package] = info.version
        for spec in info.requires or ():
            child = Requirement(spec)
            if child.marker is None or any(child.marker.evaluate({**env, "extra": x}) for x in fresh):
                pending.append(child)
    return versions


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=("web", "worker"))
    parser.add_argument("--verify", type=Path)
    args = parser.parse_args()
    actual = closure(args.mode)
    if args.verify:
        expected = dict(line.split("==", 1) for line in args.verify.read_text().splitlines()
                        if line and not line.startswith("#"))
        mismatch = sorted(name for name in expected.keys() | actual.keys()
                          if expected.get(name) != actual.get(name))
        if mismatch:
            sys.exit("Runtime lock mismatch: " + ", ".join(mismatch))
        return
    print("# Python 3.12 Linux. Regenerate with tools/lock_runtime.py " + args.mode)
    for name, version in sorted(actual.items()):
        print(f"{name}=={version}")


if __name__ == "__main__":
    main()
