"""Web UI for yt-report: submit a YouTube URL, browse the generated reports.

Usage:
    yt-report-web [--host 127.0.0.1] [--port 8765] [--out-dir reports] [--model MODEL]
                  [--provider codex] [--provider claude]
                  [--kindle-to ADDRESS --kindle-from ADDRESS]

There is no authentication. Keep the default host and put the UI behind a
private network or an authenticating proxy, see the README.
"""
import argparse
import itertools
import json
import queue
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

from . import Error
from .kindle import send
from .publish import publish
from .report import PROVIDERS, make_report

YOUTUBE_HOSTS = {"youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com", "youtu.be"}

# Reports embed text derived from untrusted transcripts, so they get no scripts
# and an opaque origin. Links still have to open the video.
REPORT_CSP = (
    "default-src 'none'; style-src 'unsafe-inline' https://fonts.googleapis.com; "
    "font-src https://fonts.gstatic.com; img-src https://i.ytimg.com; "
    "sandbox allow-popups allow-popups-to-escape-sandbox allow-top-navigation-by-user-activation"
)

PAGE = Path(__file__).with_name("index.html").read_bytes()


class Worker:
    """Generates reports one at a time on a background thread."""

    def __init__(self, out_dir, model, cookies_from_browser, providers=("codex",)):
        self.providers = providers
        self.out_dir = out_dir
        self.model = model
        self.cookies_from_browser = cookies_from_browser
        self.jobs = {}
        self.ids = itertools.count(1)
        self.queue = queue.Queue()
        threading.Thread(target=self.run, daemon=True).start()

    def submit(self, url, provider):
        job = {"id": next(self.ids), "url": url, "provider": provider, "status": "queued", "error": None}
        self.jobs[job["id"]] = job
        self.queue.put(job)

    def run(self):
        while True:
            job = self.queue.get()
            try:
                make_report(
                    job["url"], self.out_dir,
                    cookies_from_browser=self.cookies_from_browser, provider=job["provider"],
                    model=self.model if job["provider"] == self.providers[0] else None,
                    status=lambda s: job.update(status=s),
                )
                del self.jobs[job["id"]]
            except Exception as e:
                job["error"] = str(e) or type(e).__name__

    def state(self):
        reports = [json.loads(p.read_text(encoding="utf-8")) for p in Path(self.out_dir).glob("*.json")]
        # Only the URL: the update key would let any visitor overwrite the page
        for r in reports:
            if "published" in r:
                r["published"] = r["published"]["url"]
        reports.sort(key=lambda r: r["created"], reverse=True)
        return {"jobs": list(self.jobs.values()), "reports": reports, "providers": self.providers}


def is_youtube_url(url):
    parsed = urlparse(url)
    return parsed.scheme in ("http", "https") and parsed.hostname in YOUTUBE_HOSTS


class Handler(BaseHTTPRequestHandler):
    worker = None
    # Keyword arguments for kindle.send, or None when sending isn't configured
    kindle = None
    # One publish or send at a time: both rewrite the report's metadata, and
    # double clicks shouldn't create two pages or send twice
    lock = threading.Lock()

    def respond(self, code, body, content_type, headers=()):
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        for name, value in headers:
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)

    def respond_json(self, code, data):
        self.respond(code, json.dumps(data).encode(), "application/json")

    def do_GET(self):
        path = urlparse(self.path).path
        if path == "/":
            self.respond(200, PAGE, "text/html; charset=utf-8")
        elif path == "/api/state":
            self.respond_json(200, {**self.worker.state(), "kindle": self.kindle is not None})
        elif match := re.fullmatch(r"/reports/([\w-]+)\.html", path):
            report = Path(self.worker.out_dir) / f"{match[1]}.html"
            if report.is_file():
                self.respond(200, report.read_bytes(), "text/html; charset=utf-8", [("Content-Security-Policy", REPORT_CSP)])
            else:
                self.respond_json(404, {"error": "not found"})
        else:
            self.respond_json(404, {"error": "not found"})

    def do_POST(self):
        path = urlparse(self.path).path
        if path == "/api/jobs":
            self.submit()
        elif path == "/api/publish":
            self.publish()
        elif path == "/api/kindle" and self.kindle:
            self.send_to_kindle()
        else:
            self.respond_json(404, {"error": "not found"})

    def read_body(self, name):
        """Require a string field and return the body, or None after an error response."""
        # Requiring JSON makes browsers preflight cross-site requests, which we
        # don't answer, so other sites can't act through a visitor's browser.
        if self.headers.get("Content-Type") != "application/json":
            self.respond_json(415, {"error": "expected application/json"})
            return None
        try:
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))
            body[name] = body[name].strip()
            return body
        except (ValueError, KeyError, TypeError, AttributeError):
            self.respond_json(400, {"error": "invalid request"})
            return None

    def submit(self):
        if (body := self.read_body("url")) is None:
            return
        url = body["url"]
        provider = body.get("provider", self.worker.providers[0])
        if provider not in self.worker.providers:
            return self.respond_json(400, {"error": "invalid provider"})
        if not is_youtube_url(url):
            return self.respond_json(400, {"error": "not a YouTube URL"})
        self.worker.submit(url, provider)
        self.respond_json(202, {})

    def read_report(self):
        """Return the path of the report named by the JSON body's id, or None after an error response."""
        if (body := self.read_body("id")) is None:
            return
        report_id = body["id"]
        report = Path(self.worker.out_dir) / f"{report_id}.html"
        if not re.fullmatch(r"[\w-]+", report_id) or not report.is_file():
            self.respond_json(404, {"error": "not found"})
            return None
        return report

    def publish(self):
        if (report := self.read_report()) is None:
            return
        with self.lock:
            try:
                url = publish(report)
            except Error as e:
                return self.respond_json(502, {"error": str(e)})
        self.respond_json(200, {"url": url})

    def send_to_kindle(self):
        if (report := self.read_report()) is None:
            return
        with self.lock:
            try:
                send(report, **self.kindle)
            except Error as e:
                return self.respond_json(502, {"error": str(e)})
        self.respond_json(200, {})


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8765)
    p.add_argument("--out-dir", default="reports")
    p.add_argument("--provider", choices=PROVIDERS, action="append",
                   help="enabled provider, repeat to offer a choice (first is default; otherwise codex)")
    p.add_argument("--model", help="model override for the default provider only")
    p.add_argument("--cookies-from-browser", metavar="BROWSER", help="load cookies from a browser supported by yt-dlp")
    p.add_argument("--kindle-to", metavar="ADDRESS", help="Send to Kindle email address; enables sending reports as EPUB")
    p.add_argument("--kindle-from", metavar="ADDRESS", help="sender, which must be on the Kindle account's approved list")
    p.add_argument("--smtp-host", default="localhost", help="SMTP relay accepting mail without authentication")
    p.add_argument("--smtp-port", type=int, default=25)
    a = p.parse_args()
    if bool(a.kindle_to) != bool(a.kindle_from):
        p.error("--kindle-to and --kindle-from go together")

    Path(a.out_dir).mkdir(parents=True, exist_ok=True)
    Handler.worker = Worker(a.out_dir, a.model, a.cookies_from_browser, a.provider or ["codex"])
    if a.kindle_to:
        Handler.kindle = {"to": a.kindle_to, "sender": a.kindle_from, "host": a.smtp_host, "port": a.smtp_port}
    print(f"Listening on http://{a.host}:{a.port}")
    ThreadingHTTPServer((a.host, a.port), Handler).serve_forever()


if __name__ == "__main__":
    main()
