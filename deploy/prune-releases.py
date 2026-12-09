#!/usr/bin/env python3
"""Conservatively retain the active and two most recent prior releases.

This runs only at the updater's terminal success point. Any layout or ordering
ambiguity is a no-op; cleanup must never make an update fail.
"""
from __future__ import annotations

import os
import re
import shutil
import sys
from pathlib import Path

SHA_RE = re.compile(r"[0-9a-f]{40}\Z")


class UnsafeLayout(Exception):
    pass


def diagnostic(message: str) -> None:
    print(f"release cleanup skipped: {message}", file=sys.stderr)


def inspect_layout(releases: Path, current: Path, old_target: Path) -> tuple[dict[str, os.stat_result], str, str]:
    try:
        releases.lstat()
    except OSError as exc:
        raise UnsafeLayout(f"cannot inspect release root ({exc})") from exc
    if not releases.is_dir() or releases.is_symlink():
        raise UnsafeLayout("release root is not a real directory")

    try:
        current.lstat()
        active_path = current.resolve(strict=True)
    except OSError as exc:
        raise UnsafeLayout(f"current target is unavailable ({exc})") from exc
    if not current.is_symlink():
        raise UnsafeLayout("current is not a symlink")
    if active_path.parent != releases or not SHA_RE.fullmatch(active_path.name):
        raise UnsafeLayout("current does not resolve directly to a SHA release")

    old_path = Path(os.path.abspath(old_target))
    if old_path.parent != releases or not SHA_RE.fullmatch(old_path.name):
        raise UnsafeLayout("previous release target is not an exact SHA release path")
    if old_path == active_path:
        raise UnsafeLayout("active and previous release targets are ambiguous")

    releases_by_name: dict[str, os.stat_result] = {}
    try:
        entries = list(os.scandir(releases))
    except OSError as exc:
        raise UnsafeLayout(f"cannot list release root ({exc})") from exc
    for entry in entries:
        if not SHA_RE.fullmatch(entry.name):
            raise UnsafeLayout(f"unexpected release entry {entry.name!r}")
        try:
            info = entry.stat(follow_symlinks=False)
        except OSError as exc:
            raise UnsafeLayout(f"cannot inspect release {entry.name} ({exc})") from exc
        if not entry.is_dir(follow_symlinks=False):
            raise UnsafeLayout(f"release {entry.name} is not a real directory")
        releases_by_name[entry.name] = info

    active_name = active_path.name
    old_name = old_path.name
    if active_name not in releases_by_name or old_name not in releases_by_name:
        raise UnsafeLayout("active or previous release is absent from release root")
    # Ensure targets are exactly the entries just inspected (not aliases or
    # paths that happen to resolve into the release tree).
    if active_path != releases / active_name or old_path != releases / old_name:
        raise UnsafeLayout("release target path is not canonical")
    return releases_by_name, active_name, old_name


def prune(releases: Path, current: Path, old_target: Path, transaction: Path) -> None:
    try:
        if os.path.lexists(transaction):
            raise UnsafeLayout("update transaction/recovery record still exists")
        dirs, active, old = inspect_layout(releases, current, old_target)

        active_mtime = dirs[active].st_mtime_ns
        old_mtime = dirs[old].st_mtime_ns
        if old_mtime >= active_mtime:
            raise UnsafeLayout("previous release ordering is not older than active release")
        additional = [name for name in dirs if name not in {active, old}]
        if any(dirs[name].st_mtime_ns >= active_mtime for name in additional):
            raise UnsafeLayout("a non-active release is not clearly older than active release")

        # Keep the newest additional prior release, so current + old target +
        # one more rollback release always remain. Equal timestamps at the
        # retention boundary are ambiguous and intentionally disable pruning.
        additional.sort(key=lambda name: (dirs[name].st_mtime_ns, name), reverse=True)
        if len(additional) > 1 and dirs[additional[0]].st_mtime_ns == dirs[additional[1]].st_mtime_ns:
            raise UnsafeLayout("prior release ordering has a timestamp tie")
        remove_names = additional[1:]
        expected_names = set(dirs)

        for name in remove_names:
            if os.path.lexists(transaction):
                raise UnsafeLayout("update transaction/recovery record reappeared")
            current_dirs, active_now, old_now = inspect_layout(releases, current, old_target)
            if set(current_dirs) != expected_names or (active_now, old_now) != (active, old):
                raise UnsafeLayout("release layout changed during cleanup")
            if name in {active, old, additional[0]}:
                raise UnsafeLayout("cleanup protection list changed")
            before = dirs[name]
            now = current_dirs[name]
            if (now.st_dev, now.st_ino) != (before.st_dev, before.st_ino):
                raise UnsafeLayout(f"release {name} changed before deletion")
            try:
                shutil.rmtree(releases / name)
            except OSError as exc:
                diagnostic(f"could not remove verified old release {name} ({exc}); remaining cleanup aborted")
                return
            expected_names.remove(name)
    except UnsafeLayout as exc:
        diagnostic(str(exc))
        return
    except Exception as exc:  # Cleanup is best-effort and must not fail deployment.
        diagnostic(f"unexpected cleanup error ({type(exc).__name__})")
        return

    if remove_names:
        print(f"Removed {len(remove_names)} verified old release(s).")


def main() -> int:
    if len(sys.argv) != 5:
        diagnostic("invalid invocation")
        return 0
    prune(Path(sys.argv[1]), Path(sys.argv[2]), Path(sys.argv[3]), Path(sys.argv[4]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
