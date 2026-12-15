"""Advisory, read-only integration evidence. Never send station data or enroll a device."""
import re
import socket
import subprocess
from urllib.request import urlopen
from http.client import HTTPException


def report(stack):
    origin = stack.services["nginx-proxy"]["environment"]["PUBLIC_SITE_ORIGIN"].rstrip("/")
    quiet = dict(stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def read(path):
        with urlopen(origin + path, timeout=4) as response:
            if response.geturl() != origin + path:
                return ""
            return response.read(8192).decode("utf-8", errors="replace")

    def auth():
        stack.compose_run("exec", "-T", "ringserver", "sh", "-ec",
                          "cd /app/host-configs && test -s auth/secret.key && "
                          "grep -Eq '^[[:space:]]*AuthServer[[:space:]]+https?://' ring.conf",
                          **quiet)
        return True

    def seedlink():
        port = next(int(p["published"]) for p in stack.services["ringserver"]["ports"]
                    if p["target"] == 16000)
        with socket.create_connection(("127.0.0.1", port), timeout=3) as conn:
            conn.sendall(b"HELLO\r\n")
            return b"seedlink" in conn.recv(256).lower()

    def proxy(kind):
        return subprocess.run(["systemctl", "is-active", "--quiet", kind + "-messaging-proxy.service"],
                              timeout=4, **quiet).returncode == 0

    def tunnel():
        if stack.services["wstunnel-server"].get("network_mode") != "host":
            return False
        with socket.create_connection(("127.0.0.1", 7001), timeout=3):
            return True

    checks = (
        ("DataLink", lambda: re.search(r"\S+_\S+/MSEED", read("/ringserver/streams")),
         "stream inventory", "confirm recent authenticated writes from an enrolled station"),
        ("AuthServer", auth, "URL and token file present", "verify a station token through ringserver"),
        ("SeedLink", seedlink, "HELLO response", "check live samples at the subscriber"),
        ("SeisComP picks", lambda: proxy("pick"), "proxy active", "compare a recent pick with the hub"),
        ("SeisComP events", lambda: proxy("event"), "proxy active", "compare a recent event with the hub"),
        ("FDSNWS", lambda: re.fullmatch(r"\d+(?:\.\d+)+", read("/fdsnws/event/1/version").strip()),
         "event version response", "check the host event service and upstream"),
        ("WSTunnel", tunnel, "local listener", "check bastion keys, enrollment and a device connection"),
    )
    print("Advisory integration checks (see deployment runbook):")
    for name, test, evidence, guide in checks:
        try:
            passed = test()
        except (OSError, HTTPException, ValueError, StopIteration, subprocess.SubprocessError):
            passed = False
        print(f"  {name} — {evidence if passed else 'unconfirmed'}. {guide.capitalize()}.")
