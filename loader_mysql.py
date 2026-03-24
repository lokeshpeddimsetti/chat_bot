"""
loader.py  (MySQL version)
──────────────────────────
Reads all Excel / CSV sales files from data/ folder,
cleans and merges them, then loads into MySQL as 4 tables:

    customers           – one row per unique mobile number
    transactions        – one row per order
    transaction_items   – one row per product line in each order
    products            – one row per unique product with pricing

Run once:   python loader.py
Re-run:     safe to run again — drops and recreates all 4 tables
Requires:   pip install pandas openpyxl mysql-connector-python sqlalchemy pymysql
"""

import os
import pandas as pd
import mysql.connector
from sqlalchemy import create_engine, text

from db_config import DB_CONFIG, DATA_DIR


# ── helpers ───────────────────────────────────────────────────────────────────

def get_engine():
    c = DB_CONFIG
    url = f"mysql+pymysql://{c['user']}:{c['password']}@{c['host']}:{c['port']}/{c['database']}?charset=utf8mb4"
    return create_engine(url)


def get_conn():
    return mysql.connector.connect(**DB_CONFIG)


# ── step 1: load all files ────────────────────────────────────────────────────

SHARED_COLS = [
    "Date", "Point of Sale", "Order Ref", "Receipt Number",
    "Customer", "Order Lines/Order Ref/Mobile", "Status",
    "Order Lines/Full Product Name",
    "Order Lines/Product/Point of Sale Category",
    "Order Lines/Product/Brand",
    "Order Lines/Product/Product Type",
    "Order Lines/Quantity",
    "Order Lines/Product/Cost",
    "Order Lines/Unit Price",
    "Order Lines/Tax Excl.",
    "Order Lines/Tax Incl.",
    "Payments/Amount",
    "Payments/Payment Method",
]


def load_files() -> pd.DataFrame:
    dfs = []
    for fname in sorted(os.listdir(DATA_DIR)):
        if not fname.endswith((".xlsx", ".xls", ".csv")):
            continue
        fpath = os.path.join(DATA_DIR, fname)
        print(f"  Reading {fname} ...")
        df = pd.read_csv(fpath) if fname.endswith(".csv") else pd.read_excel(fpath)
        cols = [c for c in SHARED_COLS if c in df.columns]
        dfs.append(df[cols])

    if not dfs:
        raise FileNotFoundError(f"No Excel/CSV files found in '{DATA_DIR}/'")

    raw = pd.concat(dfs, ignore_index=True)
    print(f"  Total rows loaded: {len(raw):,}")
    return raw


# ── step 2: clean ─────────────────────────────────────────────────────────────

def clean(raw: pd.DataFrame) -> pd.DataFrame:
    ORDER_LEVEL = [
        "Date", "Point of Sale", "Order Ref", "Receipt Number",
        "Customer", "Order Lines/Order Ref/Mobile",
        "Status", "Payments/Amount", "Payments/Payment Method",
    ]
    for col in ORDER_LEVEL:
        if col in raw.columns:
            raw[col] = raw[col].ffill()

    # keep only Posted orders
    raw = raw[raw["Status"] == "Posted"].copy()
    # drop rows with no product
    raw = raw[raw["Order Lines/Full Product Name"].notna()].copy()

    # mobile: float → clean 10-digit string
    def fix_mobile(x):
        try:
            s = str(int(float(x)))
            return s[-10:] if len(s) >= 10 else None
        except Exception:
            return None

    raw["mobile"] = raw["Order Lines/Order Ref/Mobile"].apply(fix_mobile)
    raw["date"]   = pd.to_datetime(raw["Date"], errors="coerce")

    for col in [
        "Order Lines/Quantity", "Order Lines/Unit Price",
        "Order Lines/Tax Incl.", "Order Lines/Tax Excl.",
        "Order Lines/Product/Cost", "Payments/Amount",
    ]:
        if col in raw.columns:
            raw[col] = pd.to_numeric(raw[col], errors="coerce").fillna(0)

    print(f"  Rows after cleaning : {len(raw):,}")
    print(f"  Date range          : {raw['date'].min().date()} → {raw['date'].max().date()}")
    print(f"  Unique orders       : {raw['Order Ref'].nunique():,}")
    print(f"  Unique customers    : {raw['mobile'].nunique():,}")
    return raw


# ── step 3: build dataframes ──────────────────────────────────────────────────

def build_customers(df: pd.DataFrame) -> pd.DataFrame:
    return (
        df[df["mobile"].notna()]
        .groupby("mobile")
        .agg(customer_name=("Customer", "first"))
        .reset_index()
    )


def build_transactions(df: pd.DataFrame) -> pd.DataFrame:
    txn = (
        df.groupby("Order Ref")
        .agg(
            date           = ("date",                    "first"),
            store          = ("Point of Sale",           "first"),
            receipt_number = ("Receipt Number",          "first"),
            customer_name  = ("Customer",                "first"),
            mobile         = ("mobile",                  "first"),
            total_amount   = ("Payments/Amount",         "first"),
            payment_method = ("Payments/Payment Method", "first"),
        )
        .reset_index()
        .rename(columns={"Order Ref": "order_ref"})
    )
    txn["date"] = txn["date"].dt.strftime("%Y-%m-%d %H:%M:%S")
    return txn


def build_transaction_items(df: pd.DataFrame) -> pd.DataFrame:
    items = df[[
        "Order Ref",
        "Order Lines/Full Product Name",
        "Order Lines/Product/Point of Sale Category",
        "Order Lines/Product/Brand",
        "Order Lines/Product/Product Type",
        "Order Lines/Quantity",
        "Order Lines/Unit Price",
        "Order Lines/Tax Incl.",
        "Order Lines/Tax Excl.",
        "Order Lines/Product/Cost",
    ]].copy()
    items.columns = [
        "order_ref", "product", "category", "brand",
        "product_type", "quantity", "unit_price",
        "line_total_incl", "line_total_excl", "cost",
    ]
    items = items.reset_index(drop=True)
    items.insert(0, "id", items.index + 1)
    return items


def build_products(df: pd.DataFrame) -> pd.DataFrame:
    prod = (
        df.groupby("Order Lines/Full Product Name")
        .agg(
            category     = ("Order Lines/Product/Point of Sale Category", "first"),
            brand        = ("Order Lines/Product/Brand",                  "first"),
            product_type = ("Order Lines/Product/Product Type",           "first"),
            avg_price    = ("Order Lines/Unit Price",                     "median"),
            avg_cost     = ("Order Lines/Product/Cost",                   "median"),
            times_sold   = ("Order Lines/Quantity",                       "sum"),
        )
        .reset_index()
        .rename(columns={"Order Lines/Full Product Name": "product_name"})
    )
    cat_p75 = prod.groupby("category")["avg_price"].transform(lambda x: x.quantile(0.75))
    prod["is_premium"] = (prod["avg_price"] >= cat_p75).astype(int)
    return prod


# ── step 4: create MySQL schema ───────────────────────────────────────────────

CREATE_SQL = """
DROP TABLE IF EXISTS transaction_items;
DROP TABLE IF EXISTS transactions;
DROP TABLE IF EXISTS products;
DROP TABLE IF EXISTS customers;

CREATE TABLE customers (
    mobile          VARCHAR(15)  NOT NULL,
    customer_name   VARCHAR(255),
    PRIMARY KEY (mobile)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE transactions (
    order_ref       VARCHAR(60)  NOT NULL,
    date            DATETIME,
    store           VARCHAR(100),
    receipt_number  VARCHAR(60),
    customer_name   VARCHAR(255),
    mobile          VARCHAR(15),
    total_amount    DECIMAL(10,2),
    payment_method  VARCHAR(50),
    PRIMARY KEY (order_ref),
    INDEX idx_txn_mobile  (mobile),
    INDEX idx_txn_date    (date),
    INDEX idx_txn_store   (store)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE transaction_items (
    id              INT          NOT NULL AUTO_INCREMENT,
    order_ref       VARCHAR(60),
    product         TEXT,
    category        VARCHAR(200),
    brand           VARCHAR(100),
    product_type    VARCHAR(50),
    quantity        DECIMAL(10,3),
    unit_price      DECIMAL(10,2),
    line_total_incl DECIMAL(10,2),
    line_total_excl DECIMAL(10,2),
    cost            DECIMAL(10,2),
    PRIMARY KEY (id),
    INDEX idx_items_order (order_ref),
    INDEX idx_items_cat   (category)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE products (
    product_name    VARCHAR(500) NOT NULL,
    category        VARCHAR(200),
    brand           VARCHAR(100),
    product_type    VARCHAR(50),
    avg_price       DECIMAL(10,2),
    avg_cost        DECIMAL(10,2),
    times_sold      DECIMAL(10,2),
    is_premium      TINYINT(1)   DEFAULT 0,
    PRIMARY KEY (product_name(250))
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
"""


def create_schema():
    conn = get_conn()
    cur  = conn.cursor()
    for stmt in CREATE_SQL.strip().split(";"):
        stmt = stmt.strip()
        if stmt:
            cur.execute(stmt)
    conn.commit()
    cur.close()
    conn.close()
    print("  Schema created (4 tables)")


# ── step 5: write to MySQL ────────────────────────────────────────────────────

def insert_ignore(df: pd.DataFrame, table: str, conn):
    """
    Bulk-insert rows using INSERT IGNORE so duplicate primary keys
    are silently skipped instead of raising an IntegrityError.
    This is safe to call on every run — re-running loader.py will
    add new rows and ignore anything already in the table.
    """
    if df.empty:
        return
    cols        = ", ".join(f"`{c}`" for c in df.columns)
    placeholders= ", ".join(["%s"] * len(df.columns))
    sql         = f"INSERT IGNORE INTO `{table}` ({cols}) VALUES ({placeholders})"
    cur         = conn.cursor()
    rows        = [tuple(
                    None if (hasattr(v, '__class__') and v.__class__.__name__ == 'NaTType')
                    else (None if (isinstance(v, float) and __import__('math').isnan(v)) else v)
                    for v in row
                  ) for row in df.itertuples(index=False, name=None)]
    # insert in chunks of 500
    chunk = 500
    for i in range(0, len(rows), chunk):
        cur.executemany(sql, rows[i:i+chunk])
    conn.commit()
    cur.close()


def write_tables(customers, transactions, items, products):
    conn = get_conn()

    print("  Inserting customers ...")
    insert_ignore(customers,    "customers",         conn)

    print("  Inserting transactions ...")
    insert_ignore(transactions, "transactions",      conn)

    print("  Inserting transaction_items ...")
    insert_ignore(items,        "transaction_items", conn)

    print("  Inserting products ...")
    # De-duplicate products within the dataframe itself before insert
    products_dedup = products.drop_duplicates(subset=["product_name"], keep="first")
    insert_ignore(products_dedup, "products",        conn)

    conn.close()

    # Row counts
    conn2 = get_conn()
    cur   = conn2.cursor()
    for tbl in ["customers", "transactions", "transaction_items", "products"]:
        cur.execute(f"SELECT COUNT(*) FROM `{tbl}`")
        print(f"  {tbl:<22} {cur.fetchone()[0]:>6,} rows")
    cur.close()
    conn2.close()


# ── main ──────────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    print("\n[1/5] Loading files ...")
    raw = load_files()

    print("\n[2/5] Cleaning ...")
    df = clean(raw)

    print("\n[3/5] Building tables ...")
    customers    = build_customers(df)
    transactions = build_transactions(df)
    items        = build_transaction_items(df)
    products     = build_products(df)

    print("\n[4/5] Creating MySQL schema ...")
    create_schema()

    print("\n[5/5] Writing rows ...")
    write_tables(customers, transactions, items, products)

    print("\nDone — open MySQL Workbench and run:  USE pet_store;  SHOW TABLES;")
    print("Next step:  python compute_customers.py")