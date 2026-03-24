"""
compute_customers.py  (MySQL version)
──────────────────────────────────────
Reads transactions + transaction_items from MySQL,
computes customer intelligence, writes customer_summary table.

Run:      python compute_customers.py
Requires: pet_store database populated by loader.py
Schedule: nightly, after loader.py
"""

import json
import pandas as pd
import mysql.connector
from sqlalchemy import create_engine, text
from datetime import datetime

from db_config import DB_CONFIG


SNAPSHOT_DATE = datetime.now()


# ── helpers ───────────────────────────────────────────────────────────────────

def get_engine():
    c = DB_CONFIG
    url = f"mysql+pymysql://{c['user']}:{c['password']}@{c['host']}:{c['port']}/{c['database']}?charset=utf8mb4"
    return create_engine(url)


def get_conn():
    return mysql.connector.connect(**DB_CONFIG)


# ── create customer_summary table ─────────────────────────────────────────────

CREATE_SUMMARY_SQL = """
DROP TABLE IF EXISTS customer_summary;

CREATE TABLE customer_summary (
    mobile            VARCHAR(15)    NOT NULL,
    customer_name     VARCHAR(255),
    last_visit        DATETIME,
    first_visit       DATETIME,
    total_visits      INT            DEFAULT 0,
    total_spent       DECIMAL(12,2)  DEFAULT 0,
    avg_order_value   DECIMAL(10,2)  DEFAULT 0,
    recency_days      INT            DEFAULT 0,
    tenure_days       INT            DEFAULT 0,
    favourite_store   VARCHAR(100),
    favourite_pay     VARCHAR(50),
    favourite_brand   VARCHAR(100),
    top_products      TEXT,
    top_categories    TEXT,
    R                 TINYINT,
    F                 TINYINT,
    M                 TINYINT,
    rfm_score         TINYINT,
    segment           VARCHAR(50),
    value_tier        VARCHAR(20),
    is_regular        TINYINT(1)     DEFAULT 0,
    PRIMARY KEY (mobile),
    INDEX idx_cs_segment   (segment),
    INDEX idx_cs_value     (value_tier),
    INDEX idx_cs_recency   (recency_days),
    INDEX idx_cs_visits    (total_visits)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
"""


def create_summary_table():
    conn = get_conn()
    cur  = conn.cursor()
    for stmt in CREATE_SUMMARY_SQL.strip().split(";"):
        stmt = stmt.strip()
        if stmt:
            cur.execute(stmt)
    conn.commit()
    cur.close()
    conn.close()


# ── compute ───────────────────────────────────────────────────────────────────

def compute():
    engine = get_engine()

    print("  Loading transactions ...")
    txn = pd.read_sql(
        "SELECT order_ref, date, store, customer_name, mobile, total_amount, payment_method FROM transactions",
        engine,
        parse_dates=["date"]
    )

    print("  Loading transaction_items ...")
    items = pd.read_sql(
        "SELECT order_ref, product, category, quantity FROM transaction_items",
        engine
    )

    # ── base aggregation ──────────────────────────────────────────────────────
    print("  Computing base aggregations ...")
    summary = (
        txn[txn["mobile"].notna()]
        .groupby("mobile")
        .agg(
            customer_name   = ("customer_name",  "first"),
            last_visit      = ("date",           "max"),
            first_visit     = ("date",           "min"),
            total_visits    = ("order_ref",      "nunique"),
            total_spent     = ("total_amount",   "sum"),
            favourite_store = ("store",          lambda x: x.value_counts().index[0]),
            favourite_pay   = ("payment_method", lambda x: x.value_counts().index[0]),
        )
        .reset_index()
    )

    summary["recency_days"]    = (SNAPSHOT_DATE - summary["last_visit"]).dt.days
    summary["tenure_days"]     = (summary["last_visit"] - summary["first_visit"]).dt.days
    summary["avg_order_value"] = (summary["total_spent"] / summary["total_visits"]).round(2)

    # ── top 5 products per customer ───────────────────────────────────────────
    print("  Computing top products ...")
    items_mob = items.merge(txn[["order_ref", "mobile"]], on="order_ref", how="left")

    # ── top 10 products per customer (with times_bought count) ───────────────
    prod_counts = (
        items_mob[items_mob["mobile"].notna()]
        .groupby(["mobile", "product"])["quantity"].sum()
        .reset_index()
        .rename(columns={"quantity": "times_bought"})
        .sort_values(["mobile", "times_bought"], ascending=[True, False])
    )
    top_prods = (
        prod_counts
        .groupby("mobile")
        .head(10)
        .groupby("mobile")
        .apply(lambda g: [
            {"product": r["product"], "times_bought": int(r["times_bought"])}
            for _, r in g.iterrows()
        ])
        .reset_index()
        .rename(columns={0: "top_products"})
    )
    summary = summary.merge(top_prods, on="mobile", how="left")
    summary["top_products"] = summary["top_products"].apply(
        lambda x: json.dumps(x) if isinstance(x, list) else "[]"
    )

    # ── favourite brand per customer ──────────────────────────────────────────
    items_mob_brand = items.merge(
        txn[["order_ref", "mobile"]], on="order_ref", how="left"
    )
    # load brand from transaction_items — need to re-read with brand column
    items_brand = pd.read_sql(
        "SELECT order_ref, brand FROM transaction_items", engine
    )
    items_mob_brand2 = items_brand.merge(
        txn[["order_ref", "mobile"]], on="order_ref", how="left"
    )
    fav_brand = (
        items_mob_brand2[items_mob_brand2["mobile"].notna() & items_mob_brand2["brand"].notna()]
        .groupby(["mobile", "brand"])
        .size()
        .reset_index(name="count")
        .sort_values(["mobile", "count"], ascending=[True, False])
        .groupby("mobile")
        .first()
        .reset_index()[["mobile", "brand"]]
        .rename(columns={"brand": "favourite_brand"})
    )
    summary = summary.merge(fav_brand, on="mobile", how="left")

    # ── top 3 categories per customer ─────────────────────────────────────────
    top_cats = (
        items_mob[items_mob["mobile"].notna()]
        .groupby(["mobile", "category"])["quantity"].sum()
        .reset_index()
        .sort_values(["mobile", "quantity"], ascending=[True, False])
        .groupby("mobile").head(3)
        .groupby("mobile")["category"].apply(list)
        .reset_index()
        .rename(columns={"category": "top_categories"})
    )
    summary = summary.merge(top_cats, on="mobile", how="left")
    summary["top_categories"] = summary["top_categories"].apply(
        lambda x: json.dumps(x) if isinstance(x, list) else "[]"
    )

    # ── RFM scoring 1-5 ───────────────────────────────────────────────────────
    print("  Scoring RFM ...")
    summary["R"] = pd.qcut(
        summary["recency_days"], 5, labels=[5, 4, 3, 2, 1], duplicates="drop"
    ).astype(int)
    summary["F"] = pd.qcut(
        summary["total_visits"].rank(method="first"), 5, labels=[1, 2, 3, 4, 5]
    ).astype(int)
    summary["M"] = pd.qcut(
        summary["total_spent"].rank(method="first"), 5, labels=[1, 2, 3, 4, 5]
    ).astype(int)
    summary["rfm_score"] = summary["R"] + summary["F"] + summary["M"]

    # ── segment classification ────────────────────────────────────────────────
    def segment(row):
        r, f, m = row["R"], row["F"], row["M"]
        if r >= 4 and f >= 4 and m >= 4: return "Champion"
        elif r >= 3 and f >= 3:          return "Regular"
        elif m >= 4 and f <= 2:          return "High-value occasional"
        elif r <= 2 and f >= 2:          return "At-risk"
        elif r >= 4 and f == 1:          return "New customer"
        else:                            return "Low engagement"

    summary["segment"]    = summary.apply(segment, axis=1)
    summary["value_tier"] = summary["M"].map({
        5: "High-value", 4: "High-value",
        3: "Mid-value",  2: "Mid-value",
        1: "Low-value"
    })
    summary["is_regular"] = (summary["total_visits"] >= 3).astype(int)

    # ── format dates for MySQL ────────────────────────────────────────────────
    summary["last_visit"]  = summary["last_visit"].dt.strftime("%Y-%m-%d %H:%M:%S")
    summary["first_visit"] = summary["first_visit"].dt.strftime("%Y-%m-%d %H:%M:%S")
    summary["total_spent"] = summary["total_spent"].round(2)

    return summary


# ── write ─────────────────────────────────────────────────────────────────────

def write(summary: pd.DataFrame):
    COLS = [
        "mobile", "customer_name", "last_visit", "first_visit",
        "total_visits", "total_spent", "avg_order_value",
        "recency_days", "tenure_days",
        "favourite_store", "favourite_pay", "favourite_brand",
        "top_products", "top_categories",
        "R", "F", "M", "rfm_score",
        "segment", "value_tier", "is_regular",
    ]
    engine = get_engine()
    summary[COLS].to_sql(
        "customer_summary", engine,
        if_exists="append", index=False, chunksize=200
    )

    # print stats
    conn = get_conn()
    cur  = conn.cursor()
    cur.execute("SELECT COUNT(*) FROM customer_summary")
    print(f"  customer_summary: {cur.fetchone()[0]:,} rows written")

    print("\n  Segment breakdown:")
    cur.execute("""
        SELECT segment, COUNT(*) n
        FROM customer_summary
        GROUP BY segment
        ORDER BY n DESC
    """)
    for seg, n in cur.fetchall():
        print(f"    {seg:<25} {n:>4}")

    print("\n  Value tier breakdown:")
    cur.execute("""
        SELECT value_tier, COUNT(*) n
        FROM customer_summary
        GROUP BY value_tier
        ORDER BY n DESC
    """)
    for tier, n in cur.fetchall():
        print(f"    {tier:<15} {n:>4}")

    cur.close()
    conn.close()


# ── public lookup function (used by FastAPI) ──────────────────────────────────

def lookup_customer(mobile: str) -> dict:
    """
    Called by the /customer API endpoint at runtime.
    Returns full customer profile in under 5ms.
    """
    conn = get_conn()
    cur  = conn.cursor(dictionary=True)
    cur.execute(
        "SELECT * FROM customer_summary WHERE mobile = %s LIMIT 1",
        (mobile,)
    )
    row = cur.fetchone()
    cur.close()
    conn.close()

    if not row:
        return {"found": False}

    return {
        "found":            True,
        "mobile":           row["mobile"],
        "name":             row["customer_name"],
        "last_visit":       str(row["last_visit"]),
        "first_visit":      str(row["first_visit"]),
        "total_visits":     row["total_visits"],
        "total_spent":      float(row["total_spent"]),
        "avg_order_value":  float(row["avg_order_value"]),
        "segment":          row["segment"],
        "value_tier":       row["value_tier"],
        "is_regular":       bool(row["is_regular"]),
        "recency_days":     row["recency_days"],
        "favourite_store":  row["favourite_store"],
        "favourite_brand":  row["favourite_brand"],
        "top_products":     json.loads(row["top_products"] or "[]"),
        "top_categories":   json.loads(row["top_categories"] or "[]"),
    }


# ── main ──────────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    print("\n[1/3] Creating customer_summary table ...")
    create_summary_table()

    print("\n[2/3] Computing intelligence ...")
    summary = compute()

    print("\n[3/3] Writing to MySQL ...")
    write(summary)

    print("\nDone. Next step:  python compute_crosssell.py")