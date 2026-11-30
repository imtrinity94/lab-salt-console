"""Compliance for the Lab Salt Console: OpenSCAP assessments and remediation through Salt.

Content: SCAP source datastreams (ssg-<product>-ds.xml) from the ComplianceAsCode project. The console downloads a release
(or indexes files an administrator copied into CONTENT_DIR), keeps each datastream under its SHA-256 and records its
benchmark, profiles and rules in SQLite. nginx serves CONTENT_DIR at /console-content/ so minions can fetch it.

Policies: a benchmark profile applied to a Salt target. "Run assessment" sends server/compliance_scan.py to the targeted
minions (cmd.run with the script on stdin to Salt's own Python). Each minion installs the OpenSCAP scanner if needed,
downloads the datastream, checks its SHA-256, runs "oscap xccdf eval" and returns one line of JSON with every rule's result.
"Remediate" does the same with --remediate for chosen rules. Results come back on the event bus (or from the job cache
if the service was restarted) and are stored per run and minion. Exemptions exclude a check (on one or all minions) from
the score.

console_api.py calls init() with its store and helpers, adds ROUTES to its own, and passes the job events of the
jobs this module started to on_job_new() / on_job_ret().
"""
import base64
import gzip
import hashlib
import json
import logging
import os
import re
import shutil
import ssl
import threading
import time
import urllib.request
import uuid
import xml.etree.ElementTree as ET
import zipfile

import salt.client
import salt.runner
import salt.utils.jid

log = logging.getLogger('salt-console.compliance')

CONTENT_DIR = os.environ.get('CONSOLE_CONTENT', '/var/lib/salt-console-content')
WORK_DIR = os.environ.get('CONSOLE_WORK', '/var/lib/salt-console/work')
SCANNER = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'compliance_scan.py')
MARK = 'SALTCONSOLE-COMPLIANCE '
RULE_PREFIX = 'xccdf_org.ssgproject.content_rule_'
MINION_TIMEOUT = 3000          # seconds oscap may run on a minion
RUN_TIMEOUT = MINION_TIMEOUT + 600
RELEASE_URL = 'https://github.com/ComplianceAsCode/content/releases/download/v{v}/scap-security-guide-{v}.zip'
DEFAULT_SETTINGS = {'contentVersion': '0.1.83', 'products': ['ubuntu2404', 'ubuntu2204', 'rhel9', 'almalinux9'], 'contentBaseUrl': ''}
NS = {'ds': 'http://scap.nist.gov/schema/scap/source/1.2', 'x': 'http://checklists.nist.gov/xccdf/1.2'}
X = '{%s}' % NS['x']
DS = '{%s}' % NS['ds']
SKIP_NS = ('{http://oval.mitre.org', '{http://scap.nist.gov/schema/ocil', '{http://cpe.mitre.org')
# What the console shows for each oscap result
STATUS = {'pass': 'compliant', 'fixed': 'compliant', 'fail': 'noncompliant', 'error': 'error', 'unknown': 'unknown',
          'notchecked': 'unknown', 'notapplicable': 'na', 'informational': 'na'}

SCHEMA = """
CREATE TABLE IF NOT EXISTS cmp_benchmarks (id TEXT PRIMARY KEY, file TEXT NOT NULL, product TEXT, title TEXT, version TEXT,
  bench_id TEXT, platforms TEXT, profiles TEXT NOT NULL, rules INTEGER NOT NULL, size INTEGER, source TEXT, added REAL NOT NULL);
CREATE TABLE IF NOT EXISTS cmp_rules (bench TEXT NOT NULL, rule TEXT NOT NULL, title TEXT, severity TEXT, section TEXT, cis TEXT,
  description TEXT, rationale TEXT, refs TEXT, fix TEXT, PRIMARY KEY (bench, rule));
CREATE TABLE IF NOT EXISTS cmp_policies (id TEXT PRIMARY KEY, data TEXT NOT NULL, created REAL NOT NULL, updated REAL NOT NULL);
CREATE TABLE IF NOT EXISTS cmp_runs (id TEXT PRIMARY KEY, policy_id TEXT NOT NULL, kind TEXT NOT NULL, jid TEXT, user TEXT,
  ts REAL NOT NULL, done_ts REAL, status TEXT NOT NULL, minions TEXT NOT NULL DEFAULT '[]', rules TEXT, error TEXT);
CREATE INDEX IF NOT EXISTS cmp_runs_policy ON cmp_runs(policy_id, ts);
CREATE INDEX IF NOT EXISTS cmp_runs_jid ON cmp_runs(jid);
CREATE TABLE IF NOT EXISTS cmp_results (run_id TEXT NOT NULL, minion TEXT NOT NULL, ts REAL NOT NULL, ok INTEGER NOT NULL,
  error TEXT, os TEXT, oscap TEXT, seconds INTEGER, results TEXT, PRIMARY KEY (run_id, minion));
CREATE TABLE IF NOT EXISTS cmp_exemptions (id INTEGER PRIMARY KEY AUTOINCREMENT, policy_id TEXT NOT NULL, rule TEXT NOT NULL,
  minion TEXT NOT NULL, reason TEXT, user TEXT, ts REAL NOT NULL);
"""

C = {}            # helpers from console_api: store, opts, audit, notify, kv_get, kv_put, ApiError, TARGET_TYPES
ACTIVE = {}       # jid -> run id, for runs still waiting for minions
LOCK = threading.Lock()
CONTENT = {'state': 'idle', 'message': '', 'started': None, 'finished': None, 'progress': 0}


def init(**helpers):
    C.update(helpers)
    db = C['store']
    with db.lock:
        db.db.executescript(SCHEMA)
    os.makedirs(CONTENT_DIR, mode=0o755, exist_ok=True)
    os.chmod(CONTENT_DIR, 0o755)
    os.makedirs(WORK_DIR, mode=0o700, exist_ok=True)
    for r in db.all("SELECT id, jid FROM cmp_runs WHERE status='running'"):
        if r['jid']:
            ACTIVE[r['jid']] = r['id']


def err(status, msg):
    return C['ApiError'](status, msg)


def S():
    return C['store']


def settings():
    v, _ = C['kv_get']('compliance', {})
    out = dict(DEFAULT_SETTINGS)
    out.update({k: v[k] for k in DEFAULT_SETTINGS if k in v})
    return out


# ---------------------------------------------------------------- content: parse and index a datastream
def _text(el):
    if el is None:
        return ''
    return re.sub(r'\s+', ' ', ''.join(el.itertext())).strip()


def parse_datastream(path):
    """Benchmark, profiles (with their effective rule selection) and rules of a SCAP source datastream."""
    bench = {'id': '', 'title': '', 'version': '', 'platforms': []}
    profiles, rules, default_sel = [], {}, {}
    stack = []   # open xccdf Benchmark/Group/Rule/Profile elements: [tag, title]
    for ev, el in ET.iterparse(path, events=('start', 'end')):
        tag = el.tag
        if ev == 'start':
            if tag in (X + 'Benchmark', X + 'Group', X + 'Rule', X + 'Profile'):
                stack.append([tag, None])
                if tag == X + 'Benchmark' and not bench['id']:
                    bench['id'] = el.get('id', '')
            continue
        if tag == X + 'title' and stack and stack[-1][1] is None:
            stack[-1][1] = _text(el)
            if stack[-1][0] == X + 'Benchmark' and not bench['title']:
                bench['title'] = stack[-1][1]
        elif tag == X + 'version' and len(stack) == 1 and not bench['version']:
            bench['version'] = (el.text or '').strip()
        elif tag == X + 'platform' and len(stack) == 1:
            bench['platforms'].append(el.get('idref', ''))
        elif tag == X + 'Profile':
            sel = {s.get('idref'): s.get('selected') == 'true' for s in el.findall(X + 'select')}
            profiles.append({'id': el.get('id', ''), 'title': stack[-1][1] or el.get('id', ''), 'extends': el.get('extends'),
                             'description': _text(el.find(X + 'description'))[:2000], 'select': sel})
            stack.pop()
            el.clear()
        elif tag == X + 'Rule':
            rid = el.get('id', '')
            default_sel[rid] = el.get('selected', 'true') == 'true'
            refs, cis = [], ''
            for ref in el.findall(X + 'reference'):
                href, txt = ref.get('href', ''), (ref.text or '').strip()
                if 'cisecurity.org/benchmark' in href and txt and not cis:
                    cis = txt
                refs.append([href, txt])
            for ident in el.findall(X + 'ident'):
                refs.append([ident.get('system', ''), (ident.text or '').strip()])
            fix = ''
            for f in el.findall(X + 'fix'):
                if f.get('system') == 'urn:xccdf:fix:script:sh':
                    fix = (f.text or '')[:20000]
                    break
            groups = [t for g, t in stack[:-1] if g == X + 'Group' and t]
            rules[rid] = {'rule': rid[len(RULE_PREFIX):] if rid.startswith(RULE_PREFIX) else rid,
                          'title': stack[-1][1] or rid, 'severity': el.get('severity', 'unknown'),
                          'section': ' > '.join(groups[1:] if len(groups) > 1 else groups), 'cis': cis,
                          'description': _text(el.find(X + 'description'))[:6000],
                          'rationale': _text(el.find(X + 'rationale'))[:4000], 'refs': refs[:80], 'fix': fix}
            stack.pop()
            el.clear()
        elif tag in (X + 'Group', X + 'Benchmark'):
            if stack:
                stack.pop()
            if tag == X + 'Group':
                el.clear()
        elif tag.startswith(SKIP_NS):
            el.clear()   # OVAL, OCIL and CPE content is not needed here (XHTML inside descriptions is kept)
    if not bench['id'] or not rules:
        raise ValueError('no XCCDF benchmark with rules found')
    by_id = {p['id']: p for p in profiles}

    def selection(p, seen=()):
        base = dict(default_sel)
        if p.get('extends') and p['extends'] in by_id and p['extends'] not in seen:
            base = selection(by_id[p['extends']], seen + (p['id'],))
        base.update({k: v for k, v in p['select'].items() if k in default_sel})
        return base
    out = []
    for p in profiles:
        chosen = [rules[r]['rule'] for r, on in selection(p).items() if on]
        out.append({'id': p['id'], 'title': p['title'], 'description': p['description'], 'rules': chosen})
    return bench, out, list(rules.values())


def sha256_of(path):
    h = hashlib.sha256()
    with open(path, 'rb') as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b''):
            h.update(chunk)
    return h.hexdigest()


def index_file(src, source, product=None):
    """Copies a datastream into CONTENT_DIR as <sha256>.xml (unless it is there already) and records it. Returns the id."""
    sha = sha256_of(src)
    if S().one('SELECT id FROM cmp_benchmarks WHERE id=?', (sha,)):
        return sha, False
    bench, profiles, rules = parse_datastream(src)
    dest = os.path.join(CONTENT_DIR, sha + '.xml')
    if os.path.abspath(src) != os.path.abspath(dest):
        tmp = dest + '.part'
        shutil.copyfile(src, tmp)
        os.chmod(tmp, 0o644)
        os.replace(tmp, dest)
    if not product:
        m = re.match(r'^ssg-([a-z0-9]+)-ds', os.path.basename(src))
        product = m.group(1) if m else bench['id'].replace('xccdf_org.ssgproject.content_benchmark_', '').lower()
    ts = time.time()
    with S().tx() as db:
        db.execute('INSERT INTO cmp_benchmarks(id, file, product, title, version, bench_id, platforms, profiles, rules, size, source, added) '
                   'VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',
                   (sha, sha + '.xml', product, bench['title'], bench['version'], bench['id'], json.dumps(bench['platforms']),
                    json.dumps(profiles), len(rules), os.path.getsize(dest), source, ts))
        db.executemany('INSERT OR REPLACE INTO cmp_rules(bench, rule, title, severity, section, cis, description, rationale, refs, fix) '
                       'VALUES(?,?,?,?,?,?,?,?,?,?)',
                       [(sha, r['rule'], r['title'], r['severity'], r['section'], r['cis'], r['description'], r['rationale'],
                         json.dumps(r['refs']), r['fix']) for r in rules])
    return sha, True


def rescan(user):
    """Indexes any datastream an administrator copied into CONTENT_DIR."""
    added, failed = [], []
    for name in sorted(os.listdir(CONTENT_DIR)):
        path = os.path.join(CONTENT_DIR, name)
        if not name.endswith('.xml') or not os.path.isfile(path) or re.match(r'^[0-9a-f]{64}\.xml$', name):
            continue
        try:
            sha, new = index_file(path, 'copied file ' + name)
            os.remove(path)   # kept as <sha256>.xml
            if new:
                added.append(name)
        except Exception as e:
            log.exception('cannot index %s', name)
            failed.append('%s (%s)' % (name, e))
    C['audit'](time.time(), user, 'compliance', 'rescanned content', CONTENT_DIR, 'added %s' % (', '.join(added) or 'nothing'))
    return {'added': added, 'failed': failed}


MINION_CONTENT = '/usr/share/xml/scap/ssg/content'


def minion_cmd(minion, cmd, timeout=120):
    if not re.match(r'^[\w.-]+$', minion or ''):
        raise err(400, 'Choose a minion.')
    lc = salt.client.LocalClient(mopts=dict(C['opts']))
    try:
        ret = lc.cmd(minion, 'cmd.run', [cmd], tgt_type='glob', timeout=timeout,
                     kwarg={'python_shell': True, 'output_loglevel': 'quiet'})
    finally:
        try:
            lc.destroy()
        except Exception:
            pass
    if minion not in (ret or {}):
        raise err(504, 'Minion %s did not answer.' % minion)
    return ret[minion]


def minion_files(minion):
    """Datastreams of the scap-security-guide package installed on a minion (for example ssg-rl9-ds.xml on Rocky Linux)."""
    out = minion_cmd(minion, 'ls -1 %s/ssg-*-ds.xml 2>/dev/null; true' % MINION_CONTENT, 60)
    files = [os.path.basename(x.strip()) for x in str(out).splitlines() if re.match(r'^%s/ssg-[a-z0-9]+-ds\.xml$' % MINION_CONTENT, x.strip())]
    return files


def import_from_minion(minion, name, user):
    if not re.match(r'^ssg-[a-z0-9]+-ds\.xml$', name or ''):
        raise err(400, 'Choose one of the datastreams the minion has.')
    if name not in minion_files(minion):
        raise err(404, '%s has no %s/%s. Install the scap-security-guide package on it first.' % (minion, MINION_CONTENT, name))
    # Salt trims returns larger than about 1 MB, so the compressed file comes over in 512 KB pieces.
    tmpgz = '/tmp/salt-console-%s.gz' % uuid.uuid4().hex
    try:
        size = str(minion_cmd(minion, 'gzip -c %s/%s > %s && stat -c %%s %s' % (MINION_CONTENT, name, tmpgz, tmpgz), 300)).strip()
        if not size.isdigit():
            raise err(502, 'Could not compress %s on %s: %s' % (name, minion, size[:200]))
        # Now and then one return goes missing in transit (seen with 512 KB pieces); a missing piece is fetched again as halves.
        def piece(off, n):
            try:
                out = minion_cmd(minion, 'tail -c +%d %s | head -c %d | base64 -w0' % (off + 1, tmpgz, n), 20)
            except C['ApiError']:
                out = None
            if isinstance(out, str) and re.match(r'^[A-Za-z0-9+/=]*$', out.strip()):
                data = base64.b64decode(out.strip())
                if len(data) == n:
                    return data
            if n <= 16384:
                raise err(502, 'Piece at byte %d of %s did not arrive from %s.' % (off, name, minion))
            half = n // 2
            return piece(off, half) + piece(off + half, n - half)
        total, chunk = int(size), 256 * 1024
        blob = b''.join(piece(off, min(chunk, total - off)) for off in range(0, total, chunk))
        if len(blob) != int(size):
            raise err(502, 'The file did not arrive intact from %s (%d of %s bytes).' % (minion, len(blob), size))
        data = gzip.decompress(blob)
    except (ValueError, OSError) as e:
        raise err(502, 'The file did not arrive intact from %s: %s' % (minion, e))
    finally:
        try:
            minion_cmd(minion, 'rm -f %s' % tmpgz, 60)
        except Exception:
            pass
    tmp = os.path.join(WORK_DIR, name)
    with open(tmp, 'wb') as fh:
        fh.write(data)
    try:
        sha, new = index_file(tmp, 'scap-security-guide on %s' % minion)
    except ValueError as e:
        raise err(400, '%s is not a usable datastream: %s' % (name, e))
    finally:
        os.remove(tmp)
    C['audit'](time.time(), user, 'compliance', 'imported content', name, 'from %s%s' % (minion, '' if new else ' (already present)'))
    return {'id': sha, 'new': new}


def _download(version, products, user):
    started = time.time()
    CONTENT.update(state='running', started=started, finished=None, progress=0, message='Downloading content %s' % version)
    zpath = os.path.join(WORK_DIR, 'ssg-%s.zip' % version)
    try:
        url = RELEASE_URL.format(v=version)
        ctx = ssl.create_default_context()
        with urllib.request.urlopen(url + '.sha512', context=ctx, timeout=60) as r:
            want = r.read().decode().split()[0].strip().lower()
        if not re.match(r'^[0-9a-f]{128}$', want):
            raise ValueError('the release has no valid .sha512 file')
        h = hashlib.sha512()
        with urllib.request.urlopen(url, context=ctx, timeout=120) as r, open(zpath, 'wb') as fh:
            total = int(r.headers.get('Content-Length') or 0)
            got = 0
            for chunk in iter(lambda: r.read(1 << 20), b''):
                fh.write(chunk)
                h.update(chunk)
                got += len(chunk)
                CONTENT['progress'] = int(got * 100 / total) if total else 0
        if h.hexdigest() != want:
            raise ValueError('checksum mismatch: the download is not the published release')
        CONTENT['message'] = 'Indexing benchmarks'
        found, added = [], []
        with zipfile.ZipFile(zpath) as z:
            names = {os.path.basename(n): n for n in z.namelist()}
            for prod in products:
                member = names.get('ssg-%s-ds.xml' % prod)
                if not member:
                    continue
                found.append(prod)
                out = os.path.join(WORK_DIR, 'ssg-%s-ds.xml' % prod)
                with z.open(member) as src, open(out, 'wb') as dst:
                    shutil.copyfileobj(src, dst)
                try:
                    sha, new = index_file(out, 'ComplianceAsCode %s' % version, prod)
                    if new:
                        added.append(prod)
                finally:
                    os.remove(out)
        missing = [p for p in products if p not in found]
        msg = 'Content %s: %s new, %s already present.' % (version, ', '.join(added) or 'none', ', '.join(p for p in found if p not in added) or 'none')
        if missing:
            msg += ' Not in this release: %s.' % ', '.join(missing)
        CONTENT.update(state='done', message=msg, progress=100)
        C['audit'](time.time(), user, 'compliance', 'downloaded content', version, msg)
    except Exception as e:
        log.exception('content download failed')
        CONTENT.update(state='failed', message='Content download failed: %s' % e)
        C['audit'](time.time(), user, 'compliance', 'content download failed', version, str(e))
        C['notify'](time.time(), 'compliance', 'cmp-content', 'Compliance content download failed: %s' % e, '#/compliance/benchmarks')
    finally:
        CONTENT['finished'] = time.time()
        if os.path.exists(zpath):
            os.remove(zpath)


def start_download(version, products, user):
    with LOCK:
        if CONTENT['state'] == 'running':
            raise err(409, 'A content download is already running.')
        CONTENT['state'] = 'running'
    threading.Thread(target=_download, args=(version, products, user), name='compliance-download', daemon=True).start()


# ---------------------------------------------------------------- views
def bench_view(r, with_profiles=True):
    out = {'id': r['id'], 'product': r['product'], 'title': r['title'], 'version': r['version'], 'benchmarkId': r['bench_id'],
           'platforms': json.loads(r['platforms'] or '[]'), 'rules': r['rules'], 'size': r['size'], 'source': r['source'],
           'added': r['added'], 'file': r['file']}
    if with_profiles:
        out['profiles'] = [{'id': p['id'], 'title': p['title'], 'description': p['description'], 'checks': len(p['rules'])}
                           for p in json.loads(r['profiles'])]
    return out


def get_bench(bid):
    r = S().one('SELECT * FROM cmp_benchmarks WHERE id=?', (bid,))
    if not r:
        raise err(404, 'Benchmark not found.')
    return r


def profile_of(brow, pid):
    p = next((p for p in json.loads(brow['profiles']) if p['id'] == pid), None)
    if not p:
        raise err(404, 'Profile %s is not in benchmark %s.' % (pid, brow['title']))
    return p


def rule_rows(bid, rules=None, full=False):
    cols = 'rule, title, severity, section, cis' + (', description, rationale, refs, fix' if full else ", fix != '' AS fixable")
    rows = S().all('SELECT %s FROM cmp_rules WHERE bench=?' % cols, (bid,))
    if rules is not None:
        want = set(rules)
        rows = [r for r in rows if r['rule'] in want]
    return rows


def policy_row(pid):
    r = S().one('SELECT * FROM cmp_policies WHERE id=?', (pid,))
    if not r:
        raise err(404, 'Policy not found.')
    return dict(json.loads(r['data']), id=r['id'], created=r['created'], updated=r['updated'])


def latest_state(pid):
    """Current result of every rule on every minion: the latest finished assessment of each minion, with any later
    remediation results laid over it."""
    rows = S().all("SELECT r.kind, r.ts AS run_ts, x.* FROM cmp_runs r JOIN cmp_results x ON x.run_id = r.id "
                   "WHERE r.policy_id=? ORDER BY x.ts", (pid,))
    state = {}
    for row in rows:
        m = row['minion']
        res = json.loads(row['results'] or '{}')
        cur = state.get(m)
        if row['kind'] == 'assess':
            if row['ok'] or not cur:
                state[m] = {'ts': row['ts'], 'ok': bool(row['ok']), 'error': row['error'], 'os': row['os'], 'oscap': row['oscap'],
                            'seconds': row['seconds'], 'results': {k: v for k, v in res.items() if v != 'notselected'},
                            'remediated': None}
            else:
                cur.update(lastError=row['error'], lastErrorTs=row['ts'])
        elif cur and row['ok']:
            cur['results'].update({k: v for k, v in res.items() if v != 'notselected'})
            cur['remediated'] = row['ts']
    return state


def exemptions(pid):
    return S().all('SELECT id, rule, minion, reason, user, ts FROM cmp_exemptions WHERE policy_id=? ORDER BY ts', (pid,))


def is_exempt(ex, rule, minion):
    return any(e['rule'] == rule and e['minion'] in ('*', minion) for e in ex)


def summarize(pid, pol=None):
    pol = pol or policy_row(pid)
    state = latest_state(pid)
    ex = exemptions(pid)
    counts = {'compliant': 0, 'noncompliant': 0, 'error': 0, 'unknown': 0, 'na': 0, 'exempt': 0}
    minions = []
    for m, st in sorted(state.items()):
        c = dict.fromkeys(counts, 0)
        for rule, res in st['results'].items():
            k = STATUS.get(res, 'unknown')
            if k in ('compliant', 'noncompliant') and is_exempt(ex, rule, m):
                k = 'exempt'
            c[k] += 1
        for k in counts:
            counts[k] += c[k]
        scored = c['compliant'] + c['noncompliant']
        minions.append({'minion': m, 'ts': st['ts'], 'ok': st['ok'], 'error': st['error'], 'lastError': st.get('lastError'),
                        'os': json.loads(st['os']) if st['os'] else None, 'oscap': st['oscap'], 'seconds': st['seconds'],
                        'remediated': st['remediated'], 'counts': c, 'score': round(100.0 * c['compliant'] / scored, 1) if scored else None})
    scored = counts['compliant'] + counts['noncompliant']
    last = S().one("SELECT id, kind, ts, done_ts, status, user, jid FROM cmp_runs WHERE policy_id=? ORDER BY ts DESC LIMIT 1", (pid,))
    return {'counts': counts, 'score': round(100.0 * counts['compliant'] / scored, 1) if scored else None,
            'minions': minions, 'lastRun': last, 'exemptions': len(ex)}


def checks_view(pid):
    pol = policy_row(pid)
    brow = get_bench(pol['benchmarkId'])
    prof = profile_of(brow, pol['profileId'])
    state = latest_state(pid)
    ex = exemptions(pid)
    mins = sorted(state)
    out = []
    for r in rule_rows(brow['id'], prof['rules']):
        per = {}
        c = {'compliant': 0, 'noncompliant': 0, 'error': 0, 'unknown': 0, 'na': 0, 'exempt': 0}
        for m in mins:
            res = state[m]['results'].get(r['rule'])
            if res is None:
                continue
            k = STATUS.get(res, 'unknown')
            if k in ('compliant', 'noncompliant') and is_exempt(ex, r['rule'], m):
                k = 'exempt'
            per[m] = k
            c[k] += 1
        r = dict(r, fixable=bool(r.get('fixable')), counts=c, minions=per,
                 exempt=[e for e in ex if e['rule'] == r['rule']])
        out.append(r)
    return {'policy': pol, 'minions': mins, 'checks': out}


# ---------------------------------------------------------------- policies
def validate_policy(b):
    name = str(b.get('name') or '').strip()
    if not name or len(name) > 80:
        raise err(400, 'Name is required (80 characters at most).')
    brow = get_bench(str(b.get('benchmarkId') or ''))
    profile_of(brow, str(b.get('profileId') or ''))
    tgt, tt = str(b.get('tgt') or '').strip(), str(b.get('tt') or 'glob').strip()
    if not tgt:
        raise err(400, 'Enter the target (minions) the policy applies to.')
    if tt not in C['TARGET_TYPES']:
        raise err(400, 'Unknown target type %s.' % tt)
    for r in S().all('SELECT id, data FROM cmp_policies'):
        if json.loads(r['data'])['name'].lower() == name.lower() and r['id'] != b.get('_id'):
            raise err(400, 'A policy named %s exists already.' % name)
    return {'name': name, 'description': str(b.get('description') or '').strip()[:500], 'benchmarkId': brow['id'],
            'profileId': b['profileId'], 'tgt': tgt, 'tt': tt}


def policy_list():
    out = []
    bench = {r['id']: r for r in S().all('SELECT id, title, product, version, profiles FROM cmp_benchmarks')}
    for r in S().all('SELECT * FROM cmp_policies'):
        p = dict(json.loads(r['data']), id=r['id'], created=r['created'], updated=r['updated'])
        b = bench.get(p['benchmarkId'])
        prof = next((x for x in json.loads(b['profiles']) if x['id'] == p['profileId']), None) if b else None
        p.update(benchmark=b['title'] if b else '(benchmark removed)', product=b['product'] if b else '',
                 contentVersion=b['version'] if b else '', profile=prof['title'] if prof else p['profileId'],
                 checks=len(prof['rules']) if prof else 0)
        s = summarize(r['id'], p)
        p.update(score=s['score'], counts=s['counts'], minionCount=len(s['minions']), lastRun=s['lastRun'])
        out.append(p)
    return sorted(out, key=lambda x: x['name'].lower())


# ---------------------------------------------------------------- runs
def content_url(h, brow):
    base = settings().get('contentBaseUrl') or ''
    if not base:
        host = (h.headers.get('X-Forwarded-Host') or h.headers.get('Host') or '').split(',')[0].strip()
        if not host:
            raise err(400, 'Set the content URL in Compliance > Benchmarks > Settings: minions download the benchmark from it.')
        base = 'https://' + host
    return base.rstrip('/') + '/console-content/' + brow['file']


def start_run(h, user, pid, kind, rules=None, minions=None):
    pol = policy_row(pid)
    brow = get_bench(pol['benchmarkId'])
    prof = profile_of(brow, pol['profileId'])
    if not os.path.exists(os.path.join(CONTENT_DIR, brow['file'])):
        raise err(409, 'The benchmark file %s is missing from %s. Download or copy the content again.' % (brow['file'], CONTENT_DIR))
    if kind == 'remediate':
        allowed = set(prof['rules'])
        rules = [str(r) for r in (rules or []) if str(r) in allowed]
        if not rules:
            raise err(400, 'Choose the checks to remediate.')
        if len(rules) > 500:
            raise err(400, 'Remediate at most 500 checks at a time.')
    else:
        rules = []
    if minions:
        minions = [str(m) for m in minions if re.match(r'^[\w.-]+$', str(m))]
        tgt, tt = minions, 'list'
    else:
        tgt, tt = pol['tgt'], pol['tt']
    params = {'url': content_url(h, brow), 'sha256': brow['id'], 'profile': pol['profileId'], 'rules': rules,
              'remediate': kind == 'remediate', 'timeout': MINION_TIMEOUT}
    with open(SCANNER) as fh:
        script = 'import json\nPARAMS = json.loads(%r)\n' % json.dumps(params) + fh.read()
    stdin = base64.b64encode(script.encode()).decode()
    cmd = '/opt/saltstack/salt/bin/python3 -c "import sys,base64;exec(base64.b64decode(sys.stdin.read()))"'
    ts = time.time()
    rid = uuid.uuid4().hex
    jid = salt.utils.jid.gen_jid(C['opts'])
    S().run('INSERT INTO cmp_runs(id, policy_id, kind, jid, user, ts, status, rules) VALUES(?,?,?,?,?,?,?,?)',
            (rid, pid, kind, jid, user, ts, 'running', json.dumps(rules)))
    ACTIVE[jid] = rid
    lc = salt.client.LocalClient(mopts=dict(C['opts']))
    try:
        pub = lc.run_job(tgt, 'cmd.run', [cmd], tgt_type=tt, jid=jid,
                         kwarg={'stdin': stdin, 'python_shell': False, 'timeout': MINION_TIMEOUT, 'output_loglevel': 'quiet'})
    except Exception as e:
        ACTIVE.pop(jid, None)
        S().run('DELETE FROM cmp_runs WHERE id=?', (rid,))
        raise err(502, 'Could not publish the job to the minions: %s' % e)
    finally:
        try:
            lc.destroy()
        except Exception:
            pass
    got = (pub or {}).get('minions') or []
    if not got:
        ACTIVE.pop(jid, None)
        S().run('DELETE FROM cmp_runs WHERE id=?', (rid,))
        raise err(409, 'No minions matched the target %s: %s.' % (tt, ','.join(tgt) if isinstance(tgt, list) else tgt))
    S().run('UPDATE cmp_runs SET minions=? WHERE id=?', (json.dumps(sorted(got)), rid))
    what = 'remediation of %d check%s' % (len(rules), '' if len(rules) == 1 else 's') if kind == 'remediate' else 'assessment'
    C['audit'](ts, user, 'compliance', 'started %s' % what, pol['name'], '%d minions: %s' % (len(got), ', '.join(sorted(got))[:300]), jid)
    return {'runId': rid, 'jid': jid, 'minions': sorted(got)}


def owns(jid):
    return jid in ACTIVE


def parse_return(ret):
    if not isinstance(ret, str):
        return None, 'unexpected return: %s' % json.dumps(ret, default=str)[:300]
    for line in reversed(ret.splitlines()):
        if line.startswith(MARK):
            try:
                return json.loads(line[len(MARK):]), None
            except ValueError as e:
                return None, 'unreadable scanner output: %s' % e
    return None, 'the scanner did not report a result: %s' % ret.strip()[-400:]


def record(rid, minion, ret, ts):
    data, perr = parse_return(ret)
    if data is None:
        row = (rid, minion, ts, 0, perr, None, None, None, None)
    else:
        row = (rid, minion, ts, 1 if data.get('ok') else 0, data.get('error'), json.dumps(data.get('os') or {}), data.get('oscap'),
               data.get('seconds'), json.dumps(data.get('results') or {}))
    S().run('INSERT OR IGNORE INTO cmp_results(run_id, minion, ts, ok, error, os, oscap, seconds, results) VALUES(?,?,?,?,?,?,?,?,?)', row)


def on_job_ret(jid, minion, data, ts):
    rid = ACTIVE.get(jid)
    if not rid:
        return
    ret = data.get('return')
    if data.get('retcode') not in (0, None) and not (isinstance(ret, str) and MARK in ret):
        ret = 'cmd.run failed (retcode %s): %s' % (data.get('retcode'), ret if isinstance(ret, str) else json.dumps(ret, default=str))
    record(rid, minion, ret, ts)
    check_done(rid, ts)


def check_done(rid, ts, force=False):
    run = S().one('SELECT * FROM cmp_runs WHERE id=?', (rid,))
    if not run or run['status'] != 'running':
        return
    want = json.loads(run['minions'] or '[]')
    have = {r['minion']: r for r in S().all('SELECT minion, ok FROM cmp_results WHERE run_id=?', (rid,))}
    if not force and (not want or any(m not in have for m in want)):
        return
    for m in want:
        if m not in have:
            S().run('INSERT OR IGNORE INTO cmp_results(run_id, minion, ts, ok, error) VALUES(?,?,?,0,?)',
                    (rid, m, ts, 'the minion did not return a result within %d minutes' % (RUN_TIMEOUT // 60)))
    failed = S().one('SELECT COUNT(*) AS n FROM cmp_results WHERE run_id=? AND ok=0', (rid,))['n']
    status = 'done' if not failed else 'partial' if failed < len(want) else 'failed'
    S().run('UPDATE cmp_runs SET status=?, done_ts=? WHERE id=?', (status, ts, rid))
    ACTIVE.pop(run['jid'], None)
    pol = S().one('SELECT data FROM cmp_policies WHERE id=?', (run['policy_id'],))
    name = json.loads(pol['data'])['name'] if pol else run['policy_id']
    what = 'Remediation' if run['kind'] == 'remediate' else 'Assessment'
    if failed:
        C['notify'](ts, 'compliance', 'cmp:%s' % run['policy_id'], '%s of policy %s failed on %d of %d minions.' % (what, name, failed, len(want)),
                    '#/compliance/policy/%s/activity' % run['policy_id'])


def checker_loop(stop):
    """Finishes runs whose events were missed (service restart) from the job cache, and times out silent minions."""
    while not stop.wait(30):
        ts = time.time()
        try:
            for run in S().all("SELECT id, jid, ts, minions FROM cmp_runs WHERE status='running'"):
                if ts - run['ts'] < 90:
                    continue
                have = {r['minion'] for r in S().all('SELECT minion FROM cmp_results WHERE run_id=?', (run['id'],))}
                missing = [m for m in json.loads(run['minions'] or '[]') if m not in have]
                if missing and run['jid']:
                    try:
                        rc = salt.runner.RunnerClient(dict(C['opts']))
                        found = rc.cmd('jobs.lookup_jid', [run['jid']], print_event=False) or {}
                        for m in missing:
                            if m in found:
                                record(run['id'], m, found[m], ts)
                    except Exception:
                        log.exception('job cache lookup for %s failed', run['jid'])
                check_done(run['id'], ts, force=ts - run['ts'] > RUN_TIMEOUT)
        except Exception:
            log.exception('compliance run check failed')


# ---------------------------------------------------------------- API
def r_benchmarks(h, user, qs):
    rows = S().all('SELECT * FROM cmp_benchmarks ORDER BY product, added DESC')
    used = {}
    for r in S().all('SELECT data FROM cmp_policies'):
        b = json.loads(r['data'])['benchmarkId']
        used[b] = used.get(b, 0) + 1
    return {'items': [dict(bench_view(r), policies=used.get(r['id'], 0)) for r in rows], 'content': dict(CONTENT),
            'settings': settings(), 'contentDir': CONTENT_DIR}


def r_benchmark(h, user, qs, bid):
    return bench_view(get_bench(bid))


def r_benchmark_delete(h, user, qs, bid):
    r = get_bench(bid)
    for p in S().all('SELECT data FROM cmp_policies'):
        if json.loads(p['data'])['benchmarkId'] == bid:
            raise err(409, 'Policy %s uses this benchmark. Change or delete the policy first.' % json.loads(p['data'])['name'])
    with S().tx() as db:
        db.execute('DELETE FROM cmp_rules WHERE bench=?', (bid,))
        db.execute('DELETE FROM cmp_benchmarks WHERE id=?', (bid,))
    path = os.path.join(CONTENT_DIR, r['file'])
    if os.path.exists(path):
        os.remove(path)
    C['audit'](time.time(), user, 'compliance', 'deleted benchmark', '%s %s' % (r['title'], r['version']))
    return {'deleted': bid}


def r_checks(h, user, qs, bid):
    brow = get_bench(bid)
    pid = (qs.get('profile') or [''])[0]
    rules = profile_of(brow, pid)['rules'] if pid else None
    return {'benchmark': bench_view(brow), 'profile': pid or None,
            'items': [dict(r, fixable=bool(r['fixable'])) for r in rule_rows(bid, rules)]}


def r_rule(h, user, qs, bid, rule):
    r = S().one('SELECT * FROM cmp_rules WHERE bench=? AND rule=?', (bid, rule))
    if not r:
        raise err(404, 'Check not found.')
    r['refs'] = json.loads(r['refs'] or '[]')
    r['profiles'] = [p['title'] for p in json.loads(get_bench(bid)['profiles']) if rule in p['rules']]
    return r


def r_content_download(h, user, qs):
    b = h.body()
    cur = settings()
    version = str(b.get('version') or cur['contentVersion']).strip()
    if not re.match(r'^\d+\.\d+\.\d+$', version):
        raise err(400, 'The content version looks like 0.1.83.')
    products = b.get('products') or cur['products']
    products = [p for p in (str(x).strip() for x in products) if re.match(r'^[a-z0-9]+$', p)]
    if not products:
        raise err(400, 'Choose at least one product, for example ubuntu2404.')
    cur.update(contentVersion=version, products=products)
    C['kv_put']('compliance', cur)
    start_download(version, products, user)
    C['audit'](time.time(), user, 'compliance', 'started content download', version, ', '.join(products))
    return dict(CONTENT)


def r_content_rescan(h, user, qs):
    return rescan(user)


def r_minion_files(h, user, qs):
    minion = (qs.get('minion') or [''])[0]
    return {'minion': minion, 'dir': MINION_CONTENT, 'files': minion_files(minion)}


def r_minion_import(h, user, qs):
    b = h.body()
    return import_from_minion(str(b.get('minion') or ''), str(b.get('file') or ''), user)


def r_settings_put(h, user, qs):
    b = h.body()
    cur = settings()
    if 'contentBaseUrl' in b:
        v = str(b.get('contentBaseUrl') or '').strip().rstrip('/')
        if v and not re.match(r'^https?://[\w.:\[\]-]+(/[\w./-]*)?$', v):
            raise err(400, 'The content URL looks like https://10.20.44.77 (the master as the minions reach it).')
        cur['contentBaseUrl'] = v
    if 'products' in b:
        cur['products'] = [p for p in (str(x).strip() for x in b['products'] or []) if re.match(r'^[a-z0-9]+$', p)]
    if 'contentVersion' in b:
        v = str(b['contentVersion']).strip()
        if not re.match(r'^\d+\.\d+\.\d+$', v):
            raise err(400, 'The content version looks like 0.1.83.')
        cur['contentVersion'] = v
    C['kv_put']('compliance', cur)
    C['audit'](time.time(), user, 'compliance', 'changed compliance settings', '', cur)
    return cur


def r_policies(h, user, qs):
    return {'items': policy_list()}


def r_policy_create(h, user, qs):
    p = validate_policy(h.body())
    pid, ts = uuid.uuid4().hex, time.time()
    S().run('INSERT INTO cmp_policies(id, data, created, updated) VALUES(?,?,?,?)', (pid, json.dumps(p), ts, ts))
    C['audit'](ts, user, 'compliance', 'created policy', p['name'], p)
    return policy_row(pid)


def r_policy_update(h, user, qs, pid):
    policy_row(pid)
    b = h.body()
    b['_id'] = pid
    p = validate_policy(b)
    ts = time.time()
    S().run('UPDATE cmp_policies SET data=?, updated=? WHERE id=?', (json.dumps(p), ts, pid))
    C['audit'](ts, user, 'compliance', 'changed policy', p['name'], p)
    return policy_row(pid)


def r_policy_delete(h, user, qs, pid):
    p = policy_row(pid)
    if S().one("SELECT id FROM cmp_runs WHERE policy_id=? AND status='running'", (pid,)):
        raise err(409, 'An assessment or remediation of this policy is still running.')
    with S().tx() as db:
        db.execute('DELETE FROM cmp_results WHERE run_id IN (SELECT id FROM cmp_runs WHERE policy_id=?)', (pid,))
        db.execute('DELETE FROM cmp_runs WHERE policy_id=?', (pid,))
        db.execute('DELETE FROM cmp_exemptions WHERE policy_id=?', (pid,))
        db.execute('DELETE FROM cmp_policies WHERE id=?', (pid,))
    C['audit'](time.time(), user, 'compliance', 'deleted policy', p['name'])
    return {'deleted': pid}


def r_policy(h, user, qs, pid):
    p = policy_row(pid)
    brow = S().one('SELECT * FROM cmp_benchmarks WHERE id=?', (p['benchmarkId'],))
    if brow:
        prof = next((x for x in json.loads(brow['profiles']) if x['id'] == p['profileId']), None)
        p.update(benchmark=bench_view(brow, False), profile=prof['title'] if prof else p['profileId'],
                 checks=len(prof['rules']) if prof else 0)
    running = S().one("SELECT id, kind, ts, jid FROM cmp_runs WHERE policy_id=? AND status='running' ORDER BY ts DESC LIMIT 1", (pid,))
    return dict(p, summary=summarize(pid, p), running=running)


def r_policy_checks(h, user, qs, pid):
    return checks_view(pid)


def r_policy_assess(h, user, qs, pid):
    b = h.body()
    return start_run(h, user, pid, 'assess', minions=b.get('minions'))


def r_policy_remediate(h, user, qs, pid):
    b = h.body()
    return start_run(h, user, pid, 'remediate', rules=b.get('rules'), minions=b.get('minions'))


def r_policy_activity(h, user, qs, pid):
    policy_row(pid)
    runs = S().all('SELECT id, kind, jid, user, ts, done_ts, status, minions, rules FROM cmp_runs WHERE policy_id=? ORDER BY ts DESC LIMIT 200', (pid,))
    for r in runs:
        r['minions'] = json.loads(r['minions'] or '[]')
        r['rules'] = json.loads(r['rules'] or '[]')
        res = S().all('SELECT minion, ok, error, seconds FROM cmp_results WHERE run_id=?', (r['id'],))
        r['returned'] = len(res)
        r['failed'] = [{'minion': x['minion'], 'error': x['error']} for x in res if not x['ok']]
    return {'items': runs}


def r_run(h, user, qs, rid):
    run = S().one('SELECT * FROM cmp_runs WHERE id=?', (rid,))
    if not run:
        raise err(404, 'Run not found.')
    run['minions'] = json.loads(run['minions'] or '[]')
    run['rules'] = json.loads(run['rules'] or '[]')
    out = []
    for x in S().all('SELECT * FROM cmp_results WHERE run_id=?', (rid,)):
        res = json.loads(x['results'] or '{}')
        c = {}
        for v in res.values():
            if v != 'notselected':
                c[v] = c.get(v, 0) + 1
        out.append({'minion': x['minion'], 'ts': x['ts'], 'ok': bool(x['ok']), 'error': x['error'], 'oscap': x['oscap'],
                    'seconds': x['seconds'], 'os': json.loads(x['os']) if x['os'] else None, 'counts': c,
                    'results': {k: v for k, v in res.items() if v != 'notselected'} if run['kind'] == 'remediate' else None})
    run['results'] = out
    return run


def r_exemption_add(h, user, qs, pid):
    p = policy_row(pid)
    b = h.body()
    rules = [str(r) for r in (b.get('rules') or ([b['rule']] if b.get('rule') else []))]
    prof = profile_of(get_bench(p['benchmarkId']), p['profileId'])
    rules = [r for r in rules if r in set(prof['rules'])]
    if not rules:
        raise err(400, 'Choose the checks to exempt.')
    minion = str(b.get('minion') or '*').strip() or '*'
    if minion != '*' and not re.match(r'^[\w.-]+$', minion):
        raise err(400, 'Unknown minion %s.' % minion)
    reason = str(b.get('reason') or '').strip()
    if not reason:
        raise err(400, 'Give the reason for the exemption.')
    ts = time.time()
    ex = exemptions(pid)
    added = 0
    for r in rules:
        if not any(e['rule'] == r and e['minion'] == minion for e in ex):
            S().run('INSERT INTO cmp_exemptions(policy_id, rule, minion, reason, user, ts) VALUES(?,?,?,?,?,?)',
                    (pid, r, minion, reason[:500], user, ts))
            added += 1
    C['audit'](ts, user, 'compliance', 'exempted checks', p['name'], '%d checks on %s: %s' % (added, 'all minions' if minion == '*' else minion, reason))
    return {'added': added, 'items': exemptions(pid)}


def r_exemptions(h, user, qs, pid):
    policy_row(pid)
    return {'items': exemptions(pid)}


def r_exemption_delete(h, user, qs, pid, eid):
    p = policy_row(pid)
    e = S().one('SELECT * FROM cmp_exemptions WHERE id=? AND policy_id=?', (int(eid), pid))
    if not e:
        raise err(404, 'Exemption not found.')
    S().run('DELETE FROM cmp_exemptions WHERE id=?', (int(eid),))
    C['audit'](time.time(), user, 'compliance', 'removed exemption', p['name'], '%s on %s' % (e['rule'], e['minion']))
    return {'deleted': int(eid), 'items': exemptions(pid)}


H = '([0-9a-f]{32})'
ROUTES = (
    ('GET', '/compliance/benchmarks', r_benchmarks),
    ('GET', '/compliance/benchmarks/([0-9a-f]{64})', r_benchmark),
    ('DELETE', '/compliance/benchmarks/([0-9a-f]{64})', r_benchmark_delete),
    ('GET', '/compliance/benchmarks/([0-9a-f]{64})/checks', r_checks),
    ('GET', '/compliance/benchmarks/([0-9a-f]{64})/checks/([\\w.-]+)', r_rule),
    ('POST', '/compliance/content/download', r_content_download),
    ('POST', '/compliance/content/rescan', r_content_rescan),
    ('GET', '/compliance/content/minion', r_minion_files),
    ('POST', '/compliance/content/minion', r_minion_import),
    ('PUT', '/compliance/settings', r_settings_put),
    ('GET', '/compliance/policies', r_policies),
    ('POST', '/compliance/policies', r_policy_create),
    ('GET', '/compliance/policies/' + H, r_policy),
    ('PUT', '/compliance/policies/' + H, r_policy_update),
    ('DELETE', '/compliance/policies/' + H, r_policy_delete),
    ('GET', '/compliance/policies/' + H + '/checks', r_policy_checks),
    ('POST', '/compliance/policies/' + H + '/assess', r_policy_assess),
    ('POST', '/compliance/policies/' + H + '/remediate', r_policy_remediate),
    ('GET', '/compliance/policies/' + H + '/activity', r_policy_activity),
    ('GET', '/compliance/policies/' + H + '/exemptions', r_exemptions),
    ('POST', '/compliance/policies/' + H + '/exemptions', r_exemption_add),
    ('DELETE', '/compliance/policies/' + H + '/exemptions/(\\d+)', r_exemption_delete),
    ('GET', '/compliance/runs/' + H, r_run),
)
