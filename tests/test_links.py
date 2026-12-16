"""Check links in the public guides without making network requests."""
import re
import unittest
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import unquote, urlsplit

ROOT = Path(__file__).resolve().parents[1]
GUIDES = ("README.md", "CONTRIBUTING.md", "HISTORY.md", "dataset/README.md")


class HTMLLinks(HTMLParser):
    def __init__(self):
        super().__init__()
        self.targets = []

    def handle_starttag(self, tag, attrs):
        for name, value in attrs:
            if not value:
                continue
            if name in ("href", "src"):
                self.targets.append(value)
            elif name == "srcset":
                for candidate in value.split(","):
                    if candidate.strip():
                        self.targets.append(candidate.split()[0])


class GuideLinkTests(unittest.TestCase):
    def test_relative_links_exist(self):
        for guide in GUIDES:
            source = ROOT / guide
            text = source.read_text(encoding="utf-8")
            html = HTMLLinks()
            html.feed(text)
            html.close()
            markdown = re.findall(r"\]\(\s*([^\s)]+)", text)
            for target in markdown + html.targets:
                url = urlsplit(target)
                if url.scheme or url.netloc or not url.path:
                    continue
                with self.subTest(guide=guide, target=target):
                    relative = Path(unquote(url.path))
                    self.assertFalse(relative.anchor, f"Expected a relative link in {guide}: {target}")
                    path = (source.parent / relative).resolve()
                    self.assertTrue(path.is_relative_to(ROOT) and path.exists(),
                                    f"{guide} links to missing path {target}")
