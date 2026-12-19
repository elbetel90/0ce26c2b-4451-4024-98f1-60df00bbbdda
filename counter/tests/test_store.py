"""counter.store.Store remembers every effect once, across processes and versions."""

import os
import shutil
import tempfile
import unittest

from counter.store import Store


class StoreTest(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.mkdtemp()
        self.path = os.path.join(self.folder, "state.sqlite")

    def tearDown(self):
        shutil.rmtree(self.folder, ignore_errors=True)

    def test_an_effect_is_recorded_once_per_key(self):
        store = Store(self.path)
        first = store.add_effect("key-1", 1500, "refund", {"id": "X-1"})
        again = store.add_effect("key-1", 9900, "refund", {"id": "X-1"})
        self.assertEqual(again["amount_cents"], 1500)
        self.assertEqual(first["idempotency_key"], "key-1")

    def test_a_new_store_on_the_same_file_sees_earlier_effects(self):
        Store(self.path).add_effect("key-2", 700, "fee", {})
        later = Store(self.path)
        self.assertEqual(later.effect("key-2")["amount_cents"], 700)
        self.assertIsNone(later.effect("key-3"))

    def test_the_store_works_in_memory_too(self):
        store = Store()
        store.add_effect("key-4", 100, "fee", {})
        self.assertEqual(store.effect("key-4")["action"], "fee")


if __name__ == "__main__":
    unittest.main()
