import ssl
import subprocess
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer

payload = bytes(range(256)) * 100


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/redirect":
            self.send_response(302)
            self.send_header("Location", "/payload")
            self.end_headers()
            return
        if self.path != "/payload":
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def curl(*args, data=None):
    return subprocess.run(
        [
            "curl",
            "--disable",
            "--noproxy",
            "*",
            "--silent",
            "--show-error",
            "--max-time",
            "10",
            *args,
        ],
        input=data,
        capture_output=True,
    )


class Transfer(unittest.TestCase):
    def start_server(self, tls=False):
        server = HTTPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(server.server_close)
        if tls:
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain("cert.pem", "key.pem")
            server.socket = context.wrap_socket(server.socket, server_side=True)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        self.port = server.server_port
        scheme = "https" if tls else "http"
        self.url = f"{scheme}://127.0.0.1:{self.port}"

    def assert_payload(self, result):
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, payload)


class Http(Transfer):
    def setUp(self):
        self.start_server()

    def test_download(self):
        self.assert_payload(curl("--fail", self.url + "/payload"))

    def test_redirect(self):
        self.assert_payload(curl("--fail", "--location", self.url + "/redirect"))

    def test_missing(self):
        result = curl("--fail", self.url + "/missing")
        self.assertEqual(result.returncode, 22)
        self.assertEqual(result.stdout, b"")

    def test_post(self):
        self.assert_payload(curl("--fail", "--data-binary", "@-", self.url + "/post", data=payload))


class Tls(Transfer):
    def setUp(self):
        subprocess.run(
            [
                "openssl",
                "req",
                "-x509",
                "-newkey",
                "rsa:2048",
                "-noenc",
                "-config",
                "/dev/null",
                "-days",
                "1",
                "-keyout",
                "key.pem",
                "-out",
                "cert.pem",
                "-subj",
                "/CN=unrelated.invalid",
                "-addext",
                "subjectAltName=IP:127.0.0.1",
            ],
            check=True,
            stdout=subprocess.DEVNULL,
        )
        self.start_server(tls=True)

    def test_untrusted(self):
        result = curl("--fail", self.url + "/payload")
        self.assertEqual(result.returncode, 60, result.stderr)

    def test_trusted(self):
        self.assert_payload(curl("--fail", "--cacert", "cert.pem", self.url + "/payload"))

    def test_wrong_host(self):
        result = curl(
            "--fail", "--cacert", "cert.pem",
            "--resolve", f"localhost:{self.port}:127.0.0.1",
            f"https://localhost:{self.port}/payload",
        )
        self.assertEqual(result.returncode, 60, result.stderr)


if __name__ == "__main__":
    unittest.main()
