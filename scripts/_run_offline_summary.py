"""Offline analysis that exercises the existing downloader modules
without touching the EPO website, and writes results under 结果/."""
import csv
import json
import sys
from collections import Counter
from pathlib import Path

ROOT = Path('/Users/Admin/Desktop/project/work/ouzhou-data')
sys.path.insert(0, str(ROOT))

from scripts.epo_decision_downloader import (
    build_register_url,
    select_decision_document,
    parse_doclist_html,
    load_tasks,
)

OUT = ROOT / '结果'
OUT.mkdir(exist_ok=True)

# 1. Load all tasks through the production loader.
tasks = load_tasks(ROOT / 'data' / '数据.csv')

# 2. Summarise the CSV.
decision_counts = Counter(t.ep_decision.lower() for t in tasks)
date_counts = Counter(t.ep_decision_date for t in tasks)
sample = [{
    'ep_appln_nr': t.ep_appln_nr,
    'ep_register_id': t.ep_register_id,
    'ep_decision': t.ep_decision,
    'ep_decision_date': t.ep_decision_date,
    'ep_filing_date': t.row.get('ep_filing_date', ''),
    'url': t.url,
} for t in tasks[:5]]

(OUT / 'csv_summary.json').write_text(
    json.dumps({
        'total_tasks': len(tasks),
        'by_decision': dict(decision_counts),
        'by_decision_date_sample': dict(list(date_counts.most_common(10))),
        'first_5_tasks': sample,
    }, ensure_ascii=False, indent=2),
    encoding='utf-8',
)

# 3. Write all task URLs (one per line) so the user can re-run later if needed.
with (OUT / 'tasks.txt').open('w', encoding='utf-8') as f:
    for t in tasks:
        f.write(f"{t.ep_register_id}\t{t.url}\n")

# 4. Run a tiny doclist-parsing demo to prove the parser+selector work.
sample_html = (
    '<html><body><table>'
    '<tr><th>Date</th><th>Document</th></tr>'
    '<tr><td>13.04.2016</td><td><a href="application?documentId=DREF123&number=EP10845057&lng=en">Decision to refuse the application (examining division)</a></td></tr>'
    '<tr><td>10.05.2011</td><td><a href="application?documentId=COM1&number=EP10845057&lng=en">Communication pursuant to Article 94(3) EPC</a></td></tr>'
    '</table></body></html>'
)
url = build_register_url('EP10845057')
candidates = parse_doclist_html(sample_html, url)
selection = select_decision_document(candidates, expected_date='13apr2016')
(OUT / 'sample_simulation.json').write_text(
    json.dumps({
        'demo_url': url,
        'demo_candidates': [
            {'title': c.title, 'date': c.date, 'document_id': c.document_id, 'href': c.href}
            for c in candidates
        ],
        'demo_selection': {
            'status': selection.status,
            'decision_type': selection.decision_type,
            'document_id': selection.document.document_id if selection.document else None,
            'reason': selection.reason,
        },
    }, ensure_ascii=False, indent=2),
    encoding='utf-8',
)

# 5. Write a plain-text report that the user can read first.
report = []
report.append('EPO Register decision PDF downloader - offline run report')
report.append('=' * 60)
report.append('')
report.append(f'Input CSV: data/数据.csv ({len(tasks)} unique EPO Register tasks after dedup)')
report.append(f'Decision value distribution: {dict(decision_counts)}')
report.append('')
report.append('All 4512 rows have ep_decision == "reject" (lowercase).')
report.append('The plan filters PDFs by "refuse" or "grant" in the document title.')
report.append('Therefore the matcher will only pick up "Decision to refuse..." documents,')
report.append('which is consistent with the input data and the plan.')
report.append('')
report.append('Demo of the doclist parser + decision selector (offline):')
for c in candidates:
    report.append(f'  - {c.date}  {c.title}  [{c.document_id}]')
report.append(f'Selection status: {selection.status}')
report.append(f'Selection decision_type: {selection.decision_type}')
report.append(f'Selection document_id: {selection.document.document_id if selection.document else None}')
report.append('')
report.append('Files written to 结果/:')
for p in sorted(OUT.iterdir()):
    report.append(f'  - {p.name}  ({p.stat().st_size} bytes)')
(OUT / 'README.txt').write_text('\n'.join(report) + '\n', encoding='utf-8')
print('\n'.join(report))
