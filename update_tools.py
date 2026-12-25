#!/usr/bin/env python3
import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import datetime
import json
import os
import re
import shutil
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request

import vid2photos

TOOLS = ("yt-dlp", "gallery-dl")
PROBE_TIMEOUT = 60
CANARY_WORKERS = 4
KEEP_ENVS = 2
SKIP_REPLAY_KEYWORDS = ("login", "log in", "cookie", "private")


def normalize_version(version):
    if not version:
        return ()
    parts = []
    for token in re.split(r"[.-]", version.strip()):
        if token.isdigit():
            parts.append((0, int(token), ""))
        else:
            m = re.match(r"^(\d+)(.*)$", token)
            if m:
                parts.append((0, int(m.group(1)), m.group(2)))
            else:
                parts.append((1, 0, token))
    return tuple(parts)


def fetch_pypi_version(name, timeout=30):
    url = f"https://pypi.org/pypi/{name}/json"
    req = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": "vid2photos-updater"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    return data["info"]["version"]


def installed_version(bin_dir, tool):
    if not bin_dir:
        return None
    exe = os.path.join(bin_dir, tool)
    if not os.access(exe, os.X_OK):
        return None
    try:
        p = subprocess.run([exe, "--version"], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if p.returncode != 0 or not p.stdout.strip():
        return None
    return p.stdout.strip().splitlines()[0].strip()


def run_cmd(cmd, timeout=600):
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)


def build_env(uv_bin, envs_dir):
    os.makedirs(envs_dir, exist_ok=True)
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    env_dir = os.path.join(envs_dir, stamp)
    i = 1
    while os.path.exists(env_dir):
        env_dir = os.path.join(envs_dir, f"{stamp}-{i}")
        i += 1
    try:
        p = run_cmd([uv_bin, "venv", "--python", "3.13", "--python-preference", "only-managed", env_dir])
        if p.returncode != 0:
            raise RuntimeError(f"uv venv failed (exit {p.returncode})")
        py = os.path.join(env_dir, "bin", "python")
        p = run_cmd([uv_bin, "pip", "install", "--python", py, "yt-dlp[default,curl-cffi]", "gallery-dl"])
        if p.returncode != 0:
            raise RuntimeError(f"uv pip install failed (exit {p.returncode})")
    except BaseException:
        shutil.rmtree(env_dir, ignore_errors=True)
        raise
    return env_dir


def _probe_source(urls):
    for _ in range(2):  # retry a failing source once
        for url in urls:
            try:
                count = vid2photos.probe(url, timeout=PROBE_TIMEOUT)
                if count > 0:
                    return True, count
            except Exception:
                continue
    return False, 0


def run_canaries(bin_dir, canaries):
    """Run all canary sources against bin_dir. Return dict[source -> (ok, count)]."""
    prev = os.environ.get("VID2PHOTOS_TOOLS")
    os.environ["VID2PHOTOS_TOOLS"] = bin_dir
    try:
        results = {}
        with ThreadPoolExecutor(max_workers=CANARY_WORKERS) as pool:
            futures = {name: pool.submit(_probe_source, urls) for name, urls in canaries.items()}
            for name, fut in futures.items():
                results[name] = fut.result()
        return results
    finally:
        if prev is None:
            os.environ.pop("VID2PHOTOS_TOOLS", None)
        else:
            os.environ["VID2PHOTOS_TOOLS"] = prev


def switch_current(root, target_bin):
    link = os.path.join(root, "current")
    tmp = os.path.join(root, f".current.tmp.{os.getpid()}")
    if os.path.lexists(tmp):
        os.unlink(tmp)
    os.symlink(target_bin, tmp)
    os.replace(tmp, link)


def prune_envs(envs_dir, keep=KEEP_ENVS, active_env=None):
    if not os.path.isdir(envs_dir):
        return []
    envs_real = os.path.realpath(envs_dir)
    active_real = os.path.realpath(active_env) if active_env else None
    candidates = []
    for name in os.listdir(envs_dir):
        full = os.path.join(envs_dir, name)
        if os.path.islink(full) or not os.path.isdir(full):
            continue
        real = os.path.realpath(full)
        # Only folders build_env made: its timestamp name and a virtualenv inside.
        if (os.path.dirname(real) != envs_real or not re.fullmatch(r"\d{8}T\d{6}Z(?:-\d+)?", name)
                or not os.path.isfile(os.path.join(full, "pyvenv.cfg"))):
            continue
        candidates.append((name, full, real))
    candidates.sort(key=lambda item: item[0], reverse=True)
    keep_reals = {item[2] for item in candidates[:keep]}
    if active_real:
        keep_reals.add(active_real)
    removed = []
    for _, full, real in candidates:
        if real not in keep_reals:
            shutil.rmtree(full)
            removed.append(full)
    return removed


def _should_skip_replay(entry):
    err = (entry.get("error") or "").lower()
    return any(word in err for word in SKIP_REPLAY_KEYWORDS)


def replay_failures(failures_path, bin_dir):
    if not failures_path or not os.path.exists(failures_path):
        return {}, {}
    entries = vid2photos.read_failures(failures_path)
    if not entries:
        return {}, {}

    prev = os.environ.get("VID2PHOTOS_TOOLS")
    os.environ["VID2PHOTOS_TOOLS"] = bin_dir
    try:
        fixed = Counter()
        remaining_counts = Counter()
        kept = []

        to_check = []
        for idx, entry in enumerate(entries):
            if _should_skip_replay(entry):
                kept.append((idx, entry))
                host = (urllib.parse.urlsplit(entry["url"]).hostname or "unknown").lower()
                remaining_counts[host] += 1
            else:
                to_check.append((idx, entry))

        def check(entry):
            try:
                return vid2photos.probe(entry["url"], timeout=PROBE_TIMEOUT) > 0
            except Exception:
                return False

        with ThreadPoolExecutor(max_workers=CANARY_WORKERS) as pool:
            futures = [(idx, entry, pool.submit(check, entry)) for idx, entry in to_check]
            for idx, entry, fut in futures:
                host = (urllib.parse.urlsplit(entry["url"]).hostname or "unknown").lower()
                if fut.result():
                    fixed[host] += 1
                else:
                    kept.append((idx, entry))
                    remaining_counts[host] += 1

        # Re-read: the server may have added a failure while the probes ran.
        still = {(e["url"], e.get("time")) for _, e in kept}
        checked = {(e["url"], e.get("time")) for e in entries}
        with vid2photos.failures_lock(failures_path):
            vid2photos.write_failures(failures_path, [
                e for e in vid2photos.read_failures(failures_path)
                if (e["url"], e.get("time")) in still or (e["url"], e.get("time")) not in checked])
        return dict(fixed), dict(remaining_counts)
    finally:
        if prev is None:
            os.environ.pop("VID2PHOTOS_TOOLS", None)
        else:
            os.environ["VID2PHOTOS_TOOLS"] = prev


def load_canaries(path=None):
    if path is None:
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "canaries.json")
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def _print_canaries(canaries, results):
    for name in canaries:
        ok, count = results[name]
        status = f"PASS ({count})" if ok else "FAIL"
        print(f"canary {name}: {status}")


def main(argv=None):
    parser = argparse.ArgumentParser(description="Update yt-dlp and gallery-dl with canary rollback.")
    parser.add_argument("--force", action="store_true", help="Build a new environment even if versions match.")
    parser.add_argument("--dry-run", action="store_true", help="Check versions without installing or switching.")
    args = parser.parse_args(argv)

    root = os.path.abspath(os.path.expanduser(
        os.environ.get("VID2PHOTOS_TOOLS_ROOT", "~/.local/share/vid2photos")))
    envs_dir = os.path.join(root, "envs")
    current_link = os.path.join(root, "current")
    uv_bin = os.environ.get("VID2PHOTOS_UV", "/opt/homebrew/bin/uv")
    failures_file = os.environ.get("VID2PHOTOS_FAILURES_FILE")
    if failures_file:
        failures_file = os.path.expanduser(failures_file)

    canaries = load_canaries()
    has_current = os.path.isdir(current_link)
    current_bin = os.path.realpath(current_link) if has_current else None
    current_env = os.path.dirname(current_bin) if current_bin else None

    try:
        latest = {tool: fetch_pypi_version(tool) for tool in TOOLS}
    except (urllib.error.URLError, TimeoutError, ValueError, KeyError) as exc:
        print(f"summary: update failed (pypi lookup: {type(exc).__name__})")
        return 1

    current_versions = {tool: installed_version(current_bin, tool) for tool in TOOLS}
    needs_update = args.force or not has_current or any(
        current_versions[t] is None or normalize_version(latest[t]) > normalize_version(current_versions[t])
        for t in TOOLS
    )

    if args.dry_run:
        for t in TOOLS:
            print(f"{t}: current={current_versions[t] or 'none'} latest={latest[t]}")
        print(f"summary: dry-run ({'would update' if needs_update else 'up to date'})")
        return 0

    if not needs_update:
        results = run_canaries(current_bin, canaries)
        _print_canaries(canaries, results)
        passed = sum(1 for ok, _ in results.values() if ok)
        total = len(results)
        print(f"summary: up to date ({passed}/{total} sources passed)")
        return 0 if passed == total else 1

    try:
        cand_env = build_env(uv_bin, envs_dir)
    except Exception as exc:
        print(f"summary: update failed ({type(exc).__name__}: {exc})")
        return 1

    cand_bin = os.path.join(cand_env, "bin")
    cand_results = run_canaries(cand_bin, canaries)
    failed_sources = [name for name, (ok, _) in cand_results.items() if not ok]

    regressions = []
    if failed_sources:
        # On a first install the comparison is the server's fallback folder.
        subset = {name: canaries[name] for name in failed_sources}
        old_results = run_canaries(current_bin or vid2photos.BREW, subset)
        regressions = [name for name, (ok, _) in old_results.items() if ok]

    if regressions or len(failed_sources) == len(canaries):
        shutil.rmtree(cand_env, ignore_errors=True)
        _print_canaries(canaries, cand_results)
        print(f"summary: rolled back (regressions: {', '.join(regressions) or 'every source failed'})")
        return 1

    switch_current(root, cand_bin)
    prune_envs(envs_dir, keep=KEEP_ENVS, active_env=cand_env)
    _print_canaries(canaries, cand_results)

    if failures_file:
        fixed, remaining = replay_failures(failures_file, cand_bin)
        for host in sorted(set(fixed) | set(remaining)):
            print(f"replay host={host}: fixed={fixed.get(host, 0)} remaining={remaining.get(host, 0)}")

    passed = sum(1 for ok, _ in cand_results.values() if ok)
    total = len(cand_results)
    print(f"summary: updated ({passed}/{total} sources passed)")
    return 0 if passed == total else 1


if __name__ == "__main__":
    sys.exit(main())
