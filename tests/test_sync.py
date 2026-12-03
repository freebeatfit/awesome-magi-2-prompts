import contextlib
import io
import json
import re
import unittest
from html import unescape
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from scripts import build_readme, sync

PROMPT = "Create a wide shot of a singer walking into a pool of blue stage light as the first chorus begins."
THUMBNAIL = "https://pbs.twimg.com/ext_tw_video_thumb/42/img/preview.jpg"


def candidate(post_id="42", title="Singer in Blue Light"):
    return sync.Candidate(f"https://x.com/Singer/status/{post_id}", "Singer", title, "music-video", PROMPT)


def source_rows(rows):
    return rows


def verified(creator="Singer"):
    return {
        "status": "found", "creator": creator, "language": "en", "prompt": "", "likes": 19,
        "videos": [{"thumbnail": THUMBNAIL, "url": "https://video.twimg.com/clip.mp4",
                    "width": 1920, "height": 1080, "duration": 10}],
    }


class SyncTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory(dir=Path(__file__).parent)
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.output = io.StringIO()
        self.enterContext(contextlib.redirect_stdout(self.output))

    def run_sync(self, *sources):
        return sync.sync(self.root, [(url, source_rows) for url in sources])

    def entries(self):
        return json.loads((self.root / "data/prompts.json").read_bytes())

    @patch.object(sync, "download_preview", return_value=b"preview")
    @patch.object(sync, "verify_post", return_value=verified())
    @patch.object(sync, "read_json")
    def test_dedupes_post_ids_and_skips_failed_source(self, read, verify, download):
        read.side_effect = [OSError("unavailable"), [candidate(), candidate(title="Alternate title")]]
        self.assertEqual(self.run_sync("unavailable-url", "working-url"), 0)
        verify.assert_called_once_with("42")
        download.assert_called_once_with(THUMBNAIL)
        self.assertEqual([entry["id"] for entry in self.entries()], ["x-42"])
        self.assertEqual((self.root / "data/prompts/x-42.txt").read_text(), PROMPT)
        self.assertIn("Source skipped unavailable-url", self.output.getvalue())

    @patch.object(sync, "download_preview", return_value=b"preview")
    @patch.object(sync, "verify_post", return_value=verified())
    @patch.object(sync, "read_json")
    def test_published_ids_and_entries_survive_refresh(self, read, verify, download):
        read.return_value = [candidate()]
        self.assertEqual(self.run_sync("working-url"), 0)
        path = self.root / "data/prompts.json"
        original = path.read_bytes(), path.stat().st_mtime_ns
        read.return_value = [candidate(title="Renamed upstream")]
        self.assertEqual(self.run_sync("working-url"), 0)
        read.return_value = []
        self.assertEqual(self.run_sync("working-url"), 0)
        self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), original)
        verify.assert_called_once_with("42")
        download.assert_called_once_with(THUMBNAIL)

    @patch.object(sync, "read_json", side_effect=OSError("unavailable"))
    def test_all_sources_failing_keeps_files_untouched(self, read):
        path = self.root / "data/prompts.json"
        path.parent.mkdir()
        path.write_text("[]\n")
        original = path.read_bytes(), path.stat().st_mtime_ns
        self.assertEqual(self.run_sync("unavailable-url"), 1)
        self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), original)
        self.assertFalse((path.parent / "verification.json").exists())

    @patch.object(sync, "download_preview")
    @patch.object(sync, "verify_post", return_value=verified("SomebodyElse"))
    @patch.object(sync, "read_json", return_value=[candidate()])
    def test_wrong_author_is_not_published_and_is_cached(self, read, verify, download):
        self.assertEqual(self.run_sync("working-url"), 0)
        self.assertEqual(self.run_sync("working-url"), 0)
        self.assertEqual(self.entries(), [])
        verify.assert_called_once_with("42")
        download.assert_not_called()
        self.assertIn("author mismatch: 1", self.output.getvalue())

    @patch.object(sync, "download_preview")
    @patch.object(sync, "verify_post", return_value=verified())
    @patch.object(sync, "read_json")
    def test_prompt_with_web_link_is_not_added(self, read, verify, download):
        ad_candidate = sync.Candidate(
            "https://x.com/Singer/status/42", "Singer", "Singer in Blue Light", "music-video",
            PROMPT + "\n\nTry it here: https://platform.example.ai/r/abc123",
        )
        read.return_value = [ad_candidate]
        self.assertEqual(self.run_sync("working-url"), 0)
        self.assertEqual(self.entries(), [])
        self.assertFalse((self.root / "data/prompts/x-42.txt").exists())
        download.assert_not_called()
        self.assertIn("prompt contains web link: 1", self.output.getvalue())

        www_candidate = sync.Candidate(
            "https://x.com/Singer/status/43", "Singer", "Singer in Blue Light", "music-video",
            PROMPT + " Visit www.example.com for more.",
        )
        self.assertEqual(sync.choose_entry("43", [www_candidate], verified(), {}, "2026-12-03"), ("prompt contains web link", None))

        from_post = sync.Candidate("https://x.com/Singer/status/44", "Singer", "Singer in Blue Light", "music-video", "", from_post_text=True)
        verified_with_link = {**verified(), "prompt": PROMPT + " https://example.com/ref"}
        self.assertEqual(sync.choose_entry("44", [from_post], verified_with_link, {}, "2026-12-03"), ("prompt contains web link", None))

        clean_candidate = sync.Candidate(
            "https://x.com/Singer/status/45", "Singer", "Singer in Blue Light", "music-video",
            PROMPT + " Rendered in Three.js using mage.png.",
        )
        status, entry = sync.choose_entry("45", [clean_candidate], verified(), {}, "2026-12-03")
        self.assertEqual(status, "ready")
        self.assertEqual(entry["id"], "x-45")

    def test_caption_requires_full_prompt(self):
        caption = "I tested a new video model.\n\nPrompt → blue lighting. Watch the first shot and the cut at 5s."
        self.assertEqual(sync.prompt_from_caption(caption), "")
        self.assertEqual(sync.prompt_from_caption("Prompt 👇\n\n" + PROMPT + "\nhttps://t.co/clip"), PROMPT)

    def test_every_readme_links_each_entry_with_prompt_id(self):
        _, entry = sync.choose_entry("42", [candidate()], verified(), {}, "2026-12-03")
        for path, readme in build_readme.render_all([entry]).items():
            with self.subTest(path=path):
                urls = re.findall(r"https://freebeat\.ai/[^\s\"\)]+", readme)
                queries = [parse_qs(urlsplit(unescape(url)).query) for url in urls]
                self.assertEqual(sum(q.get("prompt_id") == ["x-42"] for q in queries), 3)
                self.assertTrue(all(q.get("utm_campaign") == ["magi2"] for q in queries))

    def test_long_readmes_link_to_full_prompt(self):
        _, entry = sync.choose_entry("42", [candidate()], verified(), {}, "2026-12-03")
        entry["prompt"] = PROMPT * 7000
        pages = build_readme.render_all([entry])
        self.assertIn("(prompts/music-videos.md#x-42)", pages[Path("README.md")])
        self.assertIn(entry["prompt"], pages[Path("prompts/music-videos.md")])
        for path, readme in pages.items():
            if path.name.startswith("README"):
                self.assertLess(len(readme.encode()), build_readme.README_LIMIT)

    def test_categories_come_only_from_source_mapping_or_more(self):
        unmapped = sync.Candidate(
            "https://x.com/Singer/status/42", "Singer", "Music video action battle", "brand-new-source-cat",
            "Create a music video dance performance with comedy dialogue and anime action chase scenes.",
        )
        self.assertEqual(sync.prompt_category([unmapped]), "more")
        commercial = sync.Candidate(
            "https://x.com/Singer/status/43", "Singer", "Music video", "product-commercials",
            "Create a music video dance performance with neon lights and crowd applause.",
        )
        self.assertEqual(sync.prompt_category([commercial]), "ads-fashion")
        _, entry = sync.choose_entry("42", [unmapped], verified(), {}, "2026-12-03")
        self.assertEqual(entry["category"], "more")
        pages = build_readme.render_all([entry])
        self.assertIn("- [More](#more) (1)", pages[Path("README.md")])
        self.assertIn("## More\n", pages[Path("README.md")])
        self.assertIn("- [更多](#more) (1)", pages[Path("README.zh-CN.md")])

    def test_chinese_language_normalizes_to_zh_cn(self):
        zh_prompt = "制作一支30秒电影质感短片，镜头缓慢推进，雨夜霓虹反射在积水路面上，人物回眸微笑。"
        self.assertEqual(sync.prompt_language(zh_prompt, "", "zh"), "zh-CN")
        self.assertEqual(sync.prompt_language(PROMPT, "zh", "zh"), "zh-CN")
        self.assertEqual(sync.prompt_language(PROMPT, "zh-CN", "zh"), "zh-CN")
        self.assertEqual(sync.prompt_language(PROMPT, "", "zh"), "en")

    def test_comparison_table_renders_five_rows_in_all_languages(self):
        _, entry = sync.choose_entry("42", [candidate()], verified(), {}, "2026-12-03")
        pages = build_readme.render_all([entry])
        en = pages[Path("README.md")]
        for expected in (
            "| **Prompt** | Copy, paste, adjust | Already filled in, press create |",
            "| **References** | Find a tool that takes them | Text, image, video and audio |",
            "| **Frame** | Set it yourself | 21:9 · 16:9 · 4:3 · 1:1 · 3:4 · 9:16 in one tap |",
            "| **Music video** | Edit it yourself | Turn any song into one |",
            "| **Start** | New account at every tool | Up to **1,300 free credits** |",
        ):
            self.assertIn(expected, en)
        for lang, labels in build_readme.LABELS.items():
            page = pages[build_readme.readme_path(lang)]
            self.assertEqual(len(labels.rows), 5)
            for aspect, copy, click in labels.rows:
                self.assertIn(f"| **{aspect}** | {copy} | {click} |", page)


if __name__ == "__main__":
    unittest.main()
