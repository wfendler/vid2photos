import datetime
import io
import json
import os
import pathlib
import stat
import subprocess
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch
import zipfile

import vid2photos as app

JPEG_BYTES = b"\xff\xd8\xff\xe0" + b"\x00" * 32
PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
GIF_BYTES = b"GIF89a" + b"\x00" * 32
WEBP_BYTES = b"RIFF\x20\x00\x00\x00WEBP" + b"\x00" * 32
HEIC_BYTES = b"\x00\x00\x00\x18ftypheic\x00\x00\x00\x00mif1heic"
AVIF_BYTES = b"\x00\x00\x00\x18ftypmif1\x00\x00\x00\x00mif1avif"
MP4_BYTES = b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isomiso2"
M4A_BYTES = b"\x00\x00\x00\x18ftypM4A \x00\x00\x00\x00M4A isom"
MP3_BYTES = b"ID3\x03\x00\x00\x00\x00\x00\x00" + b"\x00" * 20
MKV_BYTES = b"\x1a\x45\xdf\xa3" + b"\x00" * 32


def _make_exec(path):
    p = pathlib.Path(path)
    p.write_text("#!/bin/sh\nexit 0\n")
    p.chmod(0o755)
    return str(p)


def _ffprobe_json(format_name="mov,mp4,m4a,3gp,3g2,mj2", major_brand="isom",
                  vcodec="h264", vtag="avc1", pix_fmt="yuv420p", acodec="aac"):
    streams = []
    if vcodec is not None:
        streams.append({
            "codec_type": "video",
            "codec_name": vcodec,
            "codec_tag_string": vtag,
            "pix_fmt": pix_fmt,
        })
    if acodec is not None:
        streams.append({
            "codec_type": "audio",
            "codec_name": acodec,
        })
    return json.dumps({
        "format": {"format_name": format_name, "tags": {"major_brand": major_brand}},
        "streams": streams,
    })


class FakeResp:
    headers = {}

    def __init__(self, body, url):
        self._buf = io.BytesIO(body if isinstance(body, bytes) else body.encode("utf-8"))
        self._url = url

    def geturl(self):
        return self._url

    def read(self, n=-1):
        return self._buf.read(n)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class ToolPathTests(unittest.TestCase):
    def test_ytdlp_and_gallery_dl_resolution_and_symlink_swap(self):
        with tempfile.TemporaryDirectory() as d:
            env1 = pathlib.Path(d, "env1")
            env2 = pathlib.Path(d, "env2")
            brew = pathlib.Path(d, "brew")
            env1.mkdir()
            env2.mkdir()
            brew.mkdir()
            _make_exec(env1 / "yt-dlp")
            _make_exec(env1 / "gallery-dl")
            _make_exec(env2 / "yt-dlp")
            _make_exec(brew / "gallery-dl")

            link = pathlib.Path(d, "current")
            link.symlink_to(env1)

            with patch.dict(os.environ, {"VID2PHOTOS_TOOLS": str(link)}, clear=False), \
                    patch.object(app, "BREW", str(brew)):
                self.assertEqual(app.ytdlp_bin(), str(link / "yt-dlp"))
                self.assertEqual(app.gallery_dl_bin(), str(link / "gallery-dl"))

                # Swap symlink while running: env2 has yt-dlp, no gallery-dl -> falls back to BREW.
                tmp = pathlib.Path(d, "current.tmp")
                tmp.symlink_to(env2)
                os.replace(tmp, link)
                self.assertEqual(os.path.realpath(app.ytdlp_bin()), os.path.realpath(env2 / "yt-dlp"))
                self.assertEqual(app.gallery_dl_bin(), str(brew / "gallery-dl"))

            # Missing everywhere -> yt-dlp falls back to YTDLP, gallery-dl is None.
            empty = pathlib.Path(d, "empty")
            empty.mkdir()
            with patch.dict(os.environ, {"VID2PHOTOS_TOOLS": str(empty)}, clear=False), \
                    patch.object(app, "BREW", str(empty)):
                self.assertEqual(app.ytdlp_bin(), app.YTDLP)
                self.assertIsNone(app.gallery_dl_bin())


class CleanUrlTests(unittest.TestCase):
    def test_strips_whitespace_and_prose_punctuation(self):
        self.assertEqual(app.clean_url("  https://example.com/post.,;:!?'\">}]  "), "https://example.com/post")
        self.assertEqual(app.clean_url("https://example.com/post)."), "https://example.com/post")
        self.assertEqual(app.clean_url("https://en.wikipedia.org/wiki/Foo_(bar)."),
                         "https://en.wikipedia.org/wiki/Foo_(bar)")
        self.assertEqual(app.clean_url("https://en.wikipedia.org/wiki/Foo_(bar))."),
                         "https://en.wikipedia.org/wiki/Foo_(bar)")


class ThreadsItemsTests(unittest.TestCase):
    def page(self, posts):
        return '<script type="application/json">' + json.dumps(posts) + "</script>"

    def test_single_photo_picks_largest_candidate(self):
        post = {
            "code": "abc",
            "media_type": 1,
            "image_versions2": {
                "candidates": [
                    {"url": "https://scontent.cdninstagram.com/small.jpg", "width": 320, "height": 320},
                    {"url": "https://scontent.cdninstagram.com/big.jpg", "width": 1080, "height": 1350},
                    {"url": "https://evil.example/huge.jpg", "width": 9999, "height": 9999},
                ]
            },
        }
        items = app.threads_items(self.page([post]), "abc")
        self.assertEqual(items, [("image", "https://scontent.cdninstagram.com/big.jpg")])

    def test_carousel_uses_only_children_in_order(self):
        post = {
            "code": "car1",
            "media_type": 8,
            "image_versions2": {
                "candidates": [{"url": "https://scontent.cdninstagram.com/cover.jpg", "width": 1080, "height": 1080}]
            },
            "carousel_media": [
                {
                    "image_versions2": {
                        "candidates": [{"url": "https://scontent.cdninstagram.com/p1.jpg", "width": 1080, "height": 1080}]
                    }
                },
                {
                    "video_versions": [
                        {"url": "https://video.fbcdn.net/low.mp4", "width": 480, "height": 480},
                        {"url": "https://video.fbcdn.net/hd.mp4", "width": 1080, "height": 1080},
                    ],
                    "image_versions2": {
                        "candidates": [{"url": "https://scontent.cdninstagram.com/thumb.jpg", "width": 1080, "height": 1080}]
                    },
                },
            ],
        }
        other = {
            "code": "other",
            "media_type": 1,
            "image_versions2": {"candidates": [{"url": "https://scontent.cdninstagram.com/other.jpg", "width": 500, "height": 500}]},
        }
        self.assertEqual(
            app.threads_items(self.page([other, post]), "car1"),
            [
                ("image", "https://scontent.cdninstagram.com/p1.jpg"),
                ("video", "https://video.fbcdn.net/hd.mp4"),
            ],
        )

    def test_text_only_post_raises(self):
        post = {"code": "txt1", "media_type": 19}
        with self.assertRaisesRegex(RuntimeError, "no photo or video"):
            app.threads_items(self.page([post]), "txt1")


class InstagramResolverTests(unittest.TestCase):
    def test_instagram_code_variants(self):
        for url, expected in [
            ("https://www.instagram.com/p/BoHk1haB5tM/", "BoHk1haB5tM"),
            ("https://instagram.com/reel/CDUMkliABpa/", "CDUMkliABpa"),
            ("https://www.instagram.com/reels/CDUMkliABpa/", "CDUMkliABpa"),
            ("https://www.instagram.com/tv/TvCode_1/", "TvCode_1"),
            ("https://www.instagram.com/some.user/p/BoHk1haB5tM/", "BoHk1haB5tM"),
            ("https://www.instagram.com/share/reel/BA123/", None),
            ("https://example.com/p/BoHk1haB5tM/", None),
        ]:
            self.assertEqual(app.instagram_code(url), expected)

    def test_graph_sidecar_double_decoded_and_ordered(self):
        ctx = {
            "gql_data": {
                "other": {"shortcode": "WRONG", "edge_sidecar_to_children": {"edges": [
                    {"node": {"display_url": "https://scontent.cdninstagram.com/wrong.jpg"}}
                ]}},
                "shortcode_media": {
                    "shortcode": "CAR123",
                    "edge_sidecar_to_children": {
                        "edges": [
                            {"node": {"display_url": "https://scontent.cdninstagram.com/1.jpg"}},
                            {"node": {"video_url": "https://video.fbcdn.net/2.mp4",
                                      "display_url": "https://scontent.cdninstagram.com/2thumb.jpg"}},
                            {"node": {"display_url": "https://evil.example/bad.jpg"}},
                        ]
                    },
                },
            }
        }
        encoded = json.dumps(json.dumps(ctx))
        page = f'<div data-media-type="GraphSidecar"></div><script>x={{"contextJSON":{encoded}}}</script>'
        self.assertEqual(
            app.instagram_items(page, "CAR123"),
            [
                ("image", "https://scontent.cdninstagram.com/1.jpg"),
                ("video", "https://video.fbcdn.net/2.mp4"),
                ("image", None),  # refused host: still counted, so the zip name says "2 of 3"
            ],
        )

    def test_graph_image_prefers_widest_srcset_and_unescapes(self):
        page = (
            '<div data-media-type="GraphImage">'
            '<img class="x EmbeddedMediaImage y" '
            'src="https://scontent.cdninstagram.com/fallback.jpg?a=1&amp;b=2" '
            'srcset="https://scontent.cdninstagram.com/640.jpg?a=1&amp;b=2 640w, '
            'https://scontent.cdninstagram.com/1080.jpg?a=1&amp;b=2 1080w, '
            'https://evil.example/4000.jpg 4000w">'
            '</div>'
        )
        self.assertEqual(
            app.instagram_items(page, "IMG1"),
            [("image", "https://scontent.cdninstagram.com/1080.jpg?a=1&b=2")],
        )

    def test_graph_image_falls_back_to_src_without_srcset(self):
        page = (
            '<div data-media-type="GraphImage">'
            '<img class="EmbeddedMediaImage" src="https://scontent.cdninstagram.com/pic.jpg?x=1&amp;y=2">'
            '</div>'
        )
        self.assertEqual(
            app.instagram_items(page, "IMG1"),
            [("image", "https://scontent.cdninstagram.com/pic.jpg?x=1&y=2")],
        )

    def test_graph_video_and_parse_failure_return_none(self):
        self.assertIsNone(app.instagram_items('<div data-media-type="GraphVideo"></div>', "V1"))
        self.assertIsNone(app.instagram_items("<html>no data</html>", "V1"))

    def test_share_redirect_and_exact_user_agent(self):
        seen_requests = []
        embed_html = (
            '<div data-media-type="GraphImage">'
            '<img class="EmbeddedMediaImage" src="https://scontent.cdninstagram.com/ok.jpg">'
            '</div>'
        )

        def fake_urlopen(req, timeout=30):
            seen_requests.append((req.full_url, req.get_header("User-agent")))
            if "/share/" in req.full_url:
                return FakeResp(b"", "https://www.instagram.com/p/SHARECODE/")
            return FakeResp(embed_html, req.full_url)

        with patch.object(app.urllib.request, "urlopen", side_effect=fake_urlopen):
            items = app._resolve_instagram("https://www.instagram.com/share/BA123/")
        self.assertEqual(items, [("image", "https://scontent.cdninstagram.com/ok.jpg")])
        self.assertEqual(seen_requests[-1], (
            "https://www.instagram.com/p/SHARECODE/embed/captioned/",
            "Mozilla/5.0",
        ))


class NormaliseAndToMp4Tests(unittest.TestCase):
    def test_magic_byte_detection_ignores_extension(self):
        with tempfile.TemporaryDirectory() as d:
            cases = [
                ("a.bin", JPEG_BYTES, ("image", ".jpg")),
                ("b.jpg", PNG_BYTES, ("image", ".png")),
                ("c.dat", GIF_BYTES, ("image", ".gif")),
                ("d.raw", HEIC_BYTES, ("image", ".heic")),
                ("e.jpg", WEBP_BYTES, ("convert_image", ".webp")),
                ("f.jpg", AVIF_BYTES, ("convert_image", ".avif")),
                ("g.bin", MP4_BYTES, ("video", ".mp4")),
                ("h.bin", MKV_BYTES, ("video", ".mkv")),
                ("i.mp3", MP3_BYTES, None),
                ("j.m4a", M4A_BYTES, None),
                ("k.txt", b"hello world", None),
            ]
            for name, data, expected in cases:
                p = pathlib.Path(d, name)
                p.write_bytes(data)
                self.assertEqual(app.detect_media(str(p)), expected, name)

    def test_webp_conversion_opaque_and_alpha(self):
        for pix_fmt, expected_ext in [("yuv420p", ".jpg"), ("yuva420p", ".png"), ("rgba", ".png")]:
            with self.subTest(pix_fmt=pix_fmt), tempfile.TemporaryDirectory() as d:
                src = pathlib.Path(d, "pic.bin")
                src.write_bytes(WEBP_BYTES)
                cmds = []

                def fake_run(cmd, timeout=app.DL_TIMEOUT):
                    cmds.append(cmd)
                    if cmd[0] == app.FFPROBE:
                        return SimpleNamespace(returncode=0, stdout=pix_fmt + "\n", stderr="")
                    pathlib.Path(cmd[-1]).write_bytes(b"converted")
                    return SimpleNamespace(returncode=0, stdout="", stderr="")

                with patch.object(app, "run", side_effect=fake_run):
                    out = app.normalise_media(str(src), d)
                self.assertTrue(out.endswith(expected_ext))
                self.assertEqual(cmds[1][0], app.FFMPEG)
                if expected_ext == ".jpg":
                    self.assertIn("-q:v", cmds[1])
                else:
                    self.assertNotIn("-q:v", cmds[1])

    def test_to_mp4_single_probe_and_codec_rules(self):
        cases = [
            # Already safe -> 1 ffprobe, 0 ffmpeg
            ("h264_ok", _ffprobe_json(vcodec="h264", pix_fmt="yuv420p", acodec="aac"), 1, None),
            ("h264_yuvj_mp3", _ffprobe_json(vcodec="h264", pix_fmt="yuvj420p", acodec="mp3"), 1, None),
            ("hevc_hvc1", _ffprobe_json(vcodec="hevc", vtag="hvc1", acodec="alac"), 1, None),
            # HEVC non-hvc1 -> -c copy -tag:v hvc1
            ("hevc_hev1", _ffprobe_json(vcodec="hevc", vtag="hev1", acodec="aac"), 3, ["-c", "copy", "-tag:v", "hvc1"]),
            # Non-Photos audio (opus) -> -c:v copy -c:a aac
            ("opus_audio", _ffprobe_json(vcodec="h264", pix_fmt="yuv420p", acodec="opus"), 3, ["-c:v", "copy", "-c:a", "aac"]),
            # H.264 10-bit pix_fmt -> re-encode libx264 yuv420p
            ("h264_10bit", _ffprobe_json(vcodec="h264", pix_fmt="yuv420p10le", acodec="aac"), 3, ["-c:v", "libx264", "-pix_fmt", "yuv420p"]),
        ]
        for label, probe_out, expected_calls, expected_tokens in cases:
            with self.subTest(label=label), tempfile.TemporaryDirectory() as d:
                src = pathlib.Path(d, "in.mp4")
                src.write_bytes(MP4_BYTES)
                cmds = []

                def fake_run(cmd, timeout=app.DL_TIMEOUT):
                    cmds.append(cmd)
                    if cmd[0] == app.FFPROBE:
                        return SimpleNamespace(returncode=0, stdout=probe_out, stderr="")
                    pathlib.Path(cmd[-1]).write_bytes(MP4_BYTES)
                    return SimpleNamespace(returncode=0, stdout="", stderr="")

                with patch.object(app, "run", side_effect=fake_run):
                    out = app.to_mp4(str(src), d)
                self.assertEqual(len(cmds), expected_calls)
                if expected_tokens is None:
                    self.assertEqual(out, str(src))
                else:
                    ff_cmd = cmds[1]
                    for tok in expected_tokens:
                        self.assertIn(tok, ff_cmd)


class RoutingAndFetchTests(unittest.TestCase):
    def test_gallery_dl_first_host_list_and_missing_gallery_dl_skip(self):
        for url in [
            "https://x.com/u/status/1",
            "https://www.x.com/u/status/1",
            "https://mobile.x.com/u/status/1",
            "https://m.x.com/u/status/1",
            "https://twitter.com/u/status/1",
            "https://www.twitter.com/u/status/1",
            "https://mobile.twitter.com/u/status/1",
            "https://m.twitter.com/u/status/1",
            "https://www.pinterest.com/pin/1/",
            "https://pinterest.co.uk/pin/1/",
            "https://pin.it/abc",
            "https://bsky.app/profile/u/post/1",
            "https://www.tiktok.com/@u/photo/1",
            "https://example.com/a.JPG",
            "https://example.com/a.avif",
        ]:
            self.assertTrue(app._gallery_dl_first(url), url)
        self.assertFalse(app._gallery_dl_first("https://www.youtube.com/watch?v=1"))
        self.assertFalse(app._gallery_dl_first("https://www.tiktok.com/@u/video/1"))

        with tempfile.TemporaryDirectory() as d:
            def fake_run(cmd, timeout=app.DL_TIMEOUT):
                if cmd[0] == app.ytdlp_bin():
                    sub = os.path.dirname(cmd[cmd.index("-o") + 1])
                    pathlib.Path(sub, "out-001.mp4").write_bytes(MP4_BYTES)
                    pathlib.Path(sub, "title.txt").write_text("X clip")
                    return SimpleNamespace(returncode=0, stdout="", stderr="")
                if cmd[0] == app.FFPROBE:
                    return SimpleNamespace(returncode=0, stdout=_ffprobe_json(), stderr="")
                return SimpleNamespace(returncode=0, stdout="", stderr="")

            with patch.object(app, "gallery_dl_bin", return_value=None), \
                    patch.object(app, "run", side_effect=fake_run):
                paths, title, expected = app.fetch("https://x.com/u/status/1", None, None, d)
            self.assertEqual(len(paths), 1)
            self.assertEqual(title, "X clip")
            self.assertEqual(expected, 1)

    def test_threads_single_video_clip_allowed(self):
        page = '<script type="application/json">' + json.dumps([{
            "code": "V1", "media_type": 2,
            "video_versions": [{"url": "https://video.fbcdn.net/clip.mp4", "width": 720, "height": 1280}],
        }]) + "</script>"
        cmds = []
        with tempfile.TemporaryDirectory() as d:
            def fake_run(cmd, timeout=app.DL_TIMEOUT):
                cmds.append(cmd)
                if cmd[0] == app.ytdlp_bin():
                    sub = os.path.dirname(cmd[cmd.index("-o") + 1])
                    pathlib.Path(sub, "out-001.mp4").write_bytes(MP4_BYTES)
                    return SimpleNamespace(returncode=0, stdout="", stderr="")
                if cmd[0] == app.FFPROBE:
                    return SimpleNamespace(returncode=0, stdout=_ffprobe_json(), stderr="")
                return SimpleNamespace(returncode=0, stdout="", stderr="")

            with patch.object(app, "_fetch_threads_page", return_value=(page, "V1")), \
                    patch.object(app, "run", side_effect=fake_run):
                paths, _, expected = app.fetch("https://www.threads.com/@u/post/V1", 1, 4, d)
            self.assertEqual(len(paths), 1)
            self.assertEqual(expected, 1)
            self.assertIn("--download-sections", cmds[0])
            self.assertIn("*1-4", cmds[0])
            self.assertEqual(cmds[0][-1], "https://video.fbcdn.net/clip.mp4")

    def test_gallery_dl_first_and_fallback_error_priority(self):
        with tempfile.TemporaryDirectory() as d:
            cmds = []

            def fake_run(cmd, timeout=app.DL_TIMEOUT):
                cmds.append(cmd)
                if "gallery-dl" in cmd[0]:
                    return SimpleNamespace(returncode=1, stdout="", stderr="gdl primary error")
                return SimpleNamespace(returncode=1, stdout="", stderr="ytdlp secondary error")

            with patch.object(app, "gallery_dl_bin", return_value="/fake/gallery-dl"), \
                    patch.object(app, "run", side_effect=fake_run):
                with self.assertRaisesRegex(RuntimeError, "gdl primary error"):
                    app.fetch("https://x.com/user/status/123", None, None, d)
            self.assertEqual(cmds[0][0], "/fake/gallery-dl")
            self.assertEqual(cmds[1][0], app.ytdlp_bin())
            self.assertIn("--ffmpeg-location", cmds[1])
            self.assertIn("--concurrent-fragments", cmds[1])

    def test_gallery_dl_partial_result_and_drop_mp3(self):
        with tempfile.TemporaryDirectory() as d:
            def fake_run(cmd, timeout=app.DL_TIMEOUT):
                items_dir = cmd[cmd.index("-D") + 1]
                p1 = pathlib.Path(items_dir, "001_a.jpg")
                p2 = pathlib.Path(items_dir, "002_b.mp3")
                p3 = pathlib.Path(items_dir, "003_c.png")
                p1.write_bytes(JPEG_BYTES)
                p2.write_bytes(MP3_BYTES)
                p3.write_bytes(PNG_BYTES)
                return SimpleNamespace(returncode=1, stdout=f"{p1}\n{p2}\n{p3}\n", stderr="partial error")

            with patch.object(app, "gallery_dl_bin", return_value="/fake/gallery-dl"), \
                    patch.object(app, "run", side_effect=fake_run):
                paths, title, expected = app.fetch("https://www.tiktok.com/@u/photo/123", None, None, d)
            self.assertEqual([pathlib.Path(p).suffix for p in paths], [".jpg", ".png"])
            self.assertEqual(expected, 2)
            self.assertEqual(title, "tiktok.com post")

    def test_ytdlp_audio_only_falls_back_to_gallery_dl(self):
        with tempfile.TemporaryDirectory() as d:
            def fake_run(cmd, timeout=app.DL_TIMEOUT):
                if cmd[0] == app.ytdlp_bin():
                    out_tpl = cmd[cmd.index("-o") + 1]
                    sub = os.path.dirname(out_tpl)
                    pathlib.Path(sub, "out.mp3").write_bytes(MP3_BYTES)
                    return SimpleNamespace(returncode=0, stdout="", stderr="")
                if cmd[0] == "/fake/gallery-dl":
                    items_dir = cmd[cmd.index("-D") + 1]
                    p1 = pathlib.Path(items_dir, "001_slide.jpg")
                    p1.write_bytes(JPEG_BYTES)
                    return SimpleNamespace(returncode=0, stdout=str(p1) + "\n", stderr="")
                return SimpleNamespace(returncode=0, stdout="", stderr="")

            with patch.object(app, "gallery_dl_bin", return_value="/fake/gallery-dl"), \
                    patch.object(app, "run", side_effect=fake_run):
                paths, _, expected = app.fetch("https://www.tiktok.com/@u/video/999", None, None, d)
            self.assertEqual(len(paths), 1)
            self.assertTrue(paths[0].endswith(".jpg"))
            self.assertEqual(expected, 1)

    def test_clip_rejects_images_and_carousels(self):
        with tempfile.TemporaryDirectory() as d:
            with self.assertRaisesRegex(RuntimeError, "Clips work on single videos only"):
                app.fetch("https://example.com/photo.jpg", 0, 5, d)
            with self.assertRaisesRegex(RuntimeError, "Clips work on single videos only"):
                app.fetch("https://www.tiktok.com/@u/photo/123", 0, 5, d)

            # Threads photo post rejected for clip
            page = '<script type="application/json">' + json.dumps([{
                "code": "P1", "media_type": 1,
                "image_versions2": {"candidates": [{"url": "https://scontent.cdninstagram.com/a.jpg", "width": 500, "height": 500}]},
            }]) + "</script>"
            with patch.object(app, "_fetch_threads_page", return_value=(page, "P1")):
                with self.assertRaisesRegex(RuntimeError, "Clips work on single videos only"):
                    app.fetch("https://www.threads.com/@u/post/P1", 0, 5, d)

            # Instagram sidecar rejected for clip
            with patch.object(app, "_resolve_instagram", return_value=[("image", "https://scontent.cdninstagram.com/a.jpg")]):
                with self.assertRaisesRegex(RuntimeError, "Clips work on single videos only"):
                    app.fetch("https://www.instagram.com/p/IMG1/", 0, 5, d)

    def test_direct_download_partial_failure_redirect_allowlist_and_max_items(self):
        with tempfile.TemporaryDirectory() as d:
            items = [
                ("image", "https://scontent.cdninstagram.com/1.jpg"),
                ("image", "https://scontent.cdninstagram.com/2.jpg"),  # redirects to evil
                ("image", "https://scontent.cdninstagram.com/3.jpg"),  # fails network
                ("image", "https://scontent.cdninstagram.com/4.png"),
            ]

            def fake_urlopen(req, timeout=30):
                u = req.full_url
                if u.endswith("/1.jpg"):
                    return FakeResp(JPEG_BYTES, u)
                if u.endswith("/2.jpg"):
                    return FakeResp(JPEG_BYTES, "https://evil.example/hijack.jpg")
                if u.endswith("/3.jpg"):
                    raise app.urllib.error.URLError("down")
                if u.endswith("/4.png"):
                    return FakeResp(PNG_BYTES, u)
                raise AssertionError(u)

            with patch.object(app.urllib.request, "urlopen", side_effect=fake_urlopen):
                paths, expected = app._download_direct(items, d)
            self.assertEqual(expected, 4)
            self.assertEqual([pathlib.Path(p).suffix for p in paths], [".jpg", ".png"])

            # Cap at MAX_ITEMS (35)
            many = [("image", f"https://scontent.cdninstagram.com/{i}.jpg") for i in range(40)]
            with patch.object(app.urllib.request, "urlopen", side_effect=lambda req, timeout=30: FakeResp(JPEG_BYTES, req.full_url)):
                paths2, expected2 = app._download_direct(many, d)
            self.assertEqual(expected2, app.MAX_ITEMS)
            self.assertEqual(len(paths2), app.MAX_ITEMS)

    def test_direct_download_stops_at_max_bytes(self):
        with tempfile.TemporaryDirectory() as d:
            items = [
                ("image", "https://scontent.cdninstagram.com/1.jpg"),
                ("image", "https://scontent.cdninstagram.com/2.jpg"),
            ]
            with patch.object(app, "MAX_BYTES", len(JPEG_BYTES) + 10), \
                    patch.object(app.urllib.request, "urlopen",
                                 side_effect=lambda req, timeout=30: FakeResp(JPEG_BYTES, req.full_url)):
                paths, expected = app._download_direct(items, d)
            self.assertEqual(expected, 2)
            self.assertEqual(len(paths), 1)


class HandlerV2AndFailuresTests(unittest.TestCase):
    def make_handler(self, path, auth="Bearer tok"):
        h = object.__new__(app.Handler)
        h.path = path
        h.headers = {"Authorization": auth}
        h.wfile = io.BytesIO()
        h.responses = []
        h.resp_headers = {}
        h.send_response = lambda code: h.responses.append(code)
        h.send_header = lambda k, v: h.resp_headers.__setitem__(k, v)
        h.end_headers = lambda: None
        return h

    def test_invalid_v_returns_400(self):
        with patch.object(app, "TOKEN", "tok"), patch.object(app, "log"):
            for path in ("/dl?url=https://example.com/a&v=1", "/dl?url=https://example.com/a&v=3", "/dl?url=https://example.com/a&v="):
                h = self.make_handler(path)
                h.do_GET()
                self.assertEqual(h.responses, [400])
                self.assertIn('filename="error.txt"', h.resp_headers.get("Content-Disposition", ""))

    def test_v2_single_photo_and_headers_and_log(self):
        logs = []

        def fake_fetch(url, start, end, workdir):
            self.assertEqual(url, "https://x.com/u/status/1")  # trailing punctuation cleaned
            p = pathlib.Path(workdir, "pic.jpg")
            p.write_bytes(JPEG_BYTES)
            app._last_via.value = "gallery-dl"
            return [str(p)], "Café post", 1

        with patch.object(app, "TOKEN", "tok"), patch.object(app, "fetch", side_effect=fake_fetch), \
                patch.object(app, "log", side_effect=logs.append):
            h = self.make_handler("/dl?url=https://x.com/u/status/1.&v=2")
            h.do_GET()

        self.assertEqual(h.responses, [200])
        self.assertEqual(h.resp_headers["Content-Type"], "image/jpeg")
        cd = h.resp_headers["Content-Disposition"]
        self.assertIn('filename="Caf post.jpg"', cd)
        self.assertIn("filename*=UTF-8''Caf%C3%A9%20post.jpg", cd)
        self.assertEqual(h.wfile.getvalue(), JPEG_BYTES)
        self.assertEqual(len(logs), 1)
        self.assertRegex(logs[0], r"^done host=x\.com via=gallery-dl items=1/1 bytes=\d+ secs=\d+\.\d$")
        self.assertNotIn("status/1", logs[0])
        self.assertNotIn("Caf", logs[0])

    def test_v2_multi_item_zip_stored_and_partial_filename(self):
        def fake_fetch(url, start, end, workdir):
            p1 = pathlib.Path(workdir, "a.jpg")
            p2 = pathlib.Path(workdir, "b.mp4")
            p1.write_bytes(JPEG_BYTES)
            p2.write_bytes(MP4_BYTES)
            app._last_via.value = "instagram"
            return [str(p1), str(p2)], "", 3

        with patch.object(app, "TOKEN", "tok"), patch.object(app, "fetch", side_effect=fake_fetch), \
                patch.object(app, "log"):
            h = self.make_handler("/dl?url=https://www.instagram.com/p/ABC/&v=2")
            h.do_GET()

        self.assertEqual(h.responses, [200])
        self.assertEqual(h.resp_headers["Content-Type"], "application/zip")
        cd = h.resp_headers["Content-Disposition"]
        self.assertIn('filename="instagram.com post (2 of 3 items).zip"', cd)
        with zipfile.ZipFile(io.BytesIO(h.wfile.getvalue())) as zf:
            self.assertEqual(zf.namelist(), ["01.jpg", "02.mp4"])
            for info in zf.infolist():
                self.assertEqual(info.compress_type, zipfile.ZIP_STORED)
            self.assertEqual(zf.read("01.jpg"), JPEG_BYTES)
            self.assertEqual(zf.read("02.mp4"), MP4_BYTES)

    def test_v2_timeout_returns_504_and_records_failure_safely(self):
        logs = []
        with tempfile.TemporaryDirectory() as d:
            ffile = os.path.join(d, "failures.jsonl")
            with patch.object(app, "TOKEN", "tok"), \
                    patch.object(app, "fetch", side_effect=subprocess.TimeoutExpired(["yt-dlp"], 600)), \
                    patch.object(app, "log", side_effect=logs.append), \
                    patch.dict(os.environ, {"VID2PHOTOS_FAILURES_FILE": ffile}, clear=False):
                h = self.make_handler("/dl?url=https://example.com/slow&v=2")
                h.do_GET()
            self.assertEqual(h.responses, [504])
            self.assertRegex(logs[0], r"^failed host=example\.com secs=\d+\.\d$")
            self.assertEqual(len(app.read_failures(ffile)), 1)

            # Unwritable path (parent is a regular file) must not raise into the request.
            blocker = os.path.join(d, "not_a_dir")
            pathlib.Path(blocker).write_text("x")
            with patch.object(app, "TOKEN", "tok"), \
                    patch.object(app, "fetch", side_effect=RuntimeError("boom")), \
                    patch.object(app, "log"), \
                    patch.dict(os.environ, {"VID2PHOTOS_FAILURES_FILE": os.path.join(blocker, "f.jsonl")}, clear=False):
                h2 = self.make_handler("/dl?url=https://example.com/fail&v=2")
                h2.do_GET()
            self.assertEqual(h2.responses, [502])

    def test_v2_complete_zip_filename_without_of(self):
        def fake_fetch(url, start, end, workdir):
            p1 = pathlib.Path(workdir, "a.jpg")
            p2 = pathlib.Path(workdir, "b.jpg")
            p1.write_bytes(JPEG_BYTES)
            p2.write_bytes(JPEG_BYTES)
            app._last_via.value = "threads"
            return [str(p1), str(p2)], "My Album", 2

        with patch.object(app, "TOKEN", "tok"), patch.object(app, "fetch", side_effect=fake_fetch), \
                patch.object(app, "log"):
            h = self.make_handler("/dl?url=https://www.threads.com/@u/post/1&v=2")
            h.do_GET()
        self.assertEqual(h.responses, [200])
        self.assertIn('filename="My Album (2 items).zip"', h.resp_headers["Content-Disposition"])

    def test_v2_failure_log_privacy_and_failure_file(self):
        logs = []
        with tempfile.TemporaryDirectory() as d:
            ffile = os.path.join(d, "failures.jsonl")
            secret_err = "tool failed on https://example.com/secret-path " + ("x" * 400)
            with patch.object(app, "TOKEN", "tok"), \
                    patch.object(app, "fetch", side_effect=RuntimeError(secret_err)), \
                    patch.object(app, "log", side_effect=logs.append), \
                    patch.dict(os.environ, {"VID2PHOTOS_FAILURES_FILE": ffile}, clear=False):
                h = self.make_handler("/dl?url=https://example.com/secret-path&v=2")
                h.do_GET()

            self.assertEqual(h.responses, [502])
            self.assertRegex(logs[0], r"^failed host=example\.com secs=\d+\.\d$")
            self.assertNotIn("secret-path", logs[0])
            self.assertNotIn("tool failed", logs[0])

            mode = stat.S_IMODE(os.stat(ffile).st_mode)
            self.assertEqual(mode, 0o600)
            entries = app.read_failures(ffile)
            self.assertEqual(len(entries), 1)
            self.assertEqual(entries[0]["url"], "https://example.com/secret-path")
            self.assertEqual(len(entries[0]["error"]), 300)

            # Dedupe + 30 day prune + max 50 cap
            old_ts = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=40)).isoformat().replace("+00:00", "Z")
            now_ts = datetime.datetime.now(datetime.timezone.utc).isoformat().replace("+00:00", "Z")
            seed = [{"time": old_ts, "url": "https://old.example/1", "error": "old"}]
            seed += [{"time": now_ts, "url": f"https://example.com/{i}", "error": "err"} for i in range(55)]
            app.write_failures(ffile, seed)

            with patch.dict(os.environ, {"VID2PHOTOS_FAILURES_FILE": ffile}, clear=False):
                app.record_failure("https://example.com/54", "updated err")
            after = app.read_failures(ffile)
            self.assertEqual(len(after), 50)
            self.assertFalse(any(e["url"] == "https://old.example/1" for e in after))
            urls = [e["url"] for e in after]
            self.assertEqual(urls.count("https://example.com/54"), 1)
            self.assertEqual(after[-1]["error"], "updated err")


class ProbeTests(unittest.TestCase):
    def test_probe_routing_metadata_only(self):
        cmds = []

        def fake_run(cmd, timeout=60):
            cmds.append(cmd)
            if cmd[0] == "/fake/gallery-dl":
                return SimpleNamespace(returncode=0, stdout="https://pbs.twimg.com/1.jpg\n| https://fallback\nhttps://pbs.twimg.com/2.jpg\n", stderr="")
            return SimpleNamespace(returncode=0, stdout="avc1.64001f\n", stderr="")

        with patch.object(app, "gallery_dl_bin", return_value="/fake/gallery-dl"), \
                patch.object(app, "run", side_effect=fake_run):
            self.assertEqual(app.probe("https://twitter.com/u/status/1"), 2)
            self.assertEqual(app.probe("https://www.youtube.com/watch?v=abc"), 1)

        self.assertIn("-g", cmds[0])
        self.assertIn("--simulate", cmds[1])

    def test_probe_ytdlp_audio_only_falls_back_to_gallery_dl(self):
        def fake_run(cmd, timeout=60):
            if cmd[0] == app.ytdlp_bin():
                return SimpleNamespace(returncode=0, stdout="none\n", stderr="")
            return SimpleNamespace(returncode=0, stdout="https://cdn.example/1.jpg\nhttps://cdn.example/2.jpg\n", stderr="")

        with patch.object(app, "gallery_dl_bin", return_value="/fake/gallery-dl"), \
                patch.object(app, "run", side_effect=fake_run):
            self.assertEqual(app.probe("https://www.tiktok.com/@u/video/123"), 2)


class PartialAndRoutingTests(unittest.TestCase):
    def test_gallery_dl_reports_missing_items_but_not_the_soundtrack(self):
        with tempfile.TemporaryDirectory() as d:
            def fake_run(cmd, timeout=app.DL_TIMEOUT):
                items = pathlib.Path(d, 'items')
                (items / '001_a.jpg').write_bytes(b'\xff\xd8\xff\xe0data')
                (items / '000_song.mp3').write_bytes(b'ID3 audio data')
                return SimpleNamespace(returncode=4, stdout='', stderr='[download][error] Failed to download 002_b.jpg\n')
            with patch.object(app, 'run', side_effect=fake_run), patch.object(app, 'gallery_dl_bin', return_value='gallery-dl'):
                paths, expected = app._fetch_gallery_dl('https://x.com/example/status/1', d)
            self.assertEqual((len(paths), expected), (1, 2))

    def test_part_files_are_not_photos(self):
        with tempfile.TemporaryDirectory() as d:
            def fake_run(cmd, timeout=app.DL_TIMEOUT):
                items = pathlib.Path(d, 'items')
                (items / '001_a.jpg').write_bytes(b'\xff\xd8\xff\xe0data')
                (items / '002_b.jpg.part').write_bytes(b'\xff\xd8\xff\xe0da')
                return SimpleNamespace(returncode=4, stdout='', stderr='[download][error] Failed to download 002_b.jpg\n')
            with patch.object(app, 'run', side_effect=fake_run), patch.object(app, 'gallery_dl_bin', return_value='gallery-dl'):
                paths, expected = app._fetch_gallery_dl('https://x.com/example/status/1', d)
            self.assertEqual((len(paths), expected), (1, 2))

    def test_truncated_download_is_rejected(self):
        url = 'https://scontent.cdninstagram.com/1.jpg'
        with tempfile.TemporaryDirectory() as d, patch.object(app.urllib.request, 'urlopen') as opened:
            response = opened.return_value.__enter__.return_value
            response.geturl.return_value = url
            response.headers = {'Content-Length': '2048'}
            response.read.side_effect = [b'\xff\xd8\xff\xe0', b'']
            with self.assertRaisesRegex(RuntimeError, 'could not download'):
                app._download_direct([('image', url)], d)

    def test_video_without_url_is_missing_not_its_poster(self):
        poster = {'candidates': [{'url': 'https://scontent.cdninstagram.com/poster.jpg', 'width': 9, 'height': 9}]}
        photo = {'media_type': 1, 'image_versions2': poster}
        post = {'code': 'C', 'media_type': 8, 'carousel_media': [photo, {'media_type': 2, 'image_versions2': poster}]}
        page = '<script type="application/json">' + json.dumps(post) + '</script>'
        self.assertEqual(app.threads_items(page, 'C'), [('image', poster['candidates'][0]['url']), ('video', None)])

    def test_profile_links_are_refused_before_any_download(self):
        with patch.object(app, 'run') as run:
            for url in ('https://x.com/someone', 'https://bsky.app/profile/a.bsky.social',
                        'https://www.instagram.com/someone/', 'https://www.pinterest.com/someone/board/'):
                with self.subTest(url=url), self.assertRaisesRegex(RuntimeError, 'not a post'):
                    app.fetch(url, None, None, '/nowhere')
            run.assert_not_called()

    def test_several_videos_from_ytdlp_and_playlists_stay_single(self):
        self.assertEqual(app._ytdlp_items('https://www.youtube.com/playlist?list=abc'), '1')
        with tempfile.TemporaryDirectory() as d:
            def fake_run(cmd, timeout=app.DL_TIMEOUT):
                sub = pathlib.Path(cmd[cmd.index('-o') + 1]).parent
                for n in (1, 2):
                    (sub / f'out-00{n}.mp4').write_bytes(b'x')
                return SimpleNamespace(returncode=0, stdout='', stderr='')
            with patch.object(app, 'run', side_effect=fake_run), \
                    patch.object(app, 'normalise_media', side_effect=lambda path, workdir: path):
                paths, _ = app._fetch_ytdlp_v2('https://www.facebook.com/a/posts/1', None, None, d)
        self.assertEqual([pathlib.Path(p).name for p in paths], ['out-001.mp4', 'out-002.mp4'])

    def test_login_errors_are_readable(self):
        self.assertIn("without an account", app.friendly("ERROR: [Reddit] Use --cookies-from-browser or --cookies"))
        self.assertEqual(app.friendly("other"), "other")

    def test_malformed_host_gets_an_answer(self):
        h = object.__new__(app.Handler)
        h.path = '/dl?v=2&url=https%3A%2F%2F%5Bprivate'
        h.headers = {'Authorization': 'Bearer test-only-placeholder'}
        with patch.object(app, 'TOKEN', 'test-only-placeholder'), patch.object(app, 'log'), \
                patch.object(h, 'send_text', create=True) as send:
            h.do_GET()
        self.assertEqual(send.call_args.args[0], 400)

    def test_reel_skips_the_embed_page(self):
        with patch.object(app, '_resolve_instagram') as embed, \
                patch.object(app, '_fetch_ytdlp_v2', return_value=(['v.mp4'], 'Title')):
            app.fetch('https://www.instagram.com/reel/abc/', None, None, '/nowhere')
            embed.assert_not_called()


class EmbedSourceTests(unittest.TestCase):
    URL = 'https://www.instagram.com/reel/abc/?igsh=me'
    LINK = 'https://www.instagram.com/reel/abc/'
    MOOV = b'\x00\x00\x00\x10moovINDEX...'
    MDAT = b'\x00\x00\x00\x01mdat\x00\x00\x00\x00\x00\x00\x00\x14DATA'

    def embed(self, run=None, title='Title', url=URL, mp4_ok=True, written=None):
        """Return (file bytes after embedding, ffmpeg command or None)."""
        seen = []

        def fake_run(cmd, timeout=app.DL_TIMEOUT):
            seen.append(cmd)
            pathlib.Path(cmd[-1]).write_bytes(MP4_BYTES + self.MDAT + self.MOOV if written is None else written)
            if run:
                return run(cmd)
            return SimpleNamespace(returncode=0, stdout='', stderr='')

        with tempfile.TemporaryDirectory() as d:
            path = pathlib.Path(d, 'v.mp4')
            path.write_bytes(b'original')
            with patch.object(app, 'run', side_effect=fake_run), patch.object(app, 'is_mp4', return_value=mp4_ok):
                app.embed_source_metadata(str(path), title, url)
            self.assertEqual(os.listdir(d), ['v.mp4'])
            return path.read_bytes(), (seen or [None])[0]

    def test_caption_lands_in_the_index_and_media_stays_put(self):
        data, cmd = self.embed(title='A\nlong  title')
        head = MP4_BYTES + self.MDAT
        self.assertTrue(data.startswith(head))
        moov = data[len(head):]
        self.assertEqual(int.from_bytes(moov[:4], 'big'), len(moov))
        self.assertEqual(moov[4:16], self.MOOV[4:])
        self.assertIn(b'com.apple.quicktime.description', moov)
        self.assertTrue(moov.endswith(self.LINK.encode()))
        self.assertIn('title=A long title', cmd)
        self.assertIn(f'comment={self.LINK}', cmd)
        self.assertEqual(cmd[cmd.index('-map_metadata') + 1], '0')

    def test_any_failure_leaves_the_original(self):
        def raises(exc):
            def run(cmd):
                raise exc
            return run
        cases = {
            'missing binary': {'run': raises(FileNotFoundError())},
            'timeout': {'run': raises(subprocess.TimeoutExpired('ffmpeg', 1))},
            'NUL in title': {'run': raises(ValueError('embedded null byte'))},
            'ffmpeg error': {'run': lambda cmd: SimpleNamespace(returncode=1, stdout='', stderr='')},
            'not an mp4': {'mp4_ok': False},
            'index not last': {'written': MP4_BYTES + self.MOOV + self.MDAT},
            'cut off': {'written': MP4_BYTES + self.MDAT + self.MOOV[:-3]},
            'empty': {'written': b''},
            'bad url': {'url': 'https://[private'},
        }
        for name, kwargs in cases.items():
            with self.subTest(name):
                self.assertEqual(self.embed(**kwargs)[0], b'original')

    def test_source_link_drops_tracking_and_credentials(self):
        for url, expected in {
            self.URL: self.LINK,
            'https://x.com/a/status/1?s=46&t=me': 'https://x.com/a/status/1',
            'https://www.youtube.com/watch?v=abc&si=me&t=9': 'https://www.youtube.com/watch?v=abc',
            'https://www.facebook.com/permalink.php?story_fbid=1&id=2&mibextid=me':
                'https://www.facebook.com/permalink.php?story_fbid=1&id=2',
            'https://u:p@example.com:8443/v?video=7&author=x&utm_source=a&access_token=b&sig=c#token=d':
                'https://example.com:8443/v?video=7&author=x',
        }.items():
            with self.subTest(url):
                self.assertEqual(app.source_link(url), expected)

    def test_fetch_tags_videos_only_and_skips_the_placeholder_title(self):
        for title, expected in (('threads.com post', ''), ('Blog post', 'Blog post')):
            with patch.object(app, '_fetch', return_value=(['a.jpg', 'b.mp4'], title, 2)), \
                    patch.object(app, 'embed_source_metadata') as embed:
                self.assertEqual(app.fetch('https://www.threads.com/@a/post/B', None, None, '/nowhere'),
                                 (['a.jpg', 'b.mp4'], title, 2))
            embed.assert_called_once_with('b.mp4', expected, 'https://www.threads.com/@a/post/B')

    def test_embedding_can_be_turned_off(self):
        with patch.object(app, '_fetch', return_value=(['b.mp4'], 'T', 1)), \
                patch.object(app, 'EMBED_SOURCE', False), patch.object(app, 'embed_source_metadata') as embed:
            app.fetch(self.URL, None, None, '/nowhere')
        embed.assert_not_called()

    def test_old_route_saves_the_threads_post_not_the_media_address(self):
        post = 'https://www.threads.com/@a/post/B'
        with tempfile.TemporaryDirectory() as d:
            pathlib.Path(d, 'out.mp4').write_bytes(MP4_BYTES)
            pathlib.Path(d, 'title.txt').write_text('AQMfile')
            with patch.object(app, 'resolve_threads', return_value='https://scontent.cdninstagram.com/v.mp4?oh=x'), \
                    patch.object(app, 'run', return_value=SimpleNamespace(returncode=0, stdout='', stderr='')), \
                    patch.object(app, 'to_mp4', side_effect=lambda path, workdir: path), \
                    patch.object(app, 'embed_source_metadata') as embed:
                app.download(post, None, None, d)
        embed.assert_called_once_with(os.path.join(d, 'out.mp4'), '', post)


if __name__ == "__main__":
    unittest.main()
