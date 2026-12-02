#!/usr/bin/env python3
"""识别库周更新门禁测试。

覆盖: 正常放行、白名单/端口/手工段、副本、manifest 与防降级、空文件与幅度、
公共后缀/非法域名/私网、单测与 gitleaks、失败现场与跟踪 Issue、合并后 CDN 与不回滚。
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(ROOT, "scripts"))

import dataset_cdn
import dataset_followup
import dataset_gate


MANUAL = (
    "# ---- 手工补充 (上游通配域缺失, 裸后缀) ----\n"
    "steam\tsteamcontent.com\n"
)


def _auto_domains(n):
    return [f"steam\texample-{i}.example.com" for i in range(n)]


def gamedomains(auto_lines):
    return "# header\n\n" + "\n".join(auto_lines) + "\n\n" + MANUAL


def gameips(cidrs):
    lines = ["# header", "# ---- SDR API /24 自动段 ----"]
    lines += [f"steam\t{cidr}" for cidr in cidrs]
    lines += [
        "",
        "# ---- AS 共识大段 (人工策定, SDR API 不可见, 保持 2026-11-08 口径) ----",
        "steam\t155.133.0.0/16",
    ]
    return "\n".join(lines) + "\n"


def streamdomains(manual_lines, auto_lines):
    pre = "# header\n" + "\n".join(manual_lines) + "\n\n"
    block = "\n".join(
        [dataset_gate.STREAM_START, "# anti-AD auto"]
        + [f"stream\t{dom}" for dom in auto_lines]
        + [dataset_gate.STREAM_END]
    )
    return pre + block + "\n"


def ports():
    return "# ports\nconsole\t3074-3074/udp\nsteam\t27015-27050/udp\n"


def downloadports():
    return "# dl\nbt\t6881-6889/tcp\nemule\t4662/tcp\n"


def confdomains(domains):
    return "# conf\n" + "\n".join(f"conf\t{dom}" for dom in domains) + "\n"


def trackers(domains):
    return "# trackers\n" + "\n".join(f"download\t{dom}" for dom in domains) + "\n"


def base_texts():
    return {
        "gamedomains.txt": gamedomains(_auto_domains(9)),
        "gameips.txt": gameips(["9.9.9.0/24", "8.8.8.0/24", "1.1.1.0/24"]),
        "gameports.txt": ports(),
        "downloadports.txt": downloadports(),
        "streamdomains.txt": streamdomains(["netflix\tnetflix.com"], ["netflix.com", "example-stream.com"]),
        "confdomains.txt": confdomains(["zoom.us", "meet.google.com"]),
        "downloadtrackers.txt": trackers(["opentrackr.org", "demo-tracker.example"]),
    }


def tree_from_texts(texts, version_date, generated="2026-12-01T03:00:00+08:00"):
    sha_size = {}
    blobs = {}
    for name, text in texts.items():
        blob = text.encode("utf-8")
        blobs[name] = blob
        sha_size[name] = (dataset_gate.sha256_bytes(blob), len(blob))
    digest = dataset_gate.fingerprint({name: sha_size[name][0] for name in sha_size})
    version = f"{version_date}-{digest}"
    tsv = dataset_gate.render_manifest_tsv(sha_size, version, generated).encode("utf-8")
    js = dataset_gate.render_manifest_json(sha_size, version, generated).encode("utf-8")
    out = {}
    for name, blob in blobs.items():
        out[f"data/{name}"] = blob
        out[f"files/usr/share/netsteer/{name}"] = blob
    out["data/manifest.tsv"] = tsv
    out["files/usr/share/netsteer/manifest.tsv"] = tsv
    out["data/manifest.json"] = js
    return out, version


def changed_of(base, head):
    keys = set(base) | set(head)
    return sorted(path for path in keys if base.get(path) != head.get(path))


def checks(report):
    return {err["check"] for err in report["errors"]}


def details(report):
    return "\n".join(err["detail"] for err in report["errors"])


class GateTests(unittest.TestCase):
    def setUp(self):
        self.base, self.base_version = tree_from_texts(base_texts(), "2026.11.24", "2026-11-24T03:00:00+08:00")

    def _head(self, texts, date="2026.12.01"):
        return tree_from_texts(texts, date, "2026-12-01T03:00:00+08:00")

    def test_normal_weekly_update_passes(self):
        texts = base_texts()
        texts["gamedomains.txt"] = gamedomains(_auto_domains(9) + ["steam\textra-weekly.example.com"])
        texts["gameips.txt"] = gameips(["9.9.9.0/24", "8.8.8.0/24", "1.1.1.0/24", "1.0.0.0/24"])
        texts["streamdomains.txt"] = streamdomains(
            ["netflix\tnetflix.com"], ["netflix.com", "example-stream.com", "extra-stream.example"]
        )
        texts["confdomains.txt"] = confdomains(["zoom.us", "meet.google.com", "webex.com"])
        texts["downloadtrackers.txt"] = trackers(
            ["opentrackr.org", "demo-tracker.example", "another-tracker.example"]
        )
        head, version = self._head(texts)
        report = dataset_gate.evaluate(self.base, head, changed_of(self.base, head))
        self.assertTrue(report["ok"], details(report))
        self.assertTrue(report["copies_ok"])
        self.assertTrue(report["manifest_ok"])
        self.assertTrue(version.endswith(dataset_gate.fingerprint({
            name: dataset_gate.sha256_bytes(head[f"data/{name}"]) for name in dataset_gate.DATA_TXT
        })))
        self.assertGreater(report["line_changes"][0]["head"], 0)

    def test_non_whitelist_path_blocked(self):
        texts = base_texts()
        texts["gamedomains.txt"] = gamedomains(_auto_domains(9) + ["steam\tok-weekly.example.com"])
        head, _version = self._head(texts)
        report = dataset_gate.evaluate(
            self.base, head, changed_of(self.base, head) + ["files/usr/bin/netsteer-feed"]
        )
        self.assertFalse(report["ok"])
        self.assertIn("path", checks(report))
        self.assertTrue(any("netsteer-feed" in err["path"] for err in report["errors"]))

    def test_manual_port_file_blocked(self):
        texts = base_texts()
        texts["gameports.txt"] = ports() + "steam\t27016-27016/udp\n"
        head, _version = self._head(texts)
        report = dataset_gate.evaluate(self.base, head, changed_of(self.base, head))
        self.assertFalse(report["ok"])
        found = checks(report)
        self.assertIn("path", found)
        self.assertIn("protected", found)

    def test_manual_sections_blocked(self):
        texts = base_texts()
        texts["gamedomains.txt"] = gamedomains(_auto_domains(9)).replace(
            "steam\tsteamcontent.com", "steam\tsteamcontent.org"
        )
        head, _version = self._head(texts)
        report = dataset_gate.evaluate(self.base, head, changed_of(self.base, head))
        self.assertIn("manual", checks(report))
        self.assertTrue(any("手工段" in err["detail"] for err in report["errors"]))

        texts = base_texts()
        texts["gameips.txt"] = gameips(["9.9.9.0/24", "8.8.8.0/24", "1.1.1.0/24"]).replace(
            "155.133.0.0/16", "155.133.0.0/15"
        )
        head, _version = self._head(texts)
        report = dataset_gate.evaluate(self.base, head, changed_of(self.base, head))
        self.assertTrue(any("AS" in err["detail"] for err in report["errors"]))

        texts = base_texts()
        texts["streamdomains.txt"] = streamdomains(
            ["netflix\tnot-the-same.example"], ["netflix.com", "example-stream.com"]
        )
        head, _version = self._head(texts)
        report = dataset_gate.evaluate(self.base, head, changed_of(self.base, head))
        self.assertTrue(any("anti-AD" in err["detail"] for err in report["errors"]))

        texts = base_texts()
        texts["streamdomains.txt"] = streamdomains(
            ["netflix\tnetflix.com"], ["netflix.com", "example-stream.com", "added-auto.example"]
        )
        head, _version = self._head(texts)
        report = dataset_gate.evaluate(self.base, head, changed_of(self.base, head))
        self.assertTrue(report["ok"], details(report))

    def test_copy_mismatch_blocked(self):
        texts = base_texts()
        texts["gamedomains.txt"] = gamedomains(_auto_domains(9) + ["steam\tonly-data.example.com"])
        head, _version = self._head(texts)
        head["files/usr/share/netsteer/gamedomains.txt"] = self.base["files/usr/share/netsteer/gamedomains.txt"]
        report = dataset_gate.evaluate(self.base, head, changed_of(self.base, head))
        self.assertIn("copy", checks(report))
        self.assertFalse(report["copies_ok"])

    def test_manifest_and_downgrade_blocked(self):
        texts = base_texts()
        texts["confdomains.txt"] = confdomains(["zoom.us", "meet.google.com", "webex.com"])
        head, _version = self._head(texts, date="2026.11.01")
        report = dataset_gate.evaluate(self.base, head, changed_of(self.base, head))
        self.assertIn("downgrade", checks(report))
        self.assertFalse(report["manifest_ok"])

        head, _version = self._head(texts, date="2026.12.01")
        tsv = head["data/manifest.tsv"].decode("utf-8")
        tsv = re.sub(r"(v=\d{4}\.\d{2}\.\d{2}-)[0-9a-f]{6}", r"\g<1>000000", tsv, count=1)
        head["data/manifest.tsv"] = tsv.encode("utf-8")
        head["files/usr/share/netsteer/manifest.tsv"] = head["data/manifest.tsv"]
        report = dataset_gate.evaluate(self.base, head, changed_of(self.base, head))
        self.assertIn("manifest", checks(report))
        self.assertTrue(any("指纹" in err["detail"] for err in report["errors"]), details(report))

        head, _version = self._head(texts, date="2026.12.01")
        doc = json.loads(head["data/manifest.json"].decode("utf-8"))
        doc["schema"] = 2
        head["data/manifest.json"] = (json.dumps(doc, indent=2, ensure_ascii=False, sort_keys=True) + "\n").encode()
        report = dataset_gate.evaluate(self.base, head, changed_of(self.base, head))
        self.assertTrue(any("schema" in err["detail"] for err in report["errors"]))

        head, _version = self._head(texts, date="2026.12.01")
        doc = json.loads(head["data/manifest.json"].decode("utf-8"))
        doc["files"].pop("gameports.txt")
        head["data/manifest.json"] = (json.dumps(doc, indent=2, ensure_ascii=False, sort_keys=True) + "\n").encode()
        report = dataset_gate.evaluate(self.base, head, changed_of(self.base, head))
        self.assertTrue(any("7 个" in err["detail"] for err in report["errors"]))

    def test_empty_and_magnitude_blocked(self):
        texts = base_texts()
        texts["gamedomains.txt"] = ""
        head, _version = self._head(texts)
        report = dataset_gate.evaluate(self.base, head, changed_of(self.base, head))
        self.assertTrue(any("空文件" in err["detail"] for err in report["errors"]))

        texts = base_texts()
        texts["downloadtrackers.txt"] = "# only a comment\n"
        head, _version = self._head(texts)
        report = dataset_gate.evaluate(self.base, head, changed_of(self.base, head))
        self.assertTrue(any("无有效数据行" in err["detail"] for err in report["errors"]))

        texts = base_texts()
        texts["gamedomains.txt"] = gamedomains(_auto_domains(6))
        head, _version = self._head(texts)
        report = dataset_gate.evaluate(self.base, head, changed_of(self.base, head))
        self.assertTrue(any("骤降" in err["detail"] for err in report["errors"]))

        texts = base_texts()
        texts["gamedomains.txt"] = gamedomains(_auto_domains(7))
        head, _version = self._head(texts)
        report = dataset_gate.evaluate(self.base, head, changed_of(self.base, head))
        self.assertFalse(any(err["check"] == "magnitude" and "gamedomains" in err["path"] for err in report["errors"]), details(report))
        self.assertTrue(report["ok"], details(report))

        texts = base_texts()
        texts["gamedomains.txt"] = gamedomains(_auto_domains(16))
        head, _version = self._head(texts)
        report = dataset_gate.evaluate(self.base, head, changed_of(self.base, head))
        self.assertTrue(any("骤增" in err["detail"] for err in report["errors"]))

        texts = base_texts()
        texts["gamedomains.txt"] = gamedomains(_auto_domains(14))
        head, _version = self._head(texts)
        report = dataset_gate.evaluate(self.base, head, changed_of(self.base, head))
        self.assertFalse(any(err["check"] == "magnitude" for err in report["errors"]), details(report))
        self.assertTrue(report["ok"], details(report))

    def test_public_suffix_illegal_domain_and_private_ip_blocked(self):
        texts = base_texts()
        texts["downloadtrackers.txt"] = trackers(["opentrackr.org", "com", "eu.org", "*.com", "*.co.nz"])
        head, _version = self._head(texts)
        report = dataset_gate.evaluate(self.base, head, changed_of(self.base, head))
        blob = details(report)
        self.assertIn("无点单标签/TLD: com", blob)
        self.assertIn("公共后缀/TLD: eu.org", blob)
        self.assertIn("过短泛域名: *.com", blob)
        self.assertIn("过短泛域名: *.co.nz", blob)

        texts = base_texts()
        texts["downloadtrackers.txt"] = trackers(["opentrackr.org", "demo-tracker.example", "co.nz"])
        base, _version = tree_from_texts(texts, "2026.11.24", "2026-11-24T03:00:00+08:00")
        texts["downloadtrackers.txt"] = trackers(["opentrackr.org", "demo-tracker.example", "co.nz", "new-ok.example"])
        head, _version = self._head(texts)
        report = dataset_gate.evaluate(base, head, changed_of(base, head))
        self.assertTrue(report["ok"], details(report))
        self.assertTrue(any("co.nz" in note for note in report["notes"]))

        texts = base_texts()
        texts["downloadtrackers.txt"] = trackers(["opentrackr.org", "co.nz", "github.io"])
        base, _version = tree_from_texts(
            {**base_texts(), "downloadtrackers.txt": trackers(["opentrackr.org", "co.nz"])},
            "2026.11.24", "2026-11-24T03:00:00+08:00",
        )
        head, _version = self._head(texts)
        report = dataset_gate.evaluate(base, head, changed_of(base, head))
        self.assertIn("公共后缀/TLD: github.io", details(report))

        texts = base_texts()
        texts["gamedomains.txt"] = gamedomains(_auto_domains(8) + ["steam\texample-0.example.com"])
        head, _version = self._head(texts)
        report = dataset_gate.evaluate(self.base, head, changed_of(self.base, head))
        self.assertIn("重复域名: example-0.example.com", details(report))

        texts = base_texts()
        texts["gamedomains.txt"] = gamedomains(_auto_domains(8) + ["gaming\tBAD DOMAIN!!"])
        head, _version = self._head(texts)
        report = dataset_gate.evaluate(self.base, head, changed_of(self.base, head))
        self.assertTrue(any("格式非法" in err["detail"] for err in report["errors"]))

        for cidr, label in (
            ("10.1.2.0/24", "10/8"),
            ("172.16.5.0/24", "172.16/12"),
            ("192.168.1.0/24", "192.168/16"),
            ("127.0.0.0/8", "127/8"),
            ("169.254.1.0/24", "169.254/16"),
            ("0.0.0.0/8", "0.0.0.0/8"),
            ("224.0.0.0/4", "组播"),
            ("999.1.1.0/24", "非法 CIDR"),
            ("1.2.3.4/24", "非法 CIDR"),
        ):
            texts = base_texts()
            texts["gameips.txt"] = gameips(["9.9.9.0/24", "8.8.8.0/24", cidr])
            head, _version = self._head(texts)
            report = dataset_gate.evaluate(self.base, head, changed_of(self.base, head))
            self.assertTrue(any(label in err["detail"] for err in report["errors"]), f"{cidr} -> {details(report)}")

    def test_unit_and_gitleaks_failure_block(self):
        blocked = dataset_gate.combine_outcomes(True, False, True)
        self.assertFalse(blocked["ok"])
        self.assertTrue(any(err["check"] == "unit-tests" for err in blocked["errors"]))
        blocked = dataset_gate.combine_outcomes(True, True, False)
        self.assertFalse(blocked["ok"])
        self.assertTrue(any(err["check"] == "gitleaks" for err in blocked["errors"]))
        self.assertTrue(dataset_gate.combine_outcomes(True, True, True)["ok"])
        self.assertFalse(any(item.get("rollback") for item in (
            blocked, dataset_gate.combine_outcomes(False, False, False)
        )))

        commands = [" ".join(cmd) for _name, cmd in dataset_gate.external_steps()]
        joined = "\n".join(commands)
        self.assertIn("tests/unit/feed.test.sh", joined)
        self.assertNotIn("build-apk", joined)
        self.assertNotIn("aarch64", joined)

        version, sha = dataset_gate.gitleaks_pin(ROOT)
        plan = dataset_gate.gitleaks_plan(version, sha)
        self.assertEqual(version, "8.30.1")
        self.assertEqual(sha, "551f6fc83ea457d62a0d98237cbad105af8d557003051f41f3e7ca7b3f2470eb")
        self.assertEqual(plan["argv"][1:], ["git", "--no-banner", "--redact", "--verbose", "."])
        self.assertIn(f"v{version}/gitleaks_{version}_linux_x64.tar.gz", plan["url"])
        secret = open(os.path.join(ROOT, ".github/workflows/secret-scan.yml"), encoding="utf-8").read()
        self.assertIn(f"GITLEAKS_VERSION: {version}", secret)
        self.assertIn(f"GITLEAKS_SHA256: {sha}", secret)

    def test_failure_keeps_scene_and_issue_alert(self):
        failed = dataset_followup.plan_after_gates(False)
        self.assertFalse(failed["merge"])
        self.assertFalse(failed["push_main"])
        self.assertTrue(failed["keep_branch"])
        self.assertTrue(failed["keep_pr"])
        self.assertTrue(failed["comment_issue"])
        self.assertFalse(failed["cdn"])
        self.assertFalse(failed["rollback"])
        self.assertTrue(failed["fail_workflow"])

        passed = dataset_followup.plan_after_gates(True)
        self.assertTrue(passed["merge"])
        self.assertFalse(passed["push_main"])
        self.assertFalse(passed["comment_issue"])

        no_diff = dataset_followup.plan_after_diff("full", False)
        self.assertTrue(no_diff["exit_early"])
        self.assertFalse(no_diff["cdn"])
        self.assertFalse(no_diff["publish"])
        cdn_only = dataset_followup.plan_after_diff("cdn-only", False)
        self.assertTrue(cdn_only["cdn"])
        self.assertFalse(cdn_only["collect"])
        self.assertFalse(cdn_only["publish"])

        self.assertEqual(
            dataset_followup.resolve_issue([]),
            {"action": "create", "title": dataset_followup.ISSUE_TITLE, "labels": [dataset_followup.ISSUE_LABEL]},
        )
        decision = dataset_followup.resolve_issue([
            {"number": 4, "title": "别的 Issue", "state": "open"},
            {"number": 9, "title": dataset_followup.ISSUE_TITLE, "state": "open"},
            {"number": 2, "title": dataset_followup.ISSUE_TITLE, "state": "open"},
            {"number": 1, "title": dataset_followup.ISSUE_TITLE, "state": "closed"},
        ])
        self.assertEqual(decision, {"action": "reuse", "number": 2})

        comment = dataset_followup.render_comment(
            kind="gate",
            run_url="https://github.com/pm-parker/netsteer/actions/runs/1",
            pr_url="https://github.com/pm-parker/netsteer/pull/12",
            artifact_url="https://github.com/pm-parker/netsteer/actions/runs/1",
            failures=["[domain] data/downloadtrackers.txt: 公共后缀/TLD: eu.org"],
        )
        self.assertIn("actions/runs/1", comment)
        self.assertIn("/pull/12", comment)
        self.assertIn("eu.org", comment)
        self.assertIn("未合并", comment)
        self.assertIn(dataset_followup.ISSUE_TITLE, comment)

        argv = dataset_followup.push_argv(dataset_followup.AUDIT_BRANCH, False)
        self.assertIn("HEAD:dataset/auto-update", argv)
        self.assertNotIn("HEAD:main", argv)
        with self.assertRaises(ValueError):
            dataset_followup.push_argv("main", True)
        head = "99989c2eb13edf57b153ed28b334eac610e3c911"
        merge = dataset_followup.merge_argv("12", head)
        self.assertIn("--merge", merge)
        self.assertIn("--delete-branch", merge)
        self.assertIn("--match-head-commit", merge)
        self.assertIn(head, merge)
        self.assertNotIn("main", [part for part in merge if part.startswith("HEAD")])
        with self.assertRaises(ValueError):
            dataset_followup.merge_argv("12", "main")

        body = dataset_followup.render_pr_body("2026.12.01-abcdef", gate_ok=True)
        self.assertIn("anti-AD", body)
        self.assertIn("trackerslist", body)
        self.assertIn("Skype", body)
        self.assertIn("gameports", body)
        self.assertIn("不 bump NS_VERSION", body)
        self.assertNotIn("streamdomains (不自动采集)", body)
        self.assertNotIn("gameports/downloadports/streamdomains", body)
        failed_body = dataset_followup.render_pr_body(
            "2026.12.01-abcdef", gate_ok=False, failures=["[path] files/usr/bin/netsteer-feed: 白名单外路径"]
        )
        self.assertIn("不会合并", failed_body)
        self.assertIn("netsteer-feed", failed_body)
        self.assertIn("anti-AD", failed_body)

    def test_cdn_purge_after_merge_and_stale_does_not_rollback(self):
        self.assertFalse(dataset_cdn.should_purge(mode="full", merged=False))
        self.assertTrue(dataset_cdn.should_purge(mode="full", merged=True))
        self.assertTrue(dataset_cdn.should_purge(mode="cdn-only", merged=False))
        after = dataset_followup.plan_after_merge(True)
        self.assertTrue(after["cdn"])
        self.assertFalse(after["rollback"])
        held = dataset_followup.plan_after_merge(False)
        self.assertFalse(held["cdn"])
        self.assertFalse(held["rollback"])
        self.assertTrue(held["keep_branch"])
        alert = dataset_followup.plan_after_cdn(False)
        self.assertFalse(alert["rollback"])
        self.assertTrue(alert["comment_issue"])
        self.assertEqual(alert["retry_mode"], "cdn-only")

        self.assertEqual(len(dataset_cdn.CDN_FILES), 9)
        self.assertIn("manifest.json", dataset_cdn.CDN_FILES)
        self.assertIn("manifest.tsv", dataset_cdn.CDN_FILES)
        self.assertEqual(dataset_cdn.RETRY_DELAYS_SEC, (30, 120, 300))

        blobs = {name: f"payload-{name}\n".encode() for name in dataset_cdn.CDN_FILES}
        expected = {
            name: {"sha256": hashlib.sha256(blob).hexdigest(), "size": len(blob)}
            for name, blob in blobs.items()
        }

        class Fake:
            def __init__(self, fail_attempts):
                self.fail_attempts = fail_attempts
                self.purges = []
                self.fetches = []
                self.sleeps = []

            def purge(self, url):
                self.purges.append(url)

            def fetch(self, url):
                self.fetches.append(url)
                attempt = 1 + len(self.sleeps)
                if attempt <= self.fail_attempts:
                    return b"stale"
                return blobs[url.rsplit("/", 1)[1]]

            def sleep(self, seconds):
                self.sleeps.append(seconds)

        ok_fake = Fake(0)
        ok = dataset_cdn.refresh(
            expected=expected, purge=ok_fake.purge, fetch=ok_fake.fetch, sleep=ok_fake.sleep,
            repo="pm-parker/netsteer", ref="main",
        )
        self.assertTrue(ok["ok"])
        self.assertFalse(ok["rollback"])
        self.assertEqual(ok["attempts"], 1)
        self.assertEqual(ok_fake.sleeps, [])
        self.assertEqual(len(ok_fake.purges), 9)
        self.assertTrue(any(url.endswith("/manifest.json") for url in ok_fake.purges))
        self.assertTrue(any("raw.githubusercontent.com" in url for url in ok_fake.fetches))
        self.assertTrue(any("cdn.jsdelivr.net" in url for url in ok_fake.fetches))

        late = Fake(3)
        caught_up = dataset_cdn.refresh(
            expected=expected, purge=late.purge, fetch=late.fetch, sleep=late.sleep,
            repo="pm-parker/netsteer", ref="main",
        )
        self.assertTrue(caught_up["ok"], caught_up)
        self.assertEqual(late.sleeps, [30, 120, 300])
        self.assertEqual(caught_up["attempts"], 4)
        self.assertFalse(caught_up["rollback"])

        stale = Fake(99)
        failed = dataset_cdn.refresh(
            expected=expected, purge=stale.purge, fetch=stale.fetch, sleep=stale.sleep,
            repo="pm-parker/netsteer", ref="main",
        )
        self.assertFalse(failed["ok"])
        self.assertFalse(failed["rollback"])
        self.assertTrue(failed["alert"])
        self.assertEqual(stale.sleeps, [30, 120, 300])
        self.assertEqual(failed["attempts"], 4)
        self.assertEqual(len(stale.purges), 9 * 4)
        comment = dataset_followup.render_comment(
            kind="cdn",
            run_url="https://github.com/pm-parker/netsteer/actions/runs/2",
            pr_url="https://github.com/pm-parker/netsteer/pull/13",
            artifact_url="https://github.com/pm-parker/netsteer/actions/runs/2",
            failures=["manifest.json cdn: sha256/bytes 未对齐"],
        )
        self.assertIn("不回滚", comment)
        self.assertIn("cdn-only", comment)
        self.assertIn("manifest.json", comment)

    def test_stale_main_skips_purge_without_rollback(self):
        repo = tempfile.mkdtemp(prefix="nsgate-stale-")
        self.addCleanup(shutil.rmtree, repo, ignore_errors=True)
        _init_content_repo(repo)
        subprocess.check_call(["git", "checkout", "-B", "dataset/auto-update"], cwd=repo)
        with open(os.path.join(repo, "data", "confdomains.txt"), "a", encoding="utf-8") as fh:
            fh.write("# merged-later\n")
        subprocess.check_call(["git", "add", "data/confdomains.txt"], cwd=repo)
        subprocess.check_call(["git", "commit", "-m", "data"], cwd=repo)
        new = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
        sleeps = []
        early = dataset_cdn.wait_for_merged_files(
            repo, new, "main", fetch=lambda: None, sleep=sleeps.append, delays=(0, 0),
        )
        self.assertFalse(early["ok"])
        self.assertFalse(early["rollback"])
        self.assertIn("跳过 purge", early["errors"][0]["detail"])
        self.assertIn("不回滚", early["errors"][0]["detail"])
        subprocess.check_call(["git", "checkout", "main"], cwd=repo)
        subprocess.check_call(["git", "merge", "--ff-only", "dataset/auto-update"], cwd=repo)
        ready = dataset_cdn.wait_for_merged_files(
            repo, new, "main", fetch=lambda: None, sleep=sleeps.append, delays=(0,),
        )
        self.assertTrue(ready["ok"])
        self.assertFalse(ready["rollback"])

    def test_repo_baseline_and_historical_public_suffixes(self):
        tree = dataset_gate.load_tree(ROOT)
        report = dataset_gate.evaluate(tree, tree, [])
        self.assertTrue(report["ok"], details(report))
        self.assertTrue(report["copies_ok"])
        self.assertTrue(report["manifest_ok"])
        found = set()
        for name in dataset_gate.DOMAIN_FILES:
            text = tree[f"data/{name}"].decode("utf-8")
            for row in dataset_gate.parse_records(name, text)[0]:
                if dataset_gate.is_public_suffix(row["value"]):
                    found.add(row["value"])
        self.assertEqual(found, {"akamaihd.net", "co.nz", "duckdns.org", "eu.org"})
        notes = "\n".join(report["notes"])
        for dom in found:
            self.assertIn(dom, notes)

        tsv = tree["data/manifest.tsv"].decode("utf-8").splitlines()[0]
        match = dataset_gate.HEADER_RE.match(tsv)
        self.assertIsNotNone(match)
        version, generated = match.group(1), match.group(2)
        sha_size = {
            name: (dataset_gate.sha256_bytes(tree[f"data/{name}"]), len(tree[f"data/{name}"]))
            for name in dataset_gate.DATA_TXT
        }
        self.assertEqual(
            dataset_gate.render_manifest_tsv(sha_size, version, generated).encode("utf-8"),
            tree["data/manifest.tsv"],
        )
        self.assertEqual(
            dataset_gate.render_manifest_json(sha_size, version, generated).encode("utf-8"),
            tree["data/manifest.json"],
        )
        self.assertTrue(version.endswith("-2777a0"))

    def test_validate_data_alignment(self):
        work = tempfile.mkdtemp(prefix="nsgate-align-")
        self.addCleanup(shutil.rmtree, work)
        cases = []
        real = os.path.join(ROOT, "data", "gamedomains.txt")
        cases.append((real, True))
        bad_dom = os.path.join(work, "gamedomains.txt")
        open(bad_dom, "w", encoding="utf-8").write("gaming\tBAD DOMAIN!!\n")
        cases.append((bad_dom, False))
        good_port = os.path.join(work, "gameports.txt")
        open(good_port, "w", encoding="utf-8").write("steam\t4662/tcp\n")
        cases.append((good_port, True))
        bad_port = os.path.join(work, "gameports.txt")
        # basename selects the rule, so the bad proto case needs its own directory
        bad_dir = os.path.join(work, "badport")
        os.makedirs(bad_dir)
        bad_port = os.path.join(bad_dir, "gameports.txt")
        open(bad_port, "w", encoding="utf-8").write("steam\t27015/abca\n")
        cases.append((bad_port, False))
        empty = os.path.join(work, "empty", "confdomains.txt")
        os.makedirs(os.path.dirname(empty))
        open(empty, "w", encoding="utf-8").write("")
        cases.append((empty, False))
        comments = os.path.join(work, "comments", "streamdomains.txt")
        os.makedirs(os.path.dirname(comments))
        open(comments, "w", encoding="utf-8").write("# only\n\n")
        cases.append((comments, False))
        ips = os.path.join(work, "ips", "gameips.txt")
        os.makedirs(os.path.dirname(ips))
        open(ips, "w", encoding="utf-8").write("steam\t9.9.9.0/24\nvalorant\t1.1.1.0/24\n")
        cases.append((ips, True))
        bad_ip = os.path.join(work, "badip", "gameips.txt")
        os.makedirs(os.path.dirname(bad_ip))
        open(bad_ip, "w", encoding="utf-8").write("steam\tnot-an-ip\n")
        cases.append((bad_ip, False))

        for path, expect_ok in cases:
            shell_ok = _shell_validate(path) == 0
            py_ok = not dataset_gate.format_errors(path, open(path, "rb").read())
            self.assertEqual(shell_ok, expect_ok, path)
            self.assertEqual(py_ok, shell_ok, path)

    def test_cli_and_publish_do_not_touch_main(self):
        repo = tempfile.mkdtemp(prefix="nsgate-repo-")
        bare = tempfile.mkdtemp(prefix="nsgate-bare-")
        self.addCleanup(shutil.rmtree, repo, ignore_errors=True)
        self.addCleanup(shutil.rmtree, bare, ignore_errors=True)
        _init_content_repo(repo)
        report = os.path.join(repo, "dataset-gate-report")
        rc = subprocess.run(
            [sys.executable, os.path.join(ROOT, "scripts/dataset_gate.py"),
             "run", "--root", repo, "--base", "HEAD", "--report", report],
            check=False,
        ).returncode
        self.assertEqual(rc, 0, open(os.path.join(report, "gate.md"), encoding="utf-8").read() if os.path.exists(os.path.join(report, "gate.md")) else "no report")
        with open(os.path.join(repo, "README"), "a", encoding="utf-8") as fh:
            fh.write("touched\n")
        rc = subprocess.run(
            [sys.executable, os.path.join(ROOT, "scripts/dataset_gate.py"),
             "run", "--root", repo, "--base", "HEAD", "--report", report],
            check=False,
        ).returncode
        self.assertNotEqual(rc, 0)
        gate = json.load(open(os.path.join(report, "gate.json"), encoding="utf-8"))
        self.assertTrue(any(err["check"] == "path" and err["path"] == "README" for err in gate["errors"]))

        subprocess.check_call(["git", "init", "--bare", bare])
        subprocess.check_call(["git", "remote", "add", "origin", bare], cwd=repo)
        subprocess.check_call(["git", "push", "-u", "origin", "HEAD:main"], cwd=repo)
        main_before = subprocess.check_output(["git", "rev-parse", "main"], cwd=repo, text=True).strip()
        with open(os.path.join(repo, "data", "confdomains.txt"), "a", encoding="utf-8") as fh:
            fh.write("# weekly touch\n")
        with open(os.path.join(repo, ".env"), "w", encoding="utf-8") as fh:
            fh.write("AWS_SECRET=supersecret-do-not-publish\n")
        bin_dir = tempfile.mkdtemp(prefix="nsgate-bin-")
        self.addCleanup(shutil.rmtree, bin_dir, ignore_errors=True)
        log_path = os.path.join(bin_dir, "gh.log")
        _write_fake_gh(bin_dir, log_path)
        old_path = os.environ.get("PATH", "")
        old_out = os.environ.get("GITHUB_OUTPUT")
        old_token = os.environ.get("GH_TOKEN")
        token = "ns-test-token-should-not-persist"
        os.environ["PATH"] = bin_dir + os.pathsep + old_path
        os.environ["GITHUB_OUTPUT"] = os.path.join(bin_dir, "output.txt")
        os.environ["GH_TOKEN"] = token
        try:
            result = dataset_followup.publish(
                root=repo, version="2026.12.01-abcdef", gate_ok=False, report_dir=report,
            )
        finally:
            os.environ["PATH"] = old_path
            if old_out is None:
                os.environ.pop("GITHUB_OUTPUT", None)
            else:
                os.environ["GITHUB_OUTPUT"] = old_out
            if old_token is None:
                os.environ.pop("GH_TOKEN", None)
            else:
                os.environ["GH_TOKEN"] = old_token
        self.assertEqual(result["branch"], "dataset/auto-update")
        self.assertFalse(result["push_main"])
        self.assertFalse(result["rollback"])
        local_main = subprocess.check_output(["git", "rev-parse", "main"], cwd=repo, text=True).strip()
        origin_main = subprocess.check_output(
            ["git", "--git-dir", bare, "rev-parse", "refs/heads/main"], text=True
        ).strip()
        origin_audit = subprocess.check_output(
            ["git", "--git-dir", bare, "rev-parse", "refs/heads/dataset/auto-update"], text=True
        ).strip()
        self.assertEqual(local_main, main_before)
        self.assertEqual(origin_main, main_before)
        self.assertNotEqual(origin_audit, main_before)
        log = open(log_path, encoding="utf-8").read()
        self.assertIn("pr create", log)
        self.assertNotIn("pr merge", log)
        self.assertIn("anti-AD", log)
        self.assertIn("README", log)
        self.assertNotIn(token, log)
        committed = subprocess.check_output(
            ["git", "diff-tree", "--no-commit-id", "--name-only", "-r", "HEAD"],
            cwd=repo, text=True,
        )
        self.assertIn("data/confdomains.txt", committed)
        self.assertNotIn("README", committed.splitlines())
        self.assertNotIn(".env", committed.splitlines())
        with open(os.path.join(repo, ".git", "config"), encoding="utf-8") as fh:
            config = fh.read()
        self.assertNotIn(token, config)
        self.assertNotIn("extraheader", config)
        basic = base64.b64encode(f"x-access-token:{token}".encode()).decode("ascii")
        self.assertNotIn(basic, config)

    def test_outside_only_dirt_skips_publish(self):
        repo = tempfile.mkdtemp(prefix="nsgate-outside-")
        bare = tempfile.mkdtemp(prefix="nsgate-outside-bare-")
        self.addCleanup(shutil.rmtree, repo, ignore_errors=True)
        self.addCleanup(shutil.rmtree, bare, ignore_errors=True)
        _init_content_repo(repo)
        subprocess.check_call(["git", "init", "--bare", bare])
        subprocess.check_call(["git", "remote", "add", "origin", bare], cwd=repo)
        subprocess.check_call(["git", "push", "origin", "HEAD:main"], cwd=repo)
        main_before = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
        with open(os.path.join(repo, "README"), "a", encoding="utf-8") as fh:
            fh.write("only outside\n")
        with open(os.path.join(repo, ".env"), "w", encoding="utf-8") as fh:
            fh.write("TOKEN=do-not-publish\n")
        result = dataset_followup.publish(
            root=repo, version="2026.12.01-abcdef", gate_ok=False, report_dir=repo,
        )
        self.assertTrue(result["skipped_publish"])
        self.assertEqual(result["commit"], "")
        self.assertFalse(result["push_main"])
        self.assertFalse(result["rollback"])
        head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
        origin_main = subprocess.check_output(
            ["git", "--git-dir", bare, "rev-parse", "refs/heads/main"], text=True
        ).strip()
        self.assertEqual(head, main_before)
        self.assertEqual(origin_main, main_before)
        audit = subprocess.run(
            ["git", "--git-dir", bare, "rev-parse", "refs/heads/dataset/auto-update"],
            capture_output=True, text=True,
        )
        self.assertNotEqual(audit.returncode, 0)
        showed = subprocess.check_output(["git", "ls-tree", "-r", "--name-only", "HEAD"], cwd=repo, text=True)
        self.assertNotIn(".env", showed.splitlines())

    def test_git_auth_basic_header_matches_checkout(self):
        token = "ghs_exampletoken"
        header = dataset_followup.git_basic_header(token)
        self.assertTrue(header.startswith("http.https://github.com/.extraheader=AUTHORIZATION: basic "))
        self.assertNotIn("bearer", header.lower())
        encoded = header.split("basic ", 1)[1]
        self.assertEqual(base64.b64decode(encoded).decode(), f"x-access-token:{token}")
        argv = dataset_followup.authenticated_git_argv(["ls-remote", "--heads", "origin", "dataset/auto-update"], token)
        self.assertEqual(argv[:3], ["git", "-c", header])
        leaked = f"remote: Invalid username or token. {token} Authorization: Basic {encoded}"
        redacted = dataset_followup.redact_git_auth(leaked, token)
        self.assertNotIn(token, redacted)
        self.assertNotIn(encoded, redacted)
        workflow = open(os.path.join(ROOT, ".github/workflows/dataset-update.yml"), encoding="utf-8").read()
        self.assertEqual(workflow.count("persist-credentials: false"), 2)
        self.assertNotIn("persist-credentials: true", workflow)
        followup = open(os.path.join(ROOT, "scripts/dataset_followup.py"), encoding="utf-8").read()
        self.assertNotIn("AUTHORIZATION: bearer", followup)
        self.assertNotIn("http.extraheader=", followup)


def _step_block(job: str, name: str) -> str:
    lines = job.splitlines(True)
    start = None
    for index, line in enumerate(lines):
        if line.startswith("      - name: ") and name in line:
            start = index
            break
    if start is None:
        raise AssertionError(f"找不到步骤 {name}")
    block = [lines[start]]
    for line in lines[start + 1:]:
        if line.startswith("      - "):
            break
        block.append(line)
    return "".join(block)


def _shell_validate(path: str) -> int:
    work = tempfile.mkdtemp(prefix="nsgate-sh-")
    try:
        fn = os.path.join(work, "vfn.sh")
        text = open(os.path.join(ROOT, "files/usr/bin/netsteer-feed"), encoding="utf-8").read().splitlines(True)
        start = next(i for i, line in enumerate(text) if line.startswith("validate_data()"))
        end = start + 1
        while end < len(text) and text[end] != "}\n":
            end += 1
        open(fn, "w", encoding="utf-8").write("".join(text[start:end + 1]))
        proc = subprocess.run(
            ["sh", "-c", '. "$1"; validate_data "$2"', "sh", fn, path],
            capture_output=True, text=True,
        )
        return proc.returncode
    finally:
        shutil.rmtree(work, ignore_errors=True)


def _init_content_repo(dst: str) -> None:
    tree = dataset_gate.load_tree(ROOT)
    for path, blob in tree.items():
        fp = os.path.join(dst, path)
        os.makedirs(os.path.dirname(fp), exist_ok=True)
        with open(fp, "wb") as fh:
            fh.write(blob)
    with open(os.path.join(dst, "README"), "w", encoding="utf-8") as fh:
        fh.write("readme\n")
    subprocess.check_call(["git", "init"], cwd=dst)
    subprocess.check_call(["git", "config", "user.email", "t@example.com"], cwd=dst)
    subprocess.check_call(["git", "config", "user.name", "t"], cwd=dst)
    subprocess.check_call(["git", "add", "-A"], cwd=dst)
    subprocess.check_call(["git", "commit", "-m", "base"], cwd=dst)
    subprocess.check_call(["git", "branch", "-M", "main"], cwd=dst)


def _write_fake_gh(bin_dir: str, log_path: str) -> None:
    path = os.path.join(bin_dir, "gh")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(
            "#!/bin/sh\n"
            f"echo \"$@\" >> '{log_path}'\n"
            'if [ "$1" = "pr" ] && [ "$2" = "list" ]; then printf "%s\\n" "[]"; exit 0; fi\n'
            'if [ "$1" = "pr" ] && [ "$2" = "create" ]; then echo "https://github.com/pm-parker/netsteer/pull/99"; exit 0; fi\n'
            "exit 0\n"
        )
    os.chmod(path, 0o755)


class WorkflowContractTests(unittest.TestCase):
    def test_workflow_contract(self):
        text = open(os.path.join(ROOT, ".github/workflows/dataset-update.yml"), encoding="utf-8").read()
        self.assertIn("contents: write", text)
        self.assertIn("pull-requests: write", text)
        self.assertIn("issues: write", text)
        self.assertIn("cron: '0 19 * * 1'", text)
        self.assertIn("cdn-only", text)
        self.assertIn("secrets.GITHUB_TOKEN", text)
        self.assertNotIn("secrets.PAT", text)
        self.assertNotIn("GH_PAT", text)
        self.assertNotIn("git tag", text)
        self.assertNotIn("softprops/action-gh-release", text)
        self.assertNotIn("https://purge.jsdelivr.net", text)
        self.assertEqual(text.count("ref: main"), 2)
        cdn_job, update_job = text.split("\n  update:", 1)
        cdn_job = cdn_job.split("  cdn-only:", 1)[1]
        self.assertNotIn("collect-datasets.py", cdn_job)
        self.assertNotIn("dataset_followup.py merge", cdn_job)
        self.assertIn("dataset_cdn.py", cdn_job)
        self.assertIn("不回滚", cdn_job)
        for earlier, later in (
            ("collect-datasets.py", "gen-manifest.py"),
            ("gen-manifest.py", "dataset_gate.py run"),
            ("dataset_gate.py run", "dataset_gate.py external"),
            ("dataset_gate.py external", "dataset_gate.py gitleaks"),
            ("dataset_gate.py gitleaks", "dataset_followup.py publish"),
            ("dataset_followup.py publish", "dataset_followup.py merge"),
            ("dataset_followup.py merge", "dataset_cdn.py"),
        ):
            self.assertLess(update_job.index(earlier), update_job.index(later), f"{earlier} before {later}")
        merge_at = update_job.index("dataset_followup.py merge")
        merge_block = update_job[merge_at - 400:merge_at]
        self.assertIn("steps.gate.outcome == 'success'", merge_block)
        self.assertIn("steps.external.outcome == 'success'", merge_block)
        self.assertIn("steps.gitleaks.outcome == 'success'", merge_block)
        cdn_at = update_job.index("dataset_cdn.py")
        self.assertIn("steps.merge.outcome == 'success'", update_job[cdn_at - 250:cdn_at])
        self.assertIn("--expect-commit", update_job)
        self.assertNotIn("--expect-commit", cdn_job)
        self.assertIn("tests/unit/feed.test.sh", "\n".join(
            " ".join(cmd) for _name, cmd in dataset_gate.external_steps()
        ))
        self.assertNotIn("build-apk.sh", update_job)
        self._assert_failure_alerts_survive_hard_failures(text, cdn_job, update_job)
        self._assert_credentials_are_step_scoped(text, cdn_job, update_job)

    def _assert_failure_alerts_survive_hard_failures(self, text, cdn_job, update_job):
        """Merge / CDN 步骤本身失败后，不含状态函数的 if 会被当成 success() && ... 而跳过。"""
        def steps(job):
            found = []
            current = None
            for line in job.splitlines():
                name_m = re.match(r"      - name: (.*)", line)
                uses_m = re.match(r"      - uses: (\S+)", line)
                if name_m or uses_m:
                    current = {
                        "name": (name_m.group(1) if name_m else uses_m.group(1)).strip(),
                        "if": "",
                    }
                    found.append(current)
                    continue
                if current is not None and not current["if"]:
                    if_m = re.match(r"        if: (.*)", line)
                    if if_m:
                        current["if"] = if_m.group(1).strip()
            return found

        def one(job, name):
            matched = [step for step in steps(job) if step["name"] == name]
            self.assertEqual(len(matched), 1, name)
            return matched[0]["if"]

        def has_status(expr, label):
            self.assertTrue(
                "always()" in expr or re.search(r"\bfailure\(\)", expr),
                f"{label} 的 if 未包含 always() 或 failure(): {expr}",
            )

        # 门禁失败时 merge 被跳过；merge 命令自身失败时 job 已失败。两条都走同一步告警。
        gate_or_merge = one(update_job, "Alert gate or merge failure")
        has_status(gate_or_merge, "门禁失败或 merge 失败告警")
        self.assertIn("steps.merge.outcome != 'success'", gate_or_merge)
        self.assertIn("steps.diff.outputs.changed == 'true'", gate_or_merge)

        update_cdn = one(update_job, "Alert CDN failure without rollback")
        has_status(update_cdn, "合并后 CDN 失败告警")
        self.assertIn("steps.cdn.outcome == 'failure'", update_cdn)

        cdn_only = one(cdn_job, "Alert CDN failure without rollback")
        has_status(cdn_only, "cdn-only CDN 失败告警")
        self.assertIn("steps.cdn.outcome == 'failure'", cdn_only)

        has_status(one(update_job, "Mark workflow failed"), "update 作业兜底失败")
        has_status(one(cdn_job, "Mark CDN retry failed"), "cdn-only 作业兜底失败")
        for job, label in ((update_job, "update"), (cdn_job, "cdn-only")):
            uploads = [step for step in steps(job) if "upload-artifact@" in step["name"]]
            self.assertEqual(len(uploads), 1, label)
            has_status(uploads[0]["if"], f"{label} artifact 上传")

    def _assert_credentials_are_step_scoped(self, text, cdn_job, update_job):
        secret = open(os.path.join(ROOT, ".github/workflows/secret-scan.yml"), encoding="utf-8").read()
        sha = re.search(r"actions/checkout@([0-9a-f]{40})", secret)
        self.assertIsNotNone(sha)
        self.assertEqual(text.count(f"actions/checkout@{sha.group(1)}"), 2)
        self.assertNotRegex(text, r"uses: \S+@v\d")
        self.assertEqual(text.count("persist-credentials: false"), 2)
        self.assertNotIn("persist-credentials: true", text)
        for name in ("Collect upstream datasets", "Unit tests and syntax", "Purge and verify CDN"):
            self.assertNotIn("GH_TOKEN", _step_block(update_job, name), name)
        self.assertNotIn("GH_TOKEN", _step_block(cdn_job, "Purge and verify CDN"))
        merge_step = _step_block(update_job, "Merge pull request")
        self.assertIn("GH_TOKEN", _step_block(update_job, "Publish audit branch and pull request"))
        self.assertIn("GH_TOKEN", merge_step)
        self.assertIn("--head", merge_step)
        self.assertIn("steps.pr.outputs.commit", merge_step)
        self.assertIn("GH_TOKEN", _step_block(update_job, "Alert gate or merge failure"))
        self.assertIn("GH_TOKEN", _step_block(update_job, "Alert CDN failure without rollback"))
        self.assertIn("GH_TOKEN", _step_block(cdn_job, "Alert CDN failure without rollback"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
