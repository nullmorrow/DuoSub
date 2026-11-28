"""S7 JVM fixture: the real S4 server and fake backend, with reversible edits."""
from pathlib import Path
import json
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "src"))
from tests.test_tablet_server import FakeBackend
from subkit.remote.pairing import PairingStore
from subkit.remote.protocol import SubtitleSnapshot
from subkit.remote.server import TabletServer


class WatchBackend(FakeBackend):
    def __init__(self, root):
        super().__init__(root)
        self.text = "original"
        self.history = []
        self.split = False
        self.reading = None

    def call(self, action, params, *, timeout):
        if action == "subtitle":
            return SubtitleSnapshot(self.revision, "[Script Info]\nTitle: " + self.text,
                                    (1920, 1080), {"0": {"member": "m1", "group": "g1",
                                    "lane": "original", "kind": "text"}}, ())
        if action == "group":
            result = super().call(action, params, timeout=timeout)
            result["texts"]["original"] = self.text
            result["members"] = [{"id": "m1", "lane": "original", "text": self.text}]
            result["split"] = self.split
            result["reading"] = self.reading
            result["memo_edits"] = self.memo_edits
            return result
        if action == "reading_candidates":
            return {"a": params["a"], "b": params["b"], "candidates": ["げん"],
                    "scope": {"text": "元声", "spans": [{"a": 0, "b": 1}, {"a": 1, "b": 2}]},
                    "ranges": {"next": {"a": 0, "b": 2, "candidates": ["げんせい"]}}}
        if action == "ops":
            op, args = params["op"], params["args"]
            if op == "undo":
                self.text, self.split = self.history.pop()
            else:
                self.history.append((self.text, self.split))
                if op == "edit_text":
                    assert args["member"] == "m1" and args["lane"] == "original"
                    self.text = args["text"]
                elif op == "split":
                    assert args["jp_at"] == 1 and args["cn_at"] == 0
                    self.split = True
                elif op == "set_reading":
                    assert args["member"] == "m1"
                    assert args["a"] == 0 and args["b"] == 2
                    assert args["reading"] == "gensei" and args["typed"] is True
                    assert args["scope"] == "episode"
                    self.reading = args
                else:
                    raise AssertionError(op)
        return super().call(action, params, timeout=timeout)


root = Path(tempfile.mkdtemp(prefix="s7-watch-"))  # bridge owns scratch deletion
store = PairingStore(root / "devices.json")
server = TabletServer(WatchBackend(root), store, host="127.0.0.1", port=0)
try:
    server.start()
    print(json.dumps({"base": f"http://127.0.0.1:{server.address[1]}", "code": store.code}), flush=True)
    sys.stdin.readline()
finally:
    server.stop()
