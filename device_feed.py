"""用本地 HTTP 回放设备记录并收集联调发件。"""

import argparse
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
from threading import Lock
from urllib.parse import parse_qs, urlsplit


def load_messages(trace):
    """读取顺序保留的合成设备消息。"""
    with Path(trace).open(encoding="utf-8") as source:
        messages = [json.loads(line) for line in source]
    for index, message in enumerate(messages, start=1):
        if (message["cursor"] != index or not isinstance(message["payload"], dict)
                or not all(isinstance(message[field], str) and message[field]
                           for field in ("device", "event"))):
            raise ValueError(f"消息格式有误，游标 {index}")
    return messages


class FeedHandler(BaseHTTPRequestHandler):
    """提供原始记录及发件捕获。"""

    def log_message(self, format, *args):
        return

    def reply(self, status, value):
        data = json.dumps(value, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        target = urlsplit(self.path)
        if target.path != "/events":
            self.reply(404, {"error": "回放地址不存在"})
            return
        try:
            query = parse_qs(target.query)
            after = int(query.get("after", ["0"])[0])
            limit = int(query.get("limit", ["50"])[0])
            if after < 0 or not 1 <= limit <= 250:
                raise ValueError
        except ValueError:
            self.reply(400, {"error": "after 必须非负，limit 必须介于 1 和 250"})
            return
        events = self.server.messages[after : after + limit]
        self.reply(200, {"events": events, "after": events[-1]["cursor"] if events else after})

    def do_POST(self):
        if urlsplit(self.path).path != "/outbox":
            self.reply(404, {"error": "设备发件地址不存在"})
            return
        try:
            size = int(self.headers["Content-Length"])
            if not 0 < size <= 65536:
                raise ValueError
            message = json.loads(self.rfile.read(size))
            if message["device"] not in self.server.devices or not isinstance(message["payload"], dict):
                raise ValueError
        except (KeyError, ValueError, TypeError):
            self.reply(400, {"error": "请提供已登记设备和对象格式的消息"})
            return
        with self.server.record_lock, self.server.outbox.open("a", encoding="utf-8") as record:
            record.write(json.dumps(message, ensure_ascii=False) + "\n")
        self.reply(202, {"captured": True})


class DeviceFeed(ThreadingHTTPServer):
    """绑定回环地址，可以重新接入并按游标继续读取。"""

    def __init__(self, port, messages, outbox):
        super().__init__(("127.0.0.1", port), FeedHandler)
        self.messages = messages
        self.devices = {item["device"] for item in messages}
        self.outbox = Path(outbox)
        self.record_lock = Lock()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--trace", default="fixtures/shift.ndjson")
    parser.add_argument("--port", type=int, default=9060)
    parser.add_argument("--outbox", default="sent.ndjson")
    parser.add_argument("action", choices=["inspect", "serve"])
    args = parser.parse_args()
    messages = load_messages(args.trace)
    if args.action == "inspect":
        print(json.dumps({"records": len(messages), "devices": Counter(row["device"] for row in messages)},
                         ensure_ascii=False, sort_keys=True))
        return
    with DeviceFeed(args.port, messages, args.outbox) as service:
        print(f"监听 http://127.0.0.1:{service.server_address[1]}", flush=True)
        service.serve_forever()


if __name__ == "__main__":
    main()
