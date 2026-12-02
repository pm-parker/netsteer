#!/usr/bin/env python3
"""门禁失败现场、跟踪 Issue 与审计 PR。

失败时只推送审计分支 dataset/auto-update 并留下未合并 PR，不推送 main、不合并、不回滚。
CDN 刷新失败同样不回滚。跟踪 Issue 标题固定为「识别库周更新门禁」。
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import re
import subprocess
import sys

from dataset_gate import ALLOWED_PATHS, ROOT_DEFAULT

AUDIT_BRANCH = "dataset/auto-update"
ISSUE_TITLE = "识别库周更新门禁"
ISSUE_LABEL = "dataset-gate"
ISSUE_LABEL_COLOR = "b60205"


def pr_title(version: str) -> str:
    return f"data: 上游数据集自动更新 {version}"


def commit_message(version: str) -> str:
    return (
        f"data: 上游数据集自动更新 {version}\n"
        "\n"
        "由 dataset-update workflow 生成。采集 cache-domains、Valve SDR、"
        "M365、trackerslist 与 anti-AD 反推段，经自动门禁后合并。\n"
        "数据集独立版本线，不 bump 插件版本号，不打 tag。\n"
    )


def _source_list() -> str:
    return "\n".join([
        "- 采集源:",
        "  - gamedomains: uklans/cache-domains (MIT)，通配行转为裸后缀；`# ---- 手工补充` 之后的手工段原样保留",
        "  - gameips: Valve 官方 SDR API（appid 730 CS2 + 570 DOTA2）中继聚合成 /24；前缀长度 <24 的 AS 共识大段原样保留",
        "  - streamdomains: anti-AD 标记之外的手工段原样保留；标记之间的 anti-AD 反推段会按平台家族表更新",
        "  - confdomains: 内置会议域名 + Microsoft 365 官方 API（serviceArea=Skype，Teams 归属该区）",
        "  - downloadtrackers: ngosang/trackerslist 归一化主域",
        "  - gameports / downloadports: 不自动采集，data/ 与包内两处副本必须与 main 字节一致",
        "- 相对 main 已存在的公共后缀允许保留（写入门禁报告）；新引入的公共后缀/TLD、无点单标签和过短泛域名会拦截",
    ])


def render_pr_body(version: str, *, gate_ok: bool, failures: list[str] | None = None) -> str:
    failures = failures or []
    source = _source_list()
    if gate_ok:
        head = (
            "本 PR 由每周定时采集自动生成 (dataset-update workflow)。"
            "自动门禁已全部通过，本工作流会立即合并进 main。"
            "与插件版本号无关，不 bump NS_VERSION，不打 tag。\n"
        )
    else:
        head = (
            "本 PR 由 dataset-update workflow 留下的审计记录。"
            "自动门禁未通过，本工作流不会合并，也不会推送 main。请勿人工合并。\n"
        )
    lines = [
        head,
        source,
        f"- manifest 版本: {version}（日期 + 内容指纹，独立版本线）",
        "",
        "合并成功之后才 purge jsdelivr `@main/data/` 下全部 9 个文件"
        "（manifest.tsv、manifest.json 和 7 个 txt），并校验 raw.githubusercontent.com"
        " 与 cdn.jsdelivr.net 的 sha256/bytes 等于刚合入的 git 对象。"
        "刷新或校验失败不回滚已合入的 main，可用 workflow_dispatch 的 mode=cdn-only 重试。",
    ]
    if not gate_ok:
        lines.extend(["", "失败项:"])
        if failures:
            lines.extend(f"- {item}" for item in failures)
        else:
            lines.append("- （见本 run 的 dataset-gate-report artifact）")
    return "\n".join(lines) + "\n"


def failure_lines(report_dir: str) -> list[str]:
    path = os.path.join(report_dir, "summary.json")
    if not os.path.isfile(path):
        path = os.path.join(report_dir, "gate.json")
    if not os.path.isfile(path):
        return []
    with open(path, encoding="utf-8") as fh:
        doc = json.load(fh)
    lines = []
    for err in doc.get("errors") or []:
        lines.append(f"[{err.get('check')}] {err.get('path')}: {err.get('detail')}")
    return lines


def render_comment(*, kind: str, run_url: str, pr_url: str, artifact_url: str,
                   failures: list[str], retry_hint: str = "") -> str:
    if kind == "cdn":
        title = "## 识别库 CDN 刷新告警"
        lead = (
            "合并已经成功。main 上的识别库数据保持原样，不回滚。"
            "CDN purge 或 sha256/bytes 校验在退避重试后仍未与刚合入的 git 对象对齐。"
        )
    else:
        title = "## 识别库周更新门禁失败"
        lead = "未合并 main，未直接推送 main，未回滚。审计分支和未合并 PR 予以保留。"
    lines = [
        title,
        "",
        lead,
        "",
        f"- 运行: {run_url or '（无）'}",
        f"- PR: {pr_url or '（无）'}",
        f"- 报告 artifact: {artifact_url or run_url or '（无）'}",
    ]
    if kind == "cdn":
        lines.append("- 重试: workflow_dispatch，mode=cdn-only（只跑 CDN purge + 校验）")
    if retry_hint:
        lines.append(f"- {retry_hint}")
    lines.extend(["", "### 失败项"])
    if failures:
        lines.extend(f"- {item}" for item in failures)
    else:
        lines.append("- （见运行日志与 artifact）")
    lines.append("")
    return "\n".join(lines)


def resolve_issue(issues: list[dict], title: str = ISSUE_TITLE) -> dict:
    matches = [
        item for item in issues
        if item.get("title") == title and item.get("state", "open") == "open"
    ]
    if not matches:
        return {"action": "create", "title": title, "labels": [ISSUE_LABEL]}
    chosen = min(matches, key=lambda item: int(item["number"]))
    return {"action": "reuse", "number": int(chosen["number"])}


def plan_after_diff(mode: str, has_diff: bool) -> dict:
    """无 diff 直接成功退出，不 purge。cdn-only 不采集、不开 PR。"""
    mode = mode or "full"
    if mode == "cdn-only":
        return {
            "collect": False,
            "gate": False,
            "publish": False,
            "merge": False,
            "cdn": True,
            "exit_early": False,
            "push_main": False,
            "rollback": False,
        }
    if not has_diff:
        return {
            "collect": True,
            "gate": False,
            "publish": False,
            "merge": False,
            "cdn": False,
            "exit_early": True,
            "push_main": False,
            "rollback": False,
        }
    return {
        "collect": True,
        "gate": True,
        "publish": True,
        "merge": False,
        "cdn": False,
        "exit_early": False,
        "push_main": False,
        "rollback": False,
    }


def plan_after_gates(gate_ok: bool) -> dict:
    return {
        "publish": True,
        "merge": bool(gate_ok),
        "push_main": False,
        "keep_branch": True,
        "keep_pr": True,
        "delete_branch": False,
        "comment_issue": not gate_ok,
        "cdn": False,
        "rollback": False,
        "fail_workflow": not gate_ok,
    }


def plan_after_merge(merged: bool) -> dict:
    return {
        "cdn": bool(merged),
        "rollback": False,
        "delete_branch": bool(merged),
        "keep_branch": not merged,
        "comment_issue": not merged,
        "fail_workflow": not merged,
        "push_main": False,
    }


def plan_after_cdn(cdn_ok: bool) -> dict:
    return {
        "rollback": False,
        "comment_issue": not cdn_ok,
        "fail_workflow": not cdn_ok,
        "retry_mode": "cdn-only",
        "push_main": False,
    }


def push_argv(branch: str, remote_exists: bool) -> list[str]:
    if branch == "main" or branch.endswith("/main"):
        raise ValueError("拒绝推送 main")
    if remote_exists:
        return [
            "git", "push",
            f"--force-with-lease=refs/heads/{branch}:refs/remotes/origin/{branch}",
            "origin", f"HEAD:{branch}",
        ]
    return ["git", "push", "-u", "origin", f"HEAD:{branch}"]


def merge_argv(number: str, head_sha: str) -> list[str]:
    if not re.fullmatch(r"[0-9a-f]{40}", head_sha or ""):
        raise ValueError("merge 需要刚发布的 40 位 head commit SHA")
    return [
        "gh", "pr", "merge", str(number), "--merge", "--delete-branch",
        "--match-head-commit", head_sha,
    ]


def _git_token() -> str:
    return os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or ""


def git_basic_header(token: str) -> str:
    """GitHub smart HTTP 只接受 Basic，且用户名固定为 x-access-token。

    与 actions/checkout 相同，但只通过本次命令的 -c 传递，不写入 .git/config。
    键限定在 https://github.com/，避免把凭据套到其他主机。
    """
    raw = base64.b64encode(f"x-access-token:{token}".encode()).decode("ascii")
    return f"http.https://github.com/.extraheader=AUTHORIZATION: basic {raw}"


def redact_git_auth(detail: str, token: str) -> str:
    if not detail or not token:
        return detail
    basic = base64.b64encode(f"x-access-token:{token}".encode()).decode("ascii")
    return detail.replace(token, "***").replace(basic, "***")


def authenticated_git_argv(args: list[str], token: str) -> list[str]:
    cmd = ["git"]
    if token:
        cmd.extend(["-c", git_basic_header(token)])
    cmd.extend(args)
    return cmd


def _git_authenticated(root: str, args: list[str], check: bool = True) -> subprocess.CompletedProcess:
    """只在这一次 git 网络命令上带 Basic 凭据，不写入 .git/config。"""
    token = _git_token()
    proc = subprocess.run(
        authenticated_git_argv(args, token), cwd=root, text=True, capture_output=True,
    )
    if check and proc.returncode != 0:
        detail = redact_git_auth(proc.stderr or proc.stdout or "", token)
        raise SystemExit(f"git {' '.join(args[:2])} 失败 (exit {proc.returncode}): {detail[:500]}")
    return proc


def _stage_allowed(root: str) -> bool:
    """只暂存白名单内的识别库路径。返回是否有暂存改动。"""
    subprocess.check_call(["git", "add", "-A", "--", *sorted(ALLOWED_PATHS)], cwd=root)
    staged = subprocess.run(["git", "diff", "--cached", "--quiet"], cwd=root)
    if staged.returncode not in (0, 1):
        raise SystemExit(f"git diff --cached 失败: {staged.returncode}")
    return staged.returncode == 1


def _git_config(root: str) -> None:
    subprocess.check_call(["git", "config", "user.name", "netsteer-dataset-bot"], cwd=root)
    subprocess.check_call(["git", "config", "user.email", "actions@users.noreply.github.com"], cwd=root)
    subprocess.check_call(["git", "config", "commit.gpgsign", "false"], cwd=root)


def unexpected_dirty(root: str) -> list[str]:
    out = subprocess.check_output(
        ["git", "status", "--porcelain", "--untracked-files=all"], cwd=root, text=True
    )
    bad = []
    for line in out.splitlines():
        if len(line) < 4:
            continue
        path = line[3:]
        if " -> " in path:
            path = path.split(" -> ", 1)[1]
        if path == "dataset-gate-report" or path.startswith("dataset-gate-report/"):
            continue
        status = line[:2]
        if path in ALLOWED_PATHS and status[0] in "MADRC" and status[1] == " ":
            continue
        bad.append(path)
    return bad


def _write_output(**pairs: str) -> None:
    path = os.environ.get("GITHUB_OUTPUT")
    if not path:
        return
    with open(path, "a", encoding="utf-8") as fh:
        for key, value in pairs.items():
            fh.write(f"{key}={value}\n")


def publish(*, root: str, version: str, gate_ok: bool, report_dir: str,
            branch: str = AUDIT_BRANCH) -> dict:
    """推送审计分支并开/更新 PR。无论门禁是否通过，都只提交白名单路径。

    白名单外的拦截明细留在门禁报告和跟踪 Issue 评论里，不进公开 PR。
    """
    if branch == "main":
        raise SystemExit("拒绝在 main 上提交")
    root = os.path.abspath(root)
    _git_config(root)
    subprocess.check_call(["git", "checkout", "-B", branch], cwd=root)
    staged = _stage_allowed(root)
    if gate_ok:
        extra = unexpected_dirty(root)
        if extra:
            raise SystemExit("门禁已通过但工作区仍有白名单外改动，拒绝提交: " + ", ".join(extra))
    if not staged:
        print("没有可公开的白名单改动，不创建提交、不推送非白名单文件")
        return {
            "number": "", "url": "", "branch": branch, "commit": "",
            "push_main": False, "rollback": False, "skipped_publish": True,
        }
    subprocess.check_call(["git", "commit", "-m", commit_message(version)], cwd=root)
    commit = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True).strip()
    remote = _git_authenticated(root, ["ls-remote", "--heads", "origin", branch], check=False)
    exists = bool((remote.stdout or "").strip()) and remote.returncode == 0
    if exists:
        _git_authenticated(root, ["fetch", "origin", branch])
    push = push_argv(branch, exists)
    _git_authenticated(root, push[1:])
    body = render_pr_body(version, gate_ok=gate_ok, failures=failure_lines(report_dir))
    number, url = upsert_pr(root, branch, pr_title(version), body)
    _write_output(number=number, url=url, commit=commit)
    return {
        "number": number, "url": url, "branch": branch, "commit": commit,
        "push_main": False, "rollback": False, "skipped_publish": False,
    }


def upsert_pr(root: str, branch: str, title: str, body: str) -> tuple[str, str]:
    listed = subprocess.check_output(
        ["gh", "pr", "list", "--head", branch, "--base", "main", "--state", "open",
         "--json", "number,url"],
        cwd=root, text=True,
    )
    prs = json.loads(listed or "[]")
    if prs:
        number = str(prs[0]["number"])
        url = prs[0]["url"]
        subprocess.check_call(
            ["gh", "pr", "edit", number, "--title", title, "--body", body], cwd=root
        )
        return number, url
    url = subprocess.check_output(
        ["gh", "pr", "create", "--base", "main", "--head", branch, "--title", title, "--body", body],
        cwd=root, text=True,
    ).strip()
    number = url.rstrip("/").split("/")[-1]
    return number, url


def merge_pr(root: str, number: str, head_sha: str) -> None:
    subprocess.check_call(merge_argv(number, head_sha), cwd=root)


def _gh_json(root: str, args: list[str]):
    raw = subprocess.check_output(["gh", *args], cwd=root, text=True)
    return json.loads(raw or "null")


def ensure_label(root: str) -> None:
    subprocess.call(
        ["gh", "label", "create", ISSUE_LABEL, "--color", ISSUE_LABEL_COLOR,
         "--description", "识别库周更新门禁跟踪", "--force"],
        cwd=root,
    )


def comment_tracking_issue(*, root: str, kind: str, report: str, run_url: str,
                           pr_url: str, artifact_url: str) -> dict:
    failures = []
    if report and os.path.isfile(report):
        with open(report, encoding="utf-8") as fh:
            doc = json.load(fh)
        for err in doc.get("errors") or []:
            failures.append(f"[{err.get('check')}] {err.get('path')}: {err.get('detail')}")
        for item in doc.get("mismatches") or []:
            failures.append(
                f"{item.get('file')} {item.get('source')}: {item.get('detail')}"
            )
        if doc.get("detail") and not failures:
            failures.append(json.dumps(doc["detail"], ensure_ascii=False)[:2000])
    body = render_comment(
        kind=kind, run_url=run_url, pr_url=pr_url, artifact_url=artifact_url, failures=failures,
    )
    issues = _gh_json(root, [
        "issue", "list", "--state", "open", "--limit", "50",
        "--search", f"{ISSUE_TITLE} in:title",
        "--json", "number,title,state",
    ]) or []
    decision = resolve_issue(issues)
    if decision["action"] == "create":
        ensure_label(root)
        intro = (
            "识别库周更新自动门禁的固定跟踪 Issue。"
            "门禁失败或 CDN 刷新失败时在此评论。已合入 main 的正确数据不回滚。\n\n---\n\n"
        )
        try:
            url = subprocess.check_output(
                ["gh", "issue", "create", "--title", ISSUE_TITLE, "--label", ISSUE_LABEL,
                 "--body", intro + body],
                cwd=root, text=True,
            ).strip()
        except subprocess.CalledProcessError:
            url = subprocess.check_output(
                ["gh", "issue", "create", "--title", ISSUE_TITLE, "--body", intro + body],
                cwd=root, text=True,
            ).strip()
        return {"action": "create", "url": url, "rollback": False}
    subprocess.check_call(
        ["gh", "issue", "comment", str(decision["number"]), "--body", body], cwd=root
    )
    return {"action": "reuse", "number": decision["number"], "rollback": False}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="识别库周更新后续动作")
    sub = parser.add_subparsers(dest="cmd", required=True)

    pub = sub.add_parser("publish")
    pub.add_argument("--root", default=ROOT_DEFAULT)
    pub.add_argument("--version", required=True)
    pub.add_argument("--gate-ok", required=True, choices=["true", "false"])
    pub.add_argument("--report", default="dataset-gate-report")
    pub.set_defaults(func=lambda args: publish(
        root=args.root, version=args.version, gate_ok=args.gate_ok == "true", report_dir=args.report,
    ))

    merge = sub.add_parser("merge")
    merge.add_argument("--root", default=ROOT_DEFAULT)
    merge.add_argument("--pr", required=True)
    merge.add_argument("--head", required=True, help="刚发布的 head commit SHA，传给 --match-head-commit")
    merge.set_defaults(func=lambda args: merge_pr(args.root, args.pr, args.head))

    comment = sub.add_parser("comment")
    comment.add_argument("--root", default=ROOT_DEFAULT)
    comment.add_argument("--kind", required=True, choices=["gate", "cdn"])
    comment.add_argument("--report", required=True)
    comment.add_argument("--run-url", default="")
    comment.add_argument("--pr-url", default="")
    comment.add_argument("--artifact-url", default="")
    comment.set_defaults(func=lambda args: comment_tracking_issue(
        root=args.root, kind=args.kind, report=args.report, run_url=args.run_url,
        pr_url=args.pr_url, artifact_url=args.artifact_url,
    ))

    body = sub.add_parser("pr-body")
    body.add_argument("--version", required=True)
    body.add_argument("--gate-ok", default="true", choices=["true", "false"])
    body.set_defaults(func=lambda args: print(render_pr_body(
        args.version, gate_ok=args.gate_ok == "true",
    ), end=""))

    args = parser.parse_args(argv)
    result = args.func(args)
    if isinstance(result, dict):
        print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
