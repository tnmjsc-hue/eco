const HASH = /^[a-f0-9]{64}$/;
const RELEASE = /^ff-calendar-[a-f0-9]{20}$/;
const SOURCE = 'https://calendar.forexfactory.com/calendar';
const VERSION = 'forex-factory-calendar-v1.0.0';
const LEGACY_FEED_VERSION = 'economic-calendar-feeds-v2.0.0';
const FEED_VERSION = 'economic-calendar-feeds-v2.1.0';
const CURRENCIES = new Set(['USD','GBP','JPY']);
const FEED_SOURCES = {
  showmytrades: 'https://showmytrades.com/api/public/calendar/v1?currency=USD,GBP,JPY&impact=all&days=30',
  'forex-factory-feed': 'https://nfs.faireconomy.media/ff_calendar_thisweek.json',
};
const DAY = /^\d{4}-\d{2}-\d{2}$/;
const TIMESTAMP = /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z$/;
const isTime = value => TIMESTAMP.test(value) && Number.isFinite(Date.parse(value));
const isReading = value => value === null || (typeof value === 'string' && value.length > 0 && value.length <= 80);

export function verifyForexPointer(pointer) {
  if (!RELEASE.test(pointer?.release_id) || !HASH.test(pointer.sha256) || !HASH.test(pointer.content_sha256)
    || pointer.url !== '/data/forex-factory/releases/' + pointer.release_id + '/calendar.json') {
    throw Error('Bản lịch Forex Factory không hợp lệ.');
  }
}

export function verifyForexCalendar(data, pointer) {
  const scoped = data?.calendar_version === FEED_VERSION;
  const v2 = scoped || data?.calendar_version === LEGACY_FEED_VERSION;
  const sourceUrl = !scoped && data?.source?.provider === 'showmytrades'
    ? 'https://showmytrades.com/api/public/calendar/v1?impact=all&days=30'
    : FEED_SOURCES[data?.source?.provider];
  if ((data?.calendar_version !== VERSION && !v2) || data.release_id !== pointer.release_id || data.content_sha256 !== pointer.content_sha256
    || !DAY.test(data.coverage_start) || !DAY.test(data.coverage_end) || data.coverage_end < data.coverage_start
    || !(v2 ? sourceUrl === data.source?.url && Boolean(data.source?.url) : (new RegExp('^' + SOURCE.replaceAll('.', '\\.') + '\\?range=[a-z]{3}\\d{1,2}\\.\\d{4}-[a-z]{3}\\d{1,2}\\.\\d{4}$')).test(data.source?.url))
    || !HASH.test(data.source.sha256) || !isTime(data.source.retrieved_at)
    || (data.revision_of !== null && !RELEASE.test(data.revision_of))
    || !Array.isArray(data.events) || data.events.length === 0
    || !Array.isArray(data.private_backup) || data.private_backup.length !== 3) {
    throw Error('Bản lịch Forex Factory không hợp lệ.');
  }
  const backedUp = new Set(data.private_backup.map(object => {
    const prefix = (v2 ? 'raw/calendar-feeds/' : 'raw/forex-factory/') + data.release_id + '/';
    if (!object.object_key.startsWith(prefix) || !HASH.test(object.sha256) || object.readback_verified !== true) {
      throw Error('Bản lịch Forex Factory không hợp lệ.');
    }
    return object.object_key.slice(prefix.length);
  }));
  if (![v2 ? 'sources.json.gz' : 'calendar.html.gz','calendar.json','manifest.json'].every(name => backedUp.has(name))) {
    throw Error('Bản lịch Forex Factory không hợp lệ.');
  }
  const ids = new Set();
  for (const event of data.events) {
    if (!Number.isSafeInteger(event.id) || event.id <= 0 || ids.has(event.id)
      || (v2 && !['showmytrades','forex-factory-feed','forex-factory-html'].includes(event.provider))
      || typeof event.title !== 'string' || !event.title || event.title.length > 180
      || (scoped ? !CURRENCIES.has(event.currency) : !/^(?:[A-Z]{3}|All)$/.test(event.currency)) || !['high','medium','low','holiday'].includes(event.impact)
      || !DAY.test(event.source_day) || event.source_day < data.coverage_start || event.source_day > data.coverage_end
      || !(event.scheduled_at === null ? typeof event.time_label === 'string' && event.time_label.length <= 48 : isTime(event.scheduled_at) && event.time_label === null)
      || typeof event.expects_actual !== 'boolean'
      || ![event.actual,event.forecast,event.previous,event.previous_initial].every(isReading)
      || (event.source_path !== null && !/^\/calendar\/\d+-[a-z0-9-]+$/.test(event.source_path))) {
      throw Error('Bản lịch Forex Factory không hợp lệ.');
    }
    ids.add(event.id);
  }
  return data;
}

export function forexEventStatus(event, now) {
  if (event.actual !== null) return 'released';
  if (event.scheduled_at === null) return 'unscheduled';
  const delta = Date.parse(event.scheduled_at) - now;
  if (delta > 0) return 'upcoming';
  if (!event.expects_actual) return 'elapsed';
  return delta >= -3600000 ? 'waiting' : 'missing';
}

// Conventional directional reading of an individual data surprise for its currency.
// Keep the list explicit: an unfamiliar release or an ambiguous series stays neutral.
const LOWER_IS_SUPPORTIVE = new Set([
  'unemployment rate', 'ilo unemployment rate', 'jobless rate', 'u6 underemployment rate',
  'unemployment claims', 'jobless claims', 'initial unemployment claims', 'initial jobless claims',
  'initial jobless claims 4 week average', 'continuing unemployment claims',
  'continuing jobless claims', 'unemployment change', 'claimant count change', 'claimant count rate', 'challenger job cuts',
  'public sector net borrowing',
]);
const HIGHER_IS_SUPPORTIVE = new Set([
  // Growth, consumption, production and investment.
  'gdp', 'gross domestic product', 'gross domestic product annualized', 'niesr gdp estimate',
  'retail sales', 'core retail sales', 'retail sales ex autos', 'retail sales control group',
  'brc retail sales monitor', 'brc like for like retail sales', 'retail trade', 'large retailers sales',
  'personal income', 'personal spending', 'household spending', 'overall household spending',
  'industrial production', 'manufacturing production', 'construction output', 'construction spending',
  'construction orders', 'factory orders', 'durable goods orders', 'core durable goods orders',
  'durable goods orders ex defense', 'durable goods orders ex transportation',
  'nondefense capital goods orders ex aircraft', 'core machinery orders', 'machinery orders',
  'machine tool orders', 'capital spending', 'total business investment', 'capacity utilization',
  'capacity utilization rate', 'index of services', 'tertiary industry activity', 'tertiary industry index',
  'nonfarm productivity', 'building permits', 'building permits change', 'housing starts',
  'housing starts change', 'annualized housing starts', 'new home sales', 'new home sales change',
  'existing home sales', 'pending home sales', 'mortgage approvals', 'total vehicle sales',
  'omdia total vehicle sales', 'redbook index', 'hpi', 'housing price index', 'house price index',
  's p cs composite 20 hpi', 's p case shiller home price indices', 'lloyds hpi',
  'lloyds house price index', 'nationwide hpi', 'nationwide housing prices', 'rightmove house price index',
  'rics house price balance', 'rics housing price balance', 'consumer credit', 'consumer credit change',
  'net lending to individuals', 'bank lending',
  // Employment, vacancies, wages and labor-market participation.
  'non farm employment change', 'nonfarm employment change', 'nonfarm payrolls', 'non farm payrolls',
  'nonfarm payrolls change', 'non farm payrolls change',
  'adp non farm employment change', 'adp nonfarm employment change', 'adp employment change', 'adp employment change 4 week average',
  'employment change', 'private payrolls', 'manufacturing payrolls', 'government payrolls',
  'hmrc payrolls change', 'jolts job openings', 'jobs applicants ratio', 'labor force participation rate',
  'participation rate', 'average hourly earnings', 'average weekly hours', 'average cash earnings',
  'average earnings index', 'average earnings excluding bonus', 'average earnings including bonus',
  'labor cash earnings', 'employment cost index',
  // Surveys and activity indices.
  'manufacturing pmi', 'services pmi', 'composite pmi', 'construction pmi', 'chicago pmi',
  'ism manufacturing pmi', 'ism services pmi', 'ism manufacturing employment index',
  'ism manufacturing new orders index', 'ism services employment index', 'ism services new orders index',
  's p global composite pmi', 's p global construction pmi', 's p global manufacturing pmi',
  's p global services pmi', 'jibun bank manufacturing pmi', 'jibun bank services pmi',
  'cb consumer confidence', 'consumer confidence', 'consumer confidence index', 'gfk consumer confidence',
  'uom consumer sentiment', 'michigan consumer sentiment index', 'michigan consumer expectations index',
  'cb leading index', 'leading indicators', 'leading economic index', 'coincident index',
  'chicago fed national activity index', 'bsi manufacturing index', 'empire state manufacturing index',
  'ny empire state manufacturing index', 'philly fed manufacturing index',
  'richmond manufacturing index', 'richmond fed manufacturing index',
  'dallas fed manufacturing business index', 'tankan manufacturing index', 'tankan non manufacturing index',
  'economy watchers sentiment', 'eco watchers survey current', 'eco watchers survey outlook',
  'cbi industrial order expectations', 'cbi realized sales', 'nahb housing market index',
  'nfib small business index', 'nfib business optimism index', 'rcm tipp economic optimism',
  'ibd tipp economic optimism', 'realclearmarkets tipp economic optimism',
  // Monetary-policy-sensitive prices, rates and net external balances.
  'cpi', 'core cpi', 'boj core cpi', 'national core cpi', 'tokyo core cpi',
  'tokyo cpi ex fresh food', 'tokyo cpi ex food energy', 'tokyo consumer price index',
  'inflation rate', 'core inflation rate', 'core consumer price index',
  'consumer price index', 'consumer price index core', 'consumer price index ex food energy',
  'ppi', 'core ppi', 'ppi input', 'ppi output', 'producer price index',
  'producer price index ex food energy', 'core pce price index', 'pce price index',
  'core personal consumption expenditure price index', 'core personal consumption expenditures price index',
  'core personal consumption expenditures prices', 'core pce prices', 'pce prices',
  'personal consumption expenditure price index', 'personal consumption expenditures price index',
  'personal consumption expenditures prices', 'core personal consumption expenditures',
  'gdp price index', 'gross domestic product price index', 'brc shop price index', 'rpi',
  'corporate service price index', 'sppi', 'unit labor costs', 'import prices', 'import price index',
  'ism manufacturing prices', 'ism manufacturing prices paid',
  'ism services prices paid', 'federal funds rate', 'fed interest rate decision', 'fed rate decision',
  'official bank rate', 'boe interest rate decision', 'boe rate decision', 'boj policy rate',
  'boj interest rate decision', 'boj rate decision', 'interest rate decision',
  'bank of japan interest rate decision', 'bank of england interest rate decision',
  'federal reserve interest rate decision',
  'trade balance', 'goods trade balance', 'goods and services trade balance', 'total trade balance',
  'trade balance non eu', 'trade balance bop basis', 'current account',
  'federal budget balance', 'monthly budget statement', 'tic long term purchases',
  'monetary base', 'm2 money stock', 'money supply m2 cd', 'm4 money supply',
]);

function calendarSeries(title) {
  return title.toLowerCase().replace(/[’']/g, '')
    .replace(/\b(?:3m\/3m|3mo\/y|3m\/y|m\/m|q\/q|y\/y|q\/y|mom|qoq|yoy|3m|s\.a\.?|n\.s\.a\.?|nsa)\b/g, ' ')
    .replace(/[^a-z0-9]+/g, ' ').trim()
    .replace(/^(?:final|flash|prelim(?:inary)?|revised|advance)\s+/, '');
}

function calendarReading(raw) {
  if (typeof raw !== 'string') return null;
  const match = /^([+-])?\s*([$£¥€])?\s*([+-])?\s*((?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?|\.\d+)\s*([KMBT%])?$/i.exec(raw.trim().replace(/−/g, '-'));
  if (!match || (match[1] && match[3]) || (match[2] && match[5] === '%')) return null;
  const [,firstSign,currency,secondSign,number,suffix=''] = match;
  const unit = suffix.toUpperCase();
  const multiplier = {K:1e3,M:1e6,B:1e9,T:1e12}[unit] ?? 1;
  const magnitude = Number(number.replaceAll(',', '')) * multiplier;
  const value = (firstSign ?? secondSign) === '-' ? -magnitude : magnitude;
  return Number.isFinite(value) ? {value, percent:unit === '%', currency} : null;
}

export function forexActualTone(event) {
  if (!CURRENCIES.has(event.currency) || event.impact === 'holiday' || typeof event.title !== 'string') return null;
  const series = calendarSeries(event.title);
  const direction = LOWER_IS_SUPPORTIVE.has(series) ? -1 : HIGHER_IS_SUPPORTIVE.has(series) ? 1 : 0;
  if (!direction) return null;
  const actual = calendarReading(event.actual), forecast = calendarReading(event.forecast);
  if (!actual || !forecast || actual.percent !== forecast.percent
    || (actual.currency && forecast.currency && actual.currency !== forecast.currency)) return null;
  const difference = actual.value - forecast.value;
  if (Math.abs(difference) <= Number.EPSILON * Math.max(Math.abs(actual.value),Math.abs(forecast.value))) return null;
  return difference * direction > 0 ? 'supportive' : 'adverse';
}
