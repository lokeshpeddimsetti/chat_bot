"""
main.py
───────
FastAPI backend for the Pet Store Customer Intelligence App.

Endpoints:
    GET  /                          health check
    GET  /customer?mobile=xxxxxxxxxx  full customer profile
    POST /recommend                 cross-sell + up-sell for cart
    GET  /popular?store=xxx         top products fallback
    GET  /reload                    re-run compute scripts (nightly trigger)

Run:
    pip install fastapi uvicorn mysql-connector-python
    uvicorn main:app --reload --port 8000

Test:
    http://localhost:8000/docs          (Swagger UI — try all endpoints)
    http://localhost:8000/customer?mobile=919885567818
"""

import json
import subprocess
from pathlib import Path
from typing import List, Optional

import mysql.connector
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse
from pydantic import BaseModel

from db_config import DB_CONFIG


# ── app setup ─────────────────────────────────────────────────────────────────

app = FastAPI(
    title       = "Pet Store Customer Intelligence",
    description = "Customer lookup, recommendations, and analytics API",
    version     = "1.0.0",
)

# Allow the cashier UI (HTML page) to call this API
app.add_middleware(
    CORSMiddleware,
    allow_origins  = ["*"],
    allow_methods  = ["*"],
    allow_headers  = ["*"],
)


# ── db helper ─────────────────────────────────────────────────────────────────

def get_conn():
    return mysql.connector.connect(**DB_CONFIG)


# ── request / response models ─────────────────────────────────────────────────

class CartRequest(BaseModel):
    cart_products: List[str]   # list of product names currently in cart
    mobile: Optional[str] = None  # optional — for personalised ranking later


# ── 1. health check ───────────────────────────────────────────────────────────

@app.get("/", tags=["Health"])
def root():
    return {"status": "ok", "message": "Pet Store API is running"}


@app.get("/cashier", response_class=HTMLResponse, tags=["UI"])
def cashier_ui():
    """Serves the cashier chatbot UI."""
    html_path = Path(__file__).parent / "cashier.html"
    return HTMLResponse(content=html_path.read_text(encoding="utf-8"))


# ── 2. customer lookup ────────────────────────────────────────────────────────

@app.get("/customer", tags=["Customer"])
def get_customer(mobile: str = Query(..., description="10-digit mobile number")):
    """
    Enter a mobile number → get the full customer profile.

    Returns:
    - Name, segment, last visit, total spent
    - Top 10 most frequently purchased products (with count)
    - Full purchase history (last 10 orders, each with line items)
    """
    # clean input — strip spaces, +, and country code 91
    mobile = mobile.strip().replace(" ", "").replace("+", "")
    # strip leading 91 country code if present (DB stores 10-digit)
    if len(mobile) == 12 and mobile.startswith("91"):
        mobile = mobile[2:]
    if len(mobile) == 13 and mobile.startswith("091"):
        mobile = mobile[3:]

    conn = get_conn()
    cur  = conn.cursor(dictionary=True)

    # ── Query 1: pre-computed profile (instant) ────────────────────────────
    cur.execute(
        """
        SELECT
            mobile, customer_name, last_visit, first_visit,
            total_visits, total_spent, avg_order_value,
            recency_days, tenure_days,
            favourite_store, favourite_pay, favourite_brand,
            top_products, top_categories,
            segment, value_tier, is_regular, rfm_score
        FROM customer_summary
        WHERE mobile = %s
        LIMIT 1
        """,
        (mobile,)
    )
    profile = cur.fetchone()

    if not profile:
        cur.close()
        conn.close()
        raise HTTPException(
            status_code = 404,
            detail      = f"No customer found for mobile: {mobile}"
        )

    # ── Query 2: purchase history — last 10 orders with line items ─────────
    cur.execute(
        """
        SELECT
            t.order_ref,
            t.date              AS visit_date,
            t.store,
            t.payment_method,
            t.total_amount      AS order_total,
            ti.product,
            ti.brand,
            ti.category,
            ti.quantity,
            ti.unit_price,
            ti.line_total_incl  AS line_total
        FROM transactions t
        JOIN transaction_items ti ON t.order_ref = ti.order_ref
        WHERE t.mobile = %s
        ORDER BY t.date DESC
        LIMIT 100
        """,
        (mobile,)
    )
    raw_history = cur.fetchall()
    cur.close()
    conn.close()

    # Group line items by order
    orders = {}
    for row in raw_history:
        ref = row["order_ref"]
        if ref not in orders:
            orders[ref] = {
                "order_ref":      ref,
                "date":           str(row["visit_date"]),
                "store":          row["store"],
                "payment_method": row["payment_method"],
                "order_total":    float(row["order_total"] or 0),
                "items":          [],
            }
        orders[ref]["items"].append({
            "product":    row["product"],
            "brand":      row["brand"],
            "category":   row["category"],
            "quantity":   float(row["quantity"] or 0),
            "unit_price": float(row["unit_price"] or 0),
            "line_total": float(row["line_total"] or 0),
        })

    purchase_history = list(orders.values())[:10]   # last 10 orders

    # ── Build response ─────────────────────────────────────────────────────
    return {
        "found":           True,
        "mobile":          profile["mobile"],

        # ── Identity ──────────────────────────────────────────────────────
        "name":            profile["customer_name"],
        "segment":         profile["segment"],
        "value_tier":      profile["value_tier"],
        "is_regular":      bool(profile["is_regular"]),

        # ── Visit summary ─────────────────────────────────────────────────
        "last_visit":      str(profile["last_visit"]),
        "first_visit":     str(profile["first_visit"]),
        "total_visits":    profile["total_visits"],
        "recency_days":    profile["recency_days"],

        # ── Spend summary ─────────────────────────────────────────────────
        "total_spent":     float(profile["total_spent"]),
        "avg_order_value": float(profile["avg_order_value"]),

        # ── Preferences ───────────────────────────────────────────────────
        "favourite_store": profile["favourite_store"],
        "favourite_brand": profile["favourite_brand"],
        "top_categories":  json.loads(profile["top_categories"] or "[]"),

        # ── Top 10 most purchased products ────────────────────────────────
        "top_products":    json.loads(profile["top_products"] or "[]"),

        # ── Full purchase history (last 10 orders) ────────────────────────
        "purchase_history": purchase_history,
    }


# ── 3. recommendations ────────────────────────────────────────────────────────

@app.post("/recommend", tags=["Recommendations"])
def recommend(req: CartRequest):
    """
    Pass the current cart → get cross-sell and up-sell suggestions.

    Input:  { "cart_products": ["Product A", "Product B"] }
    Output: { "cross_sell": [...], "up_sell": [...] }
    """
    if not req.cart_products:
        raise HTTPException(status_code=400, detail="cart_products cannot be empty")

    conn = get_conn()
    cur  = conn.cursor(dictionary=True)

    cross_sell = []
    seen       = set(req.cart_products)

    for product in req.cart_products:
        cur.execute(
            """
            SELECT product_b, lift, confidence, co_count
            FROM   product_associations
            WHERE  product_a = %s
            ORDER  BY lift DESC
            LIMIT  5
            """,
            (product,)
        )
        for row in cur.fetchall():
            if row["product_b"] not in seen:
                cross_sell.append({
                    "product":    row["product_b"],
                    "lift":       float(row["lift"]),
                    "confidence": f"{float(row['confidence'])*100:.0f}%",
                    "reason":     f"Bought together {row['co_count']}×",
                })
                seen.add(row["product_b"])

    up_sell = []
    for product in req.cart_products:
        cur.execute(
            """
            SELECT premium_product, base_price, premium_price, price_gap_pct
            FROM   upsell_pairs
            WHERE  base_product = %s
            LIMIT  1
            """,
            (product,)
        )
        row = cur.fetchone()
        if row:
            up_sell.append({
                "base":          product,
                "upgrade":       row["premium_product"],
                "base_price":    float(row["base_price"]),
                "upgrade_price": float(row["premium_price"]),
                "price_gap_pct": float(row["price_gap_pct"]),
                "extra":         f"₹{float(row['premium_price'])-float(row['base_price']):,.0f} more",
            })

    cur.close()
    conn.close()

    return {
        "cross_sell": cross_sell[:5],
        "up_sell":    up_sell,
    }


# ── 4. popular products (fallback when cart is empty) ─────────────────────────

@app.get("/popular", tags=["Recommendations"])
def popular_products(
    store: Optional[str] = Query(None, description="Filter by store name"),
    limit: int           = Query(10,   description="Number of products to return"),
):
    """
    Returns top products by revenue — shown on POS before customer adds to cart.
    Optionally filter by store name.
    """
    conn = get_conn()
    cur  = conn.cursor(dictionary=True)

    if store:
        cur.execute(
            """
            SELECT
                ti.product,
                ti.category,
                ti.brand,
                SUM(ti.line_total_incl) AS total_revenue,
                SUM(ti.quantity)        AS total_qty,
                COUNT(DISTINCT t.order_ref) AS order_count
            FROM   transaction_items ti
            JOIN   transactions t ON ti.order_ref = t.order_ref
            WHERE  t.store = %s
            GROUP  BY ti.product, ti.category, ti.brand
            ORDER  BY total_revenue DESC
            LIMIT  %s
            """,
            (store, limit)
        )
    else:
        cur.execute(
            """
            SELECT
                ti.product,
                ti.category,
                ti.brand,
                SUM(ti.line_total_incl) AS total_revenue,
                SUM(ti.quantity)        AS total_qty,
                COUNT(DISTINCT t.order_ref) AS order_count
            FROM   transaction_items ti
            JOIN   transactions t ON ti.order_ref = t.order_ref
            GROUP  BY ti.product, ti.category, ti.brand
            ORDER  BY total_revenue DESC
            LIMIT  %s
            """,
            (limit,)
        )

    rows = cur.fetchall()
    cur.close()
    conn.close()

    return {
        "store":    store or "all",
        "products": [
            {
                "product":       r["product"],
                "category":      r["category"],
                "brand":         r["brand"],
                "total_revenue": float(r["total_revenue"] or 0),
                "total_qty":     float(r["total_qty"] or 0),
                "order_count":   r["order_count"],
            }
            for r in rows
        ],
    }


# ── 5. reload — re-run compute scripts ───────────────────────────────────────

@app.get("/reload", tags=["Admin"])
def reload_data():
    """
    Manually trigger the nightly compute scripts.
    Call this after dropping new Excel files into data/ folder.
    Also called by the Windows Task Scheduler at 2 AM.
    """
    results = {}
    for script in ["loader_mysql.py", "compute_customers_mysql.py", "compute_crosssell_mysql.py"]:
        try:
            result = subprocess.run(
                ["python", script],
                capture_output = True,
                text           = True,
                timeout        = 300,
            )
            results[script] = "ok" if result.returncode == 0 else result.stderr[-300:]
        except Exception as e:
            results[script] = str(e)

    all_ok = all(v == "ok" for v in results.values())
    return {
        "status":  "ok" if all_ok else "partial_failure",
        "scripts": results,
    }

# ── 6. benchmark endpoint ─────────────────────────────────────────────────────

@app.get("/benchmark-ui", response_class=HTMLResponse, tags=["Admin"])
def benchmark_ui():
    """Serves the benchmark test UI."""
    html_path = Path(__file__).parent / "benchmark.html"
    return HTMLResponse(content=html_path.read_text(encoding="utf-8"))


@app.get("/run-benchmark", tags=["Admin"])
def run_benchmark():
    """
    Runs the full performance benchmark — idle, 1, 2, 3 concurrent users.
    Takes approximately 30–45 seconds to complete.
    Call from the benchmark UI at /benchmark-ui
    """
    import threading
    import statistics
    import os
    import socket

    try:
        import psutil
    except ImportError:
        raise HTTPException(
            status_code=500,
            detail="psutil not installed. Run: pip install psutil"
        )

    SAMPLE_SECONDS   = 5
    REQUESTS_PER_USER = 5
    BASE_URL         = "http://127.0.0.1:8001"

    TEST_MOBILES = ["9885567818", "8008026892", "9845375142", "9347977777"]
    TEST_CART    = ["Sheba Fish With Sasami Adult Cat Wet Food - 35 gm"]

    import urllib.request
    import urllib.error
    import json as _json
    import time

    # ── resource helper ───────────────────────────────────────────────────────
    def get_app_pid():
        for proc in psutil.process_iter(['pid', 'cmdline']):
            try:
                cmd = ' '.join(proc.info['cmdline'] or [])
                if 'uvicorn' in cmd and 'main:app' in cmd:
                    return proc.info['pid']
            except Exception:
                pass
        return None

    def get_usage(pid):
        if pid:
            try:
                proc = psutil.Process(pid)
                children = proc.children(recursive=True)
                cpu = proc.cpu_percent(interval=0.5)
                ram = proc.memory_info().rss / 1024 / 1024
                for c in children:
                    try:
                        cpu += c.cpu_percent(interval=0)
                        ram += c.memory_info().rss / 1024 / 1024
                    except Exception:
                        pass
                return round(cpu, 1), round(ram, 1)
            except Exception:
                pass
        return round(psutil.cpu_percent(interval=0.5), 1), round(psutil.virtual_memory().used / 1024 / 1024, 1)

    # ── request helper ────────────────────────────────────────────────────────
    def timed_get(path):
        try:
            start = time.perf_counter()
            req = urllib.request.urlopen(f"{BASE_URL}{path}", timeout=10)
            req.read()
            return round((time.perf_counter() - start) * 1000, 1)
        except Exception:
            return None

    def timed_post(path, body):
        try:
            data = _json.dumps(body).encode()
            req  = urllib.request.Request(
                f"{BASE_URL}{path}", data=data,
                headers={"Content-Type": "application/json"}, method="POST"
            )
            start = time.perf_counter()
            urllib.request.urlopen(req, timeout=10).read()
            return round((time.perf_counter() - start) * 1000, 1)
        except Exception:
            return None

    # ── idle measurement ──────────────────────────────────────────────────────
    pid = get_app_pid()

    cpu_s, ram_s = [], []
    for _ in range(SAMPLE_SECONDS * 2):
        c, r = get_usage(pid)
        cpu_s.append(c); ram_s.append(r)
        time.sleep(0.5)

    idle = {
        "cpu_avg":    round(statistics.mean(cpu_s), 1),
        "cpu_peak":   round(max(cpu_s), 1),
        "ram_avg_mb": round(statistics.mean(ram_s), 1),
        "ram_peak_mb":round(max(ram_s), 1),
    }

    # ── scenario runner ───────────────────────────────────────────────────────
    def user_task(uid, results):
        mobile = TEST_MOBILES[uid % len(TEST_MOBILES)]
        for i in range(REQUESTS_PER_USER):
            if i % 2 == 0:
                ms = timed_get(f"/customer?mobile={mobile}")
                ep = "lookup"
            else:
                ms = timed_post("/recommend", {"cart_products": TEST_CART})
                ep = "recommend"
            if ms is not None:
                results.append({"ep": ep, "ms": ms})
            time.sleep(0.1)

    def run_scenario(num_users):
        results = []
        threads = [threading.Thread(target=user_task, args=(i, results)) for i in range(num_users)]
        cpu_s2, ram_s2 = [], []

        for t in threads:
            t.start()

        while any(t.is_alive() for t in threads):
            c, r = get_usage(pid)
            cpu_s2.append(c); ram_s2.append(r)
            time.sleep(0.4)

        for t in threads:
            t.join()

        lookup_ms  = [r["ms"] for r in results if r["ep"] == "lookup"]
        rec_ms     = [r["ms"] for r in results if r["ep"] == "recommend"]
        all_ms     = [r["ms"] for r in results]

        def safe_avg(lst): return round(statistics.mean(lst), 1) if lst else 0
        def safe_max(lst): return round(max(lst), 1) if lst else 0

        return {
            "num_users":        num_users,
            "total_requests":   len(results),
            "cpu_avg":          round(statistics.mean(cpu_s2), 1) if cpu_s2 else 0,
            "cpu_peak":         round(max(cpu_s2), 1) if cpu_s2 else 0,
            "ram_avg_mb":       round(statistics.mean(ram_s2), 1) if ram_s2 else 0,
            "ram_peak_mb":      round(max(ram_s2), 1) if ram_s2 else 0,
            "lookup_avg_ms":    safe_avg(lookup_ms),
            "lookup_max_ms":    safe_max(lookup_ms),
            "recommend_avg_ms": safe_avg(rec_ms),
            "recommend_max_ms": safe_max(rec_ms),
            "overall_avg_ms":   safe_avg(all_ms),
            "overall_max_ms":   safe_max(all_ms),
        }

    scenarios = [run_scenario(n) for n in [1, 2, 3]]

    # ── server info ───────────────────────────────────────────────────────────
    server_info = {
        "hostname":      socket.gethostname(),
        "cpu_cores":     psutil.cpu_count(logical=True),
        "total_ram_gb":  round(psutil.virtual_memory().total / 1024**3, 1),
        "os":            f"{os.uname().sysname} {os.uname().release}",
    }

    # ── rating ────────────────────────────────────────────────────────────────
    avg3 = scenarios[2]["overall_avg_ms"]
    if avg3 < 200:   rating = "Excellent"
    elif avg3 < 500: rating = "Good"
    elif avg3 < 1000:rating = "Fair"
    else:            rating = "Needs Attention"

    return {
        "generated_at": __import__("datetime").datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "server":       server_info,
        "idle":         idle,
        "scenarios":    scenarios,
        "rating":       rating,
    }

# ── 7. activity logging ───────────────────────────────────────────────────────

# ── create activity_log table (run once on startup) ───────────────────────────

def _create_activity_table():
    try:
        conn = get_conn()
        cur  = conn.cursor()
        cur.execute("""
            CREATE TABLE IF NOT EXISTS activity_log (
                id            INT           NOT NULL AUTO_INCREMENT,
                event_type    VARCHAR(50)   NOT NULL,
                mobile        VARCHAR(15),
                customer_name VARCHAR(255),
                segment       VARCHAR(50),
                product       VARCHAR(500),
                category      VARCHAR(200),
                source_ip     VARCHAR(45),
                session_id    VARCHAR(64),
                created_at    DATETIME      DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (id),
                INDEX idx_al_event   (event_type),
                INDEX idx_al_created (created_at),
                INDEX idx_al_session (session_id),
                INDEX idx_al_mobile  (mobile)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
        """)
        conn.commit()
        cur.close()
        conn.close()
    except Exception as e:
        print(f"  [activity_log] table init warning: {e}")

_create_activity_table()


# ── log event request model ───────────────────────────────────────────────────

class ActivityEvent(BaseModel):
    event_type    : str
    mobile        : Optional[str] = None
    customer_name : Optional[str] = None
    segment       : Optional[str] = None
    product       : Optional[str] = None
    category      : Optional[str] = None
    session_id    : Optional[str] = None


@app.post("/log-activity", tags=["Activity"])
def log_activity(event: ActivityEvent, request: Request):
    """
    Called silently by cashier.html on every meaningful action.
    Events: page_open | customer_lookup | cart_add | recommendation_used
    """
    try:
        source_ip = request.headers.get("X-Forwarded-For", request.client.host)
        source_ip = source_ip.split(",")[0].strip()
        conn = get_conn()
        cur  = conn.cursor()
        cur.execute(
            """
            INSERT INTO activity_log
                (event_type, mobile, customer_name, segment,
                 product, category, source_ip, session_id)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
            """,
            (
                event.event_type,
                event.mobile        or None,
                event.customer_name or None,
                event.segment       or None,
                event.product       or None,
                event.category      or None,
                source_ip,
                event.session_id    or None,
            )
        )
        conn.commit()
        cur.close()
        conn.close()
        return {"logged": True}
    except Exception as e:
        return {"logged": False, "error": str(e)}


# ── activity dashboard data ───────────────────────────────────────────────────

@app.get("/activity-data", tags=["Activity"])
def activity_data():
    """Returns aggregated activity stats for the manager dashboard."""
    conn = get_conn()
    cur  = conn.cursor(dictionary=True)

    cur.execute("""
        SELECT event_type, COUNT(*) AS cnt
        FROM   activity_log
        WHERE  DATE(created_at) = CURDATE()
        GROUP  BY event_type
    """)
    today_raw = {r["event_type"]: r["cnt"] for r in cur.fetchall()}

    cur.execute("""
        SELECT COUNT(DISTINCT session_id) AS cnt
        FROM   activity_log
        WHERE  DATE(created_at) = CURDATE()
          AND  session_id IS NOT NULL
    """)
    sessions_today = cur.fetchone()["cnt"]

    cur.execute("""
        SELECT HOUR(created_at) AS hr, event_type, COUNT(*) AS cnt
        FROM   activity_log
        WHERE  DATE(created_at) = CURDATE()
        GROUP  BY hr, event_type
        ORDER  BY hr
    """)
    hourly_raw = cur.fetchall()
    hourly = {h: {"customer_lookup":0,"cart_add":0,"recommendation_used":0,"page_open":0}
              for h in range(24)}
    for r in hourly_raw:
        if r["event_type"] in hourly[r["hr"]]:
            hourly[r["hr"]][r["event_type"]] = r["cnt"]

    cur.execute("""
        SELECT DATE(created_at) AS day, event_type, COUNT(*) AS cnt
        FROM   activity_log
        WHERE  created_at >= CURDATE() - INTERVAL 6 DAY
        GROUP  BY day, event_type
        ORDER  BY day
    """)
    weekly_raw = cur.fetchall()
    weekly = {}
    for r in weekly_raw:
        day = str(r["day"])
        if day not in weekly:
            weekly[day] = {"customer_lookup":0,"cart_add":0,
                           "recommendation_used":0,"page_open":0}
        if r["event_type"] in weekly[day]:
            weekly[day][r["event_type"]] = r["cnt"]

    cur.execute("""
        SELECT event_type, mobile, customer_name, segment,
               product, category, source_ip, session_id, created_at
        FROM   activity_log
        ORDER  BY created_at DESC
        LIMIT  40
    """)
    recent = []
    for r in cur.fetchall():
        recent.append({
            "event_type":    r["event_type"],
            "mobile":        r["mobile"],
            "customer_name": r["customer_name"],
            "segment":       r["segment"],
            "product":       r["product"],
            "category":      r["category"],
            "source_ip":     r["source_ip"],
            "session_id":    (r["session_id"] or "")[:8],
            "created_at":    str(r["created_at"]),
        })

    cur.execute("""
        SELECT customer_name, mobile, segment, COUNT(*) AS lookups
        FROM   activity_log
        WHERE  event_type = 'customer_lookup'
          AND  DATE(created_at) = CURDATE()
          AND  customer_name IS NOT NULL
        GROUP  BY customer_name, mobile, segment
        ORDER  BY lookups DESC
        LIMIT  8
    """)
    top_customers = [dict(r) for r in cur.fetchall()]

    cur.execute("""
        SELECT product, category, COUNT(*) AS adds
        FROM   activity_log
        WHERE  event_type IN ('cart_add','recommendation_used')
          AND  DATE(created_at) = CURDATE()
          AND  product IS NOT NULL
        GROUP  BY product, category
        ORDER  BY adds DESC
        LIMIT  8
    """)
    top_products = [dict(r) for r in cur.fetchall()]

    rec_used  = today_raw.get("recommendation_used", 0)
    cart_adds = today_raw.get("cart_add", 0)
    rec_rate  = round(rec_used / (cart_adds + rec_used) * 100, 1) if (cart_adds + rec_used) > 0 else 0

    cur.execute("SELECT event_type, COUNT(*) AS cnt FROM activity_log GROUP BY event_type")
    alltime = {r["event_type"]: r["cnt"] for r in cur.fetchall()}

    cur.close()
    conn.close()

    return {
        "today": {
            "page_opens":           today_raw.get("page_open", 0),
            "customer_lookups":     today_raw.get("customer_lookup", 0),
            "cart_adds":            today_raw.get("cart_add", 0),
            "recommendations_used": today_raw.get("recommendation_used", 0),
            "active_sessions":      sessions_today,
            "rec_acceptance_rate":  rec_rate,
        },
        "hourly":        [{"hour": h, **hourly[h]} for h in range(24)],
        "weekly":        [{"day": d, **weekly[d]} for d in sorted(weekly)],
        "recent":        recent,
        "top_customers": top_customers,
        "top_products":  top_products,
        "alltime": {
            "page_opens":           alltime.get("page_open", 0),
            "customer_lookups":     alltime.get("customer_lookup", 0),
            "cart_adds":            alltime.get("cart_add", 0),
            "recommendations_used": alltime.get("recommendation_used", 0),
        },
    }


@app.get("/activity-ui", response_class=HTMLResponse, tags=["Activity"])
def activity_ui():
    """Serves the manager activity dashboard."""
    html_path = Path(__file__).parent / "activity.html"
    return HTMLResponse(content=html_path.read_text(encoding="utf-8"))

# ── run directly ──────────────────────────────────────────────────────────────

if __name__ == "__main__":
    import uvicorn
    uvicorn.run("main:app", host="0.0.0.0", port=8000, reload=True)