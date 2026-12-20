#!/usr/bin/env python3
"""summary.py OUT  -> Markdown summary of a build.py run; prints finished=true|false as the last line on stderr."""
import json, os, sys
out = sys.argv[1]
st = json.load(open(os.path.join(out, 'status.json')))
failed = st.get('failed', [])
if not isinstance(failed, list): failed = []
kept = st.get('kept', [])          # modules with errors whose object was written anyway (build.py --keep-going)
failed = failed + kept
blocked = st.get('blocked', st.get('failed_or_blocked', 0))
left = st['total'] - st['ok'] - len(failed) - (blocked if isinstance(blocked, int) else 0)
print(f"### Build of the import cone\n")
print(f"| modules | compiled or reused | failed | blocked by a failure | not reached yet |\n|---|---|---|---|---|")
print(f"| {st['total']} | {st['ok']} | {len(failed)} | {blocked} | {left} |\n")
if kept:
    print(f"{len(kept)} of the failed modules still got an object, so the modules that import them were compiled too.\n")
for m in failed[:30]:
    print(f"**{m}**\n\n```")
    try:
        print(''.join(open(os.path.join(out, 'logs', m + '.log'), errors='replace').readlines()[:25]).rstrip())
    except OSError:
        print('(no log)')
    print('```\n')
print('finished=' + ('true' if left <= 0 else 'false'), file=sys.stderr)
