"""Run synthetic guest cases through build_draft; no guest messages are sent."""
import argparse
import csv
import html
import json
import os
import sqlite3
from contextlib import closing
from datetime import date
from pathlib import Path
from time import monotonic


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--cases', type=Path, default=Path(__file__).with_name('guest_test_cases.json'))
    p.add_argument('--output', type=Path, required=True)
    p.add_argument('--limit', type=int)
    p.add_argument('--category')
    p.add_argument('--arrival', default='2027-01-11', type=date.fromisoformat)
    p.add_argument('--departure', default='2027-01-15', type=date.fromisoformat)
    a = p.parse_args()
    if a.departure <= a.arrival or (a.limit is not None and a.limit < 1):
        p.error('Check dates and limit.')
    from apartment_import import DEFAULT_DB
    from property_guide import INBOX_DB
    from app.create_draft import DraftRequest, build_draft
    inventory = Path(os.getenv('PMS_INFO_DB') or DEFAULT_DB).resolve()
    inbox = Path(os.getenv('PMS_INBOX_DB') or INBOX_DB).resolve()
    with closing(sqlite3.connect(inventory.as_uri()+'?mode=ro', uri=True)) as db:
        known = {r[0] for r in db.execute('SELECT id FROM apartments')}
    with closing(sqlite3.connect(inbox.as_uri()+'?mode=ro', uri=True)) as db:
        units = {k: json.loads(v) for k,v in db.execute('SELECT id,facts FROM units')}
    cases = [(i, c) for i,c in enumerate(json.loads(a.cases.read_text(encoding='utf-8')),1)
             if not a.category or c[0] == a.category]
    cases = cases[:a.limit]
    if not cases:
        p.error('No matching cases.')
    a.output.mkdir(parents=True, exist_ok=False)
    fields = ['id','category','apartment','conversation','expected','status','seconds','draft','staff_note','error','review']
    rows = []
    def report():
        esc = lambda v: html.escape(str(v))
        body = ''.join('<tr>'+''.join('<td>'+esc(r[k])+'</td>' for k in fields)+'</tr>' for r in rows)
        (a.output/'report.html').write_text('<!doctype html><meta charset="utf-8"><title>Guest reply tests</title><style>body{font:15px system-ui;margin:24px}table{border-collapse:collapse}th,td{border:1px solid #ccc;padding:10px;vertical-align:top;white-space:pre-wrap}th{position:sticky;top:0;background:#eee}td:nth-child(4),td:nth-child(5),td:nth-child(8){min-width:240px}</style><h1>Guest reply tests</h1><p>Completed means a draft was generated, not that it passed review.</p><table><tr>'+''.join('<th>'+esc(k)+'</th>' for k in fields)+'</tr>'+body+'</table>',encoding='utf-8')
    with (a.output/'results.jsonl').open('w',encoding='utf-8') as log, (a.output/'results.csv').open('w',encoding='utf-8-sig',newline='') as csvfile:
        writer=csv.DictWriter(csvfile,fieldnames=fields); writer.writeheader()
        for i,c in cases:
            category,apt,question,expected,*rest=c
            history=(rest[0] if rest else [])+[['guest',question]]
            row=dict.fromkeys(fields,''); row.update(id=i,category=category,apartment=apt,conversation='\n'.join(f'{s}: {t}' for s,t in history),expected=expected)
            start=monotonic(); print(f'[{i}] {apt}: {question}',flush=True)
            try:
                if apt not in known or apt not in units:
                    raise ValueError(f'Apartment {apt} missing from inventory or inbox units')
                booking=dict(apt_id=apt,arrival=a.arrival.isoformat(),departure=a.departure.isoformat(),n_days=(a.departure-a.arrival).days,n_guests=4 if 'we’re four people' in question or "we're four people" in question else 2,n_children=1 if 'baby cot' in question.lower() else 0)
                request=DraftRequest(conversation_id=f'test-{i}',reservation_id=f'test-booking-{i}',messages=[dict(sender=s,text=t) for s,t in history])
                result=build_draft(request,booking=(booking,{'timezone':'Europe/Lisbon',**units[apt]}))
                row.update(draft=result.draft,staff_note=result.staff_note,status='completed',review='Pending')
                if result.draft.strip()=='LOOKUP_PROPERTY_GUIDE' or result.draft.strip().startswith('SEARCH_PLACES'):
                    row.update(status='error',error='Internal routing response leaked')
            except Exception as exc:
                row.update(status='error',error=f'{type(exc).__name__}: {exc}')
            row['seconds']=round(monotonic()-start,2); rows.append(row)
            log.write(json.dumps(row,ensure_ascii=False)+'\n'); log.flush(); writer.writerow(row); csvfile.flush(); report()
            print(f"  {row['status']} ({row['seconds']}s)\n  {row['draft'] or row['error']}",flush=True)
    print(f"{sum(r['status']=='completed' for r in rows)}/{len(rows)} drafts generated. Open {a.output/'report.html'}")

if __name__=='__main__':
    main()
