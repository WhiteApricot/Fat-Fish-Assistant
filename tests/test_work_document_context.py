import unittest

from fat_fish.work.context import artifact_excerpt


class WorkDocumentContext(unittest.TestCase):
    def test_only_matching_safe_excerpt(self):
        artifact = dict(filename="report.docx", artifact_id="one", size=500, sha256="a" * 64)
        stored = dict(artifact, path="artifact.bin")
        result = dict(artifact=artifact, file_excerpt="会议记录")
        self.assertEqual("会议记录", artifact_excerpt(result, stored))
        self.assertEqual("", artifact_excerpt(result, dict(stored, artifact_id="two")))
        for value in ("password=demo", "x" * 601, "a\x00b", None):
            self.assertEqual("", artifact_excerpt(dict(result, file_excerpt=value), stored))
