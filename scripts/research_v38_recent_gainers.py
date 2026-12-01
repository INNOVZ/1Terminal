"""Offline, bounded analysis of captured Binance candles and public radar episodes.

No synthetic quotes, OI or spot evidence; hourly labels are not continuous leaderboard membership.
"""
from __future__ import annotations

import hashlib
import json
import math
from datetime import UTC, datetime
from pathlib import Path
from statistics import median

HOUR = 3_600_000


def analyze(directory: Path) -> dict:
    captured = json.loads((directory / 'raw/hourly-universe.json').read_text())
    end = captured['endTime']
    windows, failures = {}, {}
    for symbol, text in captured['results'].items():
        try:
            bars = json.loads(text)['result']
            by_time = {int(b[6]): b for b in bars if int(b[6]) <= end}
            if not by_time:
                raise ValueError('empty history')
            windows[symbol] = by_time
        except (KeyError, ValueError, TypeError) as exc:
            failures[symbol] = str(exc)

    def features(symbol, at):
        data = windows.get(symbol, {})
        bars = [data.get(at - n*HOUR) for n in range(25)]
        if any(b is None for b in bars):
            return None
        prices = [float(b[4]) for b in bars]
        volumes = [float(b[7]) for b in bars[:24]]
        if not all(math.isfinite(v) and v > 0 for v in prices) or not all(math.isfinite(v) and v >= 0 for v in volumes):
            return None
        r6 = (prices[0]/prices[6]-1)*100
        old_volume = sum(volumes[6:24])/18
        return {'return_24h_pct':(prices[0]/prices[24]-1)*100,
                'return_6h_pct':r6, 'volume_24h':sum(volumes),
                'va6':(sum(volumes[:6])/6)/old_volume if old_volume > 0 else None,
                'price':prices[0]}

    boards, first_entry, first_certified, unknown_by_slot = {}, {}, {}, {}
    for i in range(49):
        at = end - (48-i)*HOUR
        slot_features = {symbol:features(symbol,at) for symbol in captured['results']}
        unknown_by_slot[at] = sum(f is None for f in slot_features.values())
        ranked = [(f['return_24h_pct'], symbol, f) for symbol,f in slot_features.items() if f and f['volume_24h']>=500000]
        ranked.sort(key=lambda x:(-x[0],x[1]))
        boards[at] = ranked[:10]
        for rank,(_,symbol,_) in enumerate(ranked[:10],1):
            first_entry.setdefault(symbol,at)
            if rank+unknown_by_slot[at]<=10:
                first_certified.setdefault(symbol,at)

    ledger = json.loads((directory/'raw/live-watchlist.json').read_text())
    episodes = ledger.get('resolved',[]) + ledger.get('on_radar',[]) + ledger.get('watchlist',[])
    unique = {e['episode_id']: e for e in episodes}
    def epoch(s):
        return int(datetime.fromisoformat(s.replace('Z','+00:00')).timestamp()*1000)
    def historical_publications(symbol, at):
        # Both USDT and USDC represent the same base; preserve original episode IDs.
        base = symbol.removesuffix('USDT')
        return [{'episode_id':e['episode_id'],'published_at':e['published_at'],'status':e['status'],
                 'policy_version':e.get('policy_version'), 'lead_hours':round((at-epoch(e['published_at']))/HOUR,3),
                 'resolved_at':e.get('resolved_at'), 'direction':e['direction'],
                 'history_semantics':'Tracked episode origin; ledger alone cannot certify first ON_RADAR time after graduation',
                 'unresolved_at_entry':not e.get('resolved_at') or epoch(e['resolved_at'])>at}
                for e in unique.values() if e['direction']=='long' and e['symbol'].removesuffix('USDT').removesuffix('USDC')==base
                and at-48*HOUR<=epoch(e['published_at'])<at]

    events = []
    initial = {s for _,s,_ in boards[end-48*HOUR]}
    for symbol,at in first_entry.items():
        if symbol in initial:
            continue
        pre = features(symbol,at-HOUR)
        btc = features('BTCUSDT',at-HOUR)
        if pre and btc:
            pre['relative_6h_pp'] = pre['return_6h_pct']-btc['return_6h_pct']
        events.append({'symbol':symbol,'first_hourly_top10_at':datetime.fromtimestamp((at+1)/1000,UTC).isoformat(),
                       'membership_status':'certified_inside_at_some_hour' if symbol in first_certified else 'boundary_unknown',
                       'first_certified_inside_at':datetime.fromtimestamp((first_certified[symbol]+1)/1000,UTC).isoformat() if symbol in first_certified else None,
                       'pre_entry_1h':pre,'prior_long_episodes':historical_publications(symbol,at)})

    def board_report(at):
        return [{'symbol':s, 'return_24h_pct':round(r,3),'volume_24h':round(f['volume_24h']),
                 'rank_lower':rank,'rank_upper':rank+unknown_by_slot[at],
                 'certified_inside':rank+unknown_by_slot[at]<=10,
                 'prior_long_episodes':historical_publications(s,at)} for rank,(r,s,f) in enumerate(boards[at],1)]
    rs = [e['pre_entry_1h']['relative_6h_pp'] for e in events if e['pre_entry_1h'] and 'relative_6h_pp' in e['pre_entry_1h']]
    accel = [e['pre_entry_1h']['va6'] for e in events if e['pre_entry_1h'] and e['pre_entry_1h']['va6'] is not None]
    return {'schema':'atlas-v38-recent-gainers-v1','anchor_utc':datetime.fromtimestamp((end+1)/1000,UTC).isoformat(),
            'scope':'Currently trading crypto USDT perpetuals; trailing-24h closed-hour ranking, minimum $500k turnover; survivorship and hourly sampling limitations',
            'captured_symbols':len(captured['results']),'usable_symbols':len(windows),'input_failures':failures,
            'top10_at_anchor':board_report(end),'top10_24h_earlier':board_report(end-24*HOUR),
            'initial_top10':sorted(initial),'new_hourly_top10_entrants':events,
            'new_entrants_n':len(events),'certified_new_entrants_n':sum(e['membership_status'].startswith('certified') for e in events),
            'unknown_rank_members_at_anchor':unknown_by_slot[end],
            'membership_semantics':'Observed top10 of available eligible histories; boundary uncertainty retained with rank bounds','with_prior_ledger_episode_n':sum(bool(e['prior_long_episodes']) for e in events),
            'with_unresolved_prior_episode_n':sum(any(p['unresolved_at_entry'] for p in e['prior_long_episodes']) for e in events),
            'pre_entry_1h_median_rs6_pp':median(rs) if rs else None,'pre_entry_1h_median_va6':median(accel) if accel else None,
            'ledger_summary':ledger['summary'],'claims':{'trade_win_rate':None,'forward_precision':None,'spot_led_causality_established':False},
            'sha256':{str(p.relative_to(directory)):hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted((directory/'raw').glob('*.json'))}}


if __name__ == '__main__':
    root = Path('tmp/atlas-v38-20261129')
    result = analyze(root)
    (root/'recent-gainers-analysis.json').write_text(json.dumps(result,indent=2)+'\n')
    print(json.dumps({k:result[k] for k in ('anchor_utc','usable_symbols','new_entrants_n','with_prior_ledger_episode_n','pre_entry_1h_median_rs6_pp','pre_entry_1h_median_va6')},indent=2))
