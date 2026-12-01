"""Bounded JSON-RPC client shared by the adapter acceptance tests."""

import json
import queue
import threading
import time

MAX_MESSAGE = 8_388_608


def require(condition, detail):
    if not condition:
        raise AssertionError(detail)


class MCPClient:
    def __init__(self, process, evidence, timeout):
        self.process, self.evidence, self.timeout = process, evidence, timeout
        self.sequence = 0
        self.queue = queue.Queue(maxsize=1024)
        self.failure = None
        self.reader = threading.Thread(target=self.read, daemon=True)
        self.reader.start()

    def read(self):
        try:
            while True:
                line = self.process.stdout.readline(MAX_MESSAGE + 1)
                if not line:
                    raise EOFError("MCP server stdout closed")
                require(len(line.encode()) <= MAX_MESSAGE, "MCP message exceeded acceptance bound")
                self.queue.put_nowait(json.loads(line))
        except Exception as error:
            self.failure = error

    def send(self, method, params, notification=False, timeout=None):
        self.sequence += 1
        message = {"jsonrpc": "2.0", "method": method, "params": params}
        if not notification:
            message["id"] = self.sequence
        self.process.stdin.write(json.dumps(message) + "\n")
        self.process.stdin.flush()
        if notification:
            return
        deadline = time.monotonic() + (timeout or self.timeout)
        while time.monotonic() < deadline:
            try:
                response = self.queue.get(timeout=min(0.1, max(0.01, deadline - time.monotonic())))
            except queue.Empty:
                if self.failure:
                    raise self.failure
                continue
            if response.get("id") != message["id"]:
                require("method" in response and "id" not in response, "Unexpected MCP response/request")
                continue
            self.evidence.write(json.dumps({"request": message, "response": response}) + "\n")
            self.evidence.flush()
            require(self.evidence.tell() <= 32 * 1024 * 1024, "Protocol evidence exceeded acceptance bound")
            require("error" not in response, response)
            return response["result"]
        raise TimeoutError(method + "; result unknown, no write retry")

    def initialize(self):
        self.send("initialize", {"protocolVersion": "2025-11-25", "capabilities": {},
                                "clientInfo": {"name": "codex-acceptance", "version": "1"}})
        self.send("notifications/initialized", {}, notification=True)
        return self.list_tools()

    def list_tools(self):
        catalog, cursor, seen = {}, None, set()
        for _ in range(100):
            page = self.send("tools/list", {"cursor": cursor} if cursor else {})
            for tool in page["tools"]:
                require(tool["name"] not in catalog, "Duplicate catalog tool")
                catalog[tool["name"]] = tool
            cursor = page.get("nextCursor")
            if not cursor:
                return catalog
            require(cursor not in seen, "Cyclic tool catalog")
            seen.add(cursor)
        raise RuntimeError("Unbounded tool catalog")

