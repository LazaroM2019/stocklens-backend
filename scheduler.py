"""
StockLens — Background scheduler
- Polls yfinance every N minutes and checks price alerts.
- Downloads 15-minute OHLCV candles for all active symbols
  every 15 minutes, Monday–Friday from 10:31 AM to 5:00 PM ET.

pip install apscheduler requests
"""

from apscheduler.schedulers.blocking import BlockingScheduler
import requests, logging, os, datetime
try:
    from zoneinfo import ZoneInfo
    ET = ZoneInfo('America/New_York')
except ImportError:
    import pytz
    ET = pytz.timezone('America/New_York')

logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
log = logging.getLogger('stocklens.scheduler')

API_BASE      = os.getenv('API_BASE', 'http://localhost:5000')
POLL_INTERVAL = int(os.getenv('POLL_INTERVAL_MINUTES', '5'))

# Market window (Eastern Time)
CANDLE_START = datetime.time(10, 31)
CANDLE_END   = datetime.time(17,  0)

scheduler = BlockingScheduler()


@scheduler.scheduled_job('interval', minutes=POLL_INTERVAL, id='check_alerts')
def check_alerts():
    try:
        resp = requests.post(f'{API_BASE}/api/alerts/check', timeout=30)
        data = resp.json()
        triggered = data.get('triggered', [])
        if triggered:
            log.warning(f'{len(triggered)} alert(s) triggered: {[a["ticker"] for a in triggered]}')
        else:
            log.info(f'Alert check complete — {data.get("checked",0)} alerts checked, none triggered.')
    except Exception as e:
        log.error(f'Alert check failed: {e}')


@scheduler.scheduled_job('interval', minutes=15, id='fetch_15m_candles')
def fetch_15m_candles():
    """Download 15m candles for all active symbols during market hours (Mon–Fri, 10:31–17:00 ET)."""
    now_et = datetime.datetime.now(ET)

    # Skip weekends
    if now_et.weekday() > 4:
        return

    # Skip outside market window
    current_time = now_et.time().replace(second=0, microsecond=0)
    if not (CANDLE_START <= current_time <= CANDLE_END):
        return

    today    = now_et.strftime('%Y-%m-%d')
    tomorrow = (now_et + datetime.timedelta(days=1)).strftime('%Y-%m-%d')

    try:
        resp = requests.post(
            f'{API_BASE}/api/ohlcv/fetch-all',
            json={'interval': '15m', 'start_date': today, 'end_date': tomorrow},
            timeout=120,
        )
        resp.raise_for_status()
        data     = resp.json()
        results  = data.get('results', [])
        inserted = sum(r.get('inserted', 0) for r in results)
        errors   = [r['ticker'] for r in results if 'error' in r]
        msg = f'15m candles — {len(results)} symbols, {inserted} new rows'
        if errors:
            msg += f', errors: {errors}'
        log.info(msg)
    except Exception as e:
        log.error(f'15m candle fetch failed: {e}')


if __name__ == '__main__':
    log.info(f'Scheduler started — alerts every {POLL_INTERVAL} min | 15m candles Mon–Fri 10:31–17:00 ET')
    scheduler.start()
