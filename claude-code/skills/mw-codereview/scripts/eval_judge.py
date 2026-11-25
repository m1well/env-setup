"""Measures the verify step of the skill: an LLM judges single scanner hits, and its verdicts are compared
with a golden set of hits a person has checked.

    python3 scripts/eval_judge.py collect ROOT [ROOT ...] [--per-label 20] [--golden FILE]
    python3 scripts/eval_judge.py run [--golden FILE] [--model MODEL] [--jobs 4] [--limit N]

collect  reads the newest docs/mw-codereview-*/findings.json of every root: hits of an open finding are
         `real`, discarded hits are `false_positive`. Only hits that still fire on today's tree are kept,
         spread over roots and checks, highest severity first. Those verdicts came out of a review run -
         read the file and correct the labels before trusting any number.
run      scans every root again, hands each golden hit to `claude -p` with references/evaluation.md as the
         rubric, and prints the confusion table, precision, recall and every disagreement.
"""
import argparse
import itertools
import json
import subprocess
import sys
import tempfile
import time
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent
REFERENCES = HERE.parent / 'references'
GOLDEN = Path.home() / '.config' / 'mw-codereview' / 'golden.json'
SEVERITIES = ['critical', 'high', 'medium', 'low']
LABELS = ['real', 'false_positive']
VERDICTS = ['confirmed', 'suspicion', 'false_positive']
SCHEMA = {
    'type': 'object',
    'properties': {'reasoning': {'type': 'string'}, 'verdict': {'enum': VERDICTS}},
    'required': ['reasoning', 'verdict'],
    'additionalProperties': False,
}
PROMPT = """You verify one hit of a static scanner in the repository in the current directory. The scanner matches
patterns and decides nothing: the hit is a candidate, and your reading of the code is the verdict.

[{severity}] {check} - {title}
{where}
evidence: {evidence}
verify: {verify}

Open the file at the line, and the callers when the verdict depends on where a value comes from. Then decide:
- confirmed: the problem exists in this code
- suspicion: the code alone cannot decide it - it needs runtime, another system or the deployment
- false_positive: the code is fine; name what makes it so

Write the reasoning first, with file and line of what decided it, then the verdict.

Rules:
- Read config files (application*.yml, .properties, .env, realm exports) only with
  `python3 {scanner} . --cat <file>[:from-to]`. It masks secret values. Never Read or Grep them.
- docs/mw-codereview-* holds the output of earlier reviews. It is not evidence - do not open it.

How the checks are judged (the files it names are in {references}):

"""


def scan(root: Path) -> dict:
    with tempfile.TemporaryDirectory() as out:
        subprocess.run([sys.executable, str(HERE / 'scan.py'), str(root), '--no-tools', '--baseline', 'none',
                        '--out', out], check=True, capture_output=True)
        return json.loads((Path(out) / 'scan.json').read_text(encoding='utf-8'))


def labelled(root: Path) -> list[dict]:
    books = sorted(root.glob('docs/mw-codereview-*/findings.json'))
    if not books:
        sys.exit(f'{root}: no docs/mw-codereview-*/findings.json')
    book = json.loads(books[-1].read_text(encoding='utf-8'))
    notes = {
        'real': {key: f'{f["id"]} {f["title"]}' for f in book['findings'] if f['status'] == 'open'
                 for key in f.get('hits', [])},
        'false_positive': {d['key']: d.get('reason', '') for d in book['decisions'] if d['verdict'] == 'discarded'},
    }
    contradictory = notes['real'].keys() & notes['false_positive'].keys()
    return [{'root': str(root), 'key': h['key'], 'check': h['check'], 'severity': h['severity'], 'file': h['file'],
             'line': h.get('line'), 'label': label, 'note': note[h['key']]}
            for h in scan(root)['hits'] for label, note in notes.items()
            if h['key'] in note and h['key'] not in contradictory and h.get('file') and not h.get('secret')]


def spread(items: list[dict], n: int) -> list[dict]:
    buckets = defaultdict(list)
    for item in sorted(items, key=lambda i: (SEVERITIES.index(i['severity']), i['key'])):
        buckets[item['root'], item['check']].append(item)
    return [i for layer in itertools.zip_longest(*buckets.values()) for i in layer if i][:n]


def collect(roots: list[Path], per_label: int, golden: Path) -> None:
    if golden.exists():
        sys.exit(f'{golden} exists - move it away or pass another --golden')
    items = [i for root in roots for i in labelled(root.resolve())]
    picked = [spread([i for i in items if i['label'] == label], per_label) for label in LABELS]
    mixed = [i for pair in itertools.zip_longest(*picked) for i in pair if i]
    golden.parent.mkdir(parents=True, exist_ok=True)
    golden.write_text(json.dumps(mixed, indent=2, ensure_ascii=False) + '\n', encoding='utf-8')
    counts = ', '.join(f'{n} {label}' for label, n in Counter(i['label'] for i in mixed).items())
    print(f'{golden}: {counts} out of {len(items)} labelled hits. Check the labels by hand.')


def place(hit: dict) -> str:
    return hit['file'] + (f':{hit["line"]}' if hit.get('line') else '')


def where(item: dict, hit: dict) -> str:
    return f'{Path(item["root"]).name}/{place(hit)}'


def judge(item: dict, hit: dict, spec: dict, model: str | None) -> dict:
    prompt = PROMPT.format(severity=hit['severity'], check=hit['check'], title=spec['title'], where=place(hit),
                           evidence=hit.get('evidence', '') + (f'   ({hit["note"]})' if hit.get('note') else ''),
                           verify=spec['verify'], scanner=HERE / 'scan.py', references=REFERENCES)
    prompt += (REFERENCES / 'evaluation.md').read_text(encoding='utf-8')
    cmd = ['claude', '-p', '--output-format', 'json', '--json-schema', json.dumps(SCHEMA),
           '--tools', 'Read,Grep,Glob,Bash', '--allowedTools', 'Read', 'Grep', 'Glob',
           f'Bash(python3 {HERE / "scan.py"} *)', '--disallowedTools', 'Read(docs/mw-codereview-*/**)',
           '--permission-mode', 'dontAsk', '--add-dir', str(REFERENCES), '--disable-slash-commands',
           '--strict-mcp-config', '--no-session-persistence', *(['--model', model] if model else [])]
    try:
        done = subprocess.run(cmd, input=prompt, cwd=item['root'], capture_output=True, text=True, timeout=900)
        reply = json.loads(done.stdout)
        answer = {**reply['structured_output'], 'cost': reply['total_cost_usd']}
    except subprocess.TimeoutExpired:
        answer = {'verdict': 'error', 'reasoning': 'timeout', 'cost': 0}
    except (ValueError, KeyError, TypeError):
        answer = {'verdict': 'error', 'reasoning': (done.stdout or done.stderr)[-400:], 'cost': 0}
    print(f'  {answer["verdict"]:<14} {hit["check"]} {where(item, hit)}', file=sys.stderr, flush=True)
    return answer


def ratio(part: int, whole: int) -> str:
    return f'{part / whole:.2f} ({part} of {whole})' if whole else 'n/a'


def run(golden: Path, model: str | None, jobs: int, limit: int | None) -> None:
    items = json.loads(golden.read_text(encoding='utf-8'))[:limit]
    scans = {root: scan(Path(root)) for root in sorted({i['root'] for i in items})}
    live = {(root, h['key']): h for root, result in scans.items() for h in result['hits']}
    stale = [i for i in items if (i['root'], i['key']) not in live]
    todo = [i for i in items if (i['root'], i['key']) in live]
    started = time.monotonic()
    with ThreadPoolExecutor(jobs) as pool:
        answers = list(pool.map(
            lambda i: judge(i, live[i['root'], i['key']], scans[i['root']]['checks'][i['check']], model), todo))
    table = Counter((i['label'], a['verdict']) for i, a in zip(todo, answers))
    failed = sum(a['verdict'] == 'error' for a in answers)

    print(f'{len(todo) - failed} judged, {failed} failed, {len(stale)} stale, {time.monotonic() - started:.0f}s, '
          f'${sum(a["cost"] for a in answers):.2f}, model {model or "default"}\n')
    print(f'{"golden / judge":<16}' + ''.join(f'{v:>16}' for v in VERDICTS))
    for label in LABELS:
        print(f'{label:<16}' + ''.join(f'{table[label, v]:>16}' for v in VERDICTS))
    found = table['real', 'confirmed'] + table['real', 'suspicion']
    wrong = table['false_positive', 'confirmed'] + table['false_positive', 'suspicion']
    print(f'\nprecision {ratio(found, found + wrong)}   recall {ratio(found, found + table["real", "false_positive"])}'
          '   (suspicion counts as real)\n')

    for item, answer in zip(todo, answers):
        agrees = (answer['verdict'] == 'false_positive') == (item['label'] == 'false_positive')
        if answer['verdict'] == 'error' or not agrees:
            hit = live[item['root'], item['key']]
            print(f'{item["label"]} -> {answer["verdict"]}  [{hit["severity"]}] {hit["check"]} {where(item, hit)}')
            print(f'    golden: {item["note"]}')
            print(f'    judge:  {answer["reasoning"]}\n')
    for item in stale:
        print(f'stale (the hit no longer fires, collect again): {item["check"]} {where(item, item)}')


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest='command', required=True)
    collecting = commands.add_parser('collect')
    collecting.add_argument('roots', nargs='+', type=Path)
    collecting.add_argument('--per-label', type=int, default=20)
    running = commands.add_parser('run')
    running.add_argument('--model')
    running.add_argument('--jobs', type=int, default=4)
    running.add_argument('--limit', type=int)
    for command in (collecting, running):
        command.add_argument('--golden', type=Path, default=GOLDEN)
    args = parser.parse_args()
    if args.command == 'collect':
        collect(args.roots, args.per_label, args.golden)
    else:
        run(args.golden, args.model, args.jobs, args.limit)


if __name__ == '__main__':
    main()
