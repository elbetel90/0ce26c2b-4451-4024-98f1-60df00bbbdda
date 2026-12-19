"""Builders for the world's real result form. Every tool answers in three layers:

    {"ok": true, "error": null, "grade": null,
     "data": {"status": "ok", "replayed": false, "tool": <name>, "response": <result>}}

A failure still says ok true: data.status is "error" and the response is
{"error": <code>}. An outage is that with the code service_unavailable.
"""


def envelope(response, tool="any_tool", status="ok"):
    return {"ok": True, "error": None, "grade": None,
            "data": {"status": status, "replayed": False, "tool": tool, "response": response}}


def refused(code, tool="any_tool"):
    return envelope({"error": code}, tool, "error")


def outage(tool="any_tool"):
    return refused("service_unavailable", tool)
