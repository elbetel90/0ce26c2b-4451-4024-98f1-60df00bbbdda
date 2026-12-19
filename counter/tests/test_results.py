"""counter.world.unwrap reads any world result, whatever the tool."""

import unittest

from counter.tests.support import envelope, outage, refused
from counter.world import ToolError, unwrap


class ThreeLayersTest(unittest.TestCase):
    def test_the_result_is_the_response_inside_the_call_record(self):
        self.assertEqual(unwrap(envelope({"thing": {"id": "X-1"}}, "things_get")), {"thing": {"id": "X-1"}})

    def test_a_list_response_is_returned_as_it_is(self):
        self.assertEqual(unwrap(envelope([{"id": "A"}, {"id": "B"}], "things_find")), [{"id": "A"}, {"id": "B"}])

    def test_status_error_is_a_refusal_although_ok_is_true(self):
        value = unwrap(refused("thing_unknown", "things_get"))
        self.assertTrue(value["refused"])
        self.assertEqual(value["error"], "thing_unknown")

    def test_an_outage_in_a_call_record_raises_503(self):
        with self.assertRaises(ToolError) as caught:
            unwrap(outage("messages_send"))
        self.assertEqual(caught.exception.status, 503)

    def test_unwrapping_twice_is_harmless(self):
        once = unwrap(envelope({"thing": {"id": "X-1"}}))
        self.assertEqual(unwrap(once), once)


class OtherFormsTest(unittest.TestCase):
    def test_data_without_a_call_record_is_the_result(self):
        self.assertEqual(unwrap({"ok": True, "error": None, "grade": None, "data": {"thing": 1}}), {"thing": 1})

    def test_ok_false_is_a_refusal_with_its_code(self):
        value = unwrap({"ok": False, "data": None, "grade": None,
                        "error": {"code": "over_limit", "message": "too much"}})
        self.assertTrue(value["refused"])
        self.assertEqual(value["error"], "over_limit")

    def test_ok_false_outage_and_a_bare_503_raise(self):
        for value in ({"ok": False, "data": None, "grade": None,
                       "error": {"code": "service_unavailable", "message": "try again", "status": 503}},
                      {"error": "service_unavailable", "status": 503}):
            with self.assertRaises(ToolError) as caught:
                unwrap(value)
            self.assertEqual(caught.exception.status, 503)


if __name__ == "__main__":
    unittest.main()
