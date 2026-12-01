"""Offline spot/perp confirmation at pre-entry cutoffs; selected-case diagnostics only."""
from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

from algotrader.domain.models import Candle
from algotrader.domain.spot_lead import assess_spot_lead


def candles(text):
    rows=json.loads(text)['result']
    return [Candle(datetime.fromtimestamp(int(r[0])/1000,UTC),datetime.fromtimestamp(int(r[6])/1000,UTC),
                   *(Decimal(str(r[i])) for i in (1,2,3,4,5,7)),
                   taker_buy_volume=Decimal(str(r[9])),taker_buy_quote_volume=Decimal(str(r[10]))) for r in rows]


def analyze(root):
    captured=json.loads((root/'raw/spot-perp-15m.json').read_text())
    recent=json.loads((root/'recent-gainers-analysis.json').read_text())
    meta={r['symbol'] for r in json.loads((root/'raw/spot-universe.json').read_text())}
    output=[]
    anchor=datetime.fromisoformat(recent['anchor_utc'])
    for symbol,pair in captured['results'].items():
        try:
            spot,perp=map(candles,pair)
            event=next((e for e in recent['new_hourly_top10_entrants'] if e['symbol']==symbol),None)
            cutoff=datetime.fromisoformat(event['first_hourly_top10_at'])-timedelta(hours=1,milliseconds=1) if event else anchor-timedelta(milliseconds=1)
            evidence=assess_spot_lead([b for b in spot if b.closed_at<=cutoff], [b for b in perp if b.closed_at<=cutoff],now=cutoff)
            supportive_cutoffs=[]
            if event:
                entry=datetime.fromisoformat(event['first_hourly_top10_at'])
                for quarters_before in range(24,0,-1):
                    tick=entry-timedelta(minutes=15*quarters_before,milliseconds=1)
                    probe=assess_spot_lead([b for b in spot if b.closed_at<=tick], [b for b in perp if b.closed_at<=tick],now=tick)
                    if probe.supportive:
                        supportive_cutoffs.append({'cutoff':tick.isoformat(),'lead_minutes':15*quarters_before})
            output.append({'symbol':symbol,'sample':'one_hour_before_first_hourly_entry' if event else 'anchor_selected_case',
                           'cutoff':cutoff.isoformat(),'evidence':evidence.as_dict(),
                           'supportive_cutoffs_in_prior_6h':supportive_cutoffs})
        except (ValueError,KeyError,TypeError) as exc:
            output.append({'symbol':symbol,'unavailable':str(exc)})
    return {'scope':'Selected cases; no claim of predictive precision or spot-led causality',
            'anchor_utc':anchor.isoformat(),
            'anchor_leaders_binance_spot_available':{r['symbol']:r['symbol'] in meta for r in recent['top10_at_anchor']},
            'cases':output}


if __name__=='__main__':
    root=Path('tmp/atlas-v38-20261129')
    result=analyze(root)
    (root/'spot-diagnostics.json').write_text(json.dumps(result,indent=2)+'\n')
    print([(r['symbol'],r.get('evidence',{}).get('supportive'),r.get('evidence',{}).get('reason')) for r in result['cases']])
