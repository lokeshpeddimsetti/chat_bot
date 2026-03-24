"""
compute_crosssell.py  (MySQL version)
──────────────────────────────────────
Reads transaction_items from MySQL, runs basket analysis,
computes lift scores, and writes:

    product_associations  – cross-sell: top 5 per product by lift score
    upsell_pairs          – up-sell:    same category, 5–45% price gap

Run:      python compute_crosssell.py
Requires: pet_store database populated by loader.py
Schedule: nightly, after compute_customers.py
"""

import json
import pandas as pd
import mysql.connector
from sqlalchemy import create_engine
from itertools import combinations
from collections import Counter

from db_config import DB_CONFIG


# ── thresholds ────────────────────────────────────────────────────────────────
MIN_PAIR_COUNT  = 3      # ignore pairs seen fewer than 3 times across all baskets
MIN_LIFT        = 1.5    # only genuine associations (>1 = better than chance)
TOP_N_CROSSSELL = 5      # max suggestions returned per product
UPSELL_GAP_MIN  = 0.05   # upgrade must cost at least 5% more
UPSELL_GAP_MAX  = 0.45   # but no more than 45% more (beyond this = hard sell)
TOP_N_UPSELL    = 1      # one upgrade suggestion per product


# ── helpers ───────────────────────────────────────────────────────────────────

def get_engine():
    c = DB_CONFIG
    url = f"mysql+pymysql://{c['user']}:{c['password']}@{c['host']}:{c['port']}/{c['database']}?charset=utf8mb4"
    return create_engine(url)


def get_conn():
    return mysql.connector.connect(**DB_CONFIG)


# ── create tables ─────────────────────────────────────────────────────────────

CREATE_SQL = """
DROP TABLE IF EXISTS product_associations;
DROP TABLE IF EXISTS upsell_pairs;

CREATE TABLE product_associations (
    id          INT           NOT NULL AUTO_INCREMENT,
    product_a   VARCHAR(500)  NOT NULL,
    product_b   VARCHAR(500)  NOT NULL,
    co_count    INT           DEFAULT 0,
    lift        DECIMAL(10,3) DEFAULT 0,
    confidence  DECIMAL(6,4)  DEFAULT 0,
    support     DECIMAL(8,5)  DEFAULT 0,
    PRIMARY KEY (id),
    INDEX idx_pa_product_a (product_a(250)),
    INDEX idx_pa_lift      (lift)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE upsell_pairs (
    id              INT           NOT NULL AUTO_INCREMENT,
    base_product    VARCHAR(500)  NOT NULL,
    premium_product VARCHAR(500)  NOT NULL,
    base_price      DECIMAL(10,2) DEFAULT 0,
    premium_price   DECIMAL(10,2) DEFAULT 0,
    price_gap_pct   DECIMAL(6,1)  DEFAULT 0,
    category        VARCHAR(200),
    PRIMARY KEY (id),
    INDEX idx_up_base (base_product(250))
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
"""


def create_tables():
    conn = get_conn()
    cur  = conn.cursor()
    for stmt in CREATE_SQL.strip().split(";"):
        stmt = stmt.strip()
        if stmt:
            cur.execute(stmt)
    conn.commit()
    cur.close()
    conn.close()
    print("  Tables created: product_associations, upsell_pairs")


# ── cross-sell: basket co-occurrence + lift ───────────────────────────────────

def compute_crosssell() -> pd.DataFrame:
    engine = get_engine()
    print("  Loading baskets from MySQL ...")
    items = pd.read_sql(
        """
        SELECT ti.order_ref, ti.product
        FROM   transaction_items ti
        JOIN   transactions t ON ti.order_ref = t.order_ref
        WHERE  ti.product  IS NOT NULL
          AND  ti.quantity > 0
        """,
        engine
    )

    baskets = (
        items.groupby("order_ref")["product"]
        .apply(lambda x: list(set(x)))
        .tolist()
    )
    total_orders = len(baskets)
    print(f"  Baskets        : {total_orders:,}")

    product_counts = Counter()
    pair_counts    = Counter()

    for basket in baskets:
        for p in basket:
            product_counts[p] += 1
        for a, b in combinations(sorted(basket), 2):
            pair_counts[(a, b)] += 1

    print(f"  Unique products: {len(product_counts):,}")
    print(f"  Unique pairs   : {len(pair_counts):,}")

    records = []
    for (a, b), count in pair_counts.items():
        if count < MIN_PAIR_COUNT:
            continue
        sup_a  = product_counts[a] / total_orders
        sup_b  = product_counts[b] / total_orders
        sup_ab = count / total_orders
        lift   = sup_ab / (sup_a * sup_b)
        if lift < MIN_LIFT:
            continue

        conf_ab = sup_ab / sup_a   # P(B|A)
        conf_ba = sup_ab / sup_b   # P(A|B)

        records += [
            dict(product_a=a, product_b=b,
                 co_count=count,
                 lift=round(lift, 3), confidence=round(conf_ab, 4),
                 support=round(sup_ab, 5)),
            dict(product_a=b, product_b=a,
                 co_count=count,
                 lift=round(lift, 3), confidence=round(conf_ba, 4),
                 support=round(sup_ab, 5)),
        ]

    df = pd.DataFrame(records)
    print(f"  Rules total    : {len(df):,}")

    # keep top N per product_a by lift
    df = (
        df.sort_values(["product_a", "lift"], ascending=[True, False])
        .groupby("product_a")
        .head(TOP_N_CROSSSELL)
        .reset_index(drop=True)
    )
    print(f"  After top-{TOP_N_CROSSSELL} filter : {len(df):,} rows")
    return df


# ── up-sell: price-gap rule within category ───────────────────────────────────

def compute_upsell() -> pd.DataFrame:
    engine = get_engine()
    products = pd.read_sql(
        "SELECT product_name, category, avg_price FROM products WHERE avg_price > 0",
        engine
    )

    records = []
    for cat, grp in products.groupby("category"):
        grp = grp.sort_values("avg_price").reset_index(drop=True)
        for _, base in grp.iterrows():
            candidates = grp[
                (grp["avg_price"] > base["avg_price"] * (1 + UPSELL_GAP_MIN)) &
                (grp["avg_price"] <= base["avg_price"] * (1 + UPSELL_GAP_MAX)) &
                (grp["product_name"] != base["product_name"])
            ].sort_values("avg_price")

            for _, premium in candidates.head(TOP_N_UPSELL).iterrows():
                gap = round(
                    (premium["avg_price"] - base["avg_price"])
                    / base["avg_price"] * 100, 1
                )
                records.append({
                    "base_product":    base["product_name"],
                    "premium_product": premium["product_name"],
                    "base_price":      round(float(base["avg_price"]), 2),
                    "premium_price":   round(float(premium["avg_price"]), 2),
                    "price_gap_pct":   gap,
                    "category":        cat,
                })

    df = pd.DataFrame(records)
    print(f"  Up-sell pairs  : {len(df):,}")
    return df


# ── write both tables ─────────────────────────────────────────────────────────

def write(crosssell: pd.DataFrame, upsell: pd.DataFrame):
    engine = get_engine()
    crosssell.to_sql("product_associations", engine,
                     if_exists="append", index=False, chunksize=500)
    upsell.to_sql("upsell_pairs", engine,
                  if_exists="append", index=False, chunksize=500)

    conn = get_conn()
    cur  = conn.cursor()
    for tbl in ["product_associations", "upsell_pairs"]:
        cur.execute(f"SELECT COUNT(*) FROM {tbl}")
        print(f"  {tbl:<25} {cur.fetchone()[0]:>6,} rows")
    cur.close()
    conn.close()


# ── top pairs report ──────────────────────────────────────────────────────────

def print_report():
    conn = get_conn()
    cur  = conn.cursor()

    print("\n  Top 10 cross-sell pairs by lift:")
    cur.execute("""
        SELECT product_a, product_b, lift, confidence, co_count
        FROM   product_associations
        ORDER  BY lift DESC
        LIMIT  10
    """)
    for a, b, lift, conf, cnt in cur.fetchall():
        print(f"    lift={float(lift):>7.1f}x  {str(a)[:50]}")
        print(f"                   → {str(b)[:50]}  (seen {cnt}x)")

    print("\n  Top 10 up-sell pairs (smallest gap — easiest conversion):")
    cur.execute("""
        SELECT base_product, premium_product, base_price, premium_price, price_gap_pct
        FROM   upsell_pairs
        ORDER  BY price_gap_pct ASC
        LIMIT  10
    """)
    for base, prem, bp, pp, gap in cur.fetchall():
        print(f"    +{float(gap):>5.1f}%  ₹{float(bp):>7,.0f} → ₹{float(pp):>7,.0f}  {str(base)[:45]}")

    cur.close()
    conn.close()


# ── public recommend function (used by FastAPI) ───────────────────────────────

def get_recommendations(cart_products: list) -> dict:
    """
    Called by the POST /recommend API endpoint at runtime.
    Input : list of product names currently in the cart
    Output: {"cross_sell": [...], "up_sell": [...]}
    """
    conn = get_conn()
    cur  = conn.cursor(dictionary=True)

    cross_sell = []
    seen       = set(cart_products)

    for product in cart_products:
        cur.execute(
            """
            SELECT product_b, lift, confidence, co_count
            FROM   product_associations
            WHERE  product_a = %s
            ORDER  BY lift DESC
            LIMIT  %s
            """,
            (product, TOP_N_CROSSSELL)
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
    for product in cart_products:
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
                "base_price":    f"₹{float(row['base_price']):,.0f}",
                "upgrade_price": f"₹{float(row['premium_price']):,.0f}",
                "extra":         f"₹{float(row['premium_price'])-float(row['base_price']):,.0f} more",
                "gap_pct":       f"+{float(row['price_gap_pct']):.1f}%",
            })

    cur.close()
    conn.close()
    return {
        "cross_sell": cross_sell[:TOP_N_CROSSSELL],
        "up_sell":    up_sell,
    }


# ── main ──────────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    print("\n[1/4] Creating tables ...")
    create_tables()

    print("\n[2/4] Computing cross-sell associations ...")
    crosssell = compute_crosssell()

    print("\n[3/4] Computing up-sell pairs ...")
    upsell = compute_upsell()

    print("\n[4/4] Writing to MySQL ...")
    write(crosssell, upsell)

    print_report()

    print("\nAll tables ready in MySQL:")
    print("  customers             POS lookup")
    print("  transactions          order history")
    print("  transaction_items     line items")
    print("  products              catalogue + pricing")
    print("  customer_summary      pre-computed profiles")
    print("  product_associations  cross-sell engine")
    print("  upsell_pairs          up-sell engine")
    print("\nNext step:  python main.py  (FastAPI server)")