#!/usr/bin/env python3
"""Weekly sync of upstream xuxin1955/Actions into this fork.

The fork keeps a small set of local customisations (2-device build, docker,
USB Wi-Fi drivers, WCN3620 patch, nosim/net guard, weekly sync workflow).
This script:

1. reads the latest commit of xuxin1955/Actions main (git ls-remote, API fallback);
2. if it differs from .github/UPSTREAM_SHA (or FORCE_SYNC=1), downloads and
   extracts the upstream archive;
3. replaces upstream-managed files in the repo, deleting files that vanished
   upstream (tracked via .github/UPSTREAM_FILES);
4. re-applies local customisations (transform Build_imm_8916.yml / config,
   copy custom/overlay on top, bump the ath patch count in the pre-check script);
5. writes .github/UPSTREAM_SHA + .github/UPSTREAM_FILES and emits
   updated=true|false to $GITHUB_OUTPUT.

No git operations are done here; the workflow commits and pushes the result.
"""

import io
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import urllib.request

UPSTREAM_REPO = "xuxin1955/Actions"
UPSTREAM_BRANCH = "main"
DEVICES = "jz02v10 w001"
KEEP_WORKFLOWS = {"Build_imm_8916.yml", "Sync_upstream.yml"}
BUILD_WORKFLOW = ".github/workflows/Build_imm_8916.yml"
BASE_CONFIG = "config/jz02v10.config"
CHECK_SCRIPT = "scripts/msm89xx/check-kernel-patches-8916.sh"
SHA_FILE = ".github/UPSTREAM_SHA"
FILES_FILE = ".github/UPSTREAM_FILES"
PROTECTED_EXACT = {SHA_FILE, FILES_FILE, ".github/sync_upstream.py",
                   ".github/workflows/Sync_upstream.yml"}
PROTECTED_PREFIX = ("custom/",)
SKIP_PREFIX = (".git/",)


def log(msg):
    print(msg, flush=True)


def protected(rel):
    if rel in PROTECTED_EXACT:
        return True
    return rel.startswith(PROTECTED_PREFIX)


def upstream_sha():
    try:
        out = subprocess.check_output(
            ["git", "ls-remote", f"https://github.com/{UPSTREAM_REPO}.git",
             f"refs/heads/{UPSTREAM_BRANCH}"],
            stderr=subprocess.DEVNULL, timeout=60).decode()
        sha = out.split()[0] if out.strip() else ""
        if re.fullmatch(r"[0-9a-f]{40}", sha):
            return sha
    except Exception as exc:  # noqa: BLE001
        log(f"git ls-remote failed: {exc}")
    url = f"https://api.github.com/repos/{UPSTREAM_REPO}/commits/{UPSTREAM_BRANCH}"
    req = urllib.request.Request(url, headers={"User-Agent": "sync-upstream"})
    with urllib.request.urlopen(req, timeout=60) as resp:
        import json
        return json.loads(resp.read().decode())["sha"]


def download_archive(dest):
    urls = [
        f"https://codeload.github.com/{UPSTREAM_REPO}/tar.gz/refs/heads/{UPSTREAM_BRANCH}",
        f"https://github.com/{UPSTREAM_REPO}/archive/refs/heads/{UPSTREAM_BRANCH}.tar.gz",
    ]
    last = None
    for url in urls:
        try:
            log(f"downloading {url}")
            req = urllib.request.Request(url, headers={"User-Agent": "sync-upstream"})
            with urllib.request.urlopen(req, timeout=180) as resp:
                data = resp.read()
            with open(dest, "wb") as fh:
                fh.write(data)
            return
        except Exception as exc:  # noqa: BLE001
            last = exc
            log(f"download failed: {exc}")
    raise RuntimeError(f"cannot download upstream archive: {last}")


def iter_upstream(extract_dir):
    """Yield (posix_relpath, abs_path) for files in the extracted archive."""
    for root, dirs, files in os.walk(extract_dir):
        dirs.sort()
        for name in sorted(files):
            full = os.path.join(root, name)
            rel = os.path.relpath(full, extract_dir).replace(os.sep, "/")
            if rel.startswith(SKIP_PREFIX):
                continue
            yield rel, full


def read_lines(path):
    with open(path, "r", encoding="utf-8", newline="") as fh:
        return fh.read()


def write_text(path, text):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="") as fh:
        fh.write(text)


def transform_build_workflow(text):
    new_text, n = re.subn(r"(?m)^(\s*)ALL_DEVICES:.*$",
                          rf'\1ALL_DEVICES: "{DEVICES}"', text, count=1)
    if n != 1:
        raise RuntimeError("ALL_DEVICES line not found in Build_imm_8916.yml")
    text = new_text

    # weekly compile is driven by Sync_upstream.yml (only when upstream changed),
    # so drop upstream's own cron schedule to avoid duplicate builds
    new_text, n = re.subn(
        r"(?m)^  schedule:\n(?:  - cron: [^\n]*\n)+",
        "  # 每周定时触发改由 Sync_upstream.yml 负责：上游 xuxin1955/Actions 有更新时\n"
        "  # 同步完成后通过 repository_dispatch 触发本工作流编译；上游无更新则不编译。\n",
        text, count=1)
    if n == 1 and "workflow_dispatch:" in new_text:
        text = new_text
    else:
        log("WARN: schedule block not found; keeping upstream schedule")

    text = re.sub(r"DEVICE_NAME=_multi\d+", "DEVICE_NAME=_multi2", text, count=1)
    return text


def transform_config(text):
    add_lines = []
    for raw in read_lines("custom/config.add").splitlines():
        line = raw.strip()
        if line.startswith("CONFIG_PACKAGE_") and "=" in line:
            add_lines.append(line)
    out = []
    keys = []
    for line in add_lines:
        key = line[len("CONFIG_PACKAGE_"):].split("=", 1)[0]
        keys.append((key, line))
    pats = [re.compile(r"^(?:# )?CONFIG_PACKAGE_%s(?:=| is not set)" % re.escape(k))
            for k, _ in keys]
    for line in text.splitlines():
        if any(p.match(line) for p in pats):
            continue
        out.append(line)
    out.extend(line for _, line in keys)
    return "\n".join(out) + "\n"


def transform_check_script(text):
    m = re.search(r'(?m)^check_count ath ([0-9]+) "\$NATH"$', text)
    if not m:
        log("WARN: 'check_count ath N \"$NATH\"' not found in pre-check script; "
            "patch count check may fail until adjusted")
        return text
    val = f'check_count ath $(({m.group(1)} + 1)) "$NATH"'
    return text[:m.start()] + val + text[m.end():]


def copy_overlay():
    overlay = "custom/overlay"
    if not os.path.isdir(overlay):
        return 0
    count = 0
    for root, dirs, files in os.walk(overlay):
        dirs.sort()
        for name in sorted(files):
            src = os.path.join(root, name)
            rel = os.path.relpath(src, overlay)
            dst = os.path.join(".", rel)
            os.makedirs(os.path.dirname(dst) or ".", exist_ok=True)
            shutil.copy2(src, dst)
            count += 1
    return count


def main():
    force = os.environ.get("FORCE_SYNC", "") == "1"
    sha = upstream_sha()
    old_sha = read_lines(SHA_FILE).strip() if os.path.exists(SHA_FILE) else ""
    log(f"upstream {UPSTREAM_REPO}@{UPSTREAM_BRANCH} sha={sha} local={old_sha or 'none'}")

    github_output = os.environ.get("GITHUB_OUTPUT")
    if sha == old_sha and not force:
        log("upstream unchanged, nothing to do")
        if github_output:
            with open(github_output, "a", encoding="utf-8") as fh:
                fh.write("updated=false\n")
                fh.write(f"sha={sha}\n")
        return 0

    tmp = tempfile.mkdtemp(prefix="upstream-")
    try:
        archive = os.path.join(tmp, "actions.tar.gz")
        local_archive = os.environ.get("UPSTREAM_ARCHIVE_PATH", "")
        if local_archive and os.path.isfile(local_archive):
            log(f"using local archive {local_archive}")
            shutil.copyfile(local_archive, archive)
        else:
            download_archive(archive)
        extract_dir = os.path.join(tmp, "src")
        os.makedirs(extract_dir)
        with tarfile.open(archive, "r:gz") as tf:
            # strip the single top-level directory
            members = []
            for m in tf.getmembers():
                parts = m.name.split("/", 1)
                if len(parts) < 2 or not parts[1]:
                    continue
                m.name = parts[1]
                members.append(m)
            tf.extractall(extract_dir, members=members, filter="data")

        new_files = []
        for rel, full in iter_upstream(extract_dir):
            if protected(rel):
                continue
            new_files.append(rel)
        new_set = set(new_files)

        old_files = []
        if os.path.exists(FILES_FILE):
            old_files = [l.strip() for l in read_lines(FILES_FILE).splitlines() if l.strip()]
        removed = 0
        for rel in old_files:
            if rel in new_set or protected(rel):
                continue
            path = os.path.join(".", rel)
            if os.path.isfile(path):
                os.remove(path)
                removed += 1
        log(f"removed {removed} stale upstream file(s)")

        for rel, full in iter_upstream(extract_dir):
            if protected(rel):
                continue
            dst = os.path.join(".", rel)
            os.makedirs(os.path.dirname(dst) or ".", exist_ok=True)
            shutil.copy2(full, dst)
        log(f"copied {len(new_files)} upstream file(s)")

        # keep only our build workflow + sync workflow
        wf_dir = os.path.join(".github", "workflows")
        if os.path.isdir(wf_dir):
            for name in sorted(os.listdir(wf_dir)):
                if name not in KEEP_WORKFLOWS:
                    path = os.path.join(wf_dir, name)
                    if os.path.isfile(path):
                        os.remove(path)
                        log(f"removed workflow {name}")

        # local transforms
        wf = read_lines(BUILD_WORKFLOW)
        write_text(BUILD_WORKFLOW, transform_build_workflow(wf))
        log("applied Build_imm_8916.yml customisations")

        cfg = read_lines(BASE_CONFIG)
        write_text(BASE_CONFIG, transform_config(cfg))
        log(f"applied config additions from custom/config.add to {BASE_CONFIG}")

        chk = read_lines(CHECK_SCRIPT)
        write_text(CHECK_SCRIPT, transform_check_script(chk))

        n_overlay = copy_overlay()
        log(f"copied {n_overlay} overlay file(s)")

        write_text(FILES_FILE, "\n".join(sorted(new_files)) + "\n")
        write_text(SHA_FILE, sha + "\n")

        if github_output:
            with open(github_output, "a", encoding="utf-8") as fh:
                fh.write("updated=true\n")
                fh.write(f"sha={sha}\n")
        log("sync completed")
        return 0
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
