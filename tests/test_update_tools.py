import contextlib
import io
import json
import os
import pathlib
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import update_tools
import vid2photos


def _make_fake_env(root, name, ytdlp_ver="2026.12.03", gdl_ver="1.32.16"):
    env = pathlib.Path(root, "envs", name)
    bin_dir = env / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    for tool, ver in (("yt-dlp", ytdlp_ver), ("gallery-dl", gdl_ver)):
        p = bin_dir / tool
        p.write_text(f"#!/bin/sh\necho '{ver}'\n")
        p.chmod(0o755)
    (pathlib.Path(root) / "envs" / name / "pyvenv.cfg").write_text("")
    return env, bin_dir


class UpdateToolsTests(unittest.TestCase):
    def test_canaries_json_has_all_required_sources(self):
        canaries = update_tools.load_canaries()
        expected = {
            "youtube": ["https://www.youtube.com/watch?v=jNQXAC9IVRw"],
            "tiktok": ["https://www.tiktok.com/@tiktok/video/7106594312292453675"],
            "tiktok-photo": ["https://www.tiktok.com/@chillezy/photo/7240568259186019630"],
            "instagram": [
                "https://www.instagram.com/reel/CDUMkliABpa/",
                "https://www.instagram.com/p/aye83DjauH/",
            ],
            "instagram-carousel": ["https://www.instagram.com/p/BoHk1haB5tM/"],
            "instagram-photo": ["https://www.instagram.com/p/BqvsDleB3lV/"],
            "x-photo": ["https://twitter.com/perrypumas/status/894001459754180609"],
            "x-video": ["https://twitter.com/UltimaShadowX/status/1577719286659006464"],
            "facebook": ["https://www.facebook.com/reel/1195289147628387"],
            "pinterest": [
                "https://www.pinterest.com/pin/858146903966145189/",
                "https://www.pinterest.com/pin/664281013778109217/",
            ],
            "threads": ["https://www.threads.com/share/_ybrT67bD"],
        }
        self.assertEqual(canaries, expected)

    def test_version_normalization(self):
        self.assertEqual(update_tools.normalize_version("2026.12.03"), update_tools.normalize_version("2026.12.3"))
        self.assertGreater(update_tools.normalize_version("2026.12.10"), update_tools.normalize_version("2026.12.3"))
        self.assertGreater(update_tools.normalize_version("1.33.0"), update_tools.normalize_version("1.32.16"))

    def test_dry_run_does_not_build_or_switch(self):
        with tempfile.TemporaryDirectory() as d:
            _, bin1 = _make_fake_env(d, "20260101T000000Z", "2026.12.03", "1.32.16")
            os.symlink(str(bin1), os.path.join(d, "current"))
            buf = io.StringIO()
            with patch.dict(os.environ, {"VID2PHOTOS_TOOLS_ROOT": d}, clear=False), \
                    patch.object(update_tools, "fetch_pypi_version", side_effect=lambda n: "2026.12.3" if n == "yt-dlp" else "1.32.17"), \
                    patch.object(update_tools, "build_env") as build_mock, \
                    contextlib.redirect_stdout(buf):
                rc = update_tools.main(["--dry-run"])
            self.assertEqual(rc, 0)
            build_mock.assert_not_called()
            self.assertIn("would update", buf.getvalue())

    def test_up_to_date_normalizes_zero_padding_and_runs_canaries(self):
        with tempfile.TemporaryDirectory() as d:
            _, bin1 = _make_fake_env(d, "20260101T000000Z", "2026.12.03", "1.32.16")
            os.symlink(str(bin1), os.path.join(d, "current"))
            canaries = {"s1": ["https://a.example/1", "https://a.example/2"]}
            seen_attempts = []

            def fake_probe(url, timeout=60):
                seen_attempts.append((os.environ.get("VID2PHOTOS_TOOLS"), url))
                if url.endswith("/1"):
                    raise RuntimeError("broken")
                return 1

            buf = io.StringIO()
            with patch.dict(os.environ, {"VID2PHOTOS_TOOLS_ROOT": d}, clear=False), \
                    patch.object(update_tools, "load_canaries", return_value=canaries), \
                    patch.object(update_tools, "fetch_pypi_version", side_effect=lambda n: "2026.12.3" if n == "yt-dlp" else "1.32.16"), \
                    patch.object(update_tools, "build_env") as build_mock, \
                    patch.object(vid2photos, "probe", side_effect=fake_probe), \
                    contextlib.redirect_stdout(buf):
                rc = update_tools.main([])
            self.assertEqual(rc, 0)
            build_mock.assert_not_called()
            self.assertIn("canary s1: PASS", buf.getvalue())
            self.assertNotIn("a.example", buf.getvalue())

    def test_update_switch_prune_and_replay_failures(self):
        with tempfile.TemporaryDirectory() as d:
            _make_fake_env(d, "20260101T000000Z", "2026.01.01", "1.30.0")
            _, bin2 = _make_fake_env(d, "20260201T000000Z", "2026.02.01", "1.31.0")
            os.symlink(str(bin2), os.path.join(d, "current"))
            # Unrelated directory outside envs/ and symlink inside envs/ must never be deleted.
            outside = pathlib.Path(d, "keepme")
            outside.mkdir()
            (pathlib.Path(d, "envs") / "symlink-escape").symlink_to(outside)

            ffile = os.path.join(d, "failures.jsonl")
            vid2photos.write_failures(ffile, [
                {"time": "2026-12-24T00:00:00Z", "url": "https://x.com/fixed-secret", "error": "extractor broken"},
                {"time": "2026-12-24T00:00:00Z", "url": "https://x.com/still-broken-secret", "error": "http 500"},
                {"time": "2026-12-24T00:00:00Z", "url": "https://reddit.com/private-secret", "error": "login required for private post"},
            ])

            def fake_build(uv_bin, envs_dir):
                env3, _ = _make_fake_env(d, "20260301T000000Z", "2026.12.03", "1.32.16")
                return str(env3)

            replayed = []

            def fake_probe(url, timeout=60):
                replayed.append(url)
                if "still-broken" in url:
                    raise RuntimeError("still failing")
                return 2

            canaries = {"youtube": ["https://www.youtube.com/watch?v=jNQXAC9IVRw"]}
            buf = io.StringIO()
            with patch.dict(os.environ, {"VID2PHOTOS_TOOLS_ROOT": d, "VID2PHOTOS_FAILURES_FILE": ffile}, clear=False), \
                    patch.object(update_tools, "load_canaries", return_value=canaries), \
                    patch.object(update_tools, "fetch_pypi_version", side_effect=lambda n: "2026.12.3" if n == "yt-dlp" else "1.32.16"), \
                    patch.object(update_tools, "build_env", side_effect=fake_build), \
                    patch.object(vid2photos, "probe", side_effect=fake_probe), \
                    contextlib.redirect_stdout(buf):
                rc = update_tools.main([])

            self.assertEqual(rc, 0)
            self.assertEqual(os.path.realpath(os.path.join(d, "current")),
                             os.path.realpath(os.path.join(d, "envs", "20260301T000000Z", "bin")))
            # Kept newest 2 envs only; deleted oldest; left outside & symlink intact.
            self.assertFalse(os.path.exists(os.path.join(d, "envs", "20260101T000000Z")))
            self.assertTrue(os.path.exists(os.path.join(d, "envs", "20260201T000000Z")))
            self.assertTrue(os.path.exists(os.path.join(d, "envs", "20260301T000000Z")))
            self.assertTrue(outside.exists())
            # Login/private entry was skipped, fixed entry dropped, still-broken kept.
            self.assertNotIn("https://reddit.com/private-secret", replayed)
            remaining = [e["url"] for e in vid2photos.read_failures(ffile)]
            self.assertEqual(remaining, [
                "https://x.com/still-broken-secret",
                "https://reddit.com/private-secret",
            ])
            out = buf.getvalue()
            self.assertIn("replay host=x.com: fixed=1 remaining=1", out)
            self.assertNotIn("fixed-secret", out)
            self.assertNotIn("still-broken-secret", out)
            self.assertNotIn("private-secret", out)

    def test_rollback_when_candidate_regresses(self):
        with tempfile.TemporaryDirectory() as d:
            _, old_bin = _make_fake_env(d, "20260101T000000Z", "2026.01.01", "1.30.0")
            os.symlink(str(old_bin), os.path.join(d, "current"))
            cand_env_holder = {}

            def fake_build(uv_bin, envs_dir):
                env_new, _ = _make_fake_env(d, "20260301T000000Z", "2026.12.03", "1.32.16")
                cand_env_holder["path"] = str(env_new)
                return str(env_new)

            def fake_probe(url, timeout=60):
                tools = os.environ.get("VID2PHOTOS_TOOLS", "")
                if "tiktok" in url and "20260301T000000Z" in tools:
                    raise RuntimeError("regression on " + url)
                return 1

            canaries = {
                "youtube": ["https://www.youtube.com/watch?v=1"],
                "tiktok": ["https://www.tiktok.com/@u/video/secret-id"],
            }
            buf = io.StringIO()
            with patch.dict(os.environ, {"VID2PHOTOS_TOOLS_ROOT": d}, clear=False), \
                    patch.object(update_tools, "load_canaries", return_value=canaries), \
                    patch.object(update_tools, "fetch_pypi_version", side_effect=lambda n: "2026.12.3" if n == "yt-dlp" else "1.32.16"), \
                    patch.object(update_tools, "build_env", side_effect=fake_build), \
                    patch.object(vid2photos, "probe", side_effect=fake_probe), \
                    contextlib.redirect_stdout(buf):
                rc = update_tools.main([])

            self.assertEqual(rc, 1)
            self.assertEqual(os.path.realpath(os.path.join(d, "current")), os.path.realpath(old_bin))
            self.assertFalse(os.path.exists(cand_env_holder["path"]))
            self.assertIn("rolled back", buf.getvalue())
            self.assertNotIn("secret-id", buf.getvalue())

    def test_switches_when_failure_already_failed_on_old_env_and_exits_1(self):
        with tempfile.TemporaryDirectory() as d:
            _, old_bin = _make_fake_env(d, "20260101T000000Z", "2026.01.01", "1.30.0")
            os.symlink(str(old_bin), os.path.join(d, "current"))

            def fake_build(uv_bin, envs_dir):
                env_new, _ = _make_fake_env(d, "20260301T000000Z", "2026.12.03", "1.32.16")
                return str(env_new)

            def fake_probe(url, timeout=60):
                if "tiktok" in url:
                    raise RuntimeError("down upstream")
                return 1

            canaries = {
                "youtube": ["https://www.youtube.com/watch?v=1"],
                "tiktok": ["https://www.tiktok.com/@u/video/2"],
            }
            buf = io.StringIO()
            with patch.dict(os.environ, {"VID2PHOTOS_TOOLS_ROOT": d}, clear=False), \
                    patch.object(update_tools, "load_canaries", return_value=canaries), \
                    patch.object(update_tools, "fetch_pypi_version", side_effect=lambda n: "2026.12.3" if n == "yt-dlp" else "1.32.16"), \
                    patch.object(update_tools, "build_env", side_effect=fake_build), \
                    patch.object(vid2photos, "probe", side_effect=fake_probe), \
                    contextlib.redirect_stdout(buf):
                rc = update_tools.main([])

            self.assertEqual(rc, 1)
            self.assertEqual(os.path.realpath(os.path.join(d, "current")),
                             os.path.realpath(os.path.join(d, "envs", "20260301T000000Z", "bin")))
            self.assertIn("updated (1/2 sources passed)", buf.getvalue())

    def test_canary_retries_failing_source_once(self):
        calls = {"n": 0}

        def fake_probe(url, timeout=60):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("transient")
            return 1

        with patch.object(vid2photos, "probe", side_effect=fake_probe):
            res = update_tools.run_canaries("/tmp", {"s1": ["https://example.com/1"]})
        self.assertEqual(res["s1"], (True, 1))
        self.assertEqual(calls["n"], 2)

    def test_force_and_initial_install_and_failed_build_preserves_old(self):
        with tempfile.TemporaryDirectory() as d:
            # Initial install with no current env yet
            def fake_build_initial(uv_bin, envs_dir):
                env1, _ = _make_fake_env(d, "20260101T000000Z", "2026.12.03", "1.32.16")
                return str(env1)

            canaries = {"youtube": ["https://www.youtube.com/watch?v=1"]}
            with patch.dict(os.environ, {"VID2PHOTOS_TOOLS_ROOT": d}, clear=False), \
                    patch.object(update_tools, "load_canaries", return_value=canaries), \
                    patch.object(update_tools, "fetch_pypi_version", side_effect=lambda n: "2026.12.3" if n == "yt-dlp" else "1.32.16"), \
                    patch.object(update_tools, "build_env", side_effect=fake_build_initial), \
                    patch.object(vid2photos, "probe", return_value=1), \
                    contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(update_tools.main([]), 0)
            old_target = os.path.realpath(os.path.join(d, "current"))

            # --force with failing build leaves old current intact and exits 1
            with patch.dict(os.environ, {"VID2PHOTOS_TOOLS_ROOT": d}, clear=False), \
                    patch.object(update_tools, "load_canaries", return_value=canaries), \
                    patch.object(update_tools, "fetch_pypi_version", side_effect=lambda n: "2026.12.3" if n == "yt-dlp" else "1.32.16"), \
                    patch.object(update_tools, "build_env", side_effect=RuntimeError("uv failed")), \
                    contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(update_tools.main(["--force"]), 1)
            self.assertEqual(os.path.realpath(os.path.join(d, "current")), old_target)

    def test_build_env_invokes_exact_uv_commands_and_cleans_up_on_failure(self):
        cmds = []

        def fake_run(cmd, timeout=600):
            cmds.append(cmd)
            if cmd[1] == "venv":
                os.makedirs(os.path.join(cmd[-1], "bin"), exist_ok=True)
                return SimpleNamespace(returncode=0, stdout="", stderr="")
            return SimpleNamespace(returncode=1, stdout="", stderr="pip fail")

        with tempfile.TemporaryDirectory() as d:
            envs_dir = os.path.join(d, "envs")
            with patch.object(update_tools, "run_cmd", side_effect=fake_run):
                with self.assertRaises(RuntimeError):
                    update_tools.build_env("/opt/homebrew/bin/uv", envs_dir)
            self.assertEqual(cmds[0][:5], ["/opt/homebrew/bin/uv", "venv", "--python", "3.13", "--python-preference"])
            self.assertEqual(cmds[0][5], "only-managed")
            self.assertEqual(cmds[1][:3], ["/opt/homebrew/bin/uv", "pip", "install"])
            self.assertIn("yt-dlp[default,curl-cffi]", cmds[1])
            self.assertIn("gallery-dl", cmds[1])
            self.assertEqual(os.listdir(envs_dir), [])


if __name__ == "__main__":
    unittest.main()
