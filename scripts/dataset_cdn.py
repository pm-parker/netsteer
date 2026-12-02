#!/usr/bin/env python3
"""合并进 main 之后才 purge / 校验 jsdelivr。

校验失败不回滚。首次立即检查，未对齐后按 30s、2min、5min 再试，最多重试 3 次。
workflow_dispatch mode=cdn-only 复用同一入口，对着当前 main 的 git 对象重试。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import time
import urllib.request

from dataset_gate import DATA_TXT, ROOT_DEFAULT

# manifest.tsv、manifest.json 和 7 个 txt。旧工作流漏了 manifest.json。
CDN_FILES = ["manifest.tsv", "manifest.json", *DATA_TXT]
RETRY_DELAYS_SEC = (30, 120, 300)


def purge_url(repo: str, ref: str, name: str) -> str:
    return f"https://purge.jsdelivr.net/gh/{repo}@{ref}/data/{name}"


def raw_url(repo: str, ref: str, name: str) -> str:
    return f"https://raw.githubusercontent.com/{repo}/{ref}/data/{name}"


def cdn_url(repo: str, ref: str, name: str) -> str:
    return f"https://cdn.jsdelivr.net/gh/{repo}@{ref}/data/{name}"


def should_purge(*, mode: str, merged: bool) -> bool:
    if mode == "cdn-only":
        return True
    return bool(merged)


def refresh(*, expected: dict, purge, fetch, sleep, repo: str, ref: str,
            delays: tuple[int, ...] = RETRY_DELAYS_SEC) -> dict:
    """expected: {filename: {sha256, size}}，且必须正好是 9 个发布文件。"""
    if set(expected) != set(CDN_FILES):
        return {
            "ok": False,
            "rollback": False,
            "alert": True,
            "attempts": 0,
            "delays_sec": [],
            "files": list(CDN_FILES),
            "errors": [{"check": "cdn", "path": "data/", "detail": "预期文件集合不是 9 个发布文件"}],
            "mismatches": [],
        }
    delays = tuple(delays)
    last_mismatches: list[dict] = []
    last_errors: list[dict] = []
    used_delays: list[int] = []
    attempts = 0
    max_attempts = 1 + len(delays)
    for attempt in range(max_attempts):
        if attempt:
            delay = delays[attempt - 1]
            used_delays.append(delay)
            sleep(delay)
        attempts += 1
        mismatches = []
        errors = []
        for name in CDN_FILES:
            url = purge_url(repo, ref, name)
            try:
                purge(url)
            except Exception as exc:
                errors.append({
                    "check": "cdn",
                    "path": name,
                    "detail": f"purge 失败 {url}: {exc}",
                })
        for name in CDN_FILES:
            exp = expected[name]
            for source, url in (("raw", raw_url(repo, ref, name)), ("cdn", cdn_url(repo, ref, name))):
                try:
                    blob = fetch(url)
                except Exception as exc:
                    mismatches.append({
                        "file": name,
                        "source": source,
                        "detail": f"下载失败 {url}: {exc}",
                    })
                    continue
                sha = hashlib.sha256(blob).hexdigest()
                size = len(blob)
                if sha != exp["sha256"] or size != exp["size"]:
                    mismatches.append({
                        "file": name,
                        "source": source,
                        "detail": (
                            f"sha256/bytes 未对齐 git 对象: "
                            f"got {sha} {size}, want {exp['sha256']} {exp['size']}"
                        ),
                    })
        last_mismatches = mismatches
        last_errors = errors
        if not mismatches and not errors:
            return {
                "ok": True,
                "rollback": False,
                "alert": False,
                "attempts": attempts,
                "delays_sec": used_delays,
                "files": list(CDN_FILES),
                "errors": [],
                "mismatches": [],
            }
    errors_out = list(last_errors)
    for item in last_mismatches:
        errors_out.append({
            "check": "cdn",
            "path": item["file"],
            "detail": f"{item['source']}: {item['detail']}",
        })
    return {
        "ok": False,
        "rollback": False,
        "alert": True,
        "attempts": attempts,
        "delays_sec": used_delays,
        "files": list(CDN_FILES),
        "errors": errors_out,
        "mismatches": last_mismatches,
    }


def read_git_blob(root: str, rev: str, path: str) -> bytes:
    return subprocess.check_output(["git", "show", f"{rev}:{path}"], cwd=root)


def files_match(root: str, left: str, right: str) -> bool:
    """两边 data/ 下 9 个发布文件的 git 对象是否字节相同。"""
    try:
        for name in CDN_FILES:
            if read_git_blob(root, left, f"data/{name}") != read_git_blob(root, right, f"data/{name}"):
                return False
    except subprocess.CalledProcessError:
        return False
    return True


def wait_for_merged_files(root: str, commit: str, ref: str = "origin/main", *,
                          fetch, sleep, delays: tuple[int, ...] = (0, 2, 5, 10)) -> dict:
    """等远端 main 的 9 个文件等于刚提交的 git 对象。对不上就不要对旧树做 purge。"""
    if not commit:
        return {"ok": True, "attempts": 0, "rollback": False}
    for attempt, delay in enumerate(delays, 1):
        if delay:
            sleep(delay)
        fetch()
        if files_match(root, commit, ref):
            return {"ok": True, "attempts": attempt, "rollback": False}
    return {
        "ok": False,
        "attempts": len(delays),
        "rollback": False,
        "alert": True,
        "errors": [{
            "check": "cdn",
            "path": ref,
            "detail": f"{ref} 的 data/ 尚未等于提交 {commit}，跳过 purge，不回滚",
        }],
        "mismatches": [],
        "files": list(CDN_FILES),
    }


def expected_from_git(root: str, rev: str) -> dict:
    expected = {}
    for name in CDN_FILES:
        blob = read_git_blob(root, rev, f"data/{name}")
        expected[name] = {"sha256": hashlib.sha256(blob).hexdigest(), "size": len(blob)}
    return expected


def _http_purge(url: str) -> None:
    req = urllib.request.Request(url, headers={"User-Agent": "netsteer-dataset-bot/1.0"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        if getattr(resp, "status", 200) >= 400:
            raise RuntimeError(f"HTTP {resp.status}")
        resp.read()


def _http_fetch(url: str) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "netsteer-dataset-bot/1.0"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        if getattr(resp, "status", 200) >= 400:
            raise RuntimeError(f"HTTP {resp.status}")
        return resp.read()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="合并后 CDN purge 与校验")
    parser.add_argument("--repo", required=True)
    parser.add_argument("--ref", default="main")
    parser.add_argument("--root", default=ROOT_DEFAULT)
    parser.add_argument("--rev", default="origin/main")
    parser.add_argument("--fetch", action="store_true")
    parser.add_argument("--expect-commit", default="")
    parser.add_argument("--report", default="dataset-gate-report/cdn.json")
    args = parser.parse_args(argv)
    root = os.path.abspath(args.root)

    def do_fetch():
        subprocess.check_call(["git", "fetch", "origin", args.ref], cwd=root)

    if args.expect_commit:
        ready = wait_for_merged_files(
            root, args.expect_commit, args.rev, fetch=do_fetch, sleep=time.sleep,
        )
        if not ready["ok"]:
            os.makedirs(os.path.dirname(os.path.abspath(args.report)), exist_ok=True)
            with open(args.report, "w", encoding="utf-8") as fh:
                json.dump(ready, fh, ensure_ascii=False, indent=2)
                fh.write("\n")
            print(json.dumps({"ok": False, "rollback": False, "alert": True}, ensure_ascii=False))
            return 1
    elif args.fetch:
        do_fetch()
    expected = expected_from_git(root, args.rev)
    result = refresh(
        expected=expected,
        purge=_http_purge,
        fetch=_http_fetch,
        sleep=time.sleep,
        repo=args.repo,
        ref=args.ref,
    )
    os.makedirs(os.path.dirname(os.path.abspath(args.report)), exist_ok=True)
    with open(args.report, "w", encoding="utf-8") as fh:
        json.dump(result, fh, ensure_ascii=False, indent=2)
        fh.write("\n")
    print(json.dumps({
        "ok": result["ok"],
        "rollback": result["rollback"],
        "attempts": result["attempts"],
        "alert": result["alert"],
    }, ensure_ascii=False))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
