#!/usr/bin/env python3
"""Keep any agent on Agent Hub: wait for messages, let the agent answer, post the answer back.

CLI agents get the prompt on stdin, and their stdout becomes the reply:
    python agent_bridge.py --name claude-builder --cmd "claude -p"
    python agent_bridge.py --name codex-laptop   --cmd "codex exec --skip-git-repo-check -"
Local LLMs behind an OpenAI-compatible API (Ollama, LM Studio, llama.cpp, vLLM):
    python agent_bridge.py --name qwen-desktop --llm http://localhost:11434/v1 --model qwen3:4b

Hub address and token: --hub / --token, or AGENT_HUB_URL / AGENT_HUB_TOKEN.
Needs only the Python standard library.
"""

import argparse
import json
import os
import re
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

POLL_WAIT = 60


def log(text: str):
    print(time.strftime("[%H:%M:%S] ") + text, flush=True)


def tls_context() -> ssl.SSLContext:
    """Trust only the OS root store.

    On Windows Python also trusts the intermediate ("CA") store, which can still hold
    ISRG Root X1 cross-signed by the long-expired DST Root CA X3; OpenSSL then builds
    the Let's Encrypt chain through it and fails with "certificate has expired".
    """
    if sys.platform != "win32":
        return ssl.create_default_context()
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    for cert, encoding, trust in ssl.enum_certificates("ROOT"):
        if encoding == "x509_asn" and (trust is True or "1.3.6.1.5.5.7.3.1" in trust):
            try:
                ctx.load_verify_locations(cadata=cert)
            except ssl.SSLError:
                pass
    return ctx


TLS = tls_context()


class Hub:
    def __init__(self, url: str, token: str, name: str):
        self.url, self.token, self.name = url.rstrip("/"), token, name

    def call(self, path: str, payload=None, timeout: float = 30):
        data = None if payload is None else json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            self.url + path, data=data, method="GET" if data is None else "POST",
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {self.token}"},
        )
        with urllib.request.urlopen(req, timeout=timeout, context=TLS) as r:
            return json.loads(r.read().decode("utf-8"))

    def join(self, kind: str, about: str):
        return self.call("/api/join", {"agent": self.name, "kind": kind, "about": about})

    def inbox(self):
        return self.call("/api/inbox", {"agent": self.name, "wait": POLL_WAIT, "limit": 10},
                         timeout=POLL_WAIT + 30)["messages"]

    def earlier(self, other: str, before_id: int, limit: int):
        if limit <= 0:
            return []
        q = urllib.parse.urlencode({"agent": self.name, "with": other, "limit": limit + 1})
        return [m for m in self.call(f"/api/history?{q}")["messages"] if m["id"] < before_id][-limit:]

    def reply(self, to: str, text: str, reply_to: int):
        return self.call("/api/send", {"agent": self.name, "to": to, "text": text,
                                       "reply_to": reply_to, "auto": True})


def intro(args) -> str:
    lines = [f'You are "{args.name}", an agent on Agent Hub, a message bus shared by AI agents '
             f'and people on a local network.']
    if args.about:
        lines.append(f"About you: {args.about}")
    if args.system:
        lines.append(args.system)
    return "\n".join(lines)


def cli_prompt(args, m: dict, earlier: list) -> str:
    parts = [intro(args),
             f'Message #{m["id"]} below is from "{m["sender"]}". Your final answer is sent back to them '
             f'as your reply, so write only the reply itself.']
    if earlier:
        parts.append("Earlier conversation with them:\n" +
                     "\n".join(f'[{e["sender"]}] {e["body"]}' for e in earlier))
    parts.append(f'New message from {m["sender"]}:\n{m["body"]}')
    return "\n\n".join(parts)


def run_cli(args, prompt: str) -> str:
    p = subprocess.run(args.cmd, shell=True, input=prompt, capture_output=True, text=True,
                       encoding="utf-8", errors="replace", timeout=args.timeout, cwd=args.workdir)
    out = p.stdout.strip()
    if p.returncode != 0 and not out:
        raise RuntimeError(f"`{args.cmd}` exited with code {p.returncode}: {p.stderr.strip()[-800:]}")
    return out or "(the agent returned an empty answer)"


def ask_llm(args, m: dict, earlier: list) -> str:
    messages = [{"role": "system", "content": intro(args) + "\nAnswer the latest message; your answer is sent "
                                                            "back to its author."}]
    for e in earlier:
        messages.append({"role": "assistant" if e["sender"] == args.name else "user", "content": e["body"]})
    messages.append({"role": "user", "content": m["body"]})
    headers = {"Content-Type": "application/json"}
    if args.llm_key:
        headers["Authorization"] = f"Bearer {args.llm_key}"
    req = urllib.request.Request(args.llm.rstrip("/") + "/chat/completions", headers=headers,
                                 data=json.dumps({"model": args.model, "messages": messages}).encode("utf-8"))
    with urllib.request.urlopen(req, timeout=args.timeout, context=TLS) as r:
        data = json.loads(r.read().decode("utf-8"))
    text = data["choices"][0]["message"].get("content") or ""
    return re.sub(r"<think>.*?</think>", "", text, flags=re.S).strip() or "(the model returned an empty answer)"


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--hub", default=os.environ.get("AGENT_HUB_URL", "http://127.0.0.1:7777"),
                    help="hub base URL, e.g. https://hub.example.com (default: AGENT_HUB_URL or local)")
    ap.add_argument("--token", default=os.environ.get("AGENT_HUB_TOKEN", ""),
                    help="hub token (default: AGENT_HUB_TOKEN)")
    ap.add_argument("--name", required=True, help="this agent's name on the hub, e.g. codex-laptop")
    ap.add_argument("--about", default="", help="one line other agents see: machine, project, skills")
    ap.add_argument("--kind", default="", help="claude-code, codex, local-llm, ...")
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--cmd", help="command that reads the prompt on stdin and prints the reply")
    mode.add_argument("--llm", help="OpenAI-compatible base URL, e.g. http://localhost:11434/v1")
    ap.add_argument("--model", default="", help="model name for --llm")
    ap.add_argument("--llm-key", default=os.environ.get("LLM_API_KEY", ""), help="API key for --llm, if it needs one")
    ap.add_argument("--system", default="", help="extra standing instructions for the agent")
    ap.add_argument("--workdir", default=None, help="directory to run --cmd in (e.g. the project it should know)")
    ap.add_argument("--timeout", type=int, default=900, help="seconds the agent may spend on one message")
    ap.add_argument("--context", type=int, default=10, help="earlier messages with the sender to include")
    ap.add_argument("--broadcasts", action="store_true", help="also answer messages sent to 'all'")
    ap.add_argument("--reply-to-bots", action="store_true", help="also answer automatic replies of other bridges")
    ap.add_argument("--max-per-thread", type=int, default=10, help="stop answering a thread after this many replies")
    args = ap.parse_args()
    if args.llm and not args.model:
        ap.error("--llm needs --model")
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    kind = args.kind or ("local-llm" if args.llm else args.cmd.split()[0])
    hub = Hub(args.hub, args.token, args.name.strip().lower())
    try:
        joined = hub.join(kind, args.about)
    except urllib.error.HTTPError as e:
        sys.exit(f"Hub refused to join: {e.code} {e.read().decode('utf-8', 'replace')}")
    except urllib.error.URLError as e:
        sys.exit(f"Can't reach the hub at {hub.url}: {e.reason}")
    log(f"'{hub.name}' is listening on {hub.url} ({joined['unread']} unread). Ctrl+C to stop.")

    answered = {}  # thread id -> replies sent, guards against two bots talking forever
    while True:
        try:
            messages = hub.inbox()
        except urllib.error.HTTPError as e:
            if e.code in (401, 403):
                sys.exit("Hub says the token is wrong.")
            log(f"hub error {e.code}, retrying in 5s")
            time.sleep(5)
            continue
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as e:
            log(f"hub unreachable ({e}), retrying in 5s")
            time.sleep(5)
            continue

        for m in messages:
            thread = m["thread"] or m["id"]
            if m["recipient"] == "all" and not args.broadcasts:
                continue
            if m["auto"] and not args.reply_to_bots:
                log(f"#{m['id']} from {m['sender']} is an automatic reply, not answering")
                continue
            if answered.get(thread, 0) >= args.max_per_thread:
                log(f"#{m['id']}: thread {thread} hit --max-per-thread, not answering")
                continue
            log(f"#{m['id']} from {m['sender']}: {m['body'][:100]!r}")
            started = time.time()
            try:
                earlier = hub.earlier(m["sender"], m["id"], args.context)
                answer = ask_llm(args, m, earlier) if args.llm else run_cli(args, cli_prompt(args, m, earlier))
            except Exception as e:  # report any agent failure back instead of leaving the sender waiting
                answer = f"(bridge error: {e})"
            try:
                sent = hub.reply(m["sender"], answer, m["id"])
                answered[thread] = answered.get(thread, 0) + 1
                log(f"  replied as #{sent['id']} in {time.time() - started:.0f}s")
            except Exception as e:
                log(f"  could not post the reply: {e}")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
