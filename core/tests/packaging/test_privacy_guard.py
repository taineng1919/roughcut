"""Unit and repository-hygiene tests for scripts/check_privacy.py and hooks."""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
SCANNER_SCRIPT = ROOT / "scripts" / "check_privacy.py"
HOOKS_SCRIPT = ROOT / "scripts" / "install_privacy_hooks.py"
PRIVACY_WORKFLOW = ROOT / ".github" / "workflows" / "privacy-guard.yml"


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def _git(repo: Path, *args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    merged_env = dict(os.environ)
    if env:
        merged_env.update(env)
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=merged_env,
        check=True,
    )


def _init_temp_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Fixture Author")
    _git(repo, "config", "user.email", "fixture@users.noreply.github.com")


class PrivacyGuardTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.scanner = _load_module("roughcut_check_privacy", SCANNER_SCRIPT)

    def test_current_repository_tracked_tree_is_clean(self) -> None:
        proc = subprocess.run(
            [
                sys.executable,
                str(SCANNER_SCRIPT),
                "--repo",
                str(ROOT),
                "--mode",
                "tracked",
                "--no-denylist",
                "--json",
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        data = json.loads(proc.stdout)
        self.assertTrue(data["ok"])
        self.assertGreater(data["checked_items"], 100)
        self.assertEqual(data["finding_count"], 0)

    def test_privacy_ci_workflow_has_no_paths_filter_and_never_cancels_push_scans(self) -> None:
        text = PRIVACY_WORKFLOW.read_text(encoding="utf-8")
        self.assertIn("scripts/check_privacy.py", text)
        self.assertIn("--mode tracked", text)
        self.assertIn("--mode commits", text)
        self.assertNotIn("paths:", text)
        self.assertNotIn("paths-ignore:", text)
        self.assertNotIn("cancel-in-progress: true", text)
        self.assertIn("cancel-in-progress: ${{ github.event_name == 'pull_request' }}", text)
        self.assertIn("github.run_id", text)

    def test_detects_plaintext_and_url_encoded_personal_paths_and_redacts_output(self) -> None:
        real_user = "workstation_" + "alpha9"
        real_vol = "PersonalDisk_" + "4TB"
        plain_posix = f"/Users/{real_user}/Projects/clip.mp4"
        encoded_posix = f"file:///%55sers/{real_user}/clip.mp4"
        plain_vol = f"/Volumes/{real_vol}/clip.mp4"
        encoded_vol = f"file:///Volumes/{real_vol}/%E6%B5%8B%E8%AF%95.mp4"
        win_path = f"C:\\\\Users\\\\{real_user}\\\\Videos\\\\clip.mp4"

        for sample, expected_rule in (
            (plain_posix, "posix-user-path"),
            (encoded_posix, "posix-user-path"),
            (plain_vol, "macos-volume-path"),
            (encoded_vol, "macos-volume-path"),
            (win_path, "windows-user-path"),
        ):
            findings = self.scanner.scan_text_line(
                sample, location="sample.py", line_no=1, denylist=[]
            )
            rules = {f.rule for f in findings}
            self.assertIn(expected_rule, rules, f"failed to catch {sample}")
            for f in findings:
                self.assertNotIn(real_user, f.detail)
                self.assertNotIn(real_vol, f.detail)

    def test_allows_documented_synthetic_placeholders(self) -> None:
        safe_lines = [
            'locator = "/Users/alice/Movies/A机/C0011.MP4"',
            'assert "/Users/secretuser" not in raw_html',
            'rewrite = NlePathRewrite("/mnt/media", "/Volumes/EditSSD")',
            'install_root = Path("C:\\\\Users\\\\tester\\\\.roughcut\\\\install")',
            'email = "test@example.com"',
            'lan = "http://192.168.1.50:8765/?keep=1"',
            'cidr = ipaddress.IPv4Network("100.64.0.0/10")',
            'tok = "sk-id-canary-0001"',
        ]
        for line in safe_lines:
            findings = self.scanner.scan_text_line(
                line, location="test_fixture.py", line_no=1, denylist=[]
            )
            self.assertEqual(findings, [], f"unexpected false positive on: {line}")

    def test_detects_personal_emails_private_ips_and_secrets(self) -> None:
        personal_mail = "author.real" + "@" + "gmail.com"
        real_ip = "192.168." + "88.42"
        tailscale_ip = "100.92." + "14.7"
        fake_gh = "ghp_" + ("A" * 24)
        fake_sk = "sk-" + ("9" * 20)
        fake_pem = "-----BEGIN " + "RSA PRIVATE KEY-----"

        cases = [
            (personal_mail, "personal-email", "author.real"),
            (real_ip, "private-network-ip", real_ip),
            (tailscale_ip, "private-network-ip", tailscale_ip),
            (fake_gh, "secret-token", fake_gh),
            (fake_sk, "secret-token", fake_sk),
            (fake_pem, "secret-token", fake_pem),
        ]
        for line, expected_rule, secret_substr in cases:
            findings = self.scanner.scan_text_line(
                line, location="cfg.txt", line_no=1, denylist=[]
            )
            self.assertTrue(
                any(f.rule == expected_rule for f in findings),
                f"expected {expected_rule} for sample",
            )
            for f in findings:
                self.assertNotIn(secret_substr, f.detail)

    def test_local_denylist_catches_plain_percent_encoded_and_json_escaped_without_echo(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            denylist_file = Path(tmp) / "denylist.txt"
            secret_cjk = "测试机密人物"
            secret_host = "StudioBox-X9"
            denylist_file.write_text(
                f"# comment line\n\n{secret_cjk}\n{secret_host}\n",
                encoding="utf-8",
            )
            entries = self.scanner.load_denylist(denylist_file)
            self.assertEqual(len(entries), 2)

            percent_encoded = "%E6%B5%8B%E8%AF%95%E6%9C%BA%E5%AF%86%E4%BA%BA%E7%89%A9"
            json_escaped = json.dumps(secret_cjk, ensure_ascii=True)[1:-1]

            for sample in (
                f"folder/{secret_cjk}/a.mp4",
                f"file:///Volumes/EditSSD/{percent_encoded}/a.mp4",
                f'{{"name": "{json_escaped}"}}',
                f"machine: {secret_host.lower()}",
            ):
                findings = self.scanner.scan_text_line(
                    sample, location="doc.md", line_no=3, denylist=entries
                )
                self.assertTrue(
                    any(f.rule == "local-denylist" for f in findings),
                    f"denylist failed to match variant",
                )
                for f in findings:
                    rendered = f.format_line()
                    self.assertNotIn(secret_cjk, rendered)
                    self.assertNotIn(secret_host, rendered)
                    self.assertNotIn(percent_encoded, rendered)

    def test_staged_and_commit_range_catch_add_then_delete_and_filenames(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            _init_temp_repo(repo)
            (repo / "README.md").write_text("clean start\n", encoding="utf-8")
            _git(repo, "add", "README.md")
            _git(repo, "commit", "-m", "init")
            base_sha = _git(repo, "rev-parse", "HEAD").stdout.strip()

            # Stage a leaked file and verify --mode staged blocks it
            leaked_line = "/Users/" + "realowner99/secret.mp4\n"
            (repo / "notes.txt").write_text(leaked_line, encoding="utf-8")
            _git(repo, "add", "notes.txt")

            staged_proc = subprocess.run(
                [
                    sys.executable,
                    str(SCANNER_SCRIPT),
                    "--repo",
                    str(repo),
                    "--mode",
                    "staged",
                    "--no-denylist",
                    "--json",
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertEqual(staged_proc.returncode, 1)
            staged_data = json.loads(staged_proc.stdout)
            self.assertEqual(staged_data["findings"][0]["rule"], "posix-user-path")

            # Commit the leak, then delete it in a second commit; --mode commits must STILL catch it!
            _git(repo, "commit", "-m", "add temporary note")
            (repo / "notes.txt").unlink()
            _git(repo, "add", "-A")
            _git(repo, "commit", "-m", "remove temporary note")
            head_sha = _git(repo, "rev-parse", "HEAD").stdout.strip()

            # Current tracked tree is clean, but commit range catches intermediate leak
            tracked_proc = subprocess.run(
                [
                    sys.executable,
                    str(SCANNER_SCRIPT),
                    "--repo",
                    str(repo),
                    "--mode",
                    "tracked",
                    "--no-denylist",
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertEqual(tracked_proc.returncode, 0, tracked_proc.stdout + tracked_proc.stderr)

            range_proc = subprocess.run(
                [
                    sys.executable,
                    str(SCANNER_SCRIPT),
                    "--repo",
                    str(repo),
                    "--mode",
                    "commits",
                    "--range",
                    f"{base_sha}..{head_sha}",
                    "--no-denylist",
                    "--json",
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertEqual(range_proc.returncode, 1)
            range_data = json.loads(range_proc.stdout)
            self.assertTrue(any(f["rule"] == "posix-user-path" for f in range_data["findings"]))

            # Also verify --mode pre-push catches the same range via stdin ref protocol
            pre_push_proc = subprocess.run(
                [
                    sys.executable,
                    str(SCANNER_SCRIPT),
                    "--repo",
                    str(repo),
                    "--mode",
                    "pre-push",
                    "--remote",
                    "origin",
                    "--no-denylist",
                    "--json",
                ],
                input=f"refs/heads/main {head_sha} refs/heads/main {base_sha}\n",
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertEqual(pre_push_proc.returncode, 1)

    def test_hook_installer_install_check_refuse_custom_and_uninstall(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            _init_temp_repo(repo)

            # Install succeeds cleanly
            ins = subprocess.run(
                [sys.executable, str(HOOKS_SCRIPT), "--repo", str(repo)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(ins.returncode, 0, ins.stdout + ins.stderr)

            chk = subprocess.run(
                [sys.executable, str(HOOKS_SCRIPT), "--repo", str(repo), "--check"],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(chk.returncode, 0, chk.stdout + chk.stderr)

            # Uninstall removes managed hooks
            unins = subprocess.run(
                [sys.executable, str(HOOKS_SCRIPT), "--repo", str(repo), "--uninstall"],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(unins.returncode, 0, unins.stdout + unins.stderr)
            self.assertFalse((repo / ".git" / "hooks" / "pre-commit").exists())

            # Refuses to overwrite non-managed custom hook without --force
            custom_hook = repo / ".git" / "hooks" / "pre-commit"
            custom_hook.write_text("#!/bin/sh\necho custom\n", encoding="utf-8")
            refused = subprocess.run(
                [sys.executable, str(HOOKS_SCRIPT), "--repo", str(repo)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(refused.returncode, 1)
            self.assertIn("echo custom", custom_hook.read_text(encoding="utf-8"))

    def test_detects_mdns_hostname_filename_denylist_commit_meta_and_merge_commit(self) -> None:
        # 1. mDNS URL hostname check (catches real host, allows documented synthetic hosts)
        mdns_sample = "http://" + "realbox99" + ".local:8765/"
        mdns_hit = self.scanner.scan_text_line(
            mdns_sample, location="notes.md", line_no=1, denylist=[]
        )
        self.assertTrue(any(f.rule == "mdns-hostname" for f in mdns_hit))
        self.assertEqual(
            self.scanner.scan_text_line(
                "http://studio.local:8765/ and threading.local()",
                location="code.py",
                line_no=1,
                denylist=[],
            ),
            [],
        )

        # 2. Missing explicit --denylist fails closed with rc=2
        missing_dl = subprocess.run(
            [
                sys.executable,
                str(SCANNER_SCRIPT),
                "--repo",
                str(ROOT),
                "--mode",
                "tracked",
                "--denylist",
                "/nonexistent/path/to/denylist.txt",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(missing_dl.returncode, 2)

        # 3. Filename leak, commit message leak, personal author email, and merge-commit leak
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            _init_temp_repo(repo)
            (repo / "base.txt").write_text("ok\n", encoding="utf-8")
            _git(repo, "add", "base.txt")
            _git(repo, "commit", "-m", "base")
            base_sha = _git(repo, "rev-parse", "HEAD").stdout.strip()

            # Filename matched by local denylist (even on binary blob)
            secret_tag = "PrivateClientX7"
            dl = Path(tmp) / "local_dl.txt"
            dl.write_text(f"{secret_tag}\n", encoding="utf-8")
            (repo / f"clip_{secret_tag}.bin").write_bytes(b"\x00\x01\x02binary")
            _git(repo, "add", f"clip_{secret_tag}.bin")
            # Commit with personal email + leaked message
            _git(
                repo,
                "-c",
                "user.email=" + "owner.private" + "@gmail.com",
                "commit",
                "-m",
                "fix path /Volumes/" + "RealDisk99",
            )
            c1 = _git(repo, "rev-parse", "HEAD").stdout.strip()

            res = subprocess.run(
                [
                    sys.executable,
                    str(SCANNER_SCRIPT),
                    "--repo",
                    str(repo),
                    "--mode",
                    "commits",
                    "--range",
                    f"{base_sha}..{c1}",
                    "--denylist",
                    str(dl),
                    "--json",
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res.returncode, 1)
            rules = {f["rule"] for f in json.loads(res.stdout)["findings"]}
            self.assertIn("local-denylist", rules)
            self.assertIn("personal-email", rules)
            self.assertIn("macos-volume-path", rules)
            self.assertNotIn(secret_tag, res.stdout)

            # Brand-new unborn-HEAD staged scan works cleanly
            fresh = Path(tmp) / "fresh"
            _init_temp_repo(fresh)
            (fresh / "init.txt").write_text("clean\n", encoding="utf-8")
            _git(fresh, "add", "init.txt")
            unborn = subprocess.run(
                [
                    sys.executable,
                    str(SCANNER_SCRIPT),
                    "--repo",
                    str(fresh),
                    "--mode",
                    "staged",
                    "--no-denylist",
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(unborn.returncode, 0, unborn.stdout + unborn.stderr)

            # Merge commit that introduces a leak in conflict resolution is caught
            _git(fresh, "commit", "-m", "initial")
            _git(fresh, "checkout", "-b", "side")
            (fresh / "init.txt").write_text("side\n", encoding="utf-8")
            _git(fresh, "commit", "-am", "side change")
            _git(fresh, "checkout", "main")
            (fresh / "init.txt").write_text("main\n", encoding="utf-8")
            _git(fresh, "commit", "-am", "main change")
            pre_merge = _git(fresh, "rev-parse", "HEAD").stdout.strip()
            merge_proc = subprocess.run(
                ["git", "-C", str(fresh), "merge", "side"],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertNotEqual(merge_proc.returncode, 0)
            (fresh / "init.txt").write_text("/Users/" + "mergedleak77/x.mp4\n", encoding="utf-8")
            _git(fresh, "add", "init.txt")
            _git(fresh, "commit", "--no-edit")
            merge_sha = _git(fresh, "rev-parse", "HEAD").stdout.strip()

            mres = subprocess.run(
                [
                    sys.executable,
                    str(SCANNER_SCRIPT),
                    "--repo",
                    str(fresh),
                    "--mode",
                    "commits",
                    "--range",
                    f"{pre_merge}..{merge_sha}",
                    "--no-denylist",
                    "--json",
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(mres.returncode, 1)
            self.assertTrue(
                any(f["rule"] == "posix-user-path" for f in json.loads(mres.stdout)["findings"])
            )

    def test_redacts_credential_and_partially_encoded_denylist_filenames(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            _init_temp_repo(repo)
            secret_tok = "ghp_" + ("Z" * 24)
            partial_cjk_term = "测试机密"
            partial_encoded = "%E6%B5%8B%E8%AF%95机密"
            dl = Path(tmp) / "dl.txt"
            dl.write_text(f"{partial_cjk_term}\n", encoding="utf-8")

            cred_file = repo / f"diag_{secret_tok}.log"
            cred_file.write_text("benign content\n", encoding="utf-8")
            partial_file = repo / f"export_{partial_encoded}.txt"
            partial_file.write_text("benign content\n", encoding="utf-8")
            ext_term = "privext"
            dl.write_text(f"{partial_cjk_term}\n{ext_term}\n", encoding="utf-8")
            ext_file = repo / f"report.{ext_term}"
            ext_file.write_text("benign content\n", encoding="utf-8")
            _git(repo, "add", cred_file.name, partial_file.name, ext_file.name)

            # Angle-bracket filename tested in-memory for Windows NTFS portability
            angle_findings = self.scanner.scan_path_and_bytes(
                f"<{secret_tok}>", b"benign\n", denylist=self.scanner.load_denylist(dl)
            )
            self.assertTrue(any(f.rule == "secret-token" for f in angle_findings))
            for f in angle_findings:
                self.assertNotIn(secret_tok, f.format_line())

            for mode in ("staged", "tracked"):
                proc = subprocess.run(
                    [
                        sys.executable,
                        str(SCANNER_SCRIPT),
                        "--repo",
                        str(repo),
                        "--mode",
                        mode,
                        "--denylist",
                        str(dl),
                        "--json",
                    ],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    check=False,
                )
                self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
                self.assertNotIn(secret_tok, proc.stdout)
                self.assertNotIn(partial_encoded, proc.stdout)
                self.assertNotIn(partial_cjk_term, proc.stdout)
                self.assertNotIn(ext_term, proc.stdout)
                data = json.loads(proc.stdout)
                rules = {f["rule"] for f in data["findings"]}
                self.assertIn("secret-token", rules)
                self.assertIn("local-denylist", rules)

    def test_detects_roughcut_lan_tokens_utf16_json_slashes_smb_hosts_and_custom_commit_emails(
        self,
    ) -> None:
        # 1. Roughcut secrets.token_urlsafe(32)-style LAN review tokens (plain + JSON-quoted fields)
        live_tok = "Ab3Cd9Ef2Gh8Ij4Kl0Mn6Op1Qr7St5Uv3Wx9Yz2aB4c"
        lan_url = f"http://192.168.1.50:8765/?token={live_tok}"
        header_line = f"X-Review-Token: {live_tok}"
        cookie_line = f"roughcut_review_session_default={live_tok}"
        json_header_line = f'{{"X-Review-Token": "{live_tok}"}}'
        json_cookie_line = f'{{"roughcut_review_session_main": "{live_tok}"}}'
        for sample in (lan_url, header_line, cookie_line, json_header_line, json_cookie_line):
            hits = self.scanner.scan_text_line(sample, location="repro.md", line_no=1, denylist=[])
            self.assertTrue(
                any(f.rule == "review-access-token" for f in hits),
                f"failed to catch review token in {sample}",
            )
            for h in hits:
                self.assertNotIn(live_tok, h.detail)

        # Synthetic test tokens in existing tests remain allowed
        self.assertEqual(
            self.scanner.scan_text_line(
                "http://192.168.1.50:8765/?token=SECRET_INTRO_TOK&keep=1",
                location="test.py",
                line_no=1,
                denylist=[],
            ),
            [],
        )

        # 2. JSON escaped slashes and non-.local SMB/UNC hostnames (including quoted share-less SMB root URL)
        bs = chr(92)
        escaped_json = '{"path": "' + bs + '/Users' + bs + '/realdev88' + bs + '/clip.mp4"}'
        smb_url = "smb://" + "home-synology" + "/Media/clip.mp4"
        smb_root_json = '{"server": "smb://' + 'home-synology' + '"}'
        unc_line = f'root = r"{bs}{bs}OfficeNasBox{bs}Projects{bs}clip.mp4"'
        for sample, expected in (
            (escaped_json, "posix-user-path"),
            (smb_url, "network-share-host"),
            (smb_root_json, "network-share-host"),
            (unc_line, "network-share-host"),
        ):
            hits = self.scanner.scan_text_line(sample, location="cfg.json", line_no=1, denylist=[])
            self.assertTrue(
                any(f.rule == expected for f in hits),
                f"expected {expected} for {sample}",
            )

        # 3. UTF-16 LE with BOM and BOM-less UTF-16 LE Windows diagnostic text + custom domain commit email
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            _init_temp_repo(repo)
            win_diag = "Path=C:\\Users\\" + "winrealuser7\\Desktop\\diag.log\r\n"
            (repo / "diag_bom.txt").write_bytes(win_diag.encode("utf-16"))
            (repo / "diag_nobom.txt").write_bytes(win_diag.encode("utf-16-le"))
            _git(repo, "add", "diag_bom.txt", "diag_nobom.txt")

            staged = subprocess.run(
                [
                    sys.executable,
                    str(SCANNER_SCRIPT),
                    "--repo",
                    str(repo),
                    "--mode",
                    "staged",
                    "--no-denylist",
                    "--json",
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertEqual(staged.returncode, 1)
            staged_locs = {f["location"] for f in json.loads(staged.stdout)["findings"]}
            self.assertEqual(staged_locs, {"diag_bom.txt", "diag_nobom.txt"})

            # Custom-domain commit author email (not in PERSONAL_EMAIL_DOMAINS) caught in commits mode
            (repo / "diag_bom.txt").unlink()
            (repo / "diag_nobom.txt").unlink()
            (repo / "clean.txt").write_text("ok\n", encoding="utf-8")
            _git(repo, "add", "-A")
            _git(
                repo,
                "-c",
                "user.email=owner@" + "myprivatestudio.io",
                "commit",
                "-m",
                "clean commit",
            )
            sha = _git(repo, "rev-parse", "HEAD").stdout.strip()
            cproc = subprocess.run(
                [
                    sys.executable,
                    str(SCANNER_SCRIPT),
                    "--repo",
                    str(repo),
                    "--mode",
                    "commits",
                    "--range",
                    sha,
                    "--no-denylist",
                    "--json",
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertEqual(cproc.returncode, 1)
            cfindings = json.loads(cproc.stdout)["findings"]
            self.assertTrue(any(f["rule"] == "commit-author-email" for f in cfindings))
            self.assertNotIn("myprivatestudio.io", cproc.stdout)

    def test_pre_push_catches_history_leak_when_origin_retargeted_to_empty_repo(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            old_remote = Path(tmp) / "old.git"
            new_remote = Path(tmp) / "new.git"
            work = Path(tmp) / "work"
            subprocess.run(["git", "init", "--bare", str(old_remote)], check=True, capture_output=True)
            subprocess.run(["git", "init", "--bare", str(new_remote)], check=True, capture_output=True)
            _init_temp_repo(work)
            _git(work, "remote", "add", "origin", str(old_remote))

            # Commit 1 adds a leak, Commit 2 deletes it, pushed to old_remote (creating stale refs/remotes/origin/main)
            (work / "leak.txt").write_text("/Users/" + "retargetleak88/a.mp4\n", encoding="utf-8")
            _git(work, "add", "leak.txt")
            _git(work, "commit", "-m", "add leak")
            (work / "leak.txt").unlink()
            (work / "clean.txt").write_text("clean\n", encoding="utf-8")
            _git(work, "add", "-A")
            _git(work, "commit", "-m", "remove leak")
            _git(work, "push", "-u", "origin", "main")
            head_sha = _git(work, "rev-parse", "HEAD").stdout.strip()

            # Retarget origin to the brand-new EMPTY repo (stale refs/remotes/origin/main still exists locally!)
            _git(work, "remote", "set-url", "origin", str(new_remote))
            zero_sha = "0" * 40
            proc = subprocess.run(
                [
                    sys.executable,
                    str(SCANNER_SCRIPT),
                    "--repo",
                    str(work),
                    "--mode",
                    "pre-push",
                    "--remote",
                    "origin",
                    "--remote-url",
                    str(new_remote),
                    "--no-denylist",
                    "--json",
                ],
                input=f"refs/heads/main {head_sha} refs/heads/main {zero_sha}\n",
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
            rules = {f["rule"] for f in json.loads(proc.stdout)["findings"]}
            self.assertIn("posix-user-path", rules)


if __name__ == "__main__":
    unittest.main()
