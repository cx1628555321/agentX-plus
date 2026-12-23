import unittest
import xml.etree.ElementTree as ET
from html.parser import HTMLParser

from axplus.metrics import IDS
from tools.guide.build import GOALS, files, snapshot


class Links(HTMLParser):
    def __init__(self):
        super().__init__()
        self.anchors = []
        self.links = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if "id" in attrs:
            self.anchors.append(attrs["id"])
        if "href" in attrs:
            self.links.append(attrs["href"])


class Guide(unittest.TestCase):
    def test_current_diagrams_and_local_links(self):
        for path, out in files():
            self.assertEqual(
                path.read_text() == out, True, f"{path} 过期，请运行 python -m tools.guide.build"
            )
            if path.suffix == ".svg":
                ET.fromstring(out)
            else:
                links = Links()
                links.feed(out)
                self.assertEqual(len(links.anchors), len(set(links.anchors)))
                for href in links.links:
                    if href.startswith("#"):
                        self.assertIn(href[1:], links.anchors)
                    else:
                        self.assertTrue((path.parent / href).is_file(), href)

    def test_dependency_layers(self):
        for source, items in snapshot().items():
            self.assertEqual(set(items), set(GOALS))
            self.assertTrue(set(IDS) <= set(items))
            for goal, tools in items.items():
                seen = set()
                for tool, deps, _, _ in tools:
                    self.assertTrue(set(deps) <= seen, (source, goal, tool))
                    seen.add(tool)
            self.assertEqual([t[0] for t in items["quality"]], ["answer"])
            self.assertEqual(len(items["all"]), 23 if source == "default" else 31)
            self.assertIn("reference", [t[0] for t in items["all"]])
