#!/usr/bin/env python3
"""Parallel incremental Lean build for the bsd-further tree, without Lake.

usage: build.py SRC OUT [--base BASE] [--jobs N] [--threads T] [--first FILE] [--dry] ROOT_MODULE...

Compiles every module in the import cone of the ROOT_MODULEs from SRC into OUT (olean, olean.private,
olean.server, ir).  A module is recompiled only when its source, its options, or the exported interface of a
module it can see has changed, so a proof-only edit does not rebuild importers.  With --base, OUT is an
overlay: modules whose stamp matches BASE are taken from BASE and nothing is copied.

Options follow lakefile.lean: autoImplicit=false everywhere, the two backward options under BSD.RADCOM.
This is a fast check for work in progress.  `lake build` on the final tree remains the reference.
"""
import argparse, glob, hashlib, heapq, json, os, re, subprocess, sys, time

# BSD_LEAN and BSD_DEPS (colon-separated olean roots of Mathlib and its dependencies) override the defaults.
LEAN = os.environ.get('BSD_LEAN', '/home/cinna/.elan/toolchains/leanprover--lean4---v4.34.1/bin/lean')
DEPS = os.environ['BSD_DEPS'].split(':') if os.environ.get('BSD_DEPS') else (
    ['/home/cinna/.cache/agent-work/bsd-claude/mathlib/lean'] + sorted(
        glob.glob('/home/cinna/.cache/agent-work/bsd-claude/mathlib/packages/*')))
RADCOM = 'OAI.NumberTheory.BSD.RADCOM'
IMP = re.compile(r'^(public\s+)?(meta\s+)?import\s+(all\s+)?(\S+)')
EXT = ['.olean', '.olean.private', '.olean.server', '.ir', '.ir.sig', '.ilean']


def options(mod):
    o = ['-DautoImplicit=false']
    if mod == RADCOM or mod.startswith(RADCOM + '.'):
        o += ['-Dbackward.isDefEq.respectTransparency=false',
              '-Dbackward.inferInstanceAs.wrap.reuseSubInstances=false']
    return o


def header(path):
    """Imports in the module header: (name, public, all)."""
    deps, comment = [], False
    with open(path, encoding='utf-8') as f:
        for line in f:
            s = line.strip()
            if comment:
                comment = '-/' not in s
                continue
            if not s or s.startswith('--'):
                continue
            if s.startswith('/-'):
                comment = '-/' not in s[2:]
                continue
            if s in ('module', 'prelude'):
                continue
            m = IMP.match(s)
            if not m:
                break
            deps.append((m.group(4), bool(m.group(1)), bool(m.group(3))))
    return deps


def sha(*parts):
    h = hashlib.sha1()
    for p in parts:
        h.update(p if isinstance(p, bytes) else p.encode())
        h.update(b'\0')
    return h.hexdigest()


def fhash(paths):
    h = hashlib.sha1()
    for p in paths:
        try:
            with open(p, 'rb') as f:
                h.update(f.read())
        except FileNotFoundError:
            h.update(b'<none>')
        h.update(b'\0')
    return h.hexdigest()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('src'); ap.add_argument('out'); ap.add_argument('roots', nargs='*')
    ap.add_argument('--roots-file', help='file with one root module per line, added to ROOT_MODULE...')
    ap.add_argument('--skip-missing', action='store_true', help='ignore roots that have no source file')
    ap.add_argument('--manifest', help='write a JSON record of this run: stamp records of the roots, failures, '
                                       'and the list of files written (for a distributed build)')
    ap.add_argument('--base'); ap.add_argument('--jobs', type=int, default=4)
    ap.add_argument('--threads', type=int, default=2); ap.add_argument('--first')
    ap.add_argument('--min-mem', type=float, default=4.0, help='GB that must stay available before starting a job')
    ap.add_argument('--max-load', type=float, default=0, help='hold new jobs while the 1-minute load is above this')
    ap.add_argument('--dry', action='store_true')
    ap.add_argument('--deadline', type=float, default=0, help='minutes after which no new compile is started')
    ap.add_argument('--module-timeout', type=float, default=20,
                    help='minutes after which one compile is stopped and counted as failed (0: never)')
    ap.add_argument('--adopt', action='store_true',
                    help='OUT holds artifacts built elsewhere from exactly SRC (e.g. copied from a lake build): '
                         'stamp them instead of compiling. Only modules whose imports were all adopted are stamped.')
    ap.add_argument('--lock', help='take this flock around every compile, so only one lean runs at a time')
    ap.add_argument('--keep-going', action='store_true',
                    help='when a module has errors, compile it once more with kg.lean, which writes the object anyway '
                         '(failed proofs are sorry), so that its importers can be compiled too.  Such an object is '
                         'marked bad in its stamp record, its importers are marked tainted, and neither counts as '
                         'valid in a build without this flag')
    ap.add_argument('--idle', action='store_true', help='with --lock: compile only when nobody holds or waits on the lock')
    a = ap.parse_args()
    src, out, base = os.path.realpath(a.src), os.path.realpath(a.out), a.base and os.path.realpath(a.base)
    rel = lambda m: m.replace('.', '/')
    srcfile = lambda m: os.path.join(src, rel(m) + '.lean')

    # import graph of the cone
    roots = list(a.roots)
    if a.roots_file:
        roots += [l.split()[0] for l in open(a.roots_file) if l.strip() and not l.startswith('#')]
    if a.skip_missing:
        gone = [m for m in roots if not os.path.exists(srcfile(m))]
        if gone:
            print(f'skipping {len(gone)} roots without source, e.g. {gone[0]}')
        roots = [m for m in roots if os.path.exists(srcfile(m))]
    if not roots:
        sys.exit('no roots')
    deps, missing, todo = {}, [], list(roots)
    while todo:
        m = todo.pop()
        if m in deps:
            continue
        if not os.path.exists(srcfile(m)):
            sys.exit(f'no source for root {m}')
        ds = []
        for d, pub, al in header(srcfile(m)):
            if d.split('.')[0] in ('OAI', 'ComparatorChallenges'):
                if os.path.exists(srcfile(d)):
                    ds.append((d, pub, al)); todo.append(d)
                else:
                    missing.append((m, d))
        deps[m] = ds
    if missing:
        for m, d in missing[:20]:
            print(f'MISSING IMPORT {m} -> {d}')
        sys.exit(1)
    rdeps = {m: set() for m in deps}
    for m, ds in deps.items():
        for d, _, _ in ds:
            rdeps[d].add(m)

    prio = {m: 1 for m in deps}
    if a.first:
        st = [l.strip() for l in open(a.first) if l.strip() in deps]
        while st:
            m = st.pop()
            if prio[m] == 0:
                continue
            prio[m] = 0
            st += [d for d, _, _ in deps[m]]
    # modules with many transitive importers first within a priority class
    weight = {m: len(rdeps[m]) for m in deps}

    def stampfile(root, m): return os.path.join(root, rel(m) + '.stamp')

    def readstamp(root, m):
        try:
            with open(stampfile(root, m)) as f:
                return json.load(f)
        except (FileNotFoundError, ValueError):
            return None

    info = {}        # module -> stamp record of the artifacts in use
    state = {}       # ok | failed | blocked
    remaining = {m: len(set(d for d, _, _ in deps[m])) for m in deps}
    ready = [(prio[m], -weight[m], m) for m in deps if remaining[m] == 0]
    heapq.heapify(ready)
    running = {}
    built = reused = 0
    newfiles, compiled, tried = [], [], {}
    kept = {}        # module -> stamp, for modules with errors whose object was written anyway (--keep-going)
    KG = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'kg.lean')
    t0 = time.time()
    os.makedirs(os.path.join(out, 'logs'), exist_ok=True)
    logf = open(os.path.join(out, 'build.log'), 'a')

    def log(s):
        logf.write(s + '\n'); logf.flush()

    def want(m):
        srcb = open(srcfile(m), 'rb').read()
        parts = [srcb, ' '.join(options(m))]
        for d, pub, al in sorted(set(deps[m])):
            parts.append(d + ':' + info[d]['pubsig'] + (':' + info[d]['p'] if al else ''))
        return sha(*parts)

    def finish(m, ok, rec=None):
        nonlocal built
        if ok:
            state[m] = 'ok'; info[m] = rec
            for r in rdeps[m]:
                remaining[r] -= 1
                if remaining[r] == 0 and r not in state:
                    heapq.heappush(ready, (prio[r], -weight[r], r))
        else:
            state[m] = 'failed'
            st = list(rdeps[m])
            while st:
                r = st.pop()
                if r not in state:
                    state[r] = 'blocked'; st += rdeps[r]

    def record(m, stamp, root, secs):
        p = os.path.join(root, rel(m))
        x = fhash([p + '.olean', p + '.ir', p + '.ir.sig'])
        pv = fhash([p + '.olean.private'])
        pubsig = sha(x, *sorted(info[d]['pubsig'] for d, pub, _ in set(deps[m]) if pub))
        rec = {'stamp': stamp, 'x': x, 'p': pv, 'pubsig': pubsig, 'secs': secs}
        if any(info[d].get('bad') or info[d].get('taint') for d, _, _ in deps[m]):
            rec['taint'] = True          # compiled against an object that came from a module with errors
        return rec

    def start(m):
        nonlocal reused
        stamp = want(m)
        for root in (out, base):
            if not root:
                continue
            rec = readstamp(root, m)
            if rec and rec['stamp'] == stamp and os.path.exists(os.path.join(root, rel(m) + '.olean')) \
                    and (a.keep_going or not (rec.get('bad') or rec.get('taint'))):
                if rec.get('bad'):
                    kept[m] = stamp
                if root == base:
                    # Lean resolves every OAI module in the first LEAN_PATH root that has an OAI directory,
                    # so the overlay must be a complete view: link the base artifacts into it.
                    os.makedirs(os.path.dirname(os.path.join(out, rel(m))), exist_ok=True)
                    try: os.remove(os.path.join(out, rel(m) + '.stamp'))
                    except FileNotFoundError: pass
                    for e in EXT:
                        s_, d_ = os.path.join(base, rel(m) + e), os.path.join(out, rel(m) + e)
                        if os.path.islink(d_) and os.readlink(d_) == s_:
                            continue
                        if os.path.lexists(d_):
                            os.remove(d_)
                        if os.path.exists(s_):
                            os.symlink(s_, d_)
                reused += 1
                finish(m, True, rec)
                return
        if a.adopt:
            if os.path.exists(os.path.join(out, rel(m) + '.olean')):
                rec = record(m, stamp, out, 0)
                with open(stampfile(out, m), 'w') as f:
                    json.dump(rec, f)
                reused += 1
                finish(m, True, rec)
            else:
                finish(m, False)
            return
        if a.dry:
            print('stale', m); finish(m, True, {'stamp': stamp, 'x': stamp, 'p': stamp, 'pubsig': stamp, 'secs': 0})
            return
        o = os.path.join(out, rel(m))
        os.makedirs(os.path.dirname(o), exist_ok=True)
        for e in EXT + ['.stamp']:      # never write through a link into the base
            if os.path.lexists(o + e):
                os.remove(o + e)
        lp = os.path.join(out, 'logs', m + '.log')
        env = dict(os.environ, LEAN_PATH=':'.join([out] + DEPS),
                   LEAN_NUM_THREADS=str(a.threads), LEAN_ABORT_ON_PANIC='1')
        cmd = ((['flock', '-n', '-E', '99', a.lock] if a.idle else ['flock', a.lock]) if a.lock else []) \
            + ['nice', '-n', '19', 'ionice', '-c3', LEAN] + options(m) + ['-o', o + '.olean', '-i', o + '.ilean', rel(m) + '.lean']
        tried[m] = stamp
        running[m] = (subprocess.Popen(cmd, cwd=src, env=env, stdout=open(lp, 'w'), stderr=subprocess.STDOUT),
                      stamp, time.time(), lp, False)

    def start_kg(m, stamp, lp):
        # second try of a module with errors: same inputs, but the object is written whatever happens
        o = os.path.join(out, rel(m))
        for e in EXT + ['.stamp']:
            if os.path.lexists(o + e):
                os.remove(o + e)
        env = dict(os.environ, LEAN_PATH=':'.join([out] + DEPS),
                   LEAN_NUM_THREADS=str(a.threads), LEAN_ABORT_ON_PANIC='1')
        cmd = ['nice', '-n', '19', 'ionice', '-c3', LEAN, '--run', KG, rel(m) + '.lean', o + '.olean'] \
            + [x[2:] for x in options(m) if x.startswith('-D')]
        running[m] = (subprocess.Popen(cmd, cwd=src, env=env, stdout=open(lp + '.kg', 'w'), stderr=subprocess.STDOUT),
                      stamp, time.time(), lp, True)

    def memfree():
        for l in open('/proc/meminfo'):
            if l.startswith('MemAvailable'):
                return int(l.split()[1]) / 1048576
        return 99

    last = 0
    while ready or running:
        if a.deadline and time.time() - t0 > a.deadline * 60:
            if not running:
                log('DEADLINE'); print('deadline reached, stopping with work left'); break
            ready_blocked = True
        else:
            ready_blocked = False
        while ready and len(running) < a.jobs and not ready_blocked:
            if running and (memfree() < a.min_mem or (a.max_load and os.getloadavg()[0] > a.max_load)):
                break
            _, _, m = heapq.heappop(ready)
            if m not in state:
                start(m)
        for m, (p, stamp, ts, lp, is_kg) in list(running.items()):
            rc = p.poll()
            if rc is None:
                if a.module_timeout and time.time() - ts > a.module_timeout * 60:
                    p.kill(); p.wait()
                    del running[m]
                    with open(lp + ('.kg' if is_kg else ''), 'a') as f:
                        f.write(f'{rel(m)}.lean:1:0: error: stopped after {a.module_timeout:g} minutes\n')
                    log(f'TIMEOUT {m} {round(time.time() - ts, 1)}')
                    print(f'FAIL {m} (log {lp}); stopped after {a.module_timeout:g} minutes', flush=True)
                    finish(m, False)
                continue
            del running[m]
            if is_kg:
                secs = round(time.time() - ts, 1)
                if rc in (0, 1) and os.path.exists(os.path.join(out, rel(m) + '.olean')):
                    rec = record(m, stamp, out, secs)
                    rec['bad'] = True
                    with open(stampfile(out, m), 'w') as f:
                        json.dump(rec, f)
                    kept[m] = stamp
                    newfiles.extend(rel(m) + e for e in EXT + ['.stamp'] if os.path.exists(os.path.join(out, rel(m) + e)))
                    log(f'KEPT {m} {secs}')
                    print(f'FAIL {m} (log {lp}); object written anyway', flush=True)
                    finish(m, True, rec)
                else:
                    log(f'FAIL {m} {secs} rc={rc} (no object even with kg)')
                    print(f'FAIL {m} (log {lp}); no object', flush=True)
                    finish(m, False)
                continue
            if rc == 99 and a.idle:      # the shared lock was busy: other workers go first
                time.sleep(20)
                start(m)
                continue
            secs = round(time.time() - ts, 1)
            if rc == 0:
                rec = record(m, stamp, out, secs)
                with open(stampfile(out, m), 'w') as f:
                    json.dump(rec, f)
                built += 1
                compiled.append(m)
                newfiles.extend(rel(m) + e for e in EXT + ['.stamp'] if os.path.exists(os.path.join(out, rel(m) + e)))
                if os.path.getsize(lp) == 0:
                    os.remove(lp)
                log(f'ok {m} {secs}')
                finish(m, True, rec)
            elif a.keep_going:
                log(f'FAIL {m} {secs} rc={rc}, trying kg')
                start_kg(m, stamp, lp)
            else:
                log(f'FAIL {m} {secs} rc={rc}')
                print(f'FAIL {m} (log {lp})', flush=True)
                finish(m, False)
        if time.time() - last > 60:
            last = time.time()
            done = sum(1 for s in state.values() if s == 'ok')
            bad = sum(1 for s in state.values() if s != 'ok')
            json.dump({'total': len(deps), 'ok': done, 'built': built, 'reused': reused, 'failed_or_blocked': bad,
                       'running': sorted(running), 'elapsed': round(time.time() - t0), 'time': time.strftime('%F %T')},
                      open(os.path.join(out, 'status.json'), 'w'))
        if running:
            time.sleep(0.2)
    failed = sorted(m for m, s in state.items() if s == 'failed')
    blocked = sum(1 for s in state.values() if s == 'blocked')
    done = sum(1 for s in state.values() if s == 'ok')
    done -= len(kept)
    msg = (f'modules {len(deps)}  ok {done}  compiled {built}  reused {reused}  failed {len(failed)}  '
           f'with errors but object kept {len(kept)}  blocked {blocked}  {round(time.time() - t0)}s')
    print(msg); log('DONE ' + msg)
    json.dump({'total': len(deps), 'ok': done, 'built': built, 'reused': reused, 'failed': failed, 'blocked': blocked,
               'kept': sorted(kept),
               'running': [], 'elapsed': round(time.time() - t0), 'time': time.strftime('%F %T'), 'finished': True},
              open(os.path.join(out, 'status.json'), 'w'))
    if a.manifest:
        want_roots = set(roots)
        json.dump({'records': {m: info[m] for m in deps if state.get(m) == 'ok' and (m in want_roots or m in tried)},
                   'failed': {m: tried.get(m, '') for m in failed},
                   'kept': {m: {'stamp': st, 'behind': bool(info[m].get('taint'))} for m, st in sorted(kept.items())},
                   'compiled': compiled, 'files': newfiles, 'wall': round(time.time() - t0),
                   'secs': round(sum(info[m]['secs'] for m in compiled), 1)},
                  open(a.manifest, 'w'))
    for m in failed[:40]:
        print('FAILED', m)
    for m in sorted(kept)[:40]:
        print('FAILED (object kept)', m)
    sys.exit(1 if failed or kept else 0)


if __name__ == '__main__':
    main()
