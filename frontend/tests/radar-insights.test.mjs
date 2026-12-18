import { test } from 'node:test';
import assert from 'node:assert/strict';
import { radarInsights, timestamp, bookQuote, bookEventQuote, directLongAskPayoffT1 } from '../app/lib/radarInsights.ts';
const now = Date.parse('2026-11-22T10:00:00Z');
const signal = { version: 1, episode_id: 'a', published_at: '2026-11-22T09:00:00Z', price: '100', quote_observed_at: '2026-11-22T09:00:00Z' };
const quote = { price: '110', observed_at: new Date(now).toISOString() };
const base = { direction: 'long', radar_signal: signal, radar_quote: quote };
const close = (a,b) => assert.ok(Math.abs(a-b)<1e-9);
test('WebSocket book events never replace missing exchange timestamps with browser time', () => {
  assert.equal(bookEventQuote({b:'99',a:'101'}, now), null);
  assert.equal(bookEventQuote({b:'99',a:'101',E:now-61000}, now), null);
  assert.equal(bookEventQuote({b:'99',a:'101',E:now+6000}, now), null);
  assert.equal(bookEventQuote({b:'101',a:'99',E:now}, now), null);
  assert.equal(bookEventQuote({b:'99',a:'101',T:now}, now).observed_at, new Date(now).toISOString());
});
test('long and short distinguish raw change from directional result', () => {
  close(radarInsights(base, undefined, now).signalChange, 10);
  close(radarInsights({...base,direction:'short'}, undefined, now).directionalChange, -10);
});
test('price above planned entry alone cannot infer a trigger', () => {
  assert.equal(radarInsights({...base,suggested_entry:'90'}, undefined, now).triggerChange, null);
});
test('observed entry model uses locked direction and risk, never later plan', () => {
  const row = {...base, radar_triggered_at:'2026-11-22T09:30:00Z',radar_trigger_basis:'breakout', radar_trigger_entry:'100',radar_trigger_stop:'95',suggested_entry:'90'};
  close(radarInsights(row, undefined, now).triggerChange,10);
  close(radarInsights(row, undefined, now).riskMultiple,2);
  close(radarInsights({...row,direction:'short',radar_trigger_stop:'105'}, undefined, now).triggerChange,-10);
  assert.equal(radarInsights({...row,radar_trigger_stop:'105'}, undefined,now).validTrigger,false);
});
test('stale, future, invalid and pre-signal quotes suppress returns', () => {
  for(const q of [{...quote,observed_at:new Date(now-61000).toISOString()}, {...quote,observed_at:new Date(now+6000).toISOString()}, {...quote,price:'NaN'}]) {
    assert.equal(radarInsights({...base,radar_quote:q},undefined,now).signalChange,null);
  }
  assert.equal(radarInsights({...base,radar_signal:{...signal,price:null}},undefined,now).signalChange,null);
  assert.equal(radarInsights({...base,radar_signal:undefined},undefined,now).signalChange,null);
  assert.equal(timestamp('2026-11-22T10:00:00'),null);
});
test('newer timestamp wins and live refresh cannot change frozen baseline', () => {
  const result = radarInsights(base,{price:120,observed_at:new Date(now+1000).toISOString()},now+1000);
  close(result.signalChange,20);
  assert.equal(base.radar_signal.price,'100');
  assert.equal(radarInsights(base,{price:120,observed_at:new Date(now-2000).toISOString()},now).quote.price,'110');
});
test('stale trigger and future trigger do not report model profit', () => {
  const row={...base,radar_triggered_at:new Date(now+1000).toISOString(),radar_trigger_basis:'retest',radar_trigger_entry:'100',radar_trigger_stop:'95'};
  assert.equal(radarInsights(row,undefined,now).triggerChange,null);
});

test('book midpoint rejects malformed, crossed and stale markets', () => {
  const q = bookQuote('99','101',now,now);
  assert.equal(q.price,100);
  assert.equal(q.bid,99);
  assert.equal(q.ask,101);
  for (const args of [[101,99,now], [0,100,now], ['NaN',101,now], [99,101,now-61000], [99,101,undefined]]) {
    assert.equal(bookQuote(...args,now),null);
  }
});

test('directLongAskPayoffT1 computes canonical 24 bps ask->T1 payoff for Direct Core Longs only', () => {
  const directSignal = {
    version: 1,
    episode_id: 'ep-moodeng',
    published_at: new Date(now - 60000).toISOString(),
    scan_id: 'c4fc5ea8-0a1f-457c-9795-b9b9234bd84b',
    route: 'direct_core',
    price: '0.023915',
    quote_observed_at: new Date(now - 60000).toISOString(),
  };
  // Exact MOODENGUSDT Dec 17 case: ask 0.02392, stop 0.02156, T1 0.02541 -> 0.59:1 (thin)
  const moodeng = {
    direction: 'long',
    suggested_entry: '0.02357',
    suggested_stop: '0.02156',
    suggested_targets: ['0.02541', '0.02700'],
    radar_status_label: 'FRESH COIL',
    radar_signal: directSignal,
    radar_quote: { price: '0.023915', bid: '0.02391', ask: '0.02392', observed_at: new Date(now).toISOString() },
  };
  const moodengPayoff = directLongAskPayoffT1(moodeng, undefined, now);
  assert.ok(moodengPayoff);
  assert.equal(moodengPayoff.netRrT1, 0.59);
  assert.equal(moodengPayoff.tier, 'thin');
  assert.equal(moodengPayoff.ask, 0.02392);

  // Backward-compatible pre-route Direct Core signal (has non-scout scan_id, no route field yet)
  const legacyDirectSignal = { ...directSignal };
  delete legacyDirectSignal.route;
  assert.equal(directLongAskPayoffT1({ ...moodeng, radar_signal: legacyDirectSignal }, undefined, now)?.netRrT1, 0.59);

  // Newer live WS book quote overrides older server radar_quote and updates tier to healthy
  const liveTight = bookQuote('0.02329', '0.02330', now + 1000, now + 1000);
  const updated = directLongAskPayoffT1(moodeng, liveTight, now + 1000);
  assert.ok(updated);
  assert.equal(updated.tier, 'healthy');
  assert.ok(updated.netRrT1 >= 1.0);

  // Tight tier (0.75 <= netRrT1 < 1.00)
  const tightOpp = {
    direction: 'long',
    suggested_stop: '95',
    suggested_targets: ['104.7'],
    radar_signal: directSignal,
    radar_quote: { price: '100', bid: '99.9', ask: '100', observed_at: new Date(now).toISOString() },
  };
  const tightPayoff = directLongAskPayoffT1(tightOpp, undefined, now);
  assert.ok(tightPayoff);
  assert.equal(tightPayoff.tier, 'tight');
  assert.ok(tightPayoff.netRrT1 >= 0.75 && tightPayoff.netRrT1 < 1.0);

  // Provenance exclusions: SPACEUSDT Recovery Scout promotion, G2 graduations, requalification, missing/scout radar_signal
  const spaceScout = {
    direction: 'long',
    suggested_stop: '0.003261',
    suggested_targets: ['0.003873'],
    radar_status_label: 'KINETIC BREAKOUT',
    origin_scan_id: 'scout-69420741-4993-41d7-be92-aa7c676ae584',
    radar_signal: { ...directSignal, scan_id: 'scout-69420741-4993-41d7-be92-aa7c676ae584', route: 'scout' },
    radar_quote: { price: '0.003505', bid: '0.00350', ask: '0.00351', observed_at: new Date(now).toISOString() },
  };
  assert.equal(directLongAskPayoffT1(spaceScout, undefined, now), null);
  assert.equal(directLongAskPayoffT1({ ...moodeng, radar_signal: { ...directSignal, scan_id: 'scout-abc' } }, undefined, now), null);
  assert.equal(directLongAskPayoffT1({ ...moodeng, radar_signal: { ...directSignal, route: 'scout' } }, undefined, now), null);
  assert.equal(directLongAskPayoffT1({ ...moodeng, radar_signal: undefined }, undefined, now), null);
  assert.equal(directLongAskPayoffT1({ ...moodeng, origin_scan_id: 'scout-xyz' }, undefined, now), null);
  assert.equal(directLongAskPayoffT1({ ...moodeng, radar_status_label: 'KINETIC BREAKOUT' }, undefined, now), null);
  assert.equal(directLongAskPayoffT1({ ...moodeng, coil_graduation_evidence: { verified: true } }, undefined, now), null);
  assert.equal(directLongAskPayoffT1({ ...moodeng, coil_trigger_evidence: { trigger: '0.024' } }, undefined, now), null);
  assert.equal(directLongAskPayoffT1({ ...moodeng, requalification_evidence: { source: 'scout' } }, undefined, now), null);
  assert.equal(directLongAskPayoffT1({ ...moodeng, direction: 'short' }, undefined, now), null);

  // Strict quote guards: reject midpoint-only, ask-only (missing bid), stale (>60s), any future timestamp (+1ms / +1s), crossed book
  assert.equal(directLongAskPayoffT1({ ...moodeng, radar_quote: { price: '0.02392', observed_at: new Date(now).toISOString() } }, undefined, now), null);
  assert.equal(directLongAskPayoffT1({ ...moodeng, radar_quote: { price: '0.02392', ask: '0.02392', observed_at: new Date(now).toISOString() } }, undefined, now), null);
  assert.equal(directLongAskPayoffT1({ ...moodeng, radar_quote: { ...moodeng.radar_quote, observed_at: new Date(now - 61000).toISOString() } }, undefined, now), null);
  assert.equal(directLongAskPayoffT1({ ...moodeng, radar_quote: { ...moodeng.radar_quote, observed_at: new Date(now + 1000).toISOString() } }, undefined, now), null);
  assert.equal(directLongAskPayoffT1({ ...moodeng, radar_quote: { ...moodeng.radar_quote, bid: '0.02400', ask: '0.02392' } }, undefined, now), null);

  // Strict stop-breach guard: bid at or below stop must return null even if ask is slightly above stop
  assert.equal(
    directLongAskPayoffT1(
      {
        direction: 'long',
        suggested_stop: '100.00',
        suggested_targets: ['112.00'],
        radar_signal: directSignal,
        radar_quote: { price: '100.25', bid: '100.00', ask: '100.50', observed_at: new Date(now).toISOString() },
      },
      undefined,
      now,
    ),
    null,
  );
  assert.equal(
    directLongAskPayoffT1(
      { ...moodeng, radar_trigger_stop: '0.02391' },
      undefined,
      now,
    ),
    null,
  );
});
