#!/usr/bin/env python3
"""PipeCraft runner: compiles and runs C, C++ and Java for the practice lab.

  python3 pipecraft_server.py            Docker mode (each run in a throwaway container)
  python3 pipecraft_server.py --local    No Docker: uses compilers on this computer.
                                         NOT sandboxed. Only for your own code.

Keep pipecraft-etl-lab.html in the same folder, then open the address it prints.
"""
import argparse, json, os, re, secrets, shutil, signal, subprocess, tempfile, threading, uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
try:
    import resource                     # Linux and macOS only
except ImportError:
    resource = None

HERE = os.path.dirname(os.path.abspath(__file__))
TOKEN = os.environ.get("PIPECRAFT_TOKEN") or secrets.token_urlsafe(12)
SLOTS = threading.Semaphore(4)          # runs at the same time
MAX_OUT = 20000
LANGS = {
    "c":    ("gcc:14", "main.c",   "gcc -O1 -Wall /SRC/main.c -o /WORK/app.exe -lm", "/WORK/app.exe"),
    "cpp":  ("gcc:14", "main.cpp", "g++ -O1 -Wall -std=c++20 /SRC/main.cpp -o /WORK/app.exe", "/WORK/app.exe"),
    "java": ("eclipse-temurin:21-jdk", "NAME.java", "javac -d /WORK /SRC/NAME.java", "java -Xmx128m -cp /WORK NAME"),
}

def java_name(code):
    m = re.search(r"\bpublic\s+(?:final\s+)?(?:class|record|enum|interface)\s+(\w+)", code)
    if m:
        return m.group(1)
    main = code.find("void main")
    names = re.findall(r"\bclass\s+(\w+)", code[:main] if main >= 0 else code)
    return names[-1] if names else "Main"

def limits():
    resource.setrlimit(resource.RLIMIT_FSIZE, (16_000_000, 16_000_000))
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))

def step(cmd, seconds, stdin="", container=None):
    """Run one command; returns (exit code or None on timeout, output)."""
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as inp:
        inp.write(stdin.encode()); inp.seek(0)
        p = subprocess.Popen(cmd, stdin=inp, stdout=out, stderr=subprocess.STDOUT,
                             start_new_session=True, preexec_fn=limits if resource else None)
        try:
            code = p.wait(timeout=seconds)
        except subprocess.TimeoutExpired:
            code = None
        finally:
            try:
                if os.name == "posix":
                    os.killpg(p.pid, signal.SIGKILL)
                else:
                    p.kill()
            except ProcessLookupError:
                pass
            if container:
                subprocess.run(["docker", "rm", "-f", container], capture_output=True)
            p.wait()
        out.seek(0)
        return code, out.read(MAX_OUT).decode(errors="replace")

def run(lang, code, stdin, local):
    image, fname, build, start = LANGS[lang]
    name = java_name(code)
    with tempfile.TemporaryDirectory() as d:
        src, work = os.path.join(d, "src"), os.path.join(d, "work")
        os.mkdir(src); os.mkdir(work)
        with open(os.path.join(src, fname.replace("NAME", name)), "w") as f:
            f.write(code)
        build, start = (x.replace("NAME", name) for x in (build, start))
        if local:
            fix = lambda c: [a.replace("/SRC", src).replace("/WORK", work) for a in c.split()]
            rc, text = step(fix(build), 20)
            if rc != 0:
                return "Compile failed\n" + (text or "Compiler timed out")
            rc, out = step(fix(start), 5, stdin)
        else:
            os.chmod(d, 0o755); os.chmod(src, 0o755)
            os.chmod(os.path.join(src, os.listdir(src)[0]), 0o644)
            cname = "pipecraft-" + uuid.uuid4().hex
            # Compile and run in one locked-down container: no network, capped memory/CPU/processes.
            script = (f"{build.replace('/SRC', '/src').replace('/WORK', '/tmp')} || exit 97; "
                      f"timeout 5 {start.replace('/WORK', '/tmp')}")
            rc, out = step(["docker", "run", "--rm", "-i", "--name", cname, "--network", "none",
                            "--memory", "256m", "--memory-swap", "256m", "--cpus", "1", "--pids-limit", "64",
                            "--read-only", "--tmpfs", "/tmp:exec,size=64m", "--cap-drop", "ALL",
                            "--security-opt", "no-new-privileges", "--user", "65534:65534",
                            "-v", f"{src}:/src:ro", image, "sh", "-c", script], 30, stdin, cname)
            text = ""
            if rc == 97:
                return "Compile failed\n" + out
            if rc == 124:
                rc = None
        if rc is None:
            return text + out + "\n[Stopped: time limit reached]"
        if rc in (-25, 153):
            return text + out + "\n[Stopped: too much output]"
        return text + out + (f"\n[Exit code {rc}]" if rc else "")

class Handler(BaseHTTPRequestHandler):
    local = False

    def send(self, status, body, kind="application/json"):
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Token")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def reply(self, status, **data):
        self.send(status, json.dumps(data).encode())

    def do_OPTIONS(self):
        self.send(204, b"")

    def do_GET(self):
        if self.path.split("?")[0] != "/":
            return self.reply(404, error="Not found")
        try:
            with open(os.path.join(HERE, "pipecraft-etl-lab.html"), "rb") as f:
                self.send(200, f.read(), "text/html; charset=utf-8")
        except OSError:
            self.reply(404, error="Put pipecraft-etl-lab.html next to this script")

    def do_POST(self):
        if self.path != "/run":
            return self.reply(404, error="Not found")
        if not secrets.compare_digest(self.headers.get("X-Token", "").encode(), TOKEN.encode()):
            return self.reply(401, error="Wrong or missing token")
        try:
            n = int(self.headers.get("Content-Length", 0))
            if not 0 < n <= 100_000:
                raise ValueError
            req = json.loads(self.rfile.read(n))
            lang, code, stdin = req["language"], str(req["code"]), str(req.get("stdin", ""))
            if lang not in LANGS:
                raise ValueError
        except (ValueError, KeyError, TypeError):
            return self.reply(400, error="Bad request")
        if not SLOTS.acquire(blocking=False):
            return self.reply(429, error="Server busy, try again in a few seconds")
        try:
            self.reply(200, output=run(lang, code, stdin, self.local))
        except Exception as e:
            self.reply(500, error=f"Runner error: {e}")
        finally:
            SLOTS.release()

if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--local", action="store_true")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8000)
    a = ap.parse_args()
    if a.local and a.host != "127.0.0.1":
        raise SystemExit("--local is not sandboxed, so it only listens on 127.0.0.1")
    if not a.local:
        if not shutil.which("docker"):
            raise SystemExit("Docker not found. Install it, or use --local for your own code only.")
        for image in sorted({v[0] for v in LANGS.values()}):
            print("Preparing", image)
            subprocess.run(["docker", "pull", image], check=True)
    Handler.local = a.local
    print(f"\nOpen:  http://{a.host}:{a.port}/#token={TOKEN}\n")
    ThreadingHTTPServer((a.host, a.port), Handler).serve_forever()
