import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import { readFile } from 'node:fs/promises';
import test from 'node:test';
import { verifyForexCalendar, verifyForexPointer, forexEventStatus, forexActualTone } from '../public/forex-factory-model.js';
import { groupCalendarDays, selectEvents } from '../public/calendar-model.js';

test('Forex Factory published release matches its immutable pointer and has verified private backup', async () => {
  const pointer = JSON.parse(await readFile('public/data/forex-factory/latest.json'));
  verifyForexPointer(pointer);
  const bytes = await readFile('public' + pointer.url);
  assert.equal(createHash('sha256').update(bytes).digest('hex'),pointer.sha256);
  const data = verifyForexCalendar(JSON.parse(bytes),pointer);
  if (data.calendar_version === 'forex-factory-calendar-v1.0.0') {
    assert.ok(data.events.some(event => event.actual !== null && event.forecast !== null));
  } else {
    assert.ok(['showmytrades','forex-factory-feed'].includes(data.source.provider));
    assert.ok(data.events.every(event => event.provider !== 'forex-factory-feed' || event.actual === null));
    assert.throws(() => verifyForexCalendar({...data,source:{...data.source,url:'https://example.com/'}},pointer));
  }
  if (data.calendar_version === 'economic-calendar-feeds-v2.1.0') {
    assert.ok(data.events.every(event => ['USD','GBP','JPY'].includes(event.currency)));
    assert.throws(() => verifyForexCalendar({...data,events:[{...data.events[0],currency:'EUR'}]},pointer));
  } else {
    assert.ok(data.events.some(event => event.currency !== 'USD'));
    if (data.source.provider !== 'forex-factory-feed') assert.ok(data.events.some(event => event.scheduled_at === null));
  }
  assert.throws(() => verifyForexPointer({...pointer,url:'https://example.com/'}));
  assert.throws(() => verifyForexCalendar({...data,events:[data.events[0],data.events[0]]},pointer));
  assert.throws(() => verifyForexCalendar({...data,private_backup:[]},pointer));
});

test('Forex Factory waiting and range filters respect release status, timezones and masked dates', () => {
  const event = { title:'Example GDP', impact:'high', currency:'AUD', scheduled_at:'2026-11-26T19:00:00Z',
    actual:null, expects_actual:true, source_day:'2026-11-26' };
  const minute = 60_000;
  const scheduled = Date.parse(event.scheduled_at);
  assert.equal(forexEventStatus(event,scheduled-minute),'upcoming');
  assert.equal(forexEventStatus(event,scheduled),'waiting');
  assert.equal(forexEventStatus(event,scheduled+61*minute),'missing');
  assert.equal(forexEventStatus({...event,actual:'0'},scheduled),'released');
  const masked = {...event,scheduled_at:null};
  assert.equal(forexEventStatus(masked,scheduled),'unscheduled');
  const query = {start:'2026-11-27',end:'2026-11-27',zone:'Asia/Ho_Chi_Minh',currency:'AUD',search:'gdp'};
  assert.deepEqual(selectEvents([event,masked],query),[event]);
  assert.deepEqual(selectEvents([event,masked],{...query,start:'2026-11-26',end:'2026-11-26'}),[masked]);
  assert.deepEqual(selectEvents([event],{...query,currency:'USD'}),[]);
});

test('Vietnam calendar date groups split at 17:00 UTC and put date-only events first', () => {
  const endOfDay = { id:1, scheduled_at:'2026-11-26T16:59:00Z', source_day:'2026-11-26' };
  const startOfDay = { id:2, scheduled_at:'2026-11-26T17:00:00Z', source_day:'2026-11-26' };
  const next = { id:3, scheduled_at:'2026-11-27T00:30:00Z', source_day:'2026-11-27' };
  const allDay = { id:4, scheduled_at:null, source_day:'2026-11-27' };
  const events = [next,startOfDay,allDay,endOfDay];
  assert.deepEqual(groupCalendarDays(events),[
    { day:'2026-11-26', events:[endOfDay] },
    { day:'2026-11-27', events:[allDay,startOfDay,next] },
  ]);
  assert.deepEqual(selectEvents(events,{start:'2026-11-26',end:'2026-11-26'}),[endOfDay]);
  assert.deepEqual(groupCalendarDays([]),[]);
});

test('Actual color compares forecast in the usual direction for each currency', () => {
  const cases = [
    ['USD','Non-Farm Employment Change','200K','150K','supportive'],
    ['USD','Nonfarm Payrolls','-6K','92K','adverse'],
    ['USD','Unemployment Claims','181K','195K','supportive'],
    ['USD','Initial Jobless Claims','210K','200K','adverse'],
    ['GBP','Claimant Count Change','16.5K','25.3K','supportive'],
    ['GBP','ILO Unemployment Rate 3M','4.7%','4.6%','adverse'],
    ['JPY','Unemployment Rate','2.5%','2.6%','supportive'],
    ['JPY','Tokyo CPI ex Fresh Food YoY','3.0%','2.9%','supportive'],
    ['USD','Core Personal Consumption Expenditure - Price Index MoM','0.2%','0.3%','adverse'],
    ['GBP','Official Bank Rate','4.00%','4.25%','adverse'],
    ['JPY','Retail Trade YoY','3.6%','2.7%','supportive'],
    ['USD','JOLTS Job Openings','7.74M','7,440K','supportive'],
    ['GBP','Goods Trade Balance','−22.4B','-21.0B','adverse'],
    ['JPY','Current Account n.s.a. nsa','¥1.1T','¥900B','supportive'],
    ['USD','Retail Sales MoM','0.0%','-0.1%','supportive'],
    ['USD','Revised Unit Labor Costs q/q','-2.0%','-1.4%','adverse'],
    ['USD','JOLTS Job Openings','1.01M','1,010,000',null],
    ['USD','CPI m/m','0.2%','0.20%',null],
    ['USD','CPI m/m','0.2%',null,null],
    ['USD','CPI m/m',null,'0.2%',null],
    ['USD','CPI m/m','0.2%','0.2',null],
    ['USD','JOLTS Job Openings','$7.1M','£7.0M',null],
    ['JPY','BOJ Policy Rate','<1.50%','1.25%',null],
    ['GBP','MPC Official Bank Rate Votes','4-0-5','5-0-4',null],
    ['USD','Crude Oil Inventories','-2.1M','2.1M',null],
    ['USD','Unrecognized Release','20','10',null],
    ['EUR','CPI m/m','0.3%','0.2%',null],
  ];
  for (const [currency,title,actual,forecast,expected] of cases) {
    assert.equal(forexActualTone({currency,title,actual,forecast,previous:'999',impact:'high'}),expected,title);
  }
  assert.equal(forexActualTone({currency:'USD',title:'CPI m/m',actual:'0.3%',forecast:'0.2%',impact:'holiday'}),null);
});
