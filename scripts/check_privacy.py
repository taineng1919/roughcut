#!/usr/bin/env python3
"""Repository-wide privacy & secret hygiene scanner (Python 3.11+ stdlib only).

Scans tracked files, staged changes (pre-commit), or commit ranges (pre-push / CI)
for personal paths, volume/NAS hostnames, personal emails, private network IPs,
provider secrets, Roughcut LAN review access tokens, and optional repo-external
local denylist terms (plaintext, URL-encoded, JSON escaped-slash, JSON unicode-
escaped, and UTF-16 text files).

Outputs only rule IDs and redacted locations — never echoes local denylist entries,
sensitive filenames, or raw secret values.
"""

from __future__ import annotations

import argparse
import html
import json
import os
import re
import subprocess
import sys
import urllib.parse
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Iterable, Sequence

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DENYLIST_PATH = Path.home() / ".config" / "roughcut" / "privacy-denylist.txt"
ZERO_SHA = "0" * 40

# Third-party license catalogs & lockfiles whose contents come verbatim from upstream.
# Their filenames are still scanned.
EXCLUDED_CONTENT_EXACT = frozenset(
    {
        "LICENSE",
        "THIRD_PARTY_NOTICES",
        "review-ui/package-lock.json",
    }
)

# Explicit synthetic placeholder allowlists (case-insensitive for ASCII).
ALLOWED_USERNAMES = frozenset(
    {
        "alice",
        "bob",
        "demo",
        "dev",
        "example",
        "fixture",
        "name",
        "phase4",
        "private",
        "runner",
        "runneradmin",
        "sample",
        "secretuser",
        "test",
        "tester",
        "user",
        "username",
        "you",
        "yourname",
    }
)

ALLOWED_VOLUMES = frozenset(
    {
        "backup",
        "disk",
        "drive",
        "editssd",
        "externalssd",
        "media",
        "mediassd",
        "out",
        "output",
        "projectssd",
        "shoot",
        "ssd",
        "testssd",
        "volume",
        "拍摄",
    }
)

ALLOWED_MDNS_HOSTS = frozenset(
    {
        "device",
        "example",
        "h",
        "host",
        "localhost",
        "myhost",
        "sample",
        "studio",
        "test",
    }
)

ALLOWED_SHARE_HOSTS = frozenset(
    {
        "127.0.0.1",
        "device",
        "example",
        "example.com",
        "example.invalid",
        "fileserver",
        "h",
        "host",
        "localhost",
        "myhost",
        "nas",
        "sample",
        "server",
        "share",
        "studio",
        "test",
    }
)

ALLOWED_PRIVATE_IPS = frozenset(
    {
        "10.0.0.1",
        "10.0.0.2",
        "10.255.255.255",
        "100.64.0.0",
        "192.168.0.1",
        "192.168.1.1",
        "192.168.1.5",
        "192.168.1.50",
        "192.168.1.88",
    }
)

ALLOWED_SK_PREFIXES = (
    "sk-abc",
    "sk-configured",
    "sk-dashscope",
    "sk-dummy",
    "sk-env",
    "sk-example",
    "sk-fake",
    "sk-id-canary",
    "sk-key",
    "sk-live-secret",
    "sk-override",
    "sk-placeholder",
    "sk-secret",
    "sk-stored",
    "sk-test",
    "sk-token",
    "sk-valid",
)

SYNTHETIC_TOKEN_MARKERS = (
    "AUTH_",
    "CANARY",
    "CLI_LAN",
    "DEMO",
    "DROPME",
    "DUMMY",
    "EXAMPLE",
    "FAKE",
    "FIXTURE",
    "INVALID",
    "LEGACY",
    "MDNS_",
    "MOCK",
    "PLACEHOLDER",
    "REDACTED",
    "SAMPLE",
    "SECRET",
    "STUB",
    "TEST",
    "TOK",
    "TOKEN",
)

PERSONAL_EMAIL_DOMAINS = frozenset(
    {
        "126.com",
        "139.com",
        "163.com",
        "189.cn",
        "aliyun.com",
        "feishu.cn",
        "foxmail.com",
        "gmail.com",
        "hotmail.com",
        "icloud.com",
        "larksuite.com",
        "live.com",
        "me.com",
        "outlook.com",
        "proton.me",
        "protonmail.com",
        "qq.com",
        "sina.cn",
        "sina.com",
        "yahoo.com",
        "yeah.net",
    }
)

ALLOWED_COMMIT_EMAIL_DOMAINS = frozenset(
    {
        "example.com",
        "example.invalid",
        "example.org",
        "localhost",
        "users.noreply.github.com",
    }
)
ALLOWED_COMMIT_EXACT_EMAILS = frozenset({"noreply@github.com"})

POSIX_USER_PATH_RE = re.compile(r"(?<![A-Za-z0-9._-])/(Users|home)/([A-Za-z0-9._-]+)")
WINDOWS_USER_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9._-])[A-Za-z]:(?:\\+|/)Users(?:\\+|/)([A-Za-z0-9._-]+)"
)
MACOS_VOLUME_PATH_RE = re.compile(r"(?<![A-Za-z0-9._-])/Volumes/([^\s'\"`)\]<>/\\;,|]+)")
MDNS_URL_RE = re.compile(
    r"(?:https?|smb|afp)://(?:[^@\s/]+@)?([A-Za-z0-9-]+)\.local(?::\d+)?(?=[/?#\s'\"`)\]>]|$)",
    re.I,
)
SMB_AFP_URL_RE = re.compile(
    r"(?:smb|afp)://(?:[^@\s/]+@)?([A-Za-z0-9][A-Za-z0-9._-]*)(?::\d+)?(?=[/?#\s'\"`)\]>]|$)",
    re.I,
)
FILE_HOST_URL_RE = re.compile(r"file://([A-Za-z0-9][A-Za-z0-9._-]*)/", re.I)
UNC_SHARE_RE = re.compile(
    r"(?:^|[\s'\"`(])\\{2,4}([A-Za-z0-9][A-Za-z0-9._-]*)\\{1,2}([A-Za-z0-9._\u4e00-\u9fff-]+)"
)
EMAIL_RE = re.compile(r"(?<![A-Za-z0-9._%+-])([A-Za-z0-9._%+-]+)@([A-Za-z0-9.-]+\.[A-Za-z]{2,})")
PRIVATE_IP_RE = re.compile(
    r"(?<![0-9.])("
    r"192\.168\.\d{1,3}\.\d{1,3}"
    r"|10\.\d{1,3}\.\d{1,3}\.\d{1,3}"
    r"|172\.(?:1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3}"
    r"|100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.\d{1,3}\.\d{1,3}"
    r")(?![0-9.])(?!/\d)"
)
PRIVATE_KEY_RE = re.compile(
    r"-----BEGIN (?:RSA |EC |DSA |OPENSSH |PGP |ENCRYPTED )?PRIVATE KEY-----"
)
HIGH_CONFIDENCE_SECRET_RE = re.compile(
    r"(?:"
    r"(?<![A-Za-z0-9])(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}(?![A-Za-z0-9])"
    r"|(?<![A-Za-z0-9])github_pat_[A-Za-z0-9_]{20,}(?![A-Za-z0-9])"
    r"|(?<![A-Za-z0-9])AKIA[0-9A-Z]{16}(?![A-Za-z0-9])"
    r"|(?<![A-Za-z0-9])LTAI[A-Za-z0-9]{12,}(?![A-Za-z0-9])"
    r"|(?<![A-Za-z0-9])AIza[A-Za-z0-9_-]{35}(?![A-Za-z0-9_-])"
    r"|(?<![A-Za-z0-9])xox[baprs]-[A-Za-z0-9-]{10,}(?![A-Za-z0-9-])"
    r")"
)
SK_SECRET_RE = re.compile(r"(?<![A-Za-z0-9])(sk-[A-Za-z0-9_-]{16,})(?![A-Za-z0-9_-])")
URL_QUERY_TOKEN_RE = re.compile(r"[?&]token=([A-Za-z0-9._~-]{20,})(?=[&#\s'\"`)\]>]|$)", re.I)
REVIEW_TOKEN_FIELD_RE = re.compile(
    r"['\"]?(?:x-review-token|roughcut_review_session_[A-Za-z0-9_-]+|access_token)['\"]?"
    r"\s*[:=]\s*['\"]?([A-Za-z0-9_-]{24,})['\"]?",
    re.I,
)
JSON_UNICODE_ESCAPE_RE = re.compile(r"\\u([0-9a-fA-F]{4})")
SAFE_EXT_RE = re.compile(r"^\.[A-Za-z0-9]{1,10}$")


@dataclass(frozen=True)
class DenylistEntry:
    index: int
    needles: tuple[str, ...]


@dataclass(frozen=True)
class Finding:
    location: str
    line: int
    rule: str
    detail: str
    commit: str | None = None

    def format_line(self) -> str:
        prefix = f"{self.commit[:10]}:" if self.commit else ""
        loc = f"{self.location}:{self.line}" if self.line > 0 else self.location
        return f"{prefix}{loc} [{self.rule}] {self.detail}"


def is_excluded_content_path(rel_path: str) -> bool:
    norm = rel_path.replace("\\", "/")
    if norm in EXCLUDED_CONTENT_EXACT:
        return True
    if norm.startswith("core/src/roughcut/component_catalog/"):
        if norm.endswith(".lock") or norm.endswith("-artifacts.json") or "-licenses-" in norm:
            return True
    return False


def decode_text_bytes(raw: bytes) -> str | None:
    """Decode UTF-8 or UTF-16/UTF-32 text bytes; return None for true binary blobs."""
    if raw.startswith((b"\xff\xfe\x00\x00", b"\x00\x00\xfe\xff")):
        return raw.decode("utf-32", errors="replace")
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16", errors="replace")

    sample = raw[:8192]
    if b"\x00" not in sample:
        return raw.decode("utf-8", errors="replace")

    # BOM-less UTF-16 detection (common in Windows PowerShell/diagnostic exports)
    even_len = len(sample) - (len(sample) % 2)
    if even_len >= 8:
        even = sample[:even_len:2]
        odd = sample[1:even_len:2]
        even_nul = even.count(0) / len(even)
        odd_nul = odd.count(0) / len(odd)

        def _printable_ratio(buf: bytes) -> float:
            printable = sum(1 for b in buf if b in (9, 10, 13) or 32 <= b <= 126)
            return printable / len(buf)

        if odd_nul >= 0.40 and even_nul <= 0.05 and _printable_ratio(even) >= 0.70:
            return raw.decode("utf-16-le", errors="replace")
        if even_nul >= 0.40 and odd_nul <= 0.05 and _printable_ratio(odd) >= 0.70:
            return raw.decode("utf-16-be", errors="replace")

    return None


def _is_placeholder_segment(seg: str) -> bool:
    if not seg:
        return True
    if set(seg) <= {"."}:
        return True
    if seg[0] in {"<", "{", "$", "[", "("}:
        return True
    return False


def _looks_like_synthetic_token(val: str) -> bool:
    if _is_placeholder_segment(val):
        return True
    upper = val.upper()
    if any(marker in upper for marker in SYNTHETIC_TOKEN_MARKERS):
        return True
    # Pure repeated single char or pure lowercase/uppercase words without entropy
    if len(set(val)) < 6:
        return True
    classes = sum(
        (
            any(c.islower() for c in val),
            any(c.isupper() for c in val),
            any(c.isdigit() for c in val),
            any(c in "-_~" for c in val),
        )
    )
    return classes < 2


def _unescape_json_unicode(text: str) -> str:
    return JSON_UNICODE_ESCAPE_RE.sub(lambda m: chr(int(m.group(1), 16)), text)


def _decode_variants(text: str) -> tuple[str, ...]:
    variants: list[str] = [text]

    def add(v: str) -> None:
        if v not in variants:
            variants.append(v)

    if "\\/" in text:
        add(text.replace("\\/", "/"))
    if "\\u" in text or "\\U" in text:
        for base in list(variants):
            if "\\u" in base:
                add(_unescape_json_unicode(base))
    if "&" in text and ";" in text:
        for base in list(variants):
            if "&" in base and ";" in base:
                add(html.unescape(base))
    for base in list(variants):
        if "%" in base:
            unq1 = urllib.parse.unquote(base)
            add(unq1)
            if "%" in unq1:
                add(urllib.parse.unquote(unq1))
    return tuple(variants)


def load_denylist(path: Path) -> list[DenylistEntry]:
    entries: list[DenylistEntry] = []
    idx = 0
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        term = raw_line.strip()
        if not term or term.startswith("#"):
            continue
        idx += 1
        if len(term) < 2:
            continue
        needles: list[str] = [term.lower()]
        quoted = urllib.parse.quote(term, safe="").lower()
        if quoted and quoted not in needles:
            needles.append(quoted)
        json_escaped = json.dumps(term, ensure_ascii=True)[1:-1].lower()
        if json_escaped and json_escaped not in needles:
            needles.append(json_escaped)
        entries.append(DenylistEntry(index=idx, needles=tuple(needles)))
    return entries


def resolve_denylist(
    *,
    denylist_arg: str | None,
    no_denylist: bool,
) -> tuple[list[DenylistEntry], Path | None]:
    if no_denylist:
        return [], None
    explicit = denylist_arg or os.environ.get("ROUGHCUT_PRIVACY_DENYLIST", "").strip()
    if explicit:
        p = Path(explicit).expanduser()
        if not p.is_file():
            raise FileNotFoundError(f"Privacy denylist file not found: {p}")
        return load_denylist(p), p
    if DEFAULT_DENYLIST_PATH.is_file():
        return load_denylist(DEFAULT_DENYLIST_PATH), DEFAULT_DENYLIST_PATH
    return [], None


def _detect_raw_hits(
    text: str,
    denylist: Sequence[DenylistEntry],
) -> list[tuple[str, str]]:
    """Return deduplicated (rule, redacted_detail) hits for text."""
    hits: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()

    def record(rule: str, detail: str) -> None:
        key = (rule, detail)
        if key not in seen:
            seen.add(key)
            hits.append(key)

    variants = _decode_variants(text)
    variants_lower = tuple(v.lower() for v in variants)

    for variant in variants:
        for m in POSIX_USER_PATH_RE.finditer(variant):
            root_seg, user = m.group(1), m.group(2)
            if _is_placeholder_segment(user) or user.lower() in ALLOWED_USERNAMES:
                continue
            record("posix-user-path", f"/{root_seg}/<redacted>")

        for m in WINDOWS_USER_PATH_RE.finditer(variant):
            user = m.group(1)
            if _is_placeholder_segment(user) or user.lower() in ALLOWED_USERNAMES:
                continue
            record("windows-user-path", "<drive>:\\Users\\<redacted>")

        for m in MACOS_VOLUME_PATH_RE.finditer(variant):
            vol = m.group(1)
            if _is_placeholder_segment(vol) or vol.lower() in ALLOWED_VOLUMES:
                continue
            record("macos-volume-path", "/Volumes/<redacted>")

        for m in MDNS_URL_RE.finditer(variant):
            host = m.group(1)
            if host.lower() in ALLOWED_MDNS_HOSTS:
                continue
            record("mdns-hostname", "<redacted>.local")

        for m in SMB_AFP_URL_RE.finditer(variant):
            host = m.group(1)
            hl = host.lower()
            if hl.endswith(".local") or hl in ALLOWED_SHARE_HOSTS or PRIVATE_IP_RE.fullmatch(host):
                continue
            record("network-share-host", "<share-host-redacted>")

        for m in FILE_HOST_URL_RE.finditer(variant):
            host = m.group(1)
            hl = host.lower()
            if hl.endswith(".local") or hl in ALLOWED_SHARE_HOSTS or PRIVATE_IP_RE.fullmatch(host):
                continue
            record("network-share-host", "<share-host-redacted>")

        for m in UNC_SHARE_RE.finditer(variant):
            host = m.group(1)
            hl = host.lower()
            if hl in ALLOWED_SHARE_HOSTS or PRIVATE_IP_RE.fullmatch(host):
                continue
            # Avoid matching regex/escape tokens like \\s or \\d
            if len(host) <= 1:
                continue
            record("network-share-host", "<unc-host-redacted>")

        for m in EMAIL_RE.finditer(variant):
            domain = m.group(2).lower()
            if domain in PERSONAL_EMAIL_DOMAINS:
                record("personal-email", f"<redacted>@{domain}")

        for m in PRIVATE_IP_RE.finditer(variant):
            ip = m.group(1)
            if ip in ALLOWED_PRIVATE_IPS:
                continue
            if all(0 <= int(part) <= 255 for part in ip.split(".")):
                record("private-network-ip", "<private-ip-redacted>")

        if PRIVATE_KEY_RE.search(variant):
            record("secret-token", "private-key-block-redacted")

        if HIGH_CONFIDENCE_SECRET_RE.search(variant):
            record("secret-token", "provider-token-redacted")

        for m in SK_SECRET_RE.finditer(variant):
            tok = m.group(1).lower()
            if any(tok.startswith(prefix) for prefix in ALLOWED_SK_PREFIXES):
                continue
            record("secret-token", "sk-key-redacted")

        for m in URL_QUERY_TOKEN_RE.finditer(variant):
            tok = m.group(1)
            if _looks_like_synthetic_token(tok):
                continue
            record("review-access-token", "url-token-redacted")

        for m in REVIEW_TOKEN_FIELD_RE.finditer(variant):
            tok = m.group(1)
            if _looks_like_synthetic_token(tok):
                continue
            record("review-access-token", "review-token-redacted")

    if denylist:
        for entry in denylist:
            for needle in entry.needles:
                if any(needle in v for v in variants_lower):
                    record(
                        "local-denylist",
                        f"matched local denylist entry #{entry.index} (redacted)",
                    )
                    break

    return hits


INTERNAL_SENTINEL_LOCATIONS = frozenset(
    {
        "<commit-author>",
        "<commit-committer>",
        "<commit-message>",
    }
)


def _safe_suffix(name: str, denylist: Sequence[DenylistEntry]) -> str:
    ext = Path(name).suffix
    if not SAFE_EXT_RE.match(ext):
        return ""
    if _detect_raw_hits(ext, denylist) or _detect_raw_hits(ext.lstrip("."), denylist):
        return ""
    return ext


def _sanitize_location(location: str, denylist: Sequence[DenylistEntry]) -> str:
    """Guarantee that reported locations never echo secrets or denylist terms
    (including partially URL-encoded or JSON-escaped path segments)."""
    if location in INTERNAL_SENTINEL_LOCATIONS:
        return location

    norm = location.replace("\\", "/")
    parts = norm.split("/")
    sanitized_parts: list[str] = []
    for idx, seg in enumerate(parts):
        if not seg:
            sanitized_parts.append(seg)
            continue
        is_last = idx == len(parts) - 1
        if _detect_raw_hits(seg, denylist):
            suffix = _safe_suffix(seg, denylist) if is_last else ""
            sanitized_parts.append(f"<redacted-segment>{suffix}")
        else:
            sanitized_parts.append(seg)

    joined = "/".join(sanitized_parts)
    # Catch multi-segment path leaks (e.g. Users/<real>/... or Volumes/<real>/...)
    if _detect_raw_hits(joined, denylist) or _detect_raw_hits("/" + joined.lstrip("/"), denylist):
        suffix = _safe_suffix(parts[-1], denylist) if parts else ""
        return f"<redacted-path>{suffix}"
    return joined


def scan_text_line(
    text: str,
    *,
    location: str,
    line_no: int,
    denylist: Sequence[DenylistEntry],
    commit: str | None = None,
) -> list[Finding]:
    hits = _detect_raw_hits(text, denylist)
    if not hits:
        return []
    safe_location = _sanitize_location(location, denylist)
    return [
        Finding(
            location=safe_location,
            line=line_no,
            rule=rule,
            detail=detail,
            commit=commit,
        )
        for rule, detail in hits
    ]


def scan_path_and_bytes(
    rel_path: str,
    raw: bytes | None,
    *,
    denylist: Sequence[DenylistEntry],
    commit: str | None = None,
) -> list[Finding]:
    findings: list[Finding] = []
    # Always scan filename/path itself (both raw relative path and leading-slash form
    # so top-level Users/<name>/... or Volumes/<disk>/... paths are caught too).
    path_hits = _detect_raw_hits(rel_path, denylist)
    if not rel_path.startswith("/"):
        slash_hits = _detect_raw_hits("/" + rel_path, denylist)
        seen = set(path_hits)
        for h in slash_hits:
            if h not in seen:
                path_hits.append(h)
                seen.add(h)
    if path_hits:
        safe_loc = _sanitize_location(rel_path, denylist)
        findings.extend(
            Finding(location=safe_loc, line=0, rule=rule, detail=detail, commit=commit)
            for rule, detail in path_hits
        )

    if raw is None or is_excluded_content_path(rel_path):
        return findings

    text = decode_text_bytes(raw)
    if text is None:
        return findings

    for line_no, line in enumerate(text.splitlines(), 1):
        findings.extend(
            scan_text_line(
                line,
                location=rel_path,
                line_no=line_no,
                denylist=denylist,
                commit=commit,
            )
        )
    return findings


def _git(repo_root: Path, *args: str, input_bytes: bytes | None = None) -> bytes:
    proc = subprocess.run(
        ["git", "-C", str(repo_root), *args],
        input=input_bytes,
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"git {' '.join(args)} failed (rc={proc.returncode}): {err}")
    return proc.stdout


def scan_tracked(repo_root: Path, denylist: Sequence[DenylistEntry]) -> tuple[list[Finding], int]:
    out = _git(repo_root, "ls-files", "-z")
    paths = [p.decode("utf-8", errors="surrogateescape") for p in out.split(b"\x00") if p]
    findings: list[Finding] = []
    for rel in paths:
        full = repo_root / rel
        if not full.is_file() or full.is_symlink():
            findings.extend(scan_path_and_bytes(rel, None, denylist=denylist))
            continue
        findings.extend(scan_path_and_bytes(rel, full.read_bytes(), denylist=denylist))
    return findings, len(paths)


def scan_staged(repo_root: Path, denylist: Sequence[DenylistEntry]) -> tuple[list[Finding], int]:
    raw_diff = _git(repo_root, "diff", "--cached", "--raw", "--no-renames", "-z")
    tokens = [t for t in raw_diff.split(b"\x00") if t]
    findings: list[Finding] = []
    checked = 0
    i = 0
    while i + 1 < len(tokens):
        meta_tok = tokens[i].decode("utf-8", errors="replace")
        rel = tokens[i + 1].decode("utf-8", errors="surrogateescape")
        i += 2
        parts = meta_tok.lstrip(":").split()
        if len(parts) < 5:
            continue
        new_mode, new_sha, status = parts[1], parts[3], parts[4]
        if not status or status[0] not in {"A", "M", "C", "T"}:
            continue
        checked += 1
        if new_mode == "160000" or new_sha == ZERO_SHA:
            findings.extend(scan_path_and_bytes(rel, None, denylist=denylist))
            continue
        blob = _git(repo_root, "cat-file", "blob", new_sha)
        findings.extend(scan_path_and_bytes(rel, blob, denylist=denylist))
    return findings, checked


def _check_commit_email(
    email: str,
    *,
    role: str,
    sha: str,
    denylist: Sequence[DenylistEntry],
) -> list[Finding]:
    findings = scan_text_line(
        email,
        location=f"<{role}>",
        line_no=0,
        denylist=denylist,
        commit=sha,
    )
    cleaned = email.strip().lower()
    if cleaned and cleaned not in ALLOWED_COMMIT_EXACT_EMAILS:
        m = EMAIL_RE.fullmatch(cleaned)
        if m:
            domain = m.group(2).lower()
            if domain not in ALLOWED_COMMIT_EMAIL_DOMAINS:
                # Avoid duplicate with personal-email; still catch custom/corporate domains
                if not any(f.rule == "personal-email" for f in findings):
                    findings.append(
                        Finding(
                            location=f"<{role}>",
                            line=0,
                            rule="commit-author-email",
                            detail="<redacted>@<domain-redacted>",
                            commit=sha,
                        )
                    )
    return findings


def _scan_commit_list(
    repo_root: Path,
    commits: Sequence[str],
    denylist: Sequence[DenylistEntry],
) -> tuple[list[Finding], int]:
    findings: list[Finding] = []
    scanned_blobs: set[tuple[str, str]] = set()
    files_checked = 0

    for sha in commits:
        meta = _git(repo_root, "show", "-s", "--format=%ae%n%ce%n%B", sha).decode(
            "utf-8", errors="replace"
        )
        meta_lines = meta.splitlines()
        if len(meta_lines) >= 2:
            findings.extend(
                _check_commit_email(meta_lines[0], role="commit-author", sha=sha, denylist=denylist)
            )
            findings.extend(
                _check_commit_email(
                    meta_lines[1], role="commit-committer", sha=sha, denylist=denylist
                )
            )
            for idx, msg_line in enumerate(meta_lines[2:], 1):
                findings.extend(
                    scan_text_line(
                        msg_line,
                        location="<commit-message>",
                        line_no=idx,
                        denylist=denylist,
                        commit=sha,
                    )
                )

        # Check every added/modified file & blob in this commit (including merge commits
        # via -m, and even if deleted in later commits)
        raw_tree = _git(
            repo_root,
            "diff-tree",
            "--no-commit-id",
            "--raw",
            "-m",
            "-r",
            "--root",
            "--no-renames",
            "-z",
            sha,
        )
        tokens = [t for t in raw_tree.split(b"\x00") if t]
        i = 0
        while i + 1 < len(tokens):
            meta_tok = tokens[i].decode("utf-8", errors="replace")
            path_tok = tokens[i + 1].decode("utf-8", errors="surrogateescape")
            i += 2
            parts = meta_tok.lstrip(":").split()
            if len(parts) < 5:
                continue
            new_mode, new_sha, status = parts[1], parts[3], parts[4]
            if not status or status[0] not in {"A", "M", "C", "T"}:
                continue
            if new_sha == ZERO_SHA:
                continue
            key = (new_sha, path_tok)
            if key in scanned_blobs:
                continue
            scanned_blobs.add(key)
            files_checked += 1
            if new_mode == "160000":
                findings.extend(
                    scan_path_and_bytes(path_tok, None, denylist=denylist, commit=sha)
                )
                continue
            blob = _git(repo_root, "cat-file", "blob", new_sha)
            findings.extend(
                scan_path_and_bytes(path_tok, blob, denylist=denylist, commit=sha)
            )

    return findings, files_checked


def scan_commit_range(
    repo_root: Path,
    rev_range: str,
    denylist: Sequence[DenylistEntry],
) -> tuple[list[Finding], int]:
    out = _git(repo_root, "rev-list", rev_range).decode("utf-8", errors="replace")
    commits = [c.strip() for c in out.splitlines() if c.strip()]
    return _scan_commit_list(repo_root, commits, denylist)


def _live_remote_commit_shas(repo_root: Path, remote_target: str) -> list[str] | None:
    """Query the live destination remote for commit SHAs that exist locally.

    Returns None on query error (caller must fail closed and scan full history).
    """
    proc = subprocess.run(
        ["git", "-C", str(repo_root), "ls-remote", "--heads", "--tags", remote_target],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if proc.returncode != 0:
        return None
    local_commits: list[str] = []
    seen: set[str] = set()
    for line in proc.stdout.splitlines():
        parts = line.strip().split()
        if not parts:
            continue
        sha = parts[0]
        if sha in seen or len(sha) != 40:
            continue
        chk = subprocess.run(
            ["git", "-C", str(repo_root), "cat-file", "-e", f"{sha}^{{commit}}"],
            capture_output=True,
            check=False,
        )
        if chk.returncode == 0:
            seen.add(sha)
            local_commits.append(sha)
    return local_commits


def scan_pre_push(
    repo_root: Path,
    remote: str,
    stdin_lines: Iterable[str],
    denylist: Sequence[DenylistEntry],
    *,
    remote_url: str | None = None,
) -> tuple[list[Finding], int]:
    commits: list[str] = []
    seen_commits: set[str] = set()
    live_remote_shas: list[str] | None = None
    queried_remote = False
    remote_target = remote_url.strip() if remote_url and remote_url.strip() else remote

    for raw_line in stdin_lines:
        parts = raw_line.strip().split()
        if len(parts) < 4:
            continue
        _local_ref, local_sha, _remote_ref, remote_sha = parts[:4]
        if local_sha == ZERO_SHA:
            continue

        if remote_sha == ZERO_SHA:
            # Query actual destination remote refs instead of trusting stale local
            # refs/remotes/<remote>/* (critical when origin was retargeted to an empty repo).
            if not queried_remote:
                live_remote_shas = _live_remote_commit_shas(repo_root, remote_target)
                queried_remote = True
            if live_remote_shas:
                rev_args = ["rev-list", local_sha, "--not", *live_remote_shas]
            else:
                # Destination remote is empty (or query failed -> fail closed): scan full history
                rev_args = ["rev-list", local_sha]
        else:
            has_remote = subprocess.run(
                ["git", "-C", str(repo_root), "cat-file", "-e", f"{remote_sha}^{{commit}}"],
                capture_output=True,
                check=False,
            )
            if has_remote.returncode == 0:
                rev_args = ["rev-list", f"{remote_sha}..{local_sha}"]
            else:
                rev_args = ["rev-list", local_sha]

        out = _git(repo_root, *rev_args).decode("utf-8", errors="replace")
        for c in out.splitlines():
            c = c.strip()
            if c and c not in seen_commits:
                seen_commits.add(c)
                commits.append(c)
    return _scan_commit_list(repo_root, commits, denylist)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Repository-wide privacy & secret hygiene scanner."
    )
    parser.add_argument(
        "--repo",
        type=Path,
        default=ROOT,
        help="Git repository root (defaults to this repository).",
    )
    parser.add_argument(
        "--mode",
        choices=("tracked", "staged", "commits", "pre-push"),
        default="tracked",
        help="Scan scope: tracked files, staged changes, commit range, or pre-push stdin.",
    )
    parser.add_argument(
        "--range",
        dest="rev_range",
        default=None,
        help="Git revision range for --mode commits (e.g. origin/main..HEAD).",
    )
    parser.add_argument(
        "--remote",
        default="origin",
        help="Remote name for --mode pre-push (default: origin).",
    )
    parser.add_argument(
        "--remote-url",
        default=None,
        help="Optional live remote URL passed by git pre-push ($2).",
    )
    parser.add_argument(
        "--denylist",
        default=None,
        help="Optional local-only denylist file (overrides ROUGHCUT_PRIVACY_DENYLIST and default).",
    )
    parser.add_argument(
        "--no-denylist",
        action="store_true",
        help="Disable local denylist loading (recommended for CI runners).",
    )
    parser.add_argument(
        "--json",
        dest="json_output",
        action="store_true",
        help="Emit structured JSON summary to stdout.",
    )
    args = parser.parse_args(argv)

    repo_root = args.repo.resolve()
    try:
        denylist, denylist_path = resolve_denylist(
            denylist_arg=args.denylist,
            no_denylist=args.no_denylist,
        )
    except Exception as exc:
        print(f"privacy guard error: {exc}", file=sys.stderr)
        return 2

    try:
        if args.mode == "tracked":
            findings, checked = scan_tracked(repo_root, denylist)
        elif args.mode == "staged":
            findings, checked = scan_staged(repo_root, denylist)
        elif args.mode == "commits":
            if not args.rev_range:
                print(
                    "privacy guard error: --range is required for --mode commits",
                    file=sys.stderr,
                )
                return 2
            findings, checked = scan_commit_range(repo_root, args.rev_range, denylist)
        else:
            findings, checked = scan_pre_push(
                repo_root,
                args.remote,
                sys.stdin,
                denylist,
                remote_url=args.remote_url,
            )
    except Exception as exc:
        print(f"privacy guard error: {exc}", file=sys.stderr)
        return 2

    payload = {
        "ok": len(findings) == 0,
        "mode": args.mode,
        "checked_items": checked,
        "denylist_loaded": denylist_path is not None,
        "denylist_entries": len(denylist),
        "finding_count": len(findings),
        "findings": [asdict(f) for f in findings],
    }

    if args.json_output:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    elif findings:
        print(
            f"privacy guard FAILED ({len(findings)} finding(s) across {checked} checked item(s)):",
            file=sys.stderr,
        )
        for item in findings:
            print(f"  - {item.format_line()}", file=sys.stderr)
    else:
        dl_note = f", local denylist={len(denylist)} entries" if denylist_path else ""
        print(f"privacy guard passed ({args.mode}: {checked} items checked{dl_note})")

    return 0 if not findings else 1


if __name__ == "__main__":
    raise SystemExit(main())
