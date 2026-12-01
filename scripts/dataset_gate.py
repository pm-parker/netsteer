#!/usr/bin/env python3
"""识别库周更新自动门禁。

对照 main 检查候选树，任一失败即不可合并。不修改数据、不推送、不回滚。

历史公共后缀（实现时 main 上已存在，周更新必须放行，否则采集器会永远红）:
  data/gamedomains.txt       akamaihd.net   （手工段，PSL private）
  data/downloadtrackers.txt  co.nz、eu.org、duckdns.org
规则是「base 里已经出现的公共后缀可保留」，不是写死白名单。新引入的一律拦截。
"""
from __future__ import annotations

import argparse
import glob
import hashlib
import ipaddress
import json
import os
import re
import subprocess
import sys
import tarfile
import urllib.request
from datetime import datetime

ROOT_DEFAULT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PSL_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "public_suffix_list.dat")

DATA_TXT = [
    "gamedomains.txt",
    "gameips.txt",
    "gameports.txt",
    "downloadports.txt",
    "streamdomains.txt",
    "confdomains.txt",
    "downloadtrackers.txt",
]
DOMAIN_FILES = [
    "gamedomains.txt",
    "streamdomains.txt",
    "confdomains.txt",
    "downloadtrackers.txt",
]
AUTO_TXT = [
    "gamedomains.txt",
    "gameips.txt",
    "streamdomains.txt",
    "confdomains.txt",
    "downloadtrackers.txt",
]
PORT_TXT = ["gameports.txt", "downloadports.txt"]
PKG_DIR = "files/usr/share/netsteer"
DATA_DIR = "data"

MANUAL_MARKER = "# ---- 手工补充"
STREAM_START = "# ---- anti-AD 反推段 START ----"
STREAM_END = "# ---- anti-AD 反推段 END ----"

VERSION_RE = re.compile(r"^(\d{4})\.(\d{2})\.(\d{2})-([0-9a-f]{6})$")
HEADER_RE = re.compile(
    r"^# netsteer-data-manifest v=(\S+) generated=(\S+)$"
)

# 用户点名的保留/私网/组播。其余非全局地址（文档网、CGNAT、240/4 等）一并拒绝。
NAMED_BLOCKS = [
    ("10.0.0.0/8", "10/8"),
    ("172.16.0.0/12", "172.16/12"),
    ("192.168.0.0/16", "192.168/16"),
    ("127.0.0.0/8", "127/8"),
    ("169.254.0.0/16", "169.254/16"),
    ("0.0.0.0/8", "0.0.0.0/8"),
    ("224.0.0.0/4", "组播"),
]

_PSL = None


def _load_psl():
    global _PSL
    if _PSL is not None:
        return _PSL
    exact, wild, exc = set(), set(), set()
    version = ""
    with open(PSL_PATH, encoding="utf-8") as fh:
        for line in fh:
            raw = line.strip()
            if raw.startswith("// VERSION:"):
                version = raw.split(":", 1)[1].strip()
            if not raw or raw.startswith("//"):
                continue
            if raw.startswith("!"):
                exc.add(raw[1:].lower())
            elif raw.startswith("*."):
                wild.add(raw.lower())
            else:
                exact.add(raw.lower())
    _PSL = {"exact": exact, "wild": wild, "exc": exc, "version": version}
    return _PSL


def public_suffix(domain: str) -> str:
    """返回 domain 的公共后缀。domain 自身等于该后缀时，它就是公共后缀/TLD。"""
    rules = _load_psl()
    labels = domain.lower().strip(".").split(".")
    if not labels or labels == [""]:
        return domain.lower().strip(".")
    for i in range(len(labels)):
        piece = ".".join(labels[i:])
        if piece in rules["exc"]:
            return ".".join(labels[i + 1 :]) or piece
        if piece in rules["exact"]:
            return piece
        wild = "*." + ".".join(labels[i + 1 :])
        if wild in rules["wild"]:
            return piece
    return labels[-1]


def is_public_suffix(domain: str) -> bool:
    domain = domain.lower().strip(".")
    if not domain or "*" in domain:
        return False
    return public_suffix(domain) == domain


def allowed_paths():
    paths = []
    for name in AUTO_TXT:
        paths.append(f"{DATA_DIR}/{name}")
        paths.append(f"{PKG_DIR}/{name}")
    paths.append(f"{DATA_DIR}/manifest.tsv")
    paths.append(f"{DATA_DIR}/manifest.json")
    paths.append(f"{PKG_DIR}/manifest.tsv")
    return paths


ALLOWED_PATHS = frozenset(allowed_paths())


def content_paths():
    paths = list(ALLOWED_PATHS)
    for name in PORT_TXT:
        paths.append(f"{DATA_DIR}/{name}")
        paths.append(f"{PKG_DIR}/{name}")
    return paths


CONTENT_PATHS = content_paths()


def _err(check: str, path: str, detail: str) -> dict:
    return {"check": check, "path": path, "detail": detail}


def _strip_comment(line: str) -> str:
    line = line.split("#", 1)[0]
    return line.strip(" \t")


def _value_of(line: str) -> str:
    i = 0
    n = len(line)
    while i < n and line[i] not in " \t":
        i += 1
    while i < n and line[i] in " \t":
        i += 1
    return line[i:]


def _domain_charset_ok(val: str) -> bool:
    if not val:
        return False
    return all(c in "abcdefghijklmnopqrstuvwxyz0123456789.*-" for c in val)


def _ip_charset_ok(val: str) -> bool:
    if not val or any(c not in "0123456789./" for c in val):
        return False
    return "." in val


def _port_ok(val: str) -> bool:
    if "/" not in val:
        return False
    proto = val.rsplit("/", 1)[1]
    ports = val.split("/", 1)[0]
    if proto not in ("tcp", "udp"):
        return False
    if not ports or any(c not in "0123456789-" for c in ports):
        return False
    return True


def parse_records(name: str, text: str) -> tuple[list[dict], int]:
    """按 netsteer-feed validate_data 的口径切行。返回 (有效行, 非法行数)。"""
    good = []
    bad = 0
    kind = "domain" if name in DOMAIN_FILES else "ip" if name == "gameips.txt" else "port"
    for lineno, raw in enumerate(text.splitlines(), 1):
        line = _strip_comment(raw)
        if not line:
            continue
        val = _value_of(line)
        if kind == "domain":
            ok = _domain_charset_ok(val)
        elif kind == "ip":
            ok = _ip_charset_ok(val)
        else:
            ok = _port_ok(val)
        if not ok:
            bad += 1
            continue
        cat = line[: len(line) - len(val)].strip(" \t") if val else line
        # category 是第一个字段；val 已去掉它。空 category（行以空白开头）不会出现，
        # 因为 _strip_comment 已 trim。此处 cat 取第一个空白前的字段。
        cat = line.split()[0]
        good.append({"line": lineno, "category": cat, "value": val, "raw": line})
    return good, bad


def format_errors(path: str, blob: bytes) -> list[dict]:
    name = os.path.basename(path)
    if not blob:
        return [_err("format", path, "空文件")]
    try:
        text = blob.decode("utf-8")
    except UnicodeError:
        return [_err("format", path, "不是 UTF-8")]
    if text.strip("\n") == "" or not text.strip():
        # 只有换行：validate_data 对非空文件走「无有效数据行」
        if len(blob) == 0:
            return [_err("format", path, "空文件")]
    good, bad = parse_records(name, text)
    errors = []
    if bad:
        errors.append(_err("format", path, f"{bad} 行格式非法"))
    if not good:
        errors.append(_err("format", path, "无有效数据行"))
    return errors


def valid_count(name: str, blob: bytes) -> int:
    if not blob:
        return 0
    try:
        text = blob.decode("utf-8")
    except UnicodeError:
        return 0
    good, _bad = parse_records(name, text)
    return len(good)


def fingerprint(sha_by_name: dict) -> str:
    payload = "".join(f"{k}:{sha_by_name[k]}" for k in sorted(sha_by_name))
    return hashlib.sha256(payload.encode()).hexdigest()[:6]


def sha256_bytes(blob: bytes) -> str:
    return hashlib.sha256(blob).hexdigest()


def render_manifest_tsv(sha_size: dict, version: str, generated: str) -> str:
    lines = [f"# netsteer-data-manifest v={version} generated={generated}"]
    for name in sorted(sha_size):
        sha, size = sha_size[name]
        lines.append(f"{name}\t{sha}\t{size}")
    return "\n".join(lines) + "\n"


def render_manifest_json(sha_size: dict, version: str, generated: str) -> str:
    files = {name: {"sha256": sha, "size": size} for name, (sha, size) in sha_size.items()}
    manifest = {
        "schema": 1,
        "version": version,
        "generated_at": generated,
        "files": files,
    }
    return json.dumps(manifest, indent=2, ensure_ascii=False, sort_keys=True) + "\n"


def _version_date(version: str):
    m = VERSION_RE.match(version or "")
    if not m:
        return None
    try:
        return datetime(int(m.group(1)), int(m.group(2)), int(m.group(3))).date()
    except ValueError:
        return None


def _parse_tsv(blob: bytes):
    try:
        text = blob.decode("utf-8")
    except UnicodeError:
        return None, "manifest.tsv 不是 UTF-8"
    lines = text.splitlines()
    if not lines:
        return None, "manifest.tsv 为空"
    m = HEADER_RE.match(lines[0])
    if not m:
        return None, "manifest.tsv 首行不是 netsteer-data-manifest 头"
    version, generated = m.group(1), m.group(2)
    rows = []
    for line in lines[1:]:
        if not line:
            return None, "manifest.tsv 含空行"
        parts = line.split("\t")
        if len(parts) != 3:
            return None, f"manifest.tsv 行列数不是 3: {line}"
        rows.append(parts)
    return {"version": version, "generated": generated, "rows": rows}, None


def _manual_suffix(text: str):
    lines = text.splitlines(keepends=True)
    idxs = [i for i, line in enumerate(lines) if line.startswith(MANUAL_MARKER)]
    if len(idxs) != 1:
        return None
    return "".join(lines[idxs[0]:])


def _big_blocks(text: str) -> list[str]:
    """与 collect-datasets.merge_gameips_automated 同一抽取：非注释且前缀 < 24 的原始行。"""
    big = []
    for line in text.splitlines():
        if line and not line.startswith("#") and "\t" in line:
            try:
                prefix = int(line.split("\t")[1].split("/")[1])
            except (IndexError, ValueError):
                continue
            if prefix < 24:
                big.append(line)
    return big


def _stream_outside(text: str):
    if text.count(STREAM_START) != 1 or text.count(STREAM_END) != 1:
        return None
    if text.find(STREAM_START) > text.find(STREAM_END):
        return None
    pre, rest = text.split(STREAM_START, 1)
    _mid, post = rest.split(STREAM_END, 1)
    return pre, post


def _decode(blob: bytes) -> str | None:
    try:
        return blob.decode("utf-8")
    except UnicodeError:
        return None


def _wildcard_error(domain: str) -> str | None:
    if "*" not in domain:
        return None
    if not domain.startswith("*."):
        return "非法泛域名"
    rest = domain[2:]
    labels = rest.split(".")
    if len(labels) < 2 or any(len(part) < 2 for part in labels):
        return "过短泛域名"
    if any(part.startswith("-") or part.endswith("-") or part == "" for part in labels):
        return "过短泛域名"
    if is_public_suffix(rest):
        return "过短泛域名"
    return None


def _label_error(domain: str) -> str | None:
    if "*" in domain:
        return None
    labels = domain.split(".")
    if any(part == "" or part.startswith("-") or part.endswith("-") for part in labels):
        return "格式错误"
    return None


def _domains_of(text: str, name: str) -> list[str]:
    good, _bad = parse_records(name, text)
    return [row["value"] for row in good]


def _duplicate_domains(name: str, text: str) -> list[str]:
    if name == "streamdomains.txt":
        outside = _stream_outside(text)
        if outside is None:
            regions = [_domains_of(text, name)]
        else:
            pre, post = outside
            regions = [_domains_of(pre + post, name), _domains_of(text.split(STREAM_START, 1)[1].split(STREAM_END, 1)[0], name)]
    else:
        regions = [_domains_of(text, name)]
    dups = []
    for region in regions:
        seen = set()
        for dom in region:
            if dom in seen and dom not in dups:
                dups.append(dom)
            seen.add(dom)
    return dups


def _grandfathered(name: str, text: str) -> set[str]:
    return {dom for dom in _domains_of(text, name) if is_public_suffix(dom)}


def check_domains(path: str, head_text: str, base_text: str | None) -> tuple[list[dict], list[str]]:
    name = os.path.basename(path)
    errors = []
    notes = []
    base_ok = _grandfathered(name, base_text) if base_text is not None else set()
    kept = []
    for row in parse_records(name, head_text)[0]:
        dom = row["value"]
        wild = _wildcard_error(dom)
        if wild:
            errors.append(_err("domain", path, f"第 {row['line']} 行 {wild}: {dom}"))
            continue
        label = _label_error(dom)
        if label:
            errors.append(_err("domain", path, f"第 {row['line']} 行{label}: {dom}"))
            continue
        if "." not in dom:
            errors.append(_err("domain", path, f"第 {row['line']} 行无点单标签/TLD: {dom}"))
            continue
        if is_public_suffix(dom):
            if dom in base_ok:
                kept.append(dom)
            else:
                errors.append(_err("domain", path, f"第 {row['line']} 行公共后缀/TLD: {dom}"))
    dups = _duplicate_domains(name, head_text)
    for dom in dups:
        errors.append(_err("domain", path, f"重复域名: {dom}"))
    if kept:
        uniq = sorted(set(kept))
        notes.append(f"保留历史公共后缀 {path}: {', '.join(uniq)}")
    return errors, notes


def ip_block_reason(cidr: str) -> str | None:
    try:
        net = ipaddress.ip_network(cidr, strict=True)
    except ValueError:
        return f"非法 CIDR: {cidr}"
    if net.version != 4:
        return f"非法 CIDR: {cidr}"
    for block, label in NAMED_BLOCKS:
        if net.overlaps(ipaddress.ip_network(block)):
            return f"私网/保留/组播 ({label}): {cidr}"
    if not net.is_global:
        return f"私网/保留/组播: {cidr}"
    return None


def check_ips(path: str, text: str) -> list[dict]:
    errors = []
    for row in parse_records("gameips.txt", text)[0]:
        reason = ip_block_reason(row["value"])
        if reason:
            errors.append(_err("ip", path, f"第 {row['line']} 行{reason}"))
    return errors


def _magnitude(old_n: int, new_n: int) -> str | None:
    if old_n <= 0:
        if new_n > 0:
            return f"有效行 {old_n} → {new_n}，基线为 0，视为骤增"
        return None
    # >20% 骤降、>50% 骤增。正好 20% / 50% 放行。用整数比较避免浮点边界。
    if new_n * 5 < old_n * 4:
        pct = (old_n - new_n) * 100.0 / old_n
        return f"有效行 {old_n} → {new_n}，骤降 {pct:.1f}% > 20%"
    if new_n * 2 > old_n * 3:
        pct = (new_n - old_n) * 100.0 / old_n
        return f"有效行 {old_n} → {new_n}，骤增 {pct:.1f}% > 50%"
    return None


def check_manifest(head: dict[str, bytes], base: dict[str, bytes]) -> list[dict]:
    errors = []
    path_tsv = f"{DATA_DIR}/manifest.tsv"
    path_json = f"{DATA_DIR}/manifest.json"
    blobs = {}
    for name in DATA_TXT:
        key = f"{DATA_DIR}/{name}"
        blob = head.get(key)
        if blob is None:
            errors.append(_err("manifest", key, "缺少数据文件，无法校验 manifest"))
            return errors
        blobs[name] = blob
    actual = {name: (sha256_bytes(blob), len(blob)) for name, blob in blobs.items()}
    digest = fingerprint({name: actual[name][0] for name in actual})

    parsed, err = _parse_tsv(head.get(path_tsv, b""))
    if err:
        errors.append(_err("manifest", path_tsv, err))
    else:
        if _version_date(parsed["version"]) is None:
            errors.append(_err("manifest", path_tsv, f"版本号格式不是 YYYY.MM.DD-<6位hex>: {parsed['version']}"))
        else:
            hexpart = parsed["version"].rsplit("-", 1)[1]
            if hexpart != digest:
                errors.append(_err("manifest", path_tsv, f"指纹不一致: 版本 {hexpart}，重算 {digest}"))
        names = [row[0] for row in parsed["rows"]]
        if names != sorted(DATA_TXT):
            errors.append(_err("manifest", path_tsv, f"文件集合或顺序不是 7 个数据文件: {names}"))
        for name, sha, size_s in parsed["rows"]:
            if name not in actual:
                continue
            if not re.fullmatch(r"[0-9a-f]{64}", sha):
                errors.append(_err("manifest", path_tsv, f"{name} sha256 格式非法"))
                continue
            try:
                size = int(size_s)
            except ValueError:
                errors.append(_err("manifest", path_tsv, f"{name} 字节数不是整数"))
                continue
            got_sha, got_size = actual[name]
            if sha != got_sha or size != got_size:
                errors.append(_err("manifest", path_tsv, f"{name} sha256/bytes 与文件不一致"))

    raw_json = head.get(path_json)
    if not raw_json:
        errors.append(_err("manifest", path_json, "缺少 manifest.json"))
    else:
        try:
            doc = json.loads(raw_json.decode("utf-8"))
        except (UnicodeError, json.JSONDecodeError) as exc:
            errors.append(_err("manifest", path_json, f"JSON 无法解析: {exc}"))
            doc = None
        if isinstance(doc, dict):
            keys = set(doc)
            if keys != {"schema", "version", "generated_at", "files"}:
                errors.append(_err("manifest", path_json, f"顶层字段不是 schema/version/generated_at/files: {sorted(keys)}"))
            if doc.get("schema") != 1:
                errors.append(_err("manifest", path_json, f"schema 不是 1: {doc.get('schema')!r}"))
            version = doc.get("version")
            if parsed and version != parsed["version"]:
                errors.append(_err("manifest", path_json, "version 与 manifest.tsv 不一致"))
            if _version_date(version or "") is None:
                errors.append(_err("manifest", path_json, f"版本号格式非法: {version}"))
            elif str(version).rsplit("-", 1)[-1] != digest:
                errors.append(_err("manifest", path_json, f"指纹不一致: 版本 {version}，重算 {digest}"))
            files = doc.get("files")
            if not isinstance(files, dict) or set(files) != set(DATA_TXT):
                errors.append(_err("manifest", path_json, "files 集合不是 7 个数据文件"))
            elif isinstance(files, dict):
                for name, meta in files.items():
                    if not isinstance(meta, dict) or set(meta) != {"sha256", "size"}:
                        errors.append(_err("manifest", path_json, f"{name} 条目字段不是 sha256/size"))
                        continue
                    size = meta.get("size")
                    sha = meta.get("sha256")
                    if isinstance(size, bool) or not isinstance(size, int):
                        errors.append(_err("manifest", path_json, f"{name} size 不是整数"))
                        continue
                    got_sha, got_size = actual[name]
                    if sha != got_sha or size != got_size:
                        errors.append(_err("manifest", path_json, f"{name} sha256/bytes 与文件不一致"))

    base_parsed, base_err = _parse_tsv(base.get(path_tsv, b""))
    if base_err or base_parsed is None:
        errors.append(_err("downgrade", path_tsv, "无法读取 main 的 manifest 版本，拒绝发布"))
    elif parsed:
        base_date = _version_date(base_parsed["version"])
        head_date = _version_date(parsed["version"])
        if base_date is None:
            errors.append(_err("downgrade", path_tsv, f"main 版本号无法比较: {base_parsed['version']}"))
        elif head_date is None:
            pass
        elif head_date < base_date:
            errors.append(_err(
                "downgrade", path_tsv,
                f"版本日期 {parsed['version']} 早于 main {base_parsed['version']}",
            ))
    return errors


def _manual_errors(base: dict[str, bytes], head: dict[str, bytes]) -> list[dict]:
    """三个手工区域各自比较，互不影响。整文件字节相同则该区域必然保留。"""
    errors = []

    def unchanged_or_missing(path: str, missing: str) -> bool:
        b_blob, h_blob = base.get(path), head.get(path)
        if b_blob is None or h_blob is None:
            errors.append(_err("manual", path, missing))
            return True
        return b_blob == h_blob

    for folder in (DATA_DIR, PKG_DIR):
        path = f"{folder}/gamedomains.txt"
        if not unchanged_or_missing(path, "缺少 gamedomains.txt，无法证明手工段未改"):
            b_text, h_text = _decode(base[path]), _decode(head[path])
            b_suf = _manual_suffix(b_text) if b_text is not None else None
            h_suf = _manual_suffix(h_text) if h_text is not None else None
            if b_suf is None or h_suf is None or b_suf != h_suf:
                errors.append(_err("manual", path, "MANUAL_MARKER 之后的手工段相对 main 不一致"))

        path = f"{folder}/gameips.txt"
        if not unchanged_or_missing(path, "缺少 gameips.txt，无法证明 AS 大段未改"):
            b_text, h_text = _decode(base[path]), _decode(head[path])
            if b_text is None or h_text is None or _big_blocks(b_text) != _big_blocks(h_text):
                errors.append(_err("manual", path, "前缀 <24 的 AS 共识大段相对 main 不一致"))

        path = f"{folder}/streamdomains.txt"
        if not unchanged_or_missing(path, "缺少 streamdomains.txt，无法证明手工段未改"):
            b_text, h_text = _decode(base[path]), _decode(head[path])
            b_out = _stream_outside(b_text) if b_text is not None else None
            h_out = _stream_outside(h_text) if h_text is not None else None
            if b_out is None or h_out is None or b_out != h_out:
                errors.append(_err("manual", path, "anti-AD 标记之外的内容相对 main 不一致"))
    return errors


def evaluate(base: dict[str, bytes], head: dict[str, bytes], changed: list[str]) -> dict:
    errors = []
    notes = []
    norm_changed = []
    for path in changed:
        path = path.replace("\\", "/").lstrip("./")
        norm_changed.append(path)
        if path not in ALLOWED_PATHS:
            errors.append(_err("path", path, "白名单外路径"))

    for name in PORT_TXT:
        for folder in (DATA_DIR, PKG_DIR):
            path = f"{folder}/{name}"
            if base.get(path) != head.get(path):
                errors.append(_err("protected", path, "人工端口文件相对 main 必须字节一致"))

    copies_ok = True
    for name in DATA_TXT + ["manifest.tsv"]:
        data_path = f"{DATA_DIR}/{name}"
        pkg_path = f"{PKG_DIR}/{name}"
        if head.get(data_path) is None or head.get(pkg_path) is None or head.get(data_path) != head.get(pkg_path):
            copies_ok = False
            errors.append(_err("copy", name, "data/ 与 files/usr/share/netsteer/ 副本不是字节一致"))

    errors.extend(_manual_errors(base, head))

    for name in DATA_TXT:
        path = f"{DATA_DIR}/{name}"
        blob = head.get(path)
        if blob is None:
            errors.append(_err("format", path, "空文件"))
            continue
        errors.extend(format_errors(path, blob))

    line_changes = []
    for name in DATA_TXT:
        path = f"{DATA_DIR}/{name}"
        old_n = valid_count(name, base.get(path, b""))
        new_n = valid_count(name, head.get(path, b""))
        if old_n:
            pct = (new_n - old_n) * 100.0 / old_n
        else:
            pct = None
        line_changes.append({"file": name, "base": old_n, "head": new_n, "delta_pct": pct})
        reason = _magnitude(old_n, new_n)
        if reason:
            errors.append(_err("magnitude", path, reason))

    for name in DOMAIN_FILES:
        path = f"{DATA_DIR}/{name}"
        h_blob = head.get(path)
        b_blob = base.get(path)
        if not h_blob:
            continue
        h_text = _decode(h_blob)
        b_text = _decode(b_blob) if b_blob else None
        if h_text is None:
            continue
        dom_errors, dom_notes = check_domains(path, h_text, b_text)
        errors.extend(dom_errors)
        notes.extend(dom_notes)

    ip_blob = head.get(f"{DATA_DIR}/gameips.txt")
    if ip_blob:
        ip_text = _decode(ip_blob)
        if ip_text is not None:
            errors.extend(check_ips(f"{DATA_DIR}/gameips.txt", ip_text))

    manifest_errors = check_manifest(head, base)
    errors.extend(manifest_errors)

    psl_version = _load_psl().get("version", "")
    copies_ok = not any(e["check"] == "copy" for e in errors)
    manifest_ok = not any(e["check"] in ("manifest", "downgrade") for e in errors)
    return {
        "ok": not errors,
        "errors": errors,
        "notes": notes,
        "line_changes": line_changes,
        "copies_ok": copies_ok,
        "manifest_ok": manifest_ok,
        "psl_version": psl_version,
        "rollback": False,
    }


def render_markdown(report: dict) -> str:
    lines = ["# 识别库门禁报告", ""]
    lines.append("结论: **通过**" if report.get("ok") else "结论: **拦截**")
    lines.append("")
    lines.append(f"- 副本一致性: {'通过' if report.get('copies_ok') else '失败'}")
    lines.append(f"- manifest / 防降级: {'通过' if report.get('manifest_ok') else '失败'}")
    if report.get("psl_version"):
        lines.append(f"- 公共后缀表: {report['psl_version']}")
    lines.append("")
    lines.append("## 行数变化")
    lines.append("")
    lines.append("| 文件 | main 有效行 | 候选有效行 | 变化 |")
    lines.append("| --- | ---: | ---: | ---: |")
    for row in report.get("line_changes") or []:
        pct = row.get("delta_pct")
        pct_s = "n/a" if pct is None else f"{pct:+.1f}%"
        lines.append(f"| {row['file']} | {row['base']} | {row['head']} | {pct_s} |")
    lines.append("")
    lines.append("## 拦截明细")
    lines.append("")
    if not report.get("errors"):
        lines.append("无")
    else:
        for err in report["errors"]:
            lines.append(f"- [{err['check']}] `{err['path']}` {err['detail']}")
    lines.append("")
    lines.append("## 备注")
    lines.append("")
    if not report.get("notes"):
        lines.append("无")
    else:
        for note in report["notes"]:
            lines.append(f"- {note}")
    lines.append("")
    return "\n".join(lines)


def _git(root: str, args: list[str], check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=root, capture_output=True, check=check)


def changed_paths(root: str, base_rev: str) -> list[str]:
    diff = subprocess.check_output(["git", "diff", "--name-only", base_rev, "--"], cwd=root, text=True)
    others = subprocess.check_output(
        ["git", "ls-files", "--others", "--exclude-standard"], cwd=root, text=True
    )
    paths = []
    for line in (diff + "\n" + others).splitlines():
        line = line.strip().replace("\\", "/")
        if not line or line == "dataset-gate-report" or line.startswith("dataset-gate-report/"):
            continue
        paths.append(line)
    return sorted(set(paths))


def _git_bytes(root: str, rev: str, path: str) -> bytes | None:
    proc = subprocess.run(["git", "show", f"{rev}:{path}"], cwd=root, capture_output=True)
    if proc.returncode != 0:
        return None
    return proc.stdout


def load_base(root: str, rev: str) -> dict[str, bytes]:
    out = {}
    for path in CONTENT_PATHS:
        blob = _git_bytes(root, rev, path)
        if blob is not None:
            out[path] = blob
    return out


def load_head_from_disk(root: str) -> dict[str, bytes]:
    out = {}
    for path in CONTENT_PATHS:
        fp = os.path.join(root, path)
        if os.path.isfile(fp):
            with open(fp, "rb") as fh:
                out[path] = fh.read()
    return out


def load_tree(root: str) -> dict[str, bytes]:
    return load_head_from_disk(root)


def write_report(directory: str, name: str, payload: dict) -> None:
    os.makedirs(directory, exist_ok=True)
    with open(os.path.join(directory, name + ".json"), "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=2)
        fh.write("\n")
    if name == "gate":
        with open(os.path.join(directory, "gate.md"), "w", encoding="utf-8") as fh:
            fh.write(render_markdown(payload))


def cmd_run(args) -> int:
    root = os.path.abspath(args.root)
    base = load_base(root, args.base)
    head = load_head_from_disk(root)
    changed = changed_paths(root, args.base)
    report = evaluate(base, head, changed)
    report["changed_paths"] = changed
    write_report(args.report, "gate", report)
    print(render_markdown(report))
    return 0 if report["ok"] else 1


def external_steps() -> list[tuple[str, list[str]]]:
    """与 CI test job 同一组轻量单测和语法检查，不含 4 架构 apk 构建。"""
    steps = [
        ("unit-core", ["node", "tests/unit/core.test.js"]),
        ("unit-bulk", ["sh", "tests/unit/bulk.test.sh"]),
        ("unit-cfg", ["sh", "tests/unit/cfg.test.sh"]),
        ("unit-qos-awk", ["sh", "tests/unit/qos-awk.test.sh"]),
        ("unit-sense", ["sh", "tests/unit/sense.test.sh"]),
        ("unit-tune", ["sh", "tests/unit/tune.test.sh"]),
        ("unit-snapshot", ["sh", "tests/unit/snapshot.test.sh"]),
        ("unit-feed", ["sh", "tests/unit/feed.test.sh"]),
        ("unit-audit", ["sh", "tests/unit/audit-fixes.test.sh"]),
        ("unit-review-pr6", ["sh", "tests/unit/review-pr6.test.sh"]),
        ("unit-fetch-apk-static", ["sh", "tests/unit/fetch-apk-static.test.sh"]),
        ("js-syntax", ["node", "--check", "files/www/luci-static/resources/view/netsteer.js"]),
    ]
    return steps


def shell_syntax_targets(root: str) -> list[str]:
    patterns = [
        "files/usr/bin/netsteer-*",
        "files/etc/init.d/netsteer",
        "files/etc/hotplug.d/iface/99-netsteer",
    ]
    found = []
    for pattern in patterns:
        found.extend(glob.glob(os.path.join(root, pattern)))
    return sorted(found)


def gitleaks_pin(root: str) -> tuple[str, str]:
    with open(os.path.join(root, ".github/workflows/secret-scan.yml"), encoding="utf-8") as fh:
        text = fh.read()
    ver = re.search(r"GITLEAKS_VERSION:\s*([0-9.]+)", text)
    sha = re.search(r"GITLEAKS_SHA256:\s*([0-9a-f]{64})", text)
    if not ver or not sha:
        raise SystemExit("secret-scan.yml 缺少钉死的 gitleaks 版本或 sha256")
    return ver.group(1), sha.group(1)


def gitleaks_plan(version: str, sha: str) -> dict:
    filename = f"gitleaks_{version}_linux_x64.tar.gz"
    return {
        "filename": filename,
        "url": f"https://github.com/gitleaks/gitleaks/releases/download/v{version}/{filename}",
        "sha256": sha,
        "argv": ["/tmp/gitleaks", "git", "--no-banner", "--redact", "--verbose", "."],
    }


def _tail(text: str, limit: int = 40) -> str:
    lines = text.splitlines()
    return "\n".join(lines[-limit:])


def cmd_external(args) -> int:
    root = os.path.abspath(args.root)
    errors = []
    steps_out = []
    for name, cmd in external_steps():
        proc = subprocess.run(cmd, cwd=root, capture_output=True, text=True)
        tail = _tail((proc.stdout or "") + (proc.stderr or ""))
        steps_out.append({"name": name, "rc": proc.returncode, "tail": tail})
        if proc.returncode != 0:
            errors.append(_err("unit-tests", " ".join(cmd), f"exit {proc.returncode}\n{tail}"))
    for path in shell_syntax_targets(root):
        proc = subprocess.run(["sh", "-n", path], cwd=root, capture_output=True, text=True)
        rel = os.path.relpath(path, root)
        if proc.returncode != 0:
            detail = _tail((proc.stdout or "") + (proc.stderr or ""))
            errors.append(_err("unit-tests", rel, f"sh -n 失败\n{detail}"))
            steps_out.append({"name": f"sh-n {rel}", "rc": proc.returncode, "tail": detail})
    ox = subprocess.run(
        ["npx", "-y", "oxlint@latest", "files/www/luci-static/resources/view/netsteer.js"],
        cwd=root, capture_output=True, text=True,
    )
    ox_text = (ox.stdout or "") + (ox.stderr or "")
    unused = re.search(r"no-unused-vars|no-unused-expressions", ox_text) is not None
    if ox.returncode != 0 or unused:
        errors.append(_err("unit-tests", "oxlint", _tail(ox_text) or "oxlint 未通过"))
        steps_out.append({"name": "oxlint", "rc": ox.returncode or 1, "tail": _tail(ox_text)})
    else:
        steps_out.append({"name": "oxlint", "rc": 0, "tail": _tail(ox_text)})
    payload = {"ok": not errors, "errors": errors, "steps": steps_out, "rollback": False}
    write_report(args.report, "external", payload)
    return 0 if payload["ok"] else 1


def cmd_gitleaks(args) -> int:
    root = os.path.abspath(args.root)
    try:
        version, sha = gitleaks_pin(root)
        plan = gitleaks_plan(version, sha)
        dest = "/tmp/" + plan["filename"]
        urllib.request.urlretrieve(plan["url"], dest)
        got = hashlib.sha256(open(dest, "rb").read()).hexdigest()
        if got != plan["sha256"]:
            raise SystemExit(f"gitleaks sha256 不一致: {got}")
        with tarfile.open(dest) as tf:
            tf.extract("gitleaks", "/tmp")
        os.chmod("/tmp/gitleaks", 0o755)
        proc = subprocess.run(plan["argv"], cwd=root, capture_output=True, text=True)
        detail = _tail((proc.stdout or "") + (proc.stderr or ""))
        ok = proc.returncode == 0
        errors = [] if ok else [_err("gitleaks", "gitleaks", detail or f"exit {proc.returncode}")]
    except Exception as exc:
        ok = False
        errors = [_err("gitleaks", "gitleaks", str(exc))]
        version, sha = "", ""
    payload = {
        "ok": ok,
        "errors": errors,
        "version": version,
        "sha256": sha,
        "rollback": False,
    }
    write_report(args.report, "gitleaks", payload)
    return 0 if ok else 1


def build_summary(report_dir: str, outcomes: dict) -> dict:
    errors = []
    notes = []
    line_changes = []
    copies_ok = None
    manifest_ok = None
    gate_path = os.path.join(report_dir, "gate.json")
    if os.path.isfile(gate_path):
        gate = json.load(open(gate_path, encoding="utf-8"))
        errors.extend(gate.get("errors") or [])
        notes.extend(gate.get("notes") or [])
        line_changes = gate.get("line_changes") or []
        copies_ok = gate.get("copies_ok")
        manifest_ok = gate.get("manifest_ok")
    elif outcomes.get("gate") not in (None, "success", "skipped"):
        errors.append(_err("format", "gate", f"内容门禁步骤结果 {outcomes.get('gate')}，且没有 gate.json"))
    for name, check in (("external", "unit-tests"), ("gitleaks", "gitleaks")):
        path = os.path.join(report_dir, name + ".json")
        if os.path.isfile(path):
            doc = json.load(open(path, encoding="utf-8"))
            errors.extend(doc.get("errors") or [])
            if doc.get("ok") is False and not doc.get("errors"):
                errors.append(_err(check, name, "失败但没有明细"))
        outcome = outcomes.get(name if name != "external" else "external")
        if outcome not in (None, "success", "skipped") and not any(e["check"] == check for e in errors):
            errors.append(_err(check, name, f"步骤结果 {outcome}"))
    if outcomes.get("gate") not in (None, "success", "skipped") and not any(
        e["check"] not in ("unit-tests", "gitleaks") for e in errors
    ):
        errors.append(_err("format", "gate", f"内容门禁步骤结果 {outcomes.get('gate')}"))
    ok = not errors and all(outcomes.get(k) in (None, "success") for k in ("gate", "external", "gitleaks"))
    if any(outcomes.get(k) not in (None, "success") for k in ("gate", "external", "gitleaks")):
        ok = False
    return {
        "ok": ok,
        "errors": errors,
        "notes": notes,
        "line_changes": line_changes,
        "copies_ok": copies_ok,
        "manifest_ok": manifest_ok,
        "outcomes": outcomes,
        "rollback": False,
    }


def cmd_summary(args) -> int:
    outcomes = {
        "gate": args.gate_outcome or None,
        "external": args.external_outcome or None,
        "gitleaks": args.gitleaks_outcome or None,
    }
    summary = build_summary(args.report, outcomes)
    write_report(args.report, "summary", summary)
    with open(os.path.join(args.report, "summary.md"), "w", encoding="utf-8") as fh:
        fh.write(render_markdown(summary))
    print(render_markdown(summary))
    # 汇总只写报告。作业成败由工作流在合并 / CDN 步骤之后决定。
    return 0


def combine_outcomes(data_ok: bool, external_ok: bool, gitleaks_ok: bool) -> dict:
    errors = []
    if not data_ok:
        errors.append(_err("format", "gate", "内容门禁未通过"))
    if not external_ok:
        errors.append(_err("unit-tests", "external", "单测或语法检查未通过"))
    if not gitleaks_ok:
        errors.append(_err("gitleaks", "gitleaks", "gitleaks 未通过"))
    return {"ok": not errors, "errors": errors, "rollback": False}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="识别库周更新门禁")
    sub = parser.add_subparsers(dest="cmd", required=True)

    run = sub.add_parser("run")
    run.add_argument("--root", default=ROOT_DEFAULT)
    run.add_argument("--base", default="HEAD")
    run.add_argument("--report", default="dataset-gate-report")
    run.set_defaults(func=cmd_run)

    ext = sub.add_parser("external")
    ext.add_argument("--root", default=ROOT_DEFAULT)
    ext.add_argument("--report", default="dataset-gate-report")
    ext.set_defaults(func=cmd_external)

    leaks = sub.add_parser("gitleaks")
    leaks.add_argument("--root", default=ROOT_DEFAULT)
    leaks.add_argument("--report", default="dataset-gate-report")
    leaks.set_defaults(func=cmd_gitleaks)

    summary = sub.add_parser("summary")
    summary.add_argument("--report", default="dataset-gate-report")
    summary.add_argument("--gate-outcome", default="")
    summary.add_argument("--external-outcome", default="")
    summary.add_argument("--gitleaks-outcome", default="")
    summary.set_defaults(func=cmd_summary)

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
