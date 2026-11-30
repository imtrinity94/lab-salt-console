# server/compliance_scan.py - runs ON A MINION, sent by the console service through Salt (cmd.run, stdin to
# Salt's own Python). The console service prepends one line, PARAMS = {...}, before sending it.
#
# What it does:
#  1. makes sure the OpenSCAP scanner (oscap) is installed (apt or dnf);
#  2. fetches the SCAP datastream from the master (PARAMS["url"]) into /var/cache/salt-console-compliance and checks
#     its SHA-256 (PARAMS["sha256"]), which reached the minion over Salt's authenticated channel;
#  3. runs "oscap xccdf eval" for the profile, optionally limited to some rules (PARAMS["rules"]) and optionally with
#     --remediate (oscap evaluates, runs the fix of every failing rule, and evaluates those rules again);
#  4. prints one line: "SALTCONSOLE-COMPLIANCE " + JSON with the result of every rule.
# It never prints the 10 MB results file; the console keeps rule titles and descriptions itself.
import hashlib
import json
import os
import shutil
import ssl
import subprocess
import sys
import time
import urllib.request
import xml.etree.ElementTree as ET

try:
    PARAMS  # noqa: F821 - set by the line the console service prepends
except NameError:
    PARAMS = json.loads(sys.argv[1]) if len(sys.argv) > 1 else {}

CACHE = "/var/cache/salt-console-compliance"
RULE_PREFIX = "xccdf_org.ssgproject.content_rule_"
X = "{http://checklists.nist.gov/xccdf/1.2}"
ENV = dict(os.environ, PATH="/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin", DEBIAN_FRONTEND="noninteractive")


def done(payload):
    print("SALTCONSOLE-COMPLIANCE " + json.dumps(payload, separators=(",", ":")))
    sys.exit(0)


def os_release():
    info = {}
    try:
        with open("/etc/os-release") as fh:
            for line in fh:
                if "=" in line:
                    k, v = line.rstrip("\n").split("=", 1)
                    info[k] = v.strip('"')
    except OSError:
        pass
    return {"id": info.get("ID", ""), "version": info.get("VERSION_ID", ""), "name": info.get("PRETTY_NAME", "")}


def ensure_oscap():
    if shutil.which("oscap", path=ENV["PATH"]):
        return None
    # Ubuntu 24.04+ and EL 9 call the package openscap-scanner; Ubuntu 22.04 ships oscap in libopenscap8.
    if shutil.which("apt-get", path=ENV["PATH"]):
        subprocess.run(["apt-get", "update", "-y"], env=ENV, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=900)
        tries = [["apt-get", "install", "-y", "openscap-scanner"], ["apt-get", "install", "-y", "libopenscap8"]]
    elif shutil.which("dnf", path=ENV["PATH"]):
        tries = [["dnf", "install", "-y", "openscap-scanner"]]
    elif shutil.which("yum", path=ENV["PATH"]):
        tries = [["yum", "install", "-y", "openscap-scanner"]]
    else:
        return "no apt-get, dnf or yum to install the OpenSCAP scanner"
    last = ""
    for cmd in tries:
        p = subprocess.run(cmd, env=ENV, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=900)
        last = p.stdout.decode(errors="replace")[-400:]
        if p.returncode == 0 and shutil.which("oscap", path=ENV["PATH"]):
            return None
    return "installing the OpenSCAP scanner failed: " + last


def sha256_of(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def fetch_content(url, sha):
    os.makedirs(CACHE, mode=0o700, exist_ok=True)
    path = os.path.join(CACHE, sha + ".xml")
    if os.path.exists(path) and sha256_of(path) == sha:
        return path, None
    tmp = path + ".part"
    try:
        if url.startswith("/"):
            shutil.copyfile(url, tmp)
        else:
            # The master's certificate is often self-signed; integrity comes from the SHA-256 check below.
            ctx = ssl.create_default_context()
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
            with urllib.request.urlopen(url, context=ctx, timeout=120) as resp, open(tmp, "wb") as fh:
                shutil.copyfileobj(resp, fh)
    except Exception as exc:  # noqa: BLE001 - reported to the console as the scan error
        return None, "cannot download the content from %s: %s" % (url, exc)
    got = sha256_of(tmp)
    if got != sha:
        os.remove(tmp)
        return None, "content checksum mismatch (expected %s, got %s)" % (sha, got)
    os.replace(tmp, path)
    # keep only the newest few content files
    files = sorted((os.path.join(CACHE, f) for f in os.listdir(CACHE) if f.endswith(".xml")), key=os.path.getmtime)
    for old in files[:-4]:
        os.remove(old)
    return path, None


def oscap_version():
    p = subprocess.run(["oscap", "--version"], env=ENV, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    first = p.stdout.decode(errors="replace").splitlines()[:1]
    return first[0].split(")")[-1].strip() if first else ""


def run_oscap(path, rules):
    """One "oscap xccdf eval" run. Returns (rc, {rule: result}, error)."""
    results = os.path.join(CACHE, "results-%d.xml" % os.getpid())
    cmd = ["oscap", "xccdf", "eval", "--profile", PARAMS["profile"], "--results", results]
    if PARAMS.get("remediate"):
        cmd.insert(3, "--remediate")
    for rule in rules:
        cmd += ["--rule", rule if rule.startswith("xccdf_") else RULE_PREFIX + rule]
    cmd.append(path)
    p = subprocess.run(cmd, env=ENV, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=PARAMS.get("timeout", 3000))
    rc = p.returncode
    if rc == 1 or not os.path.exists(results):
        msg = (p.stderr or p.stdout).decode(errors="replace").strip().splitlines()[-5:]
        return rc, {}, "oscap failed: " + " | ".join(msg)
    out = {}
    try:
        for test in ET.parse(results).getroot().iter(X + "TestResult"):
            for rr in test.iter(X + "rule-result"):
                rid = rr.get("idref", "")
                if rid.startswith(RULE_PREFIX):
                    rid = rid[len(RULE_PREFIX):]
                res = rr.find(X + "result")
                out[rid] = res.text if res is not None else "unknown"
    finally:
        os.remove(results)
    return rc, out, None


def main():
    started = time.time()
    osinfo = os_release()
    base = {"os": osinfo, "started": int(started)}
    err = ensure_oscap()
    if err:
        done(dict(base, ok=False, error=err))
    path, err = fetch_content(PARAMS["url"], PARAMS["sha256"])
    if err:
        done(dict(base, ok=False, error=err))
    version = oscap_version()
    rules = list(PARAMS.get("rules") or [])
    # OpenSCAP before 1.3 (Ubuntu 22.04 ships 1.2.17) honours only the last --rule, so run one rule at a time there.
    try:
        old = tuple(int(x) for x in version.split(".")[:2]) < (1, 3)
    except ValueError:
        old = False
    batches = [[r] for r in rules] if (old and len(rules) > 1) else [rules]
    merged, worst = {}, 0
    for batch in batches:
        rc, res, err = run_oscap(path, batch)
        if err:
            done(dict(base, ok=False, rc=rc, error=err))
        worst = max(worst, rc)
        # a single-rule run still lists every other rule as notselected; keep the real result of each rule
        for rid, val in res.items():
            if val != "notselected" or rid not in merged:
                merged[rid] = val
    done(dict(base, ok=True, rc=worst, oscap=version, seconds=int(time.time() - started),
              remediate=bool(PARAMS.get("remediate")), results=merged))


main()
