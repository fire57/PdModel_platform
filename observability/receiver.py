import json
from http.server import BaseHTTPRequestHandler, HTTPServer


class Receiver(BaseHTTPRequestHandler):
    def do_POST(self):
        if self.path != "/alerts":
            self.send_error(404)
            return
        data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        for alert in data["alerts"]:
            print(
                json.dumps(
                    {
                        "alert": alert["labels"]["alertname"],
                        "status": alert["status"],
                        "fingerprint": alert["fingerprint"],
                    }
                ),
                flush=True,
            )
        self.send_response(204)
        self.end_headers()


if __name__ == "__main__":
    HTTPServer(("0.0.0.0", 8080), Receiver).serve_forever()
