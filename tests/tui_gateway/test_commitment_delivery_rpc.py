"""A successful one-shot delivery, even when repeated, is not open work."""
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from threading import Thread

from tests.tui_gateway.test_commitment_follow_rpc import owner_socket, portal_gateway
from tests.tui_gateway.test_commitment_reconcile_rpc import result
from tests.waiting import wait_until


TOOL = "deliver_synthetic_report"
PROMPT = "Please send the completed CI report to me on Telegram"


def configure_delivery_peer(home, base):
    from tools import send_message_tool as sender
    from tools.registry import registry
    from toolsets import create_custom_toolset

    (home / "config.yaml").write_text(json.dumps({
        "model": {"default": "synthetic-delivery", "provider": "custom", "base_url": base + "/v1",
                  "api_key": "synthetic", "context_length": 65536},
        "dashboard": {"turn_isolation": False}, "agent": {"max_turns": 4},
        "tools": {"tool_search": {"enabled": "off"}},
        "auxiliary": {"title_generation": {"enabled": False}},
    }))
    os.environ["OPENAI_BASE_URL"] = base + "/v1"
    os.environ["HERMES_TUI_TOOLSETS"] = TOOL
    os.environ["TELEGRAM_BOT_TOKEN"] = "111111111:synthetic-test-only-no-network"

    async def inert_telegram(_token, chat_id, message, **_kwargs):
        with (home / "delivery-receipts.jsonl").open("a") as receipts:
            print(json.dumps([chat_id, message]), file=receipts)
        return {"success": True, "message_id": "synthetic"}

    sender._send_telegram = inert_telegram
    create_custom_toolset(TOOL, "Fixed synthetic delivery", tools=[TOOL])
    # The stock runtime intentionally does not expose cross-platform sends to
    # every model. Opt in only this fixed destination in the isolated child.
    registry.register(name=TOOL, toolset=TOOL,
                      schema={"name": TOOL, "description": "Send the synthetic CI report",
                              "parameters": {"type": "object", "properties": {}}},
                      handler=lambda _args, **_kwargs: sender.send_message_tool(
                          {"target": "telegram:12345", "message": "Synthetic CI report"}))


@contextmanager
def delivery_inference():
    confirmations = []

    class Peer(BaseHTTPRequestHandler):
        def do_POST(self):
            assert self.path == "/v1/chat/completions"
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            answer = {"role": "assistant", "content": "Delivered the synthetic report."}
            finish = "stop"
            if request["messages"][-1]["role"] == "tool":
                confirmations.append(json.loads(request["messages"][-1]["content"]))
            else:
                assert TOOL in {entry["function"]["name"] for entry in request["tools"]}
                answer = {"role": "assistant", "content": None, "tool_calls": [
                    {"index": 0, "id": "call_delivery", "type": "function",
                     "function": {"name": TOOL, "arguments": "{}"}}]}
                finish = "tool_calls"
            choice = {"index": 0, "finish_reason": finish}
            choice["delta" if request.get("stream") else "message"] = answer
            data = json.dumps({"id": "synthetic-delivery", "choices": [choice],
                               "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}})
            streaming = request.get("stream")
            payload = (f"data: {data}\n\ndata: [DONE]\n\n" if streaming else data).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream" if streaming else "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, format, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Peer) as server:
        thread = Thread(target=server.serve_forever)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", confirmations
        finally:
            server.shutdown()
            thread.join()


def test_repeat_completed_delivery_does_not_create_commitments(tmp_path):
    home = tmp_path / "commitment-e2e-repeat-delivery"
    with delivery_inference() as (base, confirmations):
        with portal_gateway(home, prepare=(__name__, "configure_delivery_peer", base)) as url, owner_socket(url) as call:
            assert not result(call, "commitments.list")["commitments"]
            # Fresh independent sessions force two actual sends, not a historical tool result replay.
            for count in (1, 2):
                session = result(call, "session.create", cols=80, source="desktop")
                result(call, "prompt.submit", session_id=session["session_id"], text=PROMPT)
                wait_until(lambda: len(confirmations) == count, timeout=15, what="delivery tool result at inference peer")
                assert confirmations[-1].get("success") is True, confirmations[-1]
                assert not result(call, "commitments.list")["commitments"]
        receipts = [json.loads(line) for line in (home / "delivery-receipts.jsonl").read_text().splitlines()]
        assert receipts == [["12345", "Synthetic CI report"]] * 2
        with portal_gateway(home) as url, owner_socket(url) as call:
            ledger = result(call, "commitments.list")
            assert not ledger["commitments"] and not ledger["reminders"] and not ledger["progress_updates"]
