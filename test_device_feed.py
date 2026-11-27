"""检查站点回放契约及合成发件能否查询。"""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
import unittest
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from device_feed import DeviceFeed, load_messages


class DeviceFeedTests(unittest.TestCase):
    def setUp(self):
        self.messages = load_messages("fixtures/shift.ndjson")

    def test_devices_match_site(self):
        site = json.loads(Path("fixtures/site.json").read_text(encoding="utf-8"))
        self.assertEqual(set(site["device_channels"]), {message["device"] for message in self.messages})

    def test_continuation_and_outgoing_capture(self):
        with TemporaryDirectory() as directory:
            outbox = Path(directory) / "sent.ndjson"
            with DeviceFeed(0, self.messages, outbox) as service:
                thread = Thread(target=service.serve_forever, args=(0.01,), daemon=True)
                thread.start()
                root = f"http://127.0.0.1:{service.server_address[1]}"
                try:
                    with urlopen(root + "/events?limit=4", timeout=2) as response:
                        first_page = json.load(response)
                    self.assertEqual(first_page["events"], self.messages[:4])
                    with urlopen(root + f"/events?after={first_page['after']}", timeout=2) as response:
                        self.assertEqual(json.load(response)["events"], self.messages[4:])
                    request = Request(root + "/outbox", method="POST", data=json.dumps({
                        "device": self.messages[0]["device"],
                        "payload": {"request": "read_status"},
                    }).encode())
                    with urlopen(request, timeout=2) as response:
                        self.assertEqual(response.status, 202)
                        self.assertEqual(json.load(response), {"captured": True})
                    self.assertEqual(json.loads(outbox.read_bytes())["payload"], {"request": "read_status"})
                    with self.assertRaises(HTTPError) as error:
                        urlopen(root + "/events?limit=0", timeout=2)
                    self.assertEqual(error.exception.code, 400)
                    error.exception.close()
                finally:
                    service.shutdown()
                    thread.join(timeout=2)


if __name__ == "__main__":
    unittest.main()
