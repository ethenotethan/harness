"""Isolated loopback host for Portal's opt-in commitment transport qualification.

Uses the production JSON-RPC WebSocket and installed handlers, not a transport mock.
No gateway runtime, outbound delivery adapter, scheduler daemon, or provider is started.
The caller must supply a synthetic home (the live home is refused).
"""
import argparse
import os
from pathlib import Path
import sys


def main(*, prepare=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--home", required=True)
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--seed-ui", action="store_true")
    parser.add_argument("--portal-auth", action="store_true",
                        help="Serve the API adapter's authenticated Portal WebSocket instead")
    args = parser.parse_args()
    home = Path(args.home).expanduser().resolve()
    if home == Path.home() / ".hermes" or "commitment-e2e" not in home.name:
        parser.error("home must be a synthetic directory named commitment-e2e*")
    home.mkdir(parents=True, exist_ok=True)
    os.environ["HERMES_HOME"] = str(home)
    os.environ["HERMES_SKIP_CWD_ENV"] = "1"
    for key in list(os.environ):
        if key.endswith(("API_KEY", "API_BASE", "BASE_URL")):
            os.environ.pop(key)
    os.environ["OPENAI_API_KEY"] = "synthetic-not-a-credential"
    os.environ["OPENAI_BASE_URL"] = "http://127.0.0.1:9/v1"
    (home / "config.yaml").write_text(
        "model:\n  default: synthetic\n  provider: custom\n  base_url: http://127.0.0.1:9/v1\n"
        "  api_key: synthetic-not-a-credential\ndashboard:\n  turn_isolation: false\n"
        "toolsets: []\nagent:\n  max_iterations: 1\n", encoding="utf-8")
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    if prepare is not None:
        prepare(home)
    from fastapi import FastAPI, WebSocket
    from hermes_state import SessionDB
    from tui_gateway.ws import handle_ws
    import uvicorn

    with SessionDB(db_path=home / "state.db") as db:
        for key in ("commitment-source-a", "commitment-source-b"):
            if not db.get_session(key):
                db.create_session(session_id=key, source="desktop", model="synthetic")
                db.append_message(key, "user", "Synthetic commitment source " + key[-1])
    if args.seed_ui:
        from tui_gateway.commitments import CommitmentStore
        store = CommitmentStore(home)
        item = store.capture("commitment-source-a", "Build a verified synthetic timer")
        store.update(item["commitment_id"], item["revision"], {
            "status": "needs_you", "next_actor": "user", "next_action": "Review the timer acceptance tests",
            "completion_criteria": "The timer starts, pauses, and completes with verified tests",
            "revisit_at": None,
        })
    if args.portal_auth:
        import asyncio
        from aiohttp import web
        from gateway.config import PlatformConfig
        from gateway.platforms.api_server import APIServerAdapter

        adapter = APIServerAdapter(PlatformConfig(enabled=True, extra={"key": "synthetic-portal-key"}))
        api = web.Application(middlewares=[adapter._make_profile_prefix_middleware()])
        api.router.add_get("/v1/ws", adapter._handle_ws)
        async def serve():
            runner = web.AppRunner(api)
            await runner.setup()
            try:
                await web.TCPSite(runner, "127.0.0.1", args.port).start()
                print(f"Portal WebSocket listening on {runner.addresses[0][1]}", flush=True)
                await asyncio.Event().wait()
            finally:
                await runner.cleanup()

        asyncio.run(serve())
        return
    app = FastAPI()

    @app.websocket("/v1/ws")
    async def native_socket(ws: WebSocket):
        # Loopback-only fixture. Production auth is outside this feature's scope;
        # the actual production handler owns framing, dispatch and profile scope.
        await handle_ws(ws, operator=True)

    uvicorn.run(app, host="127.0.0.1", port=args.port, log_level="info")


if __name__ == "__main__":
    main()
