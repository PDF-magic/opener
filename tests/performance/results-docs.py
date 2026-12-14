#!/usr/bin/env python3
"""Protect recorded benchmark observations and their primary CI references."""

from pathlib import Path
import re
import unittest

ROOT = Path(__file__).resolve().parents[2]
REPORT = ROOT / "docs/performance/results.md"
EXPECTED = {
  "Small text PDF", "Embedded objects", "Enhanced structure", "Application launch",
  "Medium PDF", "First versus repeated scan", "Scanner CPU", "ClamAV peak RSS",
  "ClamAV repeated-startup experiment", "Native scan-progress responsiveness",
}
ROW = re.compile(
  r"^\| \[([^\]]+)\]\(([^)]+)\), ([^|]+) \| ([^|]+) \| ([^|]+) \|$"
)
JOB = re.compile(
  r"https://github\.com/PDF-magic/opener/actions/runs/[1-9]\d*/job/[1-9]\d*"
)
METRIC = re.compile(r"(\d+(?:\.\d+)?)\s+(?:ms|MiB)\b")


def validate(document):
  errors = []
  seen = set()
  for line in document.splitlines():
    if not line.startswith("| ["):
      continue
    match = ROW.fullmatch(line)
    if not match:
      errors.append("Malformed observation row")
      continue
    name, methodology, workload, results, provenance = match.groups()
    if name in seen:
      errors.append(f"Duplicate observation: {name}")
    seen.add(name)
    if not (REPORT.parent / methodology).is_file():
      errors.append(f"Missing methodology: {name}")
    if not workload.strip() or not JOB.search(provenance):
      errors.append(f"Missing workload or CI job evidence: {name}")
    values = METRIC.findall(results)
    if not values or any(float(value) <= 0 for value in values):
      errors.append(f"Missing positive timing or memory measurement: {name}")
  if seen != EXPECTED:
    errors.append(f"Unexpected observation set: {sorted(seen ^ EXPECTED)}")
  return errors


class ResultsDocsTests(unittest.TestCase):
  def setUp(self):
    self.document = REPORT.read_text(encoding="utf-8")

  def test_observations_include_primary_evidence(self):
    self.assertEqual(validate(self.document), [])
    self.assertIn("(performance/results.md)", (ROOT / "docs/README.md").read_text())

  def test_missing_and_duplicate_rows_are_rejected(self):
    row = next(line for line in self.document.splitlines() if line.startswith("| [Small text PDF]"))
    self.assertTrue(validate(self.document.replace(row, "", 1)))
    self.assertTrue(validate(self.document + "\n" + row))

  def test_invalid_evidence_and_measurement_are_rejected(self):
    self.assertTrue(validate(self.document.replace("https://github.com/PDF-magic/opener/actions/runs/", "https://example.invalid/", 1)))
    self.assertTrue(validate(self.document.replace("78.670 ms", "0 ms", 1)))


if __name__ == "__main__":
  unittest.main()
