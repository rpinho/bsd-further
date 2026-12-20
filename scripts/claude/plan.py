#!/usr/bin/env python3
"""plan.py SRC --manifests DIR [--out DIR] [--shards N] [--minutes M] [--roots-file F] [ROOT...]

Plans one wave of a distributed build.  Reads the manifests that build.py wrote in earlier waves (and in base
runs), works out which modules of the import cone already have valid objects, and splits modules that still
need compiling into shards.  A module goes to a shard only when every import of it that is not valid yet sits
in the same shard, so shards never wait for one another.  Each shard gets whole remaining cones, largest first,
up to a cost budget measured in source lines and calibrated from the compile times seen so far.

Writes DIR/shard-K.txt (one module per line) and prints a JSON summary.  With $GITHUB_OUTPUT set it also writes
matrix=[shard numbers], finished=true|false and wave statistics there.
"""
import argparse, collections, glob, json, os, sys
import numpy as np
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import build as B


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('src'); ap.add_argument('roots', nargs='*')
    ap.add_argument('--roots-file'); ap.add_argument('--manifests', required=True)
    ap.add_argument('--out'); ap.add_argument('--shards', type=int, default=19)
    ap.add_argument('--minutes', type=float, default=12, help='target compile time of one shard')
    ap.add_argument('--budget', type=float, default=0, help='fixed budget in cost units (default: calibrated)')
    ap.add_argument('--keep-going', action='store_true',
                    help='objects of modules with errors (records marked bad) and of their importers (marked '
                         'taint) count for planning, as build.py --keep-going uses them; without the flag such '
                         'records are ignored')
    a = ap.parse_args()
    src = os.path.realpath(a.src)
    path = lambda m: os.path.join(src, m.replace('.', '/') + '.lean')
    roots = list(a.roots)
    if a.roots_file and os.path.exists(a.roots_file):
        roots += [l.split()[0] for l in open(a.roots_file) if l.strip() and not l.startswith('#')]
    roots = [m for m in roots if os.path.exists(path(m))] or ['OAI.NumberTheory.BSD.WeakBSD']

    deps, cost, srcb, todo = {}, {}, {}, list(roots)
    while todo:
        m = todo.pop()
        if m in deps:
            continue
        srcb[m] = open(path(m), 'rb').read()
        deps[m] = [(d, pub, al) for d, pub, al in B.header(path(m))
                   if d.split('.')[0] in ('OAI', 'ComparatorChallenges') and os.path.exists(path(d))]
        cost[m] = srcb[m].count(b'\n') + 40
        todo.extend(d for d, _, _ in deps[m])

    # manifests, oldest first (file names sort by run and wave)
    rec, failed, units, secs = {}, {}, 0.0, 0.0
    for f in sorted(glob.glob(os.path.join(a.manifests, '**', '*.json'), recursive=True)):
        try:
            man = json.load(open(f))
        except ValueError:
            continue
        for m, r in man.get('records', {}).items():
            if (r.get('bad') or r.get('taint')) and not a.keep_going:
                continue
            rec[m] = r; failed.pop(m, None)
        for m, st in man.get('failed', {}).items():
            failed[m] = st; rec.pop(m, None)
        for m in man.get('compiled', []):
            if m in cost and m in man.get('records', {}):
                units += cost[m]; secs += man['records'][m].get('secs', 0)

    # validity, in dependency order: a record counts when its stamp is the one build.py would ask for now
    order, seen = [], set()
    for r in roots:
        st = [(r, iter(deps[r]))]
        if r in seen:
            continue
        seen.add(r)
        while st:
            m, it = st[-1]
            for d, _, _ in it:
                if d not in seen:
                    seen.add(d); st.append((d, iter(deps[d]))); break
            else:
                order.append(m); st.pop()
    valid, bad = set(), set()          # bad: failed with the current inputs, or behind such a failure
    for m in order:
        ds = sorted(set(deps[m]))
        if any(d in bad for d, _, _ in ds):
            bad.add(m); continue
        if not all(d in valid for d, _, _ in ds):
            continue
        parts = [srcb[m], ' '.join(B.options(m))]
        for d, pub, al in ds:
            parts.append(d + ':' + rec[d]['pubsig'] + (':' + rec[d]['p'] if al else ''))
        want = B.sha(*parts)
        if m in rec and rec[m]['stamp'] == want:
            valid.add(m)
        elif failed.get(m) == want:
            bad.add(m)
    rem = [m for m in order if m not in valid and m not in bad]      # dependency order
    n = len(rem)
    rate = units / secs if secs > 60 else 14.0                       # cost units per compile-second
    budget = a.budget or rate * 3.2 * a.minutes * 60                 # four compile slots, some contention
    shards = []
    if n:
        pos = {m: i for i, m in enumerate(rem)}
        c = np.array([cost[m] for m in rem], dtype=np.float64)
        C = np.zeros((n, n), dtype=bool)
        for i, m in enumerate(rem):
            C[i, i] = True
            for d, _, _ in deps[m]:
                j = pos.get(d)
                if j is not None:
                    C[i] |= C[j]
        cc = np.concatenate([C[k:k + 500].astype(np.float32) @ c.astype(np.float32) for k in range(0, n, 500)])
        budget = max(budget, float(cc.min()))                        # the smallest cone must fit somewhere
        # no more shards than the work can fill: a small change should not occupy every runner
        nsh = max(1, min(a.shards, int(np.ceil(float(c.sum()) / (0.6 * budget)))))
        owner = -np.ones(n, dtype=np.int64); load = np.zeros(nsh)
        for i in np.argsort(-cc, kind='stable'):
            if cc[i] > budget or owner[i] >= 0:
                continue
            row = C[i]
            own = np.unique(owner[row]); own = own[own >= 0]
            if len(own) == 0:
                s = int(np.argmin(load))
                if load[s] and load[s] + cc[i] > budget:
                    continue
                owner[row] = s; load[s] += cc[i]
            elif len(own) == 1:
                s = int(own[0]); new = row & (owner < 0); add = float(c[new].sum())
                if load[s] + add > budget:
                    continue
                owner[new] = s; load[s] += add
        shards = [[rem[i] for i in np.where(owner == s)[0]] for s in range(nsh)]
        shards = [s for s in shards if s]
    if a.out:
        os.makedirs(a.out, exist_ok=True)
        for k, s in enumerate(shards):
            open(os.path.join(a.out, f'shard-{k}.txt'), 'w').write('\n'.join(s) + '\n')
    fails = sorted(m for m in bad if m in failed)
    kept = sorted(m for m in valid if rec[m].get('bad'))            # errors, object written anyway
    primary = [m for m in kept if not rec[m].get('taint')]          # no module with errors among its imports
    tainted = sum(1 for m in valid if rec[m].get('taint') and not rec[m].get('bad'))
    summary = dict(modules=len(deps), valid=len(valid) - len(kept) - tainted, failed=len(fails) + len(kept),
                   kept=len(kept), primary=len(primary), tainted=tainted, blocked=len(bad) - len(fails),
                   remaining=n, planned=sum(len(s) for s in shards), shards=len(shards),
                   budget=round(budget), rate=round(rate, 1),
                   remaining_cost=int(sum(cost[m] for m in rem)), total_cost=int(sum(cost.values())))
    print(json.dumps(summary))
    for m in fails[:50]:
        print('FAILED', m)
    for m in primary[:80]:
        print('FAILED (object kept)', m)
    for m in [m for m in kept if rec[m].get('taint')][:80]:
        print('FAILED behind another failure (object kept)', m)
    go = os.environ.get('GITHUB_OUTPUT')
    if go:
        with open(go, 'a') as f:
            f.write('matrix=' + json.dumps(list(range(len(shards)))) + '\n')
            f.write('finished=' + ('true' if not shards else 'false') + '\n')
            f.write('complete=' + ('true' if n == 0 and not bad and not kept and not tainted else 'false') + '\n')
    gs = os.environ.get('GITHUB_STEP_SUMMARY')
    if gs:
        with open(gs, 'a') as f:
            f.write(f"| modules | valid | failed | behind a failure | still to build | planned now | shards |\n|---|---|---|---|---|---|---|\n"
                    f"| {len(deps)} | {len(valid)} | {len(fails)} | {len(bad) - len(fails)} | {n} | {summary['planned']} | {len(shards)} |\n\n")
            for m in fails[:50]:
                f.write(f'- failed: `{m}`\n')
            for m in primary[:80]:
                f.write(f'- failed, object kept: `{m}`\n')
            if kept:
                f.write(f'\n{len(kept)} modules have errors ({len(primary)} of them import no module with errors); '
                        f'{tainted} more compiled against their objects.\n')


if __name__ == '__main__':
    main()
