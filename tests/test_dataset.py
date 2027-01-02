"""Check the public snapshot offline using only the Python standard library."""
import csv
import json
import re
import unittest
import xml.etree.ElementTree as ET
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "dataset"


class SnapshotTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with (DATA / "projects.csv").open(encoding="utf-8", newline="") as stream:
            cls.rows = list(csv.DictReader(stream))
        cls.snapshot = json.loads((DATA / "projects.json").read_text(encoding="utf-8"))
        cls.projects = cls.snapshot["projects"]

    def test_unique_repository_keys_match(self):
        keys = [row["repository"] for row in self.rows]
        self.assertTrue(keys)
        self.assertEqual(len(keys), len(set(keys)))
        self.assertCountEqual(keys, [p["repository"] for p in self.projects])
        for row in self.rows:
            self.assertRegex(row["repository"], r"^[a-z0-9._-]+/[a-z0-9._-]+$")
            self.assertEqual(row["url"].lower(), "https://github.com/" + row["repository"])

    def test_same_classification_in_both_formats(self):
        by_key = {p["repository"]: p for p in self.projects}
        for row in self.rows:
            with self.subTest(repository=row["repository"]):
                p = by_key[row["repository"]]
                self.assertEqual(row["url"], p["url"])
                self.assertEqual(row["assessed_commit"], p["commit"] or "")
                self.assertEqual(row["sdgs"], ";".join(map(str, p["sdgs"])))
                self.assertEqual(row["sdg_targets"], ";".join(p["targets"]))
                self.assertEqual(row["human_review"], p["review"]["human"])
                self.assertIn(row["human_review"], {"pending", "confirmed"})
                for key in ("yes_votes", "valid_votes"):
                    self.assertEqual(p["review"]["automated"][key], 5)
                    self.assertEqual(row[key], "5")

    def test_same_community_measures_in_both_formats(self):
        by_key = {p["repository"]: p for p in self.projects}
        for row in self.rows:
            project = by_key[row["repository"]]
            metrics = project["metrics"]
            expected = {
                "commits": project["commits"],
                "contributors": project["contributors"],
                "core_contributors": project["core_count"],
                "age_years": project["age"],
                "core_contributor_share": metrics["core"],
                "repeat_contributor_share": metrics["repeat"],
                "recently_active_share": metrics["recent"],
                "monthly_core_transition_rate": metrics["transition"],
                "joining_rate": metrics["join"],
                "leaving_rate": metrics["leave"],
                "gini": metrics["gini"],
                "bus_factor": metrics["bus"],
                "measured_at": project["cutoff"],
            }
            for column, value in expected.items():
                with self.subTest(repository=row["repository"], column=column):
                    cell = row[column]
                    if cell == "":
                        self.assertIsNone(value)
                    elif column == "measured_at":
                        self.assertEqual(cell, value)
                    else:
                        self.assertEqual(float(cell), value)

    def test_goals_and_readme_counts(self):
        counts = Counter()
        for p in self.projects:
            goals = p["sdgs"]
            self.assertEqual(len(set(goals)), len(goals), p["repository"])
            self.assertTrue(all(type(g) is int and 1 <= g <= 17 for g in goals), p["repository"])
            counts.update(goals)
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        rows = re.findall(r"^\| (\d+) \| [^|]+ \| (\d+) \|$", readme, re.MULTILINE)
        self.assertEqual(len(rows), 17)
        self.assertEqual({int(k): int(v) for k, v in rows}, {g: counts[g] for g in range(1, 18)})

    def test_svg_goal_totals(self):
        counts = Counter(goal for project in self.projects for goal in project["sdgs"])
        ns = {"svg": "http://www.w3.org/2000/svg"}
        for theme in ("light", "dark"):
            path = ROOT / "assets" / f"sdg-projects-{theme}.svg"
            texts = ET.parse(path).findall(".//svg:text", ns)
            # Match each visible label to the count on the same baseline.
            labels = []
            values = {}
            for text in texts:
                span = text.find("svg:tspan", ns)
                value = (text.text or "").strip()
                if span is not None:
                    labels.append((int(span.text.split()[0]), text.get("y")))
                elif value.isdecimal():
                    values.setdefault(text.get("y"), []).append(int(value))

            seen = Counter(goal for goal, _ in labels)
            for goal in set(range(1, 18)) | set(seen):
                self.assertEqual(seen[goal], int(1 <= goal <= 17), f"{path.name}, goal {goal}")
            for goal, y in labels:
                self.assertEqual(values.get(y), [counts[goal]], f"{path.name}, goal {goal}")

    def test_history_contains_only_monthly_counts(self):
        for p in self.projects:
            history = p["history"]
            if history == {}:
                continue
            with self.subTest(repository=p["repository"]):
                self.assertEqual(set(history), {"monthly"})
                for entry in history["monthly"]:
                    self.assertEqual(set(entry), {"month", "commits"})
                    self.assertRegex(entry["month"], r"^\d{4}-(0[1-9]|1[0-2])$")
                    self.assertIs(type(entry["commits"]), int)
                    self.assertGreaterEqual(entry["commits"], 0)
