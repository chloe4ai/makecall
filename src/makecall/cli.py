"""makecall command line.

  makecall serve                      run the server
  makecall keys create NAME           mint an API key (shown once)
  makecall keys list | revoke KEY_ID
  makecall simulate --task "..."      rehearse a call in the terminal; you play the other side
  makecall call +1415... "task"       place a call through a running server and wait for the report
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time


def _cmd_serve(args) -> None:
    import uvicorn

    from .api import create_app

    uvicorn.run(create_app(), host=args.host, port=args.port, proxy_headers=True, forwarded_allow_ips="*")


def _cmd_keys(args) -> None:
    from .config import Settings
    from .db import DB

    db = DB(Settings.from_env().db_path)
    if args.keys_cmd == "create":
        key_id, raw = db.create_key(args.name)
        print(f"key id:  {key_id}\napi key: {raw}\n\nStore the key now; it is not shown again.")
    elif args.keys_cmd == "list":
        for k in db.list_keys():
            state = "revoked" if k["revoked_at"] else "active"
            print(f"{k['id']}  {k['name']:<20} {state}  created {time.strftime('%Y-%m-%d', time.localtime(k['created_at']))}")
    elif args.keys_cmd == "revoke":
        print("revoked" if db.revoke_key(args.key_id) else "no such active key")


async def _simulate(args) -> None:
    import anthropic

    from .agent import AnthropicLLM, CallAgent
    from .config import Settings
    from .prompts import call_system_prompt

    settings = Settings.from_env()
    agent = CallAgent(
        AnthropicLLM(anthropic.AsyncAnthropic(), args.model or settings.model, settings.effort),
        call_system_prompt(
            task=args.task,
            context=args.context,
            language=args.language,
            on_behalf_of=args.on_behalf_of,
            timezone=settings.timezone,
        ),
    )
    print("You are the person who picked up. Type what you say; empty line = stay silent; ")
    print("/press 1 = press a key; /quit = hang up.\n")
    agent.note("call connected")

    async def out(token: str) -> None:
        print(token, end="", flush=True)

    loop = asyncio.get_running_loop()
    heard: str | None = await loop.run_in_executor(None, input, "them> ")
    while True:
        if heard is not None and heard.strip() == "/quit":
            print("[you hung up]")
            return
        if heard is not None and heard.startswith("/press "):
            agent.note(f"the other side pressed {heard[7:].strip()}")
            heard = None
        elif heard is not None and not heard.strip():
            heard = None
        print("agent> ", end="", flush=True)
        result = await agent.respond(heard, out)
        print()
        for action in result.actions:
            if action.kind != "end_call":
                print(f"   [{action.kind} {json.dumps(action.args, ensure_ascii=False) if action.args else ''}]")
        if result.end:
            print(f"\n[agent hung up: {result.end.args['result']}]\n{result.end.args['note']}")
            return
        heard = await loop.run_in_executor(None, input, "them> ")


def _cmd_call(args) -> None:
    import httpx

    base = os.environ.get("MAKECALL_URL", "http://localhost:8000").rstrip("/")
    key = os.environ.get("MAKECALL_API_KEY", "")
    if not key:
        sys.exit("set MAKECALL_API_KEY (and MAKECALL_URL if the server is not on localhost:8000)")
    headers = {"Authorization": f"Bearer {key}"}
    body = {"to": args.to, "task": args.task, "language": args.language}
    if args.context:
        body["context"] = args.context
    if args.on_behalf_of:
        body["on_behalf_of"] = args.on_behalf_of
    with httpx.Client(base_url=base, headers=headers, timeout=150) as http:
        r = http.post("/v1/calls", json=body)
        if r.status_code >= 400:
            sys.exit(f"{r.status_code}: {r.text}")
        call = r.json()
        print(f"{call['id']}  dialing {call['to_number']} ...")
        last_status = None
        while not call["done"]:
            call = http.get(f"/v1/calls/{call['id']}", params={"wait": 20}).json()
            if call["status"] != last_status:
                print(f"  status: {call['status']}")
                last_status = call["status"]
        out = call["outcome"] or {}
        print(f"\nresult: {out.get('result')}\n\n{out.get('summary', '')}")
        for fact in out.get("key_facts", []):
            print(f"  - {fact}")
        for item in out.get("follow_ups", []):
            print(f"  todo: {item}")


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(prog="makecall")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("serve", help="run the server")
    s.add_argument("--host", default="0.0.0.0")
    s.add_argument("--port", type=int, default=int(os.environ.get("PORT", "8000")))
    s.set_defaults(func=_cmd_serve)

    k = sub.add_parser("keys", help="manage API keys")
    ksub = k.add_subparsers(dest="keys_cmd", required=True)
    kc = ksub.add_parser("create")
    kc.add_argument("name")
    ksub.add_parser("list")
    kr = ksub.add_parser("revoke")
    kr.add_argument("key_id")
    k.set_defaults(func=_cmd_keys)

    for name, helptext in (("simulate", "rehearse a call in the terminal"), ("call", "place a real call")):
        c = sub.add_parser(name, help=helptext)
        if name == "call":
            c.add_argument("to")
            c.add_argument("task")
        else:
            c.add_argument("--task", required=True)
            c.add_argument("--model", help="override MAKECALL_MODEL")
        c.add_argument("--context")
        c.add_argument("--language", default="en-US", choices=["en-US", "zh-CN"])
        c.add_argument("--on-behalf-of", dest="on_behalf_of")
        c.set_defaults(func=(lambda a: asyncio.run(_simulate(a))) if name == "simulate" else _cmd_call)

    args = p.parse_args(argv)
    args.func(args)


if __name__ == "__main__":
    main()
