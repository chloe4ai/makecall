import time

import pytest
from starlette.websockets import WebSocketDisconnect

CALL = {"to": "(415) 555-0100", "task": "Ask if they are open on Sunday.", "on_behalf_of": "Chloe"}


def wait_done(h, call_id, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        call = h.client.get(f"/v1/calls/{call_id}", headers=h.headers).json()
        if call["done"]:
            return call
        time.sleep(0.02)
    raise AssertionError(f"call not done: {call}")


def place(h, **overrides):
    r = h.client.post("/v1/calls", json={**CALL, **overrides}, headers=h.headers)
    assert r.status_code == 201, r.text
    return r.json()


def relay_params(h, call_id):
    row = h.service.db.get_call(call_id)
    return f"/twilio/relay?call_id={call_id}&token={row['relay_token']}"


def status(h, call_id, value):
    row = h.service.db.get_call(call_id)
    return h.client.post(
        f"/twilio/status?call_id={call_id}&token={row['relay_token']}",
        data={"CallStatus": value, "CallSid": row["twilio_sid"]},
        headers={"X-Twilio-Signature": "sig"},
    )


def test_requires_api_key(harness):
    assert harness.client.post("/v1/calls", json=CALL).status_code == 401
    assert harness.client.post("/v1/calls", json=CALL, headers={"X-API-Key": "mc_nope"}).status_code == 401
    assert harness.client.get("/v1/calls", headers={"Authorization": "Bearer mc_nope"}).status_code == 401


def test_place_call_dials_with_relay_twiml(harness):
    call = place(harness)
    assert call["status"] == "initiated" and call["to_number"] == "+14155550100"
    assert "relay_token" not in call
    placed = harness.telephony.placed[0]
    assert placed["to"] == "+14155550100" and placed["from_"] == "+14155550000"
    assert "wss://makecall.test/twilio/relay?call_id=" in placed["twiml"]
    assert 'language="en-US"' in placed["twiml"]
    assert placed["status_callback"].startswith("https://makecall.test/twilio/status?call_id=")
    assert placed["time_limit_s"] == 600


def test_rejected_number_is_not_dialed(harness):
    r = harness.client.post("/v1/calls", json={**CALL, "to": "+1 900 555 0100"}, headers=harness.headers)
    assert r.status_code == 422 and "premium" in r.json()["error"]
    assert harness.telephony.placed == []


def test_daily_limit(harness):
    for _ in range(3):
        place(harness)
    r = harness.client.post("/v1/calls", json=CALL, headers=harness.headers)
    assert r.status_code == 429


def test_twilio_failure_marks_call_failed(harness):
    harness.telephony.fail_with = RuntimeError("unverified number")
    r = harness.client.post("/v1/calls", json=CALL, headers=harness.headers)
    assert r.status_code == 502
    call = harness.client.get("/v1/calls", headers=harness.headers).json()[0]
    done = wait_done(harness, call["id"])
    assert done["status"] == "failed" and "unverified number" in done["outcome"]["summary"]


def test_calls_are_private_to_their_key(harness):
    call = place(harness)
    _, other = harness.service.db.create_key("other")
    r = harness.client.get(f"/v1/calls/{call['id']}", headers={"X-API-Key": other})
    assert r.status_code == 404


def test_full_call(harness):
    harness.script.append([
        [("text", "Hi, I'm an AI assistant calling for Chloe. Are you open Sunday?")],
        [("text", "Thank you, goodbye."), ("tool", "end_call", {"result": "completed", "note": "Open Sunday 10 to 4."})],
    ])
    call = place(harness)
    status(harness, call["id"], "in-progress")

    with harness.client.websocket_connect(relay_params(harness, call["id"])) as ws:
        ws.send_json({"type": "setup", "callSid": "CA1"})
        ws.send_json({"type": "prompt", "voicePrompt": "Hello, Luigi's.", "last": True})
        tokens = []
        while True:
            msg = ws.receive_json()
            assert msg["type"] == "text"
            if msg["last"]:
                break
            tokens.append(msg["token"])
        assert "".join(tokens).strip().startswith("Hi, I'm an AI assistant")

        ws.send_json({"type": "prompt", "voicePrompt": "Yes, ten to four.", "last": True})
        msgs = []
        while not msgs or msgs[-1]["type"] != "end":
            msgs.append(ws.receive_json())
        assert '"result": "completed"' in msgs[-1]["handoffData"]

    status(harness, call["id"], "completed")
    done = wait_done(harness, call["id"])
    roles = [e["role"] for e in done["transcript"]]
    assert roles.count("callee") == 2 and roles.count("agent") == 2
    assert done["outcome"]["summary"] == "Fake summary."
    assert done["outcome"]["assistant_note"] == "Open Sunday 10 to 4."
    assert harness.summarizer.calls[0]["end_args"]["result"] == "completed"


def test_press_keys_and_wait(harness):
    harness.script.append([
        [("tool", "press_keys", {"digits": "2"})],
        [("tool", "wait", {})],
    ])
    call = place(harness)
    with harness.client.websocket_connect(relay_params(harness, call["id"])) as ws:
        ws.send_json({"type": "setup"})
        ws.send_json({"type": "prompt", "voicePrompt": "For hours, press 2.", "last": True})
        assert ws.receive_json() == {"type": "sendDigits", "digits": "2"}
        ws.send_json({"type": "prompt", "voicePrompt": "Please hold.", "last": True})
        ws.send_json({"type": "dtmf", "digit": "5"})
    llm = harness.llms[0]
    second = llm.requests[1][-1]["content"]
    assert second[0]["type"] == "tool_result" and second[0]["content"] == "sent 2"


def test_status_finalizes_unanswered_call_without_llm(harness):
    call = place(harness)
    status(harness, call["id"], "no-answer")
    done = wait_done(harness, call["id"])
    assert done["outcome"]["result"] == "not_completed"
    assert "Nobody answered" in done["outcome"]["summary"]
    assert harness.summarizer.calls == []


def test_relay_rejects_bad_token(harness):
    call = place(harness)
    with pytest.raises(WebSocketDisconnect):
        with harness.client.websocket_connect(f"/twilio/relay?call_id={call['id']}&token=wrong") as ws:
            ws.receive_json()


def test_bad_twilio_signature(harness):
    call = place(harness)
    harness.telephony.signatures_valid = False
    assert status(harness, call["id"], "completed").status_code == 403


MCP_HEADERS = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}


def mcp(h, method, params=None, key=True):
    headers = dict(MCP_HEADERS)
    if key:
        headers |= h.headers
    body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}
    return h.client.post("/mcp", json=body, headers=headers)


def test_mcp_requires_key(harness):
    assert mcp(harness, "tools/list", key=False).status_code == 401


def test_mcp_lists_and_places_calls(harness):
    init = mcp(harness, "initialize", {
        "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"},
    })
    assert init.status_code == 200, init.text
    tools = mcp(harness, "tools/list").json()["result"]["tools"]
    assert {t["name"] for t in tools} == {"place_call", "get_call", "wait_for_call", "list_calls", "hang_up"}

    r = mcp(harness, "tools/call", {"name": "place_call", "arguments": {"to": "+14155550100", "task": "Ask hours."}})
    assert r.status_code == 200, r.text
    text = r.json()["result"]["content"][0]["text"]
    assert '"status": "initiated"' in text
    assert len(harness.telephony.placed) == 1
