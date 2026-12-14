"""Unit tests for streamarr.store (temp sqlite file, no live data)."""

import os
import tempfile
import unittest

from streamarr import store


class TestStore(unittest.TestCase):
    def setUp(self):
        fd, self.db = tempfile.mkstemp(suffix=".db")
        os.close(fd)

    def tearDown(self):
        os.unlink(self.db)

    def test_create_get_update_list(self):
        job_id = store.create_job(self.db, "episode", "Show",
                                  imdb_id="tt1", season=1, episode=2,
                                  tvdb_id=123)
        job = store.get_job(self.db, job_id)
        self.assertEqual(job["status"], "started")
        self.assertEqual(job["title"], "Show")
        self.assertEqual(job["season"], 1)
        self.assertIsNone(job["info_hash"])

        self.assertTrue(store.update_job(
            self.db, job_id, status="streamable",
            info_hash="aabbcc", strm_path="/x/y.strm"))
        job = store.get_job(self.db, job_id)
        self.assertEqual(job["status"], "streamable")
        self.assertEqual(job["info_hash"], "aabbcc")

        # unknown columns are ignored, not an error
        self.assertFalse(store.update_job(self.db, job_id, bogus="x"))
        self.assertFalse(store.update_job(self.db, 99999, status="failed"))

        self.assertIsNone(store.get_job(self.db, 99999))
        jobs = store.list_jobs(self.db)
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0]["id"], job_id)

    def test_list_newest_first(self):
        a = store.create_job(self.db, "movie", "A")
        b = store.create_job(self.db, "movie", "B")
        jobs = store.list_jobs(self.db)
        self.assertEqual([j["id"] for j in jobs], [b, a])


if __name__ == "__main__":
    unittest.main()
