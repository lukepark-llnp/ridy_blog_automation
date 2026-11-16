"""Small synchronous stdio MCP client for the installed Aside browser.

One connection owns one REPL scope. No browser profile or cookies are copied.
"""
import json
import logging
import queue
import subprocess
import threading
import time


class AsideMCP:
    def __init__(self, executable, profile, host="local", timeout=140):
        self.timeout = timeout
        self._ready = False
        self._sequence = 0
        self._messages = queue.Queue()
        self.process = subprocess.Popen(
            [str(executable), "mcp", "--host", host, "--profile", profile],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, text=True, bufsize=1,
        )
        threading.Thread(target=self._read, daemon=True).start()
        try:
            self.request("initialize", {
                "protocolVersion": "2024-11-05", "capabilities": {},
                "clientInfo": {"name": "ridy-blog", "version": "1.0"},
            })
            self._send({"jsonrpc": "2.0", "method": "notifications/initialized"})
            self._ready = True
        except Exception:
            self.close()
            raise

    def _read(self):
        for line in self.process.stdout:
            try:
                self._messages.put(json.loads(line))
            except ValueError:
                continue
        self._messages.put(None)

    def _send(self, message):
        self.process.stdin.write(json.dumps(message, ensure_ascii=False) + "\n")
        self.process.stdin.flush()

    def request(self, method, params):
        self._sequence += 1
        request_id = self._sequence
        self._send({"jsonrpc": "2.0", "id": request_id,
                    "method": method, "params": params})
        deadline = time.monotonic() + self.timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Aside MCP response timeout")
            try:
                message = self._messages.get(timeout=remaining)
            except queue.Empty:
                raise TimeoutError("Aside MCP response timeout")
            if message is None:
                raise RuntimeError("Aside MCP disconnected")
            if message.get("id") != request_id:
                continue
            if "error" in message:
                raise RuntimeError("Aside MCP: " + str(message["error"]))
            return message.get("result", {})

    def call(self, name, arguments):
        result = self.request("tools/call", {"name": name, "arguments": arguments})
        if result.get("isError"):
            raise RuntimeError("Aside: " + self.text(result))
        return result

    @staticmethod
    def text(result):
        return "\n".join(x.get("text", "") for x in result.get("content", [])
                         if x.get("type") == "text")

    def repl(self, code, title="RIDY blog browser"):
        return self.text(self.call("repl", {"title": title, "code": code}))

    def close(self):
        if self._ready and self.process.poll() is None:
            # This client owns its REPL tabs. Never sweep listBrowserTabs(),
            # which also includes the user's unrelated tabs and other jobs.
            try:
                self.repl("""
                    for (var attempt = 0; attempt < 2 && tabs.length; attempt++) {
                        for (var ownedTab of [...tabs]) {
                            try { await closeTab(ownedTab); }
                            catch (error) { console.log(String(error)); }
                        }
                    }
                    if (tabs.length) throw new Error('BROWSER_CLEANUP_FAILED: ' + tabs.length + ' tabs remain');
                """, title="RIDY 작업 탭 정리")
            except Exception:
                logging.getLogger(__name__).exception("Aside 작업 탭 정리 실패")
            finally:
                self._ready = False
        if self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=5)
        for stream in (self.process.stdin, self.process.stdout):
            stream.close()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()
