"""
StockLens — Flask backend
Requires: flask flask-cors yfinance pandas numpy ta-lib (or pandas-ta)

pip install flask flask-cors yfinance pandas numpy pandas-ta
"""

from flask import Flask, jsonify, request
from flask_cors import CORS
import yfinance as yf
import pandas as pd
import sqlite3
import io
# pandas_ta replaced with native pandas EMA
def _ema(series, length):
    return series.ewm(span=length, adjust=False).mean()
from datetime import datetime, timedelta
import json, os

app = Flask(__name__)
_cors_origins = os.getenv('CORS_ORIGINS', 'http://localhost:3000').split(',')
CORS(app, origins=_cors_origins)

# ─── Simple file-based storage (replace with SQLite/Postgres in prod) ────────
DATA_FILE = os.path.join(os.path.dirname(__file__), 'data.json')

# ─── SQLite — OHLCV storage ───────────────────────────────────────────────────
DB_FILE = os.path.join(os.path.dirname(__file__), 'stocklens.db')

def get_db():
    conn = sqlite3.connect(DB_FILE)
    conn.row_factory = sqlite3.Row
    conn.execute('PRAGMA foreign_keys = ON')
    return conn

def init_db():
    conn = get_db()
    conn.execute('''
        CREATE TABLE IF NOT EXISTS csv_imports (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            filename     TEXT    NOT NULL,
            uploaded_at  TEXT    NOT NULL,
            rows         INTEGER DEFAULT 0,
            status       TEXT    DEFAULT 'ok'
        )
    ''')
    conn.execute('''
        CREATE TABLE IF NOT EXISTS portfolio_trades (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            import_id    INTEGER,
            ticker       TEXT    NOT NULL,
            date         TEXT    NOT NULL,
            type         TEXT    NOT NULL,
            category     TEXT    NOT NULL DEFAULT 'trade',
            qty          REAL    NOT NULL,
            price        REAL    NOT NULL,
            commission   REAL    DEFAULT 0,
            notes        TEXT    DEFAULT '',
            FOREIGN KEY (import_id) REFERENCES csv_imports(id) ON DELETE CASCADE
        )
    ''')
    # Migration: add category column if missing (existing DBs)
    try:
        conn.execute("ALTER TABLE portfolio_trades ADD COLUMN category TEXT NOT NULL DEFAULT 'trade'")
    except Exception:
        pass
    # Migration: add amount column if missing
    try:
        conn.execute("ALTER TABLE portfolio_trades ADD COLUMN amount REAL DEFAULT 0")
    except Exception:
        pass
    # Backfill amount for existing records that have amount=0
    conn.execute("""
        UPDATE portfolio_trades
        SET amount = CASE
            WHEN type = 'sell' THEN  (qty * price - commission)
            WHEN type = 'buy'  THEN -(qty * price + commission)
            ELSE 0
        END
        WHERE amount = 0 AND type IN ('buy','sell')
    """)
    # Migration: unique index to prevent duplicate imports
    conn.execute('''
        CREATE UNIQUE INDEX IF NOT EXISTS uq_portfolio_trade
        ON portfolio_trades (ticker, date, type, qty, price, notes)
    ''')
    # Symbol active/inactive settings
    conn.execute('''
        CREATE TABLE IF NOT EXISTS symbol_settings (
            ticker TEXT PRIMARY KEY,
            active INTEGER NOT NULL DEFAULT 1
        )
    ''')
    # One catalog entry per (ticker, interval); unique data rows by time
    try:
        conn.execute('CREATE UNIQUE INDEX IF NOT EXISTS uq_ohlcv_catalog ON ohlcv_catalog (ticker, interval)')
    except Exception:
        pass
    try:
        conn.execute('CREATE UNIQUE INDEX IF NOT EXISTS uq_ohlcv_data ON ohlcv_data (catalog_id, time)')
    except Exception:
        pass
    conn.execute('''
        CREATE TABLE IF NOT EXISTS ohlcv_catalog (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            ticker      TEXT    NOT NULL,
            interval    TEXT    NOT NULL,
            start_date  TEXT    NOT NULL,
            end_date    TEXT    NOT NULL,
            rows        INTEGER DEFAULT 0,
            fetched_at  TEXT    NOT NULL
        )
    ''')
    conn.execute('''
        CREATE TABLE IF NOT EXISTS ohlcv_data (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            catalog_id  INTEGER NOT NULL,
            time        TEXT    NOT NULL,
            open        REAL,
            high        REAL,
            low         REAL,
            close       REAL,
            volume      INTEGER,
            FOREIGN KEY (catalog_id) REFERENCES ohlcv_catalog(id) ON DELETE CASCADE
        )
    ''')
    # Migration: drop old analyst_recommendations schema if it has wrong columns
    old_cols = {r[1] for r in conn.execute("PRAGMA table_info(analyst_recommendations)").fetchall()}
    if old_cols and 'grade_date' in old_cols:
        conn.execute('DROP TABLE IF EXISTS analyst_recommendations')
        conn.execute('DROP INDEX IF EXISTS uq_analyst_rec')
    conn.execute('''
        CREATE TABLE IF NOT EXISTS analyst_recommendations (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            ticker      TEXT    NOT NULL,
            period      TEXT    NOT NULL,
            strong_buy  INTEGER DEFAULT 0,
            buy         INTEGER DEFAULT 0,
            hold        INTEGER DEFAULT 0,
            sell        INTEGER DEFAULT 0,
            strong_sell INTEGER DEFAULT 0,
            fetched_at  TEXT    NOT NULL,
            UNIQUE (ticker, period)
        )
    ''')
    conn.commit()
    conn.close()

init_db()

def load_data():
    if not os.path.exists(DATA_FILE):
        return {"positions": [], "lots": [], "alerts": [], "sales": []}
    with open(DATA_FILE) as f:
        return json.load(f)

def save_data(data):
    with open(DATA_FILE, 'w') as f:
        json.dump(data, f, indent=2, default=str)

# ─── Portfolio ────────────────────────────────────────────────────────────────
@app.get('/api/portfolio')
def get_portfolio():
    data   = load_data()
    tickers = list({l['ticker'] for l in data['lots']})
    prices  = {}
    for t in tickers:
        try:
            info = yf.Ticker(t).fast_info
            prices[t] = info.last_price
        except Exception:
            prices[t] = None

    # Group lots by ticker
    from collections import defaultdict
    groups = defaultdict(list)
    for lot in data['lots']:
        if lot.get('open', True):
            groups[lot['ticker']].append(lot)

    positions = []
    for ticker, lots in groups.items():
        total_qty  = sum(l['qty'] for l in lots)
        total_cost = sum(l['qty'] * l['buy_price'] for l in lots)
        avg_cost   = total_cost / total_qty if total_qty else 0
        price      = prices.get(ticker)
        pl         = (price - avg_cost) * total_qty if price else None
        pl_pct     = ((price - avg_cost) / avg_cost * 100) if price and avg_cost else None
        positions.append({
            'ticker':    ticker,
            'qty':       total_qty,
            'avg_cost':  round(avg_cost, 2),
            'price':     round(price, 2) if price else None,
            'pl':        round(pl, 2)    if pl is not None else None,
            'pl_pct':    round(pl_pct, 2) if pl_pct is not None else None,
            'lots':      sorted(lots, key=lambda l: l['date']),
        })

    return jsonify({'positions': positions, 'prices': prices})


@app.post('/api/portfolio/lots')
def add_lot():
    body = request.json
    data = load_data()
    lot  = {
        'id':        len(data['lots']) + 1,
        'ticker':    body['ticker'].upper(),
        'date':      body['date'],
        'qty':       body['qty'],
        'buy_price': body['buy_price'],
        'open':      True,
    }
    data['lots'].append(lot)
    save_data(data)
    return jsonify(lot), 201


@app.post('/api/portfolio/sell')
def register_sale():
    """FIFO sale — consumes oldest lots first."""
    body     = request.json
    ticker   = body['ticker'].upper()
    sell_qty = body['qty']
    price    = body['price']
    data     = load_data()

    open_lots = sorted(
        [l for l in data['lots'] if l['ticker'] == ticker and l.get('open', True)],
        key=lambda l: l['date']
    )
    consumed = []
    remaining = sell_qty
    for lot in open_lots:
        if remaining <= 0:
            break
        take = min(lot['qty'], remaining)
        realized_pl = (price - lot['buy_price']) * take
        consumed.append({'lot_id': lot['id'], 'qty': take, 'realized_pl': round(realized_pl, 2)})
        lot['qty'] -= take
        if lot['qty'] == 0:
            lot['open'] = False
        remaining -= take

    if remaining > 0:
        return jsonify({'error': 'Not enough shares'}), 400

    sale = {
        'id':       len(data['sales']) + 1,
        'ticker':   ticker,
        'date':     body.get('date', str(datetime.today().date())),
        'qty':      sell_qty,
        'price':    price,
        'consumed': consumed,
    }
    data['sales'].append(sale)
    save_data(data)
    return jsonify(sale), 201

# ─── Prices & History ─────────────────────────────────────────────────────────
@app.get('/api/quote/<ticker>')
def get_quote(ticker):
    t    = yf.Ticker(ticker.upper())
    info = t.fast_info
    return jsonify({
        'ticker':       ticker.upper(),
        'price':        info.last_price,
        'open':         info.open,
        'high':         info.day_high,
        'low':          info.day_low,
        'prev_close':   info.previous_close,
        'volume':       info.three_month_average_volume,
        'market_cap':   info.market_cap,
    })


@app.get('/api/history/<ticker>')
def get_history(ticker):
    interval = request.args.get('interval', '30m')
    # Map interval to appropriate period
    period_map = {'15m': '5d', '30m': '5d', '1h': '1mo'}
    period = period_map.get(interval, '5d')
    t  = yf.Ticker(ticker.upper())
    df = t.history(period=period, interval=interval)
    df.index = df.index.astype(str)
    return jsonify(df[['Open','High','Low','Close','Volume']].reset_index().rename(
        columns={'Datetime':'time','Open':'open','High':'high','Low':'low','Close':'close','Volume':'volume'}
    ).to_dict(orient='records'))

# ─── EMAs ─────────────────────────────────────────────────────────────────────
@app.get('/api/emas/<ticker>')
def get_emas(ticker):
    interval  = request.args.get('interval', '30m')
    periods   = [int(p) for p in request.args.get('periods', '9,21,50').split(',')]
    period_map = {'15m': '5d', '30m': '5d', '1h': '1mo'}
    period = period_map.get(interval, '5d')

    df = yf.Ticker(ticker.upper()).history(period=period, interval=interval)
    result = {'time': df.index.astype(str).tolist()}

    for p in periods:
        col = f'EMA_{p}'
        df[col] = _ema(df['Close'], length=p)
        result[col] = df[col].round(4).tolist()

    result['close'] = df['Close'].round(4).tolist()
    return jsonify(result)

# ─── Analyst data ─────────────────────────────────────────────────────────────
@app.get('/api/analyst/targets/<ticker>')
def analyst_targets(ticker):
    return jsonify(yf.Ticker(ticker.upper()).analyst_price_targets)

@app.get('/api/analyst/recommendations/<ticker>')
def analyst_recommendations(ticker):
    df = yf.Ticker(ticker.upper()).recommendations_summary
    if df is None or df.empty:
        return jsonify([])
    return jsonify(df.to_dict(orient='records'))

@app.get('/api/analyst/upgrades/<ticker>')
def analyst_upgrades(ticker):
    df = yf.Ticker(ticker.upper()).upgrades_downgrades
    if df is None or df.empty:
        return jsonify([])
    df = df.head(20).reset_index()
    df['GradeDate'] = df['GradeDate'].astype(str)
    return jsonify(df.to_dict(orient='records'))

@app.get('/api/analyst/earnings-history/<ticker>')
def earnings_history(ticker):
    df = yf.Ticker(ticker.upper()).earnings_history
    if df is None or df.empty:
        return jsonify([])
    df = df.reset_index()
    df['Earnings Date'] = df['Earnings Date'].astype(str)
    return jsonify(df.to_dict(orient='records'))

@app.get('/api/analyst/eps-trend/<ticker>')
def eps_trend(ticker):
    df = yf.Ticker(ticker.upper()).eps_trend
    if df is None or df.empty:
        return jsonify([])
    return jsonify(df.reset_index().to_dict(orient='records'))

@app.get('/api/analyst/growth/<ticker>')
def growth_estimates(ticker):
    df = yf.Ticker(ticker.upper()).growth_estimates
    if df is None or df.empty:
        return jsonify([])
    return jsonify(df.reset_index().to_dict(orient='records'))

@app.get('/api/analyst/recommendations-local/<ticker>')
def analyst_recommendations_local(ticker):
    """Serve recommendations_summary saved in DB (populated on OHLCV download)."""
    conn = get_db()
    rows = conn.execute(
        '''SELECT period, strong_buy, buy, hold, sell, strong_sell, fetched_at
           FROM analyst_recommendations
           WHERE ticker = ?
           ORDER BY period ASC''',
        (ticker.upper(),)
    ).fetchall()
    conn.close()
    return jsonify([dict(r) for r in rows])

# ─── FIFO ─────────────────────────────────────────────────────────────────────
@app.get('/api/fifo/<ticker>')
def fifo_queue(ticker):
    data = load_data()
    lots = sorted(
        [l for l in data['lots'] if l['ticker'] == ticker.upper() and l.get('open', True)],
        key=lambda l: l['date']
    )
    return jsonify(lots)

@app.get('/api/fifo/history')
def fifo_history():
    data = load_data()
    return jsonify(data['sales'])

@app.get('/api/trader/stats')
def trader_stats():
    import numpy as np
    from collections import defaultdict, deque
    from datetime import date, timedelta

    # Period filter: '1m','2m','3m','6m','1y','2y','all'
    period = request.args.get('period', 'all')
    period_days = {'1m': 30, '2m': 60, '3m': 90, '6m': 180, '1y': 365, '2y': 730}
    cutoff = None
    if period in period_days:
        cutoff = (date.today() - timedelta(days=period_days[period])).isoformat()

    conn = get_db()
    # Always load ALL buys for correct FIFO cost basis, filter sells by period
    rows = conn.execute(
        """SELECT ticker, date, type, qty, price, commission
           FROM portfolio_trades
           WHERE type IN ('buy','sell')
           ORDER BY date ASC, id ASC"""
    ).fetchall()
    conn.close()

    if not rows:
        return jsonify({'error': 'no_trades'}), 404

    # ── FIFO matching por ticker ─────────────────────────────────────────────
    # Base ticker: "AAPL 01/17/2025 200.00 C" → "AAPL" (agrupa opciones con acciones)
    def _base(t):
        return t.split()[0] if t else t

    buy_queues = defaultdict(deque)
    trades     = []   # {ticker, date, pnl}

    for r in rows:
        ticker     = r['ticker']          # ticker completo para FIFO correcto
        qty        = float(r['qty'])
        price      = float(r['price'])
        commission = float(r['commission'])

        if r['type'] == 'buy':
            buy_queues[ticker].append([qty, price, commission])

        elif r['type'] == 'sell':
            queue     = buy_queues[ticker]
            remaining = qty
            realized  = 0.0
            buy_comm  = 0.0

            while remaining > 0 and queue:
                lot_qty, lot_price, lot_comm = queue[0]
                take        = min(lot_qty, remaining)
                frac        = take / lot_qty
                realized   += (price - lot_price) * take
                buy_comm   += lot_comm * frac
                queue[0][0] -= take
                queue[0][2] -= lot_comm * frac
                if queue[0][0] <= 1e-9:
                    queue.popleft()
                remaining -= take

            if qty > remaining:
                trade_date = r['date']
                if cutoff is None or trade_date >= cutoff:
                    trades.append({'ticker': _base(ticker), 'date': trade_date,
                                   'pnl': realized - commission - buy_comm})

    if not trades:
        return jsonify({'error': 'no_trades'}), 404

    # ── Metricas base ────────────────────────────────────────────────────────
    trade_pnls = [t['pnl'] for t in trades]
    wins       = [p for p in trade_pnls if p > 0]
    losses     = [p for p in trade_pnls if p < 0]
    total      = len(trade_pnls)

    win_pct       = len(wins) / total * 100 if total else 0
    loss_pct      = 100 - win_pct
    gross_win     = sum(wins)
    gross_loss    = abs(sum(losses))
    profit_factor = min(gross_win / gross_loss, 10) if gross_loss else (10 if gross_win else 0)
    avg_win       = gross_win  / len(wins)   if wins   else 0
    avg_loss_val  = gross_loss / len(losses) if losses else 0
    avg_win_loss  = avg_win / avg_loss_val   if avg_loss_val else avg_win

    # Expected Value por operacion
    ev_per_trade  = (win_pct / 100 * avg_win) - (loss_pct / 100 * avg_loss_val)

    # Break-even win rate (minimo WR para no perder dinero con este R:R)
    breakeven_wr  = avg_loss_val / (avg_win + avg_loss_val) * 100 if (avg_win + avg_loss_val) > 0 else 50.0

    # R multiple promedio
    r_multiple    = avg_win / avg_loss_val if avg_loss_val else 0

    # Mejor / peor trade
    best_trade  = max(trade_pnls)
    worst_trade = min(trade_pnls)

    # Curva de equity, max drawdown y secuencia de wins
    cum, peak, max_dd = 0.0, 0.0, 0.0
    equity_curve  = []
    win_sequence  = []

    for t in trades:
        p     = t['pnl']
        cum  += p
        peak  = max(peak, cum)
        max_dd = max(max_dd, peak - cum)
        equity_curve.append(round(cum, 2))
        win_sequence.append(1 if p > 0 else 0)

    net_profit      = sum(trade_pnls)
    recovery_factor = min(net_profit / max_dd, 10) if max_dd > 0 else (10 if net_profit > 0 else 0)

    # Consistencia
    arr  = np.array(trade_pnls, dtype=float)
    mean = float(arr.mean())
    std  = float(arr.std()) if len(arr) > 1 else 0
    consistency = float((np.abs(arr - mean) <= std).mean() * 100) if std > 0 else 100.0

    # ── P&L por ticker ───────────────────────────────────────────────────────
    tkr = defaultdict(lambda: {'pnl': 0.0, 'wins': 0, 'losses': 0, 'trades': 0})
    for t in trades:
        ts = tkr[t['ticker']]
        ts['pnl']    += t['pnl']
        ts['trades'] += 1
        ts['wins' if t['pnl'] > 0 else 'losses'] += 1

    by_ticker = sorted(
        [{'ticker': k, 'pnl': round(v['pnl'], 2),
          'wins': v['wins'], 'losses': v['losses'], 'trades': v['trades']}
         for k, v in tkr.items()],
        key=lambda x: x['pnl'], reverse=True
    )

    # ── P&L mensual ──────────────────────────────────────────────────────────
    monthly = defaultdict(float)
    for t in trades:
        monthly[t['date'][:7]] += t['pnl']
    monthly_pnl = sorted(
        [{'month': k, 'pnl': round(v, 2)} for k, v in monthly.items()],
        key=lambda x: x['month']
    )

    # ── Histograma de distribucion ────────────────────────────────────────────
    n_bins = 20
    bins   = np.linspace(arr.min(), arr.max(), n_bins + 1)
    counts, _ = np.histogram(arr, bins=bins)
    histogram = [
        {'from': round(float(bins[i]), 2), 'to': round(float(bins[i+1]), 2),
         'count': int(counts[i]), 'win': bool(bins[i+1] > 0)}
        for i in range(n_bins)
    ]

    # ── Semaforo de rentabilidad ──────────────────────────────────────────────
    if ev_per_trade > 5 and profit_factor >= 1.2:
        semaforo = 'rentable'
    elif ev_per_trade >= -5:
        semaforo = 'breakeven'
    else:
        semaforo = 'no_rentable'

    # ── Normalizacion para radar ──────────────────────────────────────────────
    dd_ref = max(abs(net_profit), max_dd, 1.0)
    normalized = {
        'win_pct':         round(win_pct / 100, 4),
        'profit_factor':   round(min(profit_factor / 3.0, 1), 4),
        'avg_win_loss':    round(min(avg_win_loss / 3.0, 1), 4),
        'recovery_factor': round(min(max(recovery_factor, 0) / 5.0, 1), 4),
        'max_drawdown':    round(max(1.0 - max_dd / dd_ref, 0), 4),
        'consistency':     round(consistency / 100, 4),
    }

    return jsonify({
        'total_trades':    total,
        'wins':            len(wins),
        'losses':          len(losses),
        'net_profit':      round(net_profit, 2),
        'gross_win':       round(gross_win, 2),
        'gross_loss':      round(gross_loss, 2),
        'win_pct':         round(win_pct, 1),
        'profit_factor':   round(profit_factor, 2),
        'avg_win':         round(avg_win, 2),
        'avg_loss':        round(avg_loss_val, 2),
        'avg_win_loss':    round(avg_win_loss, 2),
        'ev_per_trade':    round(ev_per_trade, 2),
        'breakeven_wr':    round(breakeven_wr, 1),
        'r_multiple':      round(r_multiple, 2),
        'best_trade':      round(best_trade, 2),
        'worst_trade':     round(worst_trade, 2),
        'max_drawdown':    round(max_dd, 2),
        'recovery_factor': round(recovery_factor, 2),
        'consistency':     round(consistency, 1),
        'semaforo':        semaforo,
        'equity_curve':    equity_curve,
        'win_sequence':    win_sequence,
        'by_ticker':       by_ticker,
        'monthly_pnl':     monthly_pnl,
        'histogram':       histogram,
        'normalized':      normalized,
    })

# ─── Alerts ───────────────────────────────────────────────────────────────────
@app.get('/api/alerts')
def get_alerts():
    return jsonify(load_data()['alerts'])

@app.post('/api/alerts')
def create_alert():
    data  = load_data()
    alert = {**request.json, 'id': len(data['alerts']) + 1, 'enabled': True, 'triggered': False}
    data['alerts'].append(alert)
    save_data(data)
    return jsonify(alert), 201

@app.put('/api/alerts/<int:alert_id>')
def update_alert(alert_id):
    data   = load_data()
    alerts = data['alerts']
    idx    = next((i for i, a in enumerate(alerts) if a['id'] == alert_id), None)
    if idx is None:
        return jsonify({'error': 'Not found'}), 404
    alerts[idx].update(request.json)
    save_data(data)
    return jsonify(alerts[idx])

@app.delete('/api/alerts/<int:alert_id>')
def delete_alert(alert_id):
    data = load_data()
    data['alerts'] = [a for a in data['alerts'] if a['id'] != alert_id]
    save_data(data)
    return jsonify({'deleted': alert_id})

# ─── Alert checker (call this from a scheduler every N minutes) ───────────────
@app.post('/api/alerts/check')
def check_alerts():
    """
    Evaluates all active alerts against current prices.
    Designed to be called by APScheduler or a cron job.
    """
    data    = load_data()
    tickers = list({a['ticker'] for a in data['alerts'] if a.get('enabled')})
    prices  = {}
    for t in tickers:
        try:
            prices[t] = yf.Ticker(t).fast_info.last_price
        except Exception:
            pass

    triggered = []
    for alert in data['alerts']:
        if not alert.get('enabled'):
            continue
        price = prices.get(alert['ticker'])
        if price is None:
            continue

        fired = False
        ct    = alert.get('condition_type', 'absolute')
        dir_  = alert.get('direction', 'down')

        if ct == 'absolute':
            thresh = alert['threshold']
            fired  = price <= thresh if dir_ == 'down' else price >= thresh

        elif ct == 'pct_from_date':
            ref_price = alert.get('ref_price', price)
            pct       = alert.get('pct_threshold', 0)
            thresh    = ref_price * (1 - pct/100) if dir_ == 'down' else ref_price * (1 + pct/100)
            fired     = price <= thresh if dir_ == 'down' else price >= thresh

        elif ct == 'pct_from_buy':
            buy_price = alert.get('buy_price', price)
            pct       = alert.get('pct_threshold', 0)
            thresh    = buy_price * (1 - pct/100) if dir_ == 'down' else buy_price * (1 + pct/100)
            fired     = price <= thresh if dir_ == 'down' else price >= thresh

        if fired and not alert.get('triggered'):
            alert['triggered'] = True
            alert['triggered_at'] = str(datetime.now())
            alert['triggered_price'] = price
            triggered.append(alert)
            if alert.get('repeat') == 'once':
                alert['enabled'] = False

    save_data(data)
    return jsonify({'triggered': triggered, 'checked': len(data['alerts'])})

# ─── ML placeholder ───────────────────────────────────────────────────────────
@app.get('/api/ml/predict/<ticker>')
def ml_predict(ticker):
    # TODO: load trained model and generate predictions
    return jsonify({
        'ticker':  ticker.upper(),
        'status':  'not_trained',
        'message': 'Model not trained yet. Collect data first.',
    })

@app.post('/api/ml/retrain')
def ml_retrain():
    # TODO: trigger model retraining pipeline
    return jsonify({'status': 'queued', 'message': 'Retraining job queued.'})

# ─── Portfolio CSV import ─────────────────────────────────────────────────────
# Supports:
#   1. Schwab / TD Ameritrade format:
#      Date, Action, Symbol, Description, Quantity, Price, Fees & Comm, Amount
#   2. Generic format:
#      ticker, date, type, qty, price [, commission, notes]

def _clean_money(val):
    """Strip $, commas, quotes and return float. Returns 0.0 for blanks."""
    if pd.isna(val):
        return 0.0
    s = str(val).strip().replace('"','').replace(',','').replace('$','')
    return float(s) if s not in ('', '--', 'N/A') else 0.0

def _clean_qty(val):
    if pd.isna(val):
        return 0.0
    s = str(val).strip().replace('"','').replace(',','')
    return float(s) if s not in ('', '--') else 0.0

def _clean_date(val):
    s = str(val).strip()
    if ' as of ' in s:          # "09/10/2025 as of 09/09/2025"
        s = s.split(' as of ')[0].strip()
    for fmt in ('%m/%d/%Y', '%Y-%m-%d', '%d/%m/%Y'):
        try:
            return pd.to_datetime(s, format=fmt).strftime('%Y-%m-%d')
        except Exception:
            pass
    return s

_SCHWAB_COLS = {'Date','Action','Symbol','Description','Quantity','Price','Fees & Comm','Amount'}

_BUY_ACTIONS        = {'Buy','Buy to Open','Buy to Close'}
_SELL_ACTIONS       = {'Sell','Sell to Close','Sell to Open'}
_DEPOSIT_ACTIONS    = {'Wire Received','MoneyLink Deposit'}
_WITHDRAWAL_ACTIONS = {'Wire Sent'}
_TRANSFER_ACTIONS   = {'MoneyLink Transfer','Internal Transfer'}
_DIVIDEND_ACTIONS   = {'Cash Dividend','Qualified Dividend','Special Qual Div','Qual Div Reinvest',
                        'Qualified Div Adj','Qual Div Reinvest Adj','Pr Yr Cash Div','Substitute Inc Pmt'}
_INTEREST_ACTIONS   = {'Bond Interest','Credit Interest','Interest Adj'}
_FEE_ACTIONS        = {'Margin Interest','Service Fee','ADR Mgmt Fee','Foreign Tax Paid',
                        'NRA Tax Adj','Foreign Tax Reclaim','Foreign Tax Reclaim Adj','Pr Yr NRA Tax'}
_JOURNAL_ACTIONS    = {'Journaled Shares', 'Reverse Split', 'Stock Merger'}
_SKIP_ACTIONS       = {'Journal', 'NRA Tax Adj', 'Cash Dividend', 'Pr Yr Cash Div'}

def _parse_schwab(df):
    rows, errors = [], []
    for i, row in df.iterrows():
        action = str(row.get('Action','')).strip()
        symbol = str(row.get('Symbol','')).strip().upper() if pd.notna(row.get('Symbol')) else ''
        date   = _clean_date(row.get('Date',''))
        notes  = str(row.get('Description','')).strip() if pd.notna(row.get('Description')) else ''
        try:
            if action in _BUY_ACTIONS | _SELL_ACTIONS:
                qty    = abs(_clean_qty(row.get('Quantity', 0)))
                price  = abs(_clean_money(row.get('Price', 0)))
                comm   = abs(_clean_money(row.get('Fees & Comm', 0)))
                amount = _clean_money(row.get('Amount', 0))   # preserves sign
                if qty <= 0 or price <= 0 or not symbol:
                    continue
                ttype    = 'buy'  if action in _BUY_ACTIONS  else 'sell'
                category = 'trade'
                label    = action if action not in ('Buy','Sell') else ''
                rows.append((symbol, date, ttype, category, qty, price, comm, amount,
                              f'[{label}] {notes}' if label else notes))

            elif action in _DEPOSIT_ACTIONS:
                amt = abs(_clean_money(row.get('Amount', 0)))
                if amt: rows.append(('', date, 'deposit', 'account', 1, amt, 0, amt, notes))

            elif action in _WITHDRAWAL_ACTIONS:
                amt = abs(_clean_money(row.get('Amount', 0)))
                if amt: rows.append(('', date, 'withdrawal', 'account', 1, amt, 0, -amt, notes))

            elif action in _TRANSFER_ACTIONS:
                amt = _clean_money(row.get('Amount', 0))
                if amt == 0: continue
                ttype = 'deposit' if amt > 0 else 'withdrawal'
                rows.append(('', date, ttype, 'account', 1, abs(amt), 0, amt, notes))

            elif action in _DIVIDEND_ACTIONS:
                amt = abs(_clean_money(row.get('Amount', 0)))
                if amt: rows.append((symbol, date, 'dividend', 'income', 1, amt, 0, amt, f'[{action}] {notes}'))

            elif action in _INTEREST_ACTIONS:
                amt = abs(_clean_money(row.get('Amount', 0)))
                if amt: rows.append(('', date, 'interest', 'income', 1, amt, 0, amt, notes))

            elif action in _FEE_ACTIONS:
                amt = abs(_clean_money(row.get('Amount', 0)))
                if amt: rows.append(('', date, 'fee', 'fee', 1, amt, 0, -amt, f'[{action}] {notes}'))

            elif action in _JOURNAL_ACTIONS:
                qty = _clean_qty(row.get('Quantity', 0))  # preserves sign
                if qty != 0 and symbol:
                    rows.append((symbol, date, 'journal', 'trade', qty, 0, 0, 0,
                                 f'[{action}] {notes}'))

            # else: skip Journal, etc.

        except Exception as e:
            errors.append(f'Fila {i+2} ({action}): {e}')
    return rows, errors


def _parse_generic(df):
    """Fallback: ticker, date, type, qty, price [, commission, notes]"""
    aliases = {
        'ticker':     ['ticker','symbol','stock'],
        'date':       ['date','fecha','trade_date'],
        'type':       ['type','action','side','tipo'],
        'qty':        ['qty','quantity','shares','cantidad'],
        'price':      ['price','unit_price','precio'],
        'commission': ['commission','comision','fee'],
        'notes':      ['notes','nota','description'],
    }
    cols = df.columns.tolist()
    def find(f):
        for a in aliases[f]:
            if a in cols: return a
        return None
    c = {f: find(f) for f in aliases}
    missing = [f for f in ['ticker','date','type','qty','price'] if not c[f]]
    if missing:
        return None, missing

    rows, errors = [], []
    for i, row in df.iterrows():
        try:
            ticker = str(row[c['ticker']]).strip().upper()
            date   = _clean_date(row[c['date']])
            ttype  = str(row[c['type']]).strip().lower()
            qty    = abs(_clean_qty(row[c['qty']]))
            price  = abs(_clean_money(row[c['price']]))
            comm   = abs(_clean_money(row[c['commission']])) if c['commission'] and pd.notna(row.get(c['commission'])) else 0.0
            notes  = str(row[c['notes']]).strip() if c['notes'] and pd.notna(row.get(c['notes'])) else ''
            if ttype in ('buy','compra'):   ttype = 'buy'
            elif ttype in ('sell','venta'): ttype = 'sell'
            else:
                errors.append(f'Fila {i+2}: tipo "{ttype}" no reconocido'); continue
            amount = (qty * price - comm) if ttype == 'sell' else -(qty * price + comm)
            rows.append((ticker, date, ttype, 'trade', qty, price, comm, amount, notes))
        except Exception as e:
            errors.append(f'Fila {i+2}: {e}')
    return rows, errors


@app.post('/api/portfolio/csv')
def import_portfolio_csv():
    if 'file' not in request.files:
        return jsonify({'error': 'No file provided'}), 400
    file = request.files['file']
    if not file.filename.lower().endswith('.csv'):
        return jsonify({'error': 'El archivo debe ser .csv'}), 400

    try:
        content = file.read().decode('utf-8-sig')
        df = pd.read_csv(io.StringIO(content))
        df.columns = [c.strip() for c in df.columns]   # keep original case for Schwab detection
    except Exception as e:
        return jsonify({'error': f'Error leyendo CSV: {e}'}), 400

    # Detect format
    is_schwab = _SCHWAB_COLS.issubset(set(df.columns))
    fmt = 'schwab'

    if is_schwab:
        rows, errors = _parse_schwab(df)
    else:
        df.columns = [c.lower().replace(' ','_') for c in df.columns]
        rows, errors = _parse_generic(df)
        if rows is None:          # missing columns returned as errors list
            return jsonify({
                'error': f'Columnas requeridas no encontradas: {errors}',
                'columns_found': df.columns.tolist(),
                'hint': 'Columnas esperadas: ticker, date, type (buy/sell), qty, price',
            }), 400
        fmt = 'generic'

    if not rows:
        return jsonify({'error': 'Sin filas válidas', 'details': errors[:20]}), 400

    conn = get_db()
    cur = conn.execute(
        'INSERT INTO csv_imports (filename, uploaded_at, rows, status) VALUES (?,?,?,?)',
        (file.filename, str(datetime.now()), len(rows), f'ok:{fmt}')
    )
    import_id = cur.lastrowid

    inserted = 0
    skipped  = 0
    for r in rows:
        result = conn.execute(
            '''INSERT OR IGNORE INTO portfolio_trades
               (import_id, ticker, date, type, category, qty, price, commission, amount, notes)
               VALUES (?,?,?,?,?,?,?,?,?,?)''',
            (import_id, *r)
        )
        if result.rowcount:
            inserted += 1
        else:
            skipped += 1

    # Update import record with actual inserted count
    conn.execute('UPDATE csv_imports SET rows = ? WHERE id = ?', (inserted, import_id))
    conn.commit()
    conn.close()

    summary = {}
    for r in rows:
        summary[r[3]] = summary.get(r[3], 0) + 1   # r[3] = category

    return jsonify({
        'import_id': import_id,
        'filename':  file.filename,
        'format':    fmt,
        'rows':      inserted,
        'skipped':   skipped,
        'summary':   summary,
        'errors':    errors[:20],
    }), 201


@app.get('/api/portfolio/imports')
def list_imports():
    conn = get_db()
    imports = conn.execute('SELECT * FROM csv_imports ORDER BY uploaded_at DESC').fetchall()
    conn.close()
    return jsonify([dict(r) for r in imports])


@app.delete('/api/portfolio/imports/<int:import_id>')
def delete_import(import_id):
    conn = get_db()
    conn.execute('DELETE FROM portfolio_trades WHERE import_id = ?', (import_id,))
    conn.execute('DELETE FROM csv_imports      WHERE id = ?',        (import_id,))
    conn.commit()
    conn.close()
    return jsonify({'deleted': import_id})


@app.get('/api/portfolio/trades')
def get_portfolio_trades():
    import_id = request.args.get('import_id')
    category  = request.args.get('category')   # trade | account | income | fee
    conn = get_db()
    base  = 'SELECT * FROM portfolio_trades'
    conds, params = [], []
    conds.append("notes NOT LIKE '%to Open]%'")
    conds.append("notes NOT LIKE '%to Close]%'")
    conds.append("notes NOT LIKE '%TDA TRAN%'")
    if import_id:
        conds.append('import_id = ?'); params.append(import_id)
    if category:
        conds.append('category = ?');  params.append(category)
    if conds:
        base += ' WHERE ' + ' AND '.join(conds)
    base += ' ORDER BY date DESC, ticker'
    rows = conn.execute(base, params).fetchall()
    conn.close()
    return jsonify([dict(r) for r in rows])


@app.get('/api/portfolio/summary')
def get_portfolio_summary():
    """Aggregates stock trades (category=trade) into current positions."""
    from collections import defaultdict
    conn = get_db()
    trades = conn.execute(
        """SELECT ticker, date, type, qty, price, commission, notes
           FROM portfolio_trades
           WHERE category = 'trade' AND type IN ('buy','sell')
             AND notes NOT LIKE '%to Open]%'
             AND notes NOT LIKE '%to Close]%'
             AND notes NOT LIKE '%TDA TRAN%'
             AND ticker NOT IN (SELECT ticker FROM symbol_settings WHERE active = 0)
           ORDER BY ticker, date"""
    ).fetchall()
    conn.close()

    positions = defaultdict(lambda: {'qty': 0.0, 'total_cost': 0.0, 'realized_pl': 0.0, 'description': ''})
    # Capture first non-empty description per ticker from buy trades
    descriptions = {}
    for t in [dict(r) for r in trades]:
        tk = t['ticker']
        notes = (t.get('notes') or '').strip()
        # Strip action prefix like "[Buy to Open] ..." to get clean description
        if notes and tk not in descriptions:
            clean = notes.split('] ', 1)[-1].strip() if notes.startswith('[') else notes
            if clean:
                descriptions[tk] = clean
        if t['type'] == 'buy':
            positions[tk]['qty']        += t['qty']
            positions[tk]['total_cost'] += t['qty'] * t['price'] + t['commission']
        elif t['type'] == 'sell':
            if positions[tk]['qty'] > 0:
                avg = positions[tk]['total_cost'] / positions[tk]['qty']
                positions[tk]['realized_pl'] += (t['price'] - avg) * t['qty'] - t['commission']
                positions[tk]['total_cost']  -= avg * t['qty']
                positions[tk]['qty']         -= t['qty']


    result = []
    for ticker, pos in positions.items():
        if round(pos['qty'], 6) <= 0:
            continue
        avg_cost = pos['total_cost'] / pos['qty'] if pos['qty'] else 0
        try:
            price = yf.Ticker(ticker).fast_info.last_price
        except Exception:
            price = None
        pl     = (price - avg_cost) * pos['qty'] if price else None
        pl_pct = ((price - avg_cost) / avg_cost * 100) if price and avg_cost else None
        result.append({
            'ticker':      ticker,
            'description': descriptions.get(ticker, ''),
            'qty':         round(pos['qty'], 4),
            'avg_cost':    round(avg_cost, 4),
            'total_cost':  round(pos['total_cost'], 2),
            'price':       round(price, 4) if price else None,
            'pl':          round(pl, 2)    if pl is not None else None,
            'pl_pct':      round(pl_pct, 2) if pl_pct is not None else None,
            'realized_pl': round(pos['realized_pl'], 2),
        })

    return jsonify(sorted(result, key=lambda x: x['ticker']))


@app.get('/api/portfolio/account-movements')
def get_account_movements():
    """Returns deposits and withdrawals for the Cuenta page."""
    conn = get_db()
    rows = conn.execute(
        """SELECT ticker, date, type, price as amount, notes
           FROM portfolio_trades
           WHERE category = 'account'
           ORDER BY date"""
    ).fetchall()
    conn.close()
    return jsonify([dict(r) for r in rows])


# ─── Symbol settings ─────────────────────────────────────────────────────────
@app.get('/api/portfolio/symbols')
def get_symbols():
    conn = get_db()
    tickers = conn.execute(
        """SELECT DISTINCT ticker FROM portfolio_trades
           WHERE ticker != ''
             AND notes NOT LIKE '%to Open]%'
             AND notes NOT LIKE '%to Close]%'
             AND notes NOT LIKE '%TDA TRAN%'
           ORDER BY ticker"""
    ).fetchall()
    settings = {r['ticker']: r['active'] for r in
                conn.execute('SELECT ticker, active FROM symbol_settings').fetchall()}
    conn.close()
    return jsonify([
        {'ticker': r['ticker'], 'active': bool(settings.get(r['ticker'], 1))}
        for r in tickers
    ])


@app.patch('/api/portfolio/symbols/<ticker>')
def update_symbol(ticker):
    active = 1 if request.json.get('active', True) else 0
    conn = get_db()
    conn.execute(
        '''INSERT INTO symbol_settings (ticker, active) VALUES (?, ?)
           ON CONFLICT(ticker) DO UPDATE SET active = excluded.active''',
        (ticker.upper(), active)
    )
    conn.commit()
    conn.close()
    return jsonify({'ticker': ticker.upper(), 'active': bool(active)})


# ─── OHLCV fetch & catalog ────────────────────────────────────────────────────
@app.post('/api/ohlcv/fetch')
def fetch_ohlcv():
    body     = request.json
    ticker   = body.get('ticker', '').upper()
    interval = body.get('interval', '1d')
    start    = body.get('start_date')
    end      = body.get('end_date')

    if not all([ticker, start, end]):
        return jsonify({'error': 'ticker, start_date and end_date are required'}), 400

    try:
        df = yf.Ticker(ticker).history(start=start, end=end, interval=interval)
    except Exception as e:
        return jsonify({'error': str(e)}), 500

    if df is None or df.empty:
        return jsonify({'error': 'No data returned for the given range and interval'}), 404

    df.index = df.index.astype(str)
    # Normalize index column name (intraday → Datetime, daily → Date)
    df_reset = df[['Open','High','Low','Close','Volume']].reset_index()
    time_col = df_reset.columns[0]  # 'Datetime' or 'Date'
    df_reset = df_reset.rename(columns={time_col: 'time', 'Open':'open', 'High':'high',
                                         'Low':'low', 'Close':'close', 'Volume':'volume'})
    records = df_reset.to_dict(orient='records')

    conn = get_db()

    # Upsert catalog: one entry per (ticker, interval)
    existing = conn.execute(
        'SELECT id, start_date, end_date FROM ohlcv_catalog WHERE ticker = ? AND interval = ?',
        (ticker, interval)
    ).fetchone()

    if existing:
        catalog_id = existing['id']
        new_start  = min(existing['start_date'], start)
        new_end    = max(existing['end_date'],   end)
    else:
        cur = conn.execute(
            'INSERT INTO ohlcv_catalog (ticker, interval, start_date, end_date, rows, fetched_at) VALUES (?,?,?,?,?,?)',
            (ticker, interval, start, end, 0, str(datetime.now()))
        )
        catalog_id = cur.lastrowid
        new_start, new_end = start, end

    # Insert only rows that don't exist yet
    inserted = 0
    for r in records:
        res = conn.execute(
            '''INSERT OR IGNORE INTO ohlcv_data (catalog_id, time, open, high, low, close, volume)
               VALUES (?,?,?,?,?,?,?)''',
            (catalog_id, r['time'], r['open'], r['high'], r['low'], r['close'], r['volume'])
        )
        inserted += res.rowcount

    # Update catalog stats
    total_rows = conn.execute(
        'SELECT COUNT(*) FROM ohlcv_data WHERE catalog_id = ?', (catalog_id,)
    ).fetchone()[0]
    conn.execute(
        'UPDATE ohlcv_catalog SET start_date=?, end_date=?, rows=?, fetched_at=? WHERE id=?',
        (new_start, new_end, total_rows, str(datetime.now()), catalog_id)
    )

    # Save analyst recommendations summary for this ticker
    try:
        rec_df = yf.Ticker(ticker).recommendations_summary
        if rec_df is not None and not rec_df.empty:
            fetched_at = str(datetime.now())
            for _, row in rec_df.iterrows():
                conn.execute(
                    '''INSERT OR REPLACE INTO analyst_recommendations
                       (ticker, period, strong_buy, buy, hold, sell, strong_sell, fetched_at)
                       VALUES (?,?,?,?,?,?,?,?)''',
                    (
                        ticker,
                        str(row.get('period', '')),
                        int(row.get('strongBuy',   0)),
                        int(row.get('buy',         0)),
                        int(row.get('hold',        0)),
                        int(row.get('sell',        0)),
                        int(row.get('strongSell',  0)),
                        fetched_at,
                    )
                )
    except Exception:
        pass  # recommendations are best-effort; don't fail the OHLCV save

    conn.commit()
    conn.close()

    return jsonify({'id': catalog_id, 'ticker': ticker, 'interval': interval,
                    'start_date': new_start, 'end_date': new_end,
                    'rows': total_rows, 'inserted': inserted,
                    'skipped': len(records) - inserted}), 201


@app.post('/api/ohlcv/fetch-all')
def fetch_ohlcv_all():
    """Fetch OHLCV data for all active portfolio symbols up to a given date."""
    body       = request.json
    end_date   = body.get('end_date')
    start_date = body.get('start_date')  # optional override
    interval   = body.get('interval', '1d')

    if not end_date:
        return jsonify({'error': 'end_date is required'}), 400

    conn = get_db()
    symbols = conn.execute(
        "SELECT ticker FROM symbol_settings WHERE active = 1"
    ).fetchall()
    conn.close()

    if not symbols:
        return jsonify({'error': 'No active symbols in portfolio'}), 404

    tickers = [r['ticker'] for r in symbols]
    results = []

    for ticker in tickers:
        # Determine start: use existing catalog end_date or 1 year back
        conn = get_db()
        existing = conn.execute(
            'SELECT end_date FROM ohlcv_catalog WHERE ticker = ? AND interval = ?',
            (ticker, interval)
        ).fetchone()
        conn.close()

        if start_date:
            ticker_start = start_date
        elif existing and existing['end_date']:
            ticker_start = existing['end_date']
        else:
            ticker_start = (datetime.strptime(end_date, '%Y-%m-%d') - timedelta(days=365)).strftime('%Y-%m-%d')

        try:
            df = yf.Ticker(ticker).history(start=ticker_start, end=end_date, interval=interval)
        except Exception as e:
            results.append({'ticker': ticker, 'error': str(e)})
            continue

        if df is None or df.empty:
            results.append({'ticker': ticker, 'inserted': 0, 'skipped': 0, 'rows': 0})
            continue

        df.index = df.index.astype(str)
        df_reset = df[['Open','High','Low','Close','Volume']].reset_index()
        time_col = df_reset.columns[0]
        df_reset = df_reset.rename(columns={time_col: 'time', 'Open':'open', 'High':'high',
                                             'Low':'low', 'Close':'close', 'Volume':'volume'})
        records = df_reset.to_dict(orient='records')

        conn = get_db()
        existing = conn.execute(
            'SELECT id, start_date, end_date FROM ohlcv_catalog WHERE ticker = ? AND interval = ?',
            (ticker, interval)
        ).fetchone()

        if existing:
            catalog_id = existing['id']
            new_start  = min(existing['start_date'], ticker_start)
            new_end    = max(existing['end_date'],   end_date)
        else:
            cur = conn.execute(
                'INSERT INTO ohlcv_catalog (ticker, interval, start_date, end_date, rows, fetched_at) VALUES (?,?,?,?,?,?)',
                (ticker, interval, ticker_start, end_date, 0, str(datetime.now()))
            )
            catalog_id = cur.lastrowid
            new_start, new_end = ticker_start, end_date

        inserted = 0
        for r in records:
            res = conn.execute(
                '''INSERT OR IGNORE INTO ohlcv_data (catalog_id, time, open, high, low, close, volume)
                   VALUES (?,?,?,?,?,?,?)''',
                (catalog_id, r['time'], r['open'], r['high'], r['low'], r['close'], r['volume'])
            )
            inserted += res.rowcount

        total_rows = conn.execute(
            'SELECT COUNT(*) FROM ohlcv_data WHERE catalog_id = ?', (catalog_id,)
        ).fetchone()[0]
        conn.execute(
            'UPDATE ohlcv_catalog SET start_date=?, end_date=?, rows=?, fetched_at=? WHERE id=?',
            (new_start, new_end, total_rows, str(datetime.now()), catalog_id)
        )
        conn.commit()
        conn.close()

        results.append({'ticker': ticker, 'inserted': inserted,
                        'skipped': len(records) - inserted, 'rows': total_rows})

    return jsonify({'results': results, 'total': len(tickers)}), 200


@app.get('/api/ohlcv/symbol/<ticker>')
def get_ohlcv_by_symbol(ticker):
    interval = request.args.get('interval', '1d')
    conn = get_db()
    catalog = conn.execute(
        'SELECT id FROM ohlcv_catalog WHERE ticker = ? AND interval = ?',
        (ticker.upper(), interval)
    ).fetchone()
    if not catalog:
        conn.close()
        return jsonify({'error': 'no_data', 'ticker': ticker.upper(), 'interval': interval}), 404
    rows = conn.execute(
        'SELECT time, open, high, low, close, volume FROM ohlcv_data WHERE catalog_id = ? ORDER BY time',
        (catalog['id'],)
    ).fetchall()
    conn.close()
    return jsonify([dict(r) for r in rows])


@app.get('/api/ohlcv/catalog')
def get_ohlcv_catalog():
    conn = get_db()
    rows = conn.execute('SELECT * FROM ohlcv_catalog ORDER BY fetched_at DESC').fetchall()
    conn.close()
    return jsonify([dict(r) for r in rows])


@app.delete('/api/ohlcv/catalog/<int:catalog_id>')
def delete_ohlcv_catalog(catalog_id):
    conn = get_db()
    conn.execute('DELETE FROM ohlcv_data    WHERE catalog_id = ?', (catalog_id,))
    conn.execute('DELETE FROM ohlcv_catalog WHERE id = ?',         (catalog_id,))
    conn.commit()
    conn.close()
    return jsonify({'deleted': catalog_id})


@app.get('/api/ohlcv/data/<int:catalog_id>')
def get_ohlcv_data(catalog_id):
    conn = get_db()
    rows = conn.execute(
        'SELECT time, open, high, low, close, volume FROM ohlcv_data WHERE catalog_id = ? ORDER BY time',
        (catalog_id,)
    ).fetchall()
    conn.close()
    return jsonify([dict(r) for r in rows])


# ─── Quant Analysis ───────────────────────────────────────────────────────────
@app.get('/api/quant/zscore/<ticker>')
def get_quant_zscore(ticker):
    interval = request.args.get('interval', '1d')
    window   = int(request.args.get('window', 20))
    conn     = get_db()
    catalog  = conn.execute(
        'SELECT id FROM ohlcv_catalog WHERE ticker = ? AND interval = ?',
        (ticker.upper(), interval)
    ).fetchone()
    if not catalog:
        conn.close()
        return jsonify({'error': 'no_data', 'ticker': ticker.upper(), 'interval': interval}), 404
    rows = conn.execute(
        'SELECT time, close FROM ohlcv_data WHERE catalog_id = ? ORDER BY time',
        (catalog['id'],)
    ).fetchall()
    conn.close()

    if len(rows) < window + 1:
        return jsonify({'error': 'insufficient_data'}), 422

    import numpy as np
    times  = [r['time'] for r in rows]
    closes = np.array([r['close'] for r in rows], dtype=float)

    # Rolling stats for price Z-score
    ma  = np.full(len(closes), np.nan)
    std = np.full(len(closes), np.nan)
    for i in range(window - 1, len(closes)):
        sl       = closes[i - window + 1: i + 1]
        ma[i]    = sl.mean()
        std[i]   = sl.std(ddof=1)

    zscore      = (closes - ma) / np.where(std > 0, std, np.nan)
    upper_band  = ma + 2 * std
    lower_band  = ma - 2 * std

    # Return Z-score (% change Z-score)
    rets     = np.concatenate([[np.nan], np.diff(closes) / closes[:-1] * 100])
    ret_ma   = np.full(len(rets), np.nan)
    ret_std  = np.full(len(rets), np.nan)
    for i in range(window - 1, len(rets)):
        sl          = rets[i - window + 1: i + 1]
        valid       = sl[~np.isnan(sl)]
        if len(valid) >= 2:
            ret_ma[i]  = valid.mean()
            ret_std[i] = valid.std(ddof=1)
    ret_zscore = (rets - ret_ma) / np.where(ret_std > 0, ret_std, np.nan)

    # Signal: 1=long, -1=short, 0=neutral
    def signal(z):
        if np.isnan(z): return 0
        if z <= -2:     return 1
        if z >= 2:      return -1
        return 0

    result = []
    for i in range(len(times)):
        z  = float(zscore[i])  if not np.isnan(zscore[i])      else None
        rz = float(ret_zscore[i]) if not np.isnan(ret_zscore[i]) else None
        result.append({
            'time':        times[i],
            'close':       round(float(closes[i]), 4),
            'ma':          round(float(ma[i]),  4) if not np.isnan(ma[i])  else None,
            'upper_band':  round(float(upper_band[i]), 4) if not np.isnan(upper_band[i]) else None,
            'lower_band':  round(float(lower_band[i]), 4) if not np.isnan(lower_band[i]) else None,
            'zscore':      round(z,  4) if z  is not None else None,
            'ret_zscore':  round(rz, 4) if rz is not None else None,
            'signal':      signal(z if z is not None else float('nan')),
        })

    return jsonify(result)


# ─── Hidden Markov Model (notebook: Quant Guild Library #51) ──────────────────
@app.get('/api/quant/hmm/<ticker>')
def get_hmm_analysis(ticker):
    import numpy as np
    import re
    from scipy.stats import norm
    from datetime import datetime, timedelta, timezone

    interval = request.args.get('interval', '1d')
    n_states = min(int(request.args.get('states', 3)), 4)
    periods  = min(int(request.args.get('periods', 30)), 180)
    seed     = int(request.args.get('seed', 0))

    conn = get_db()
    catalog = conn.execute(
        'SELECT id FROM ohlcv_catalog WHERE ticker = ? AND interval = ?',
        (ticker.upper(), interval)
    ).fetchone()
    if not catalog:
        conn.close()
        return jsonify({'error': 'no_data'}), 404

    rows = conn.execute(
        'SELECT time, close FROM ohlcv_data WHERE catalog_id = ? ORDER BY time',
        (catalog['id'],)
    ).fetchall()
    conn.close()

    if len(rows) < max(60, n_states * 20):
        return jsonify({'error': 'insufficient_data'}), 422

    times  = [r['time'] for r in rows]
    closes = np.array([r['close'] for r in rows], dtype=float)

    # Simple returns (following the notebook)
    X = np.diff(closes) / closes[:-1]
    T = len(X)
    N = n_states

    np.random.seed(42 + seed)

    # ── Initialize parameters ────────────────────────────────────────────────
    pi = np.ones(N) / N
    A  = np.random.rand(N, N)
    A  = A / A.sum(axis=1, keepdims=True)

    # Smart init: spread means across return range, sigma uniform at X.std()
    mu    = np.linspace(X.mean() - X.std(), X.mean() + X.std(), N)
    sigma = np.full(N, X.std())

    # ── Baum-Welch EM (scaled forward-backward, notebook Cell 11) ────────────
    def emission_matrix(X, mu, sigma):
        return np.column_stack([norm.pdf(X, mu[j], max(sigma[j], 1e-8)) for j in range(N)])

    prev_ll = -np.inf
    gamma   = None

    for _ in range(200):
        B = emission_matrix(X, mu, sigma)

        # Scaled forward pass
        alpha = np.zeros((T, N))
        c     = np.zeros(T)
        alpha[0] = pi * B[0]
        c[0]     = alpha[0].sum() or 1e-300
        alpha[0] /= c[0]
        for t in range(1, T):
            alpha[t] = B[t] * (alpha[t-1] @ A)
            c[t]     = alpha[t].sum() or 1e-300
            alpha[t] /= c[t]

        # Scaled backward pass
        beta       = np.zeros((T, N))
        beta[T-1]  = 1.0
        for t in range(T - 2, -1, -1):
            beta[t] = A @ (B[t + 1] * beta[t + 1])
            beta[t] /= c[t + 1]

        # Gamma (state posteriors)
        gamma     = alpha * beta
        gamma_sum = gamma.sum(axis=1, keepdims=True).clip(1e-300)
        gamma    /= gamma_sum

        # Xi (transition posteriors) — vectorized
        xi_num = (alpha[:-1, :, None]
                  * A[None, :, :]
                  * (B[1:, None, :] * beta[1:, None, :]))
        xi_sum = xi_num.sum(axis=(1, 2), keepdims=True).clip(1e-300)
        xi     = xi_num / xi_sum

        # M-step
        pi = gamma[0]
        A  = xi.sum(axis=0) / gamma[:-1].sum(axis=0, keepdims=True).T.clip(1e-300)
        A /= A.sum(axis=1, keepdims=True).clip(1e-300)

        for j in range(N):
            gj  = gamma[:, j]
            gs  = gj.sum()
            if gs > 0:
                mu[j]    = (gj * X).sum() / gs
                sigma[j] = max(np.sqrt((gj * (X - mu[j]) ** 2).sum() / gs), 1e-6)

        ll = np.log(c).sum()
        if abs(ll - prev_ll) < 1e-6:
            break
        prev_ll = ll

    # Hidden states from gamma
    hidden_states = np.argmax(gamma, axis=1)

    # ── Order states by VOLATILITY (notebook approach) ───────────────────────
    state_vols = np.array([
        X[hidden_states == i].std() if (hidden_states == i).sum() > 1 else 0.0
        for i in range(N)
    ])
    order  = np.argsort(state_vols)          # low-vol first
    remap  = {int(old): int(new) for new, old in enumerate(order)}
    hidden_states = np.array([remap[int(s)] for s in hidden_states])
    gamma  = gamma[:, order]
    A      = A[np.ix_(order, order)]
    mu     = mu[order]
    sigma  = sigma[order]

    current_state = int(hidden_states[-1])

    # State labels: Low / Medium / High volatility
    _label_map = {2: ['Vol. Baja', 'Vol. Alta'],
                  3: ['Vol. Baja', 'Vol. Media', 'Vol. Alta'],
                  4: ['Vol. Baja', 'Vol. Media', 'Vol. Alta', 'Muy Alta']}
    state_labels = _label_map.get(N, [f'Estado {i}' for i in range(N)])

    # ── Markov-chain simulation for projections (notebook Cell 10) ────────────
    N_SIM = 800
    S0    = float(closes[-1])
    paths = np.zeros((N_SIM, periods))

    for sim in range(N_SIM):
        curr = current_state
        price = S0
        for t in range(periods):
            ret      = np.random.normal(mu[curr], sigma[curr])
            price   *= (1 + ret)
            paths[sim, t] = price
            curr = int(np.random.choice(N, p=A[curr]))

    pcts = np.percentile(paths, [10, 25, 50, 75, 90], axis=0)

    # ── Generate future chart-compatible times ────────────────────────────────
    last_time_str = str(times[-1])
    future_times  = []
    if interval in ('1d', '1wk'):
        last_date = datetime.strptime(last_time_str[:10], '%Y-%m-%d').date()
        step_days = 7 if interval == '1wk' else 1
        d = last_date
        count = 0
        while count < periods:
            d = d + timedelta(days=step_days)
            if interval == '1d' and d.weekday() >= 5:
                continue
            future_times.append(d.strftime('%Y-%m-%d'))
            count += 1
    else:
        # Parse the last bar's timezone offset from the timestamp string
        tz_match = re.search(r'([+-])(\d{2}):(\d{2})$', last_time_str)
        if tz_match:
            sign   = 1 if tz_match.group(1) == '+' else -1
            offset = timezone(timedelta(hours=sign * int(tz_match.group(2)),
                                        minutes=sign * int(tz_match.group(3))))
            clean  = re.sub(r'[+-]\d{2}:\d{2}$', '', last_time_str.strip()).replace(' ', 'T')
            last_dt = datetime.fromisoformat(clean).replace(tzinfo=offset)
        else:
            clean = last_time_str.strip().replace(' ', 'T')
            try:
                last_dt = datetime.fromisoformat(clean).replace(tzinfo=timezone.utc)
            except ValueError:
                last_dt = datetime.strptime(clean[:19], '%Y-%m-%d %H:%M:%S')\
                                  .replace(tzinfo=timezone.utc)

        # Projection starts at 9:30 AM UTC-3 of the next trading day
        TZ_UTC_M3  = timezone(timedelta(hours=-3))
        step_sec   = {'15m': 900, '30m': 1800, '1h': 3600}.get(interval, 900)
        local_date = last_dt.astimezone(TZ_UTC_M3).date() + timedelta(days=1)
        while local_date.weekday() >= 5:          # skip Saturday (5) and Sunday (6)
            local_date += timedelta(days=1)
        open_dt    = datetime(local_date.year, local_date.month, local_date.day,
                              9, 30, 0, tzinfo=TZ_UTC_M3)
        start_epoch = int(open_dt.timestamp())
        future_times = [start_epoch + i * step_sec for i in range(periods)]

    projections = [
        {
            'time': future_times[i],
            'p10':  round(float(pcts[0, i]), 4),
            'p25':  round(float(pcts[1, i]), 4),
            'mean': round(float(pcts[2, i]), 4),   # median as "expected"
            'p75':  round(float(pcts[3, i]), 4),
            'p90':  round(float(pcts[4, i]), 4),
        }
        for i in range(periods)
    ]

    # ── History ───────────────────────────────────────────────────────────────
    history = [
        {
            'time':  times[i + 1],
            'close': round(float(closes[i + 1]), 4),
            'state': int(hidden_states[i]),
            'probs': [round(float(gamma[i, s]), 4) for s in range(N)],
        }
        for i in range(T)
    ]

    # Regime statistics
    states_params = []
    for s in range(N):
        mask    = hidden_states == s
        s_rets  = X[mask]
        # Max consecutive candles in this state
        max_streak, cur_streak = 0, 0
        for st in hidden_states:
            if st == s:
                cur_streak += 1
                max_streak = max(max_streak, cur_streak)
            else:
                cur_streak = 0
        states_params.append({
            'label':      state_labels[s],
            'mean':       round(float(s_rets.mean() * 100) if len(s_rets) else 0, 4),
            'std':        round(float(s_rets.std()  * 100) if len(s_rets) else 0, 4),
            'freq':       round(float(mask.mean() * 100), 1),
            'count':      int(mask.sum()),
            'max_streak': max_streak,
        })

    return jsonify({
        'ticker':        ticker.upper(),
        'interval':      interval,
        'n_states':      N,
        'current_state': current_state,
        'state_labels':  state_labels,
        'states_params': states_params,
        'transmat':      [[round(float(A[i, j]), 4) for j in range(N)] for i in range(N)],
        'last_price':    round(S0, 4),
        'history':       history,
        'projections':   projections,
    })


# ─── Run ──────────────────────────────────────────────────────────────────────
if __name__ == '__main__':
    app.run(debug=True, port=5000)
