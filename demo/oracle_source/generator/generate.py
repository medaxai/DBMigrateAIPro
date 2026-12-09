#!/usr/bin/env python3
"""
generate.py — Oracle demo dataset generator (pure stdlib, no deps)

Builds the ~50 GB Oracle source dataset for the DBMigrateAIPro demo on
2026-05-28.

Layout produced (under --output-dir, default D:\\ora_db\\sql\\):

    07_data_lookup.sql              ~150 MB at scale 35 — small dims
    08_data_facts/customer.sql      ~150 MB  — 500k customers w/ XMLTYPE
    08_data_facts/sales_YYYY_MM.sql ~400 MB × 60 files — store_sales by month
    08_data_facts/catalog_YYYY.sql  ~3 GB × 5 files     — catalog_sales by year
    08_data_facts/web_YYYY.sql      ~1.5 GB × 5 files   — web_sales by year
    08_data_facts/inventory_YYYY.sql ~3 GB × 5 files    — inventory by year
    08_data_facts/store_returns.sql ~2 GB
    08_data_facts/catalog_returns.sql ~1 GB
    08_data_facts/web_returns.sql   ~0.5 GB

Determinism: every output is seeded from --seed (default 20260528). Same args
= same files = reproducible demos.

Why pure stdlib: easy to run on a fresh demo machine. No `pip install`. No
version conflicts with the migration tool's own dependencies.

Usage:
    python generate.py --scale 0.01 --output-dir D:\\ora_db\\sql       # smoke test (~50 MB)
    python generate.py --scale 1    --output-dir D:\\ora_db\\sql       # 1.4 GB
    python generate.py --scale 35   --output-dir D:\\ora_db\\sql       # ~50 GB target
"""
from __future__ import annotations

import argparse
import os
import random
import sys
import time
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path


# Force UTF-8 on Windows so the → / ✓ characters in progress output don't
# crash on cp1252-default consoles. Same trick we apply in main.py.
if sys.platform == "win32":
    try:
        sys.stdout.reconfigure(encoding="utf-8")           # type: ignore[attr-defined]
        sys.stderr.reconfigure(encoding="utf-8")           # type: ignore[attr-defined]
    except (AttributeError, OSError):
        pass


# ╔════════════════════════════════════════════════════════════════════════════╗
# ║  Configuration                                                             ║
# ╚════════════════════════════════════════════════════════════════════════════╝

DATE_EPOCH = date(1900, 1, 1)     # matches ss_sold_date_sk surrogate convention
DATE_START = date(2020, 1, 1)
DATE_END   = date(2024, 12, 31)
TOTAL_DAYS = (DATE_END - DATE_START).days + 1

# Batch size for INSERT ALL — Oracle does NOT support the PostgreSQL/MySQL
# style multi-row `INSERT INTO t VALUES (..),(..),(..);` (ORA-00933).  We
# emit Oracle's `INSERT ALL ... SELECT 1 FROM DUAL` form instead, which
# preserves batched performance (one parse per N rows) while staying
# compatible with 11g/12c/19c/23ai.
#
# 500 rows/batch is well under Oracle's INSERT ALL limit and matches what
# sqlplus tolerates in a single statement without parser slowdowns.
BATCH_SIZE = 500

# Base TPC-DS row counts (at scale factor 1.0). Multiplied by --scale.
BASE_ROWS = {
    'customer':              50_000,
    'customer_address':      50_000,
    'customer_demographics': 1_920_800,        # fixed — combinatorial
    'item':                  18_000,
    'store':                 12,
    'warehouse':             5,
    'promotion':             300,
    'store_sales':           2_880_404,
    'catalog_sales':         1_441_548,
    'web_sales':             719_384,
    'inventory':             11_745_000,
    'store_returns':         287_514,
    'catalog_returns':       144_067,
    'web_returns':           71_763,
}

# Holiday-season multiplier (Nov/Dec get 1.5× sales)
HOLIDAY_BOOST = {11: 1.5, 12: 1.7}

# Top-5 countries get their own customer partition; rest go to DEFAULT
PARTITIONED_COUNTRIES = ('UNITED STATES', 'UNITED KINGDOM', 'GERMANY', 'FRANCE', 'INDIA')
ALL_COUNTRIES = PARTITIONED_COUNTRIES + (
    'CANADA', 'AUSTRALIA', 'BRAZIL', 'JAPAN', 'CHINA',
    'ITALY', 'SPAIN', 'NETHERLANDS', 'SWEDEN', 'MEXICO',
)

CATEGORIES = ('Books', 'Electronics', 'Apparel', 'Home', 'Sports', 'Toys', 'Grocery', 'Health')
BRANDS_PER_CAT = 20
FIRST_NAMES = (
    'James', 'Mary', 'John', 'Patricia', 'Robert', 'Jennifer', 'Michael',
    'Linda', 'William', 'Elizabeth', 'David', 'Barbara', 'Richard', 'Susan',
    'Joseph', 'Jessica', 'Thomas', 'Sarah', 'Charles', 'Karen',
)
LAST_NAMES = (
    'Smith', 'Johnson', 'Williams', 'Brown', 'Jones', 'Garcia', 'Miller',
    'Davis', 'Rodriguez', 'Martinez', 'Hernandez', 'Lopez', 'Gonzalez',
    'Wilson', 'Anderson', 'Thomas', 'Taylor', 'Moore', 'Jackson', 'Martin',
)


# ╔════════════════════════════════════════════════════════════════════════════╗
# ║  Date helpers                                                              ║
# ╚════════════════════════════════════════════════════════════════════════════╝

def date_sk(d: date) -> int:
    """Surrogate key = days since 1900-01-01 (matches partition boundaries)."""
    return (d - DATE_EPOCH).days


def random_date_in_range(rng: random.Random, start: date, end: date) -> date:
    """Uniform random date in [start, end] inclusive."""
    delta = (end - start).days
    return start + timedelta(days=rng.randint(0, delta))


def random_sales_date(rng: random.Random) -> date:
    """Sales date with holiday-season bias (Nov/Dec weighted higher)."""
    while True:
        d = random_date_in_range(rng, DATE_START, DATE_END)
        boost = HOLIDAY_BOOST.get(d.month, 1.0)
        if rng.random() < boost / 1.7:                    # accept-reject sampling
            return d


# ╔════════════════════════════════════════════════════════════════════════════╗
# ║  SQL writer — batched Oracle INSERT ALL ... SELECT 1 FROM DUAL              ║
# ╚════════════════════════════════════════════════════════════════════════════╝

class SqlWriter:
    """
    Streaming writer that emits batched Oracle INSERT ALL statements.

    Oracle (incl. 23ai) does NOT accept PG/MySQL-style multi-row
    `INSERT INTO t (...) VALUES (..), (..);` — it errors with ORA-00933.
    The Oracle-native batched form is::

        INSERT ALL
          INTO t (cols) VALUES (...)
          INTO t (cols) VALUES (...)
          ...
        SELECT 1 FROM DUAL;

    which gives the same one-parse-per-N-rows efficiency as multi-row VALUES
    on other engines.

    Usage:
        w = SqlWriter(path, 'date_dim', ['d_date_sk','d_date',...])
        w.add('(43831, DATE \\'2020-01-01\\', ...)')   # one row, already formatted
        w.close()
    """

    def __init__(self, path: Path, table: str, columns: list[str], batch: int = BATCH_SIZE):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.f = open(path, 'w', encoding='utf-8', buffering=1024 * 1024 * 4)
        self.table = table
        self.cols = columns
        self.batch = batch
        self.buf: list[str] = []
        self.total = 0
        # sqlplus pragmas: SET DEFINE OFF protects against `&` in customer
        # email addresses being treated as substitution variables.
        self.f.write(f"-- Generated row data for {table}\n")
        self.f.write("SET DEFINE OFF\n")
        self.f.write("SET FEEDBACK OFF\n")
        self.f.write("SET SCAN OFF\n")
        self.f.write("ALTER SESSION SET NLS_DATE_FORMAT='YYYY-MM-DD';\n")
        self.f.write("ALTER SESSION SET NLS_TIMESTAMP_FORMAT='YYYY-MM-DD HH24:MI:SS';\n\n")

    def add(self, row_values: str) -> None:
        """row_values is a tuple-literal like '(1, \\'foo\\', NULL)' already escaped."""
        self.buf.append(row_values)
        self.total += 1
        if len(self.buf) >= self.batch:
            self._flush()

    def _flush(self) -> None:
        if not self.buf:
            return
        col_list = ', '.join(self.cols)
        # Oracle INSERT ALL ... SELECT 1 FROM DUAL — see class docstring.
        body = '\n'.join(
            f"  INTO {self.table} ({col_list}) VALUES {row}"
            for row in self.buf
        )
        self.f.write(f"INSERT ALL\n{body}\nSELECT 1 FROM DUAL;\n")
        self.buf.clear()

    def close(self) -> None:
        self._flush()
        self.f.write("COMMIT;\n")
        self.f.close()


# ╔════════════════════════════════════════════════════════════════════════════╗
# ║  Value formatters — keep these tight, they run millions of times           ║
# ╚════════════════════════════════════════════════════════════════════════════╝

def sql_str(s: str | None) -> str:
    """Escape and quote a string for inline SQL. NULL if s is None."""
    if s is None:
        return 'NULL'
    return "'" + s.replace("'", "''") + "'"


def sql_date(d: date | None) -> str:
    if d is None:
        return 'NULL'
    return f"DATE '{d.isoformat()}'"


def sql_num(n) -> str:
    if n is None:
        return 'NULL'
    return str(n)


# ╔════════════════════════════════════════════════════════════════════════════╗
# ║  Dimension generators (small — written to 07_data_lookup.sql)              ║
# ╚════════════════════════════════════════════════════════════════════════════╝

def gen_date_dim(w: SqlWriter) -> None:
    """73 050 rows. Calendar from 1900-01-01 to 2099-12-31 (TPC-DS standard)."""
    # We only emit rows for our active range plus a small buffer either side
    # to keep the file small — date_sk values outside this range will exist
    # but not be referenced by facts.
    start = date(2019, 1, 1)
    end   = date(2025, 12, 31)
    quarter_names = ('1stQR', '2ndQR', '3rdQR', '4thQR')
    day_names = ('Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday', 'Sunday')

    d = start
    while d <= end:
        sk = date_sk(d)
        dow = d.weekday()           # 0 = Monday
        moy = d.month
        qoy = (moy - 1) // 3 + 1
        is_weekend = 'Y' if dow >= 5 else 'N'
        # Surrogate FY identical to calendar year for simplicity
        w.add(
            f"({sk}, {sql_str(f'D{sk:015d}')}, "
            f"{sql_date(d)}, {(d.year - 1900) * 12 + moy}, "
            f"{(d - date(1900,1,1)).days // 7}, "
            f"{(d.year - 1900) * 4 + qoy}, "
            f"{d.year}, {dow + 1}, {moy}, {d.day}, {qoy}, "
            f"{d.year}, {(d.year - 1900) * 4 + qoy}, {(d - date(1900,1,1)).days // 7}, "
            f"{sql_str(day_names[dow])}, {sql_str(quarter_names[qoy-1])}, "
            f"'N', {sql_str(is_weekend)}, 'N', "
            f"{date_sk(d.replace(day=1))}, "
            f"{date_sk((d.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1))})"
        )
        d += timedelta(days=1)


def gen_time_dim(w: SqlWriter) -> None:
    """86 400 rows — one per second in a day."""
    shifts = ['morning', 'afternoon', 'evening', 'night']
    meal_times = ['breakfast', 'lunch', 'dinner', None]
    for sec in range(86400):
        h = sec // 3600
        m = (sec // 60) % 60
        s = sec % 60
        am_pm = 'AM' if h < 12 else 'PM'
        shift = shifts[h // 6]
        sub_shift = shifts[(h % 12) // 6]
        meal = (
            'breakfast' if 6 <= h < 10 else
            'lunch'     if 11 <= h < 14 else
            'dinner'    if 17 <= h < 21 else
            None
        )
        w.add(
            f"({sec}, {sql_str(f'T{sec:08d}')}, {sec}, {h}, {m}, {s}, "
            f"{sql_str(am_pm)}, {sql_str(shift)}, {sql_str(sub_shift)}, "
            f"{sql_str(meal)})"
        )


def gen_customer_address(w: SqlWriter, n: int, rng: random.Random) -> None:
    street_types = ('Ave', 'Blvd', 'St', 'Way', 'Drive', 'Lane', 'Road', 'Court')
    locations = ('apartment', 'condo', 'single family', 'town house')
    states = ('CA', 'TX', 'FL', 'NY', 'PA', 'IL', 'OH', 'GA', 'NC', 'MI',
              'NJ', 'VA', 'WA', 'AZ', 'MA', 'TN', 'IN', 'MO', 'MD', 'WI')
    for sk in range(1, n + 1):
        st_type = rng.choice(street_types)
        loc = rng.choice(locations)
        w.add(
            f"({sk}, {sql_str(f'AA{sk:014d}')}, "
            f"{sql_str(str(rng.randint(1, 9999)))}, "
            f"{sql_str(rng.choice(LAST_NAMES))}, {sql_str(st_type)}, "
            f"{sql_str(f'Suite {rng.randint(1, 500)}') if rng.random() < 0.3 else 'NULL'}, "
            f"{sql_str(rng.choice(LAST_NAMES) + 'town')}, "
            f"{sql_str(rng.choice(LAST_NAMES) + ' County')}, "
            f"{sql_str(rng.choice(states))}, "
            f"{sql_str(f'{rng.randint(10000, 99999)}')}, "
            f"{sql_str('UNITED STATES')}, "
            f"{rng.uniform(-12, 12):.2f}, "
            f"{sql_str(loc)})"
        )


def gen_customer_demographics(w: SqlWriter) -> None:
    """1 920 800 rows — fixed combinatorial set."""
    genders = ('M', 'F')
    marital = ('S', 'M', 'D', 'W', 'U')
    educations = ('Primary', 'Secondary', '2 yr Degree', '4 yr Degree',
                  'Advanced Degree', 'College', 'Unknown')
    credit = ('Low Risk', 'Good', 'High Risk', 'Unknown')
    sk = 0
    for g in genders:
        for ms in marital:
            for ed in educations:
                for cr in credit:
                    for est in range(500, 10001, 500):
                        for dep in range(7):
                            sk += 1
                            w.add(
                                f"({sk}, {sql_str(g)}, {sql_str(ms)}, "
                                f"{sql_str(ed)}, {est}, {sql_str(cr)}, "
                                f"{dep}, {max(0, dep - 1)}, {max(0, dep - 2)})"
                            )


def gen_store(w: SqlWriter, n: int, rng: random.Random) -> None:
    states = ('CA', 'TX', 'FL', 'NY', 'PA', 'IL', 'OH', 'GA', 'NC', 'MI')
    for sk in range(1, n + 1):
        w.add(
            f"({sk}, {sql_str(f'S{sk:015d}')}, "
            f"{sql_date(date(2010,1,1))}, NULL, NULL, "
            f"{sql_str(f'Store #{sk}')}, "
            f"{rng.randint(50, 500)}, {rng.randint(20000, 200000)}, "
            f"{sql_str('8:00-21:00')}, {sql_str(rng.choice(FIRST_NAMES) + ' ' + rng.choice(LAST_NAMES))}, "
            f"{rng.randint(1, 10)}, NULL, NULL, NULL, "
            f"{rng.randint(1, 5)}, NULL, "
            f"{rng.randint(1, 3)}, NULL, "
            f"{sql_str(str(rng.randint(1, 9999)))}, {sql_str(rng.choice(LAST_NAMES))}, "
            f"{sql_str('Ave')}, NULL, "
            f"{sql_str(rng.choice(LAST_NAMES) + 'town')}, "
            f"{sql_str(rng.choice(LAST_NAMES) + ' County')}, "
            f"{sql_str(rng.choice(states))}, {sql_str(f'{rng.randint(10000,99999)}')}, "
            f"{sql_str('UNITED STATES')}, {rng.uniform(-8,-5):.2f}, "
            f"{rng.uniform(0.05, 0.10):.4f})"
        )


def gen_warehouse(w: SqlWriter, n: int, rng: random.Random) -> None:
    states = ('CA', 'TX', 'FL', 'NY', 'PA', 'IL', 'OH', 'GA')
    for sk in range(1, n + 1):
        w.add(
            f"({sk}, {sql_str(f'W{sk:015d}')}, "
            f"{sql_str(f'Warehouse {sk}')}, {rng.randint(50000, 500000)}, "
            f"{sql_str(str(rng.randint(1, 999)))}, "
            f"{sql_str(rng.choice(LAST_NAMES))}, {sql_str('Blvd')}, NULL, "
            f"{sql_str(rng.choice(LAST_NAMES) + ' City')}, "
            f"{sql_str(rng.choice(LAST_NAMES) + ' County')}, "
            f"{sql_str(rng.choice(states))}, {sql_str(f'{rng.randint(10000,99999)}')}, "
            f"{sql_str('UNITED STATES')}, {rng.uniform(-8,-5):.2f})"
        )


def gen_promotion(w: SqlWriter, n_promos: int, n_items: int, rng: random.Random) -> None:
    purposes = ('NEW_PRODUCT', 'CLEARANCE', 'SEASONAL', 'LOYALTY', 'INTRO')
    for sk in range(1, n_promos + 1):
        start = random_date_in_range(rng, DATE_START, DATE_END)
        end = start + timedelta(days=rng.randint(7, 60))
        item_sk = rng.randint(1, n_items)
        # 8 channel flags
        flags = ['Y' if rng.random() < 0.4 else 'N' for _ in range(8)]
        w.add(
            f"({sk}, {sql_str(f'P{sk:015d}')}, "
            f"{date_sk(start)}, {date_sk(end)}, {item_sk}, "
            f"{rng.uniform(1000, 50000):.2f}, {rng.randint(100, 10000)}, "
            f"{sql_str(f'Promo {sk}')}, "
            + ', '.join(sql_str(f) for f in flags) + ', '
            f"{sql_str('Online + Store')}, "
            f"{sql_str(rng.choice(purposes))}, 'Y')"
        )


def gen_item(w: SqlWriter, n: int, rng: random.Random) -> None:
    """item table with CLOB. Lorem-ipsum-style long description for the CLOB
    type-mapping demo."""
    units = ('Each', 'Pair', 'Set', 'Box', 'Case', 'Pack')
    containers = ('Box', 'Bag', 'Bottle', 'Wrap', 'None')
    colors = ('red', 'blue', 'green', 'black', 'white', 'silver', 'gold', 'gray')
    sizes = ('S', 'M', 'L', 'XL', 'XXL', 'N/A')
    lorem = (
        "This premium product offers exceptional quality and durability. "
        "Crafted with attention to detail, it combines innovative design "
        "with practical functionality. Whether for personal use or as a gift, "
        "it delivers consistent performance and customer satisfaction. "
        "Backed by our industry-leading warranty."
    )
    for sk in range(1, n + 1):
        cat_idx = sk % len(CATEGORIES)
        category = CATEGORIES[cat_idx]
        brand_id = (sk % BRANDS_PER_CAT) + 1
        wholesale = rng.uniform(1.0, 500.0)
        margin = rng.uniform(1.2, 2.5)
        price = wholesale * margin
        w.add(
            f"({sk}, {sql_str(f'I{sk:015d}')}, "
            f"{sql_date(date(2010,1,1))}, NULL, "
            f"{sql_str(f'{category} item #{sk}')}, "
            f"{sql_str(lorem)}, "                       # CLOB
            f"{price:.2f}, {wholesale:.2f}, "
            f"{brand_id}, {sql_str(category + ' Brand ' + str(brand_id))}, "
            f"{cat_idx + 1}, {sql_str(category + ' Class')}, "
            f"{cat_idx + 1}, {sql_str(category)}, "
            f"{rng.randint(1, 1000)}, {sql_str(f'Manufact {rng.randint(1,1000)}')}, "
            f"{sql_str(rng.choice(sizes))}, {sql_str('standard')}, "
            f"{sql_str(rng.choice(colors))}, {sql_str(rng.choice(units))}, "
            f"{sql_str(rng.choice(containers))}, "
            f"{rng.randint(1, 100)}, "
            f"{sql_str(f'{category} {rng.choice(colors)} {sk}')})"
        )


def gen_customer(w: SqlWriter, n: int, n_addr: int, n_cdemo: int, rng: random.Random) -> None:
    """Customer with XMLTYPE preferences column for type-mapping demo."""
    salutations = ('Mr.', 'Mrs.', 'Ms.', 'Dr.', 'Sir')
    langs = ('en', 'es', 'fr', 'de', 'ja', 'zh', 'pt')
    currencies = ('USD', 'EUR', 'GBP', 'JPY', 'INR', 'CAD')
    for sk in range(1, n + 1):
        fname = rng.choice(FIRST_NAMES)
        lname = rng.choice(LAST_NAMES)
        country = rng.choices(
            ALL_COUNTRIES,
            weights=[40, 15, 10, 8, 12, 5, 4, 3, 3, 3, 2, 2, 2, 2, 1],   # US-heavy
            k=1,
        )[0]
        birth_year = rng.randint(1940, 2005)
        prefs_xml = (
            f'<prefs>'
            f'<lang>{rng.choice(langs)}</lang>'
            f'<currency>{rng.choice(currencies)}</currency>'
            f'<newsletter>{("yes" if rng.random() < 0.6 else "no")}</newsletter>'
            f'</prefs>'
        )
        w.add(
            f"({sk}, {sql_str(f'C{sk:015d}')}, "
            f"{rng.randint(1, n_cdemo)}, "                # cdemo_sk
            f"{rng.randint(1, n_cdemo)}, "                # hdemo_sk (reuse)
            f"{rng.randint(1, n_addr)}, "                 # addr_sk
            f"{date_sk(DATE_START)}, {date_sk(DATE_START)}, "
            f"{sql_str(rng.choice(salutations))}, "
            f"{sql_str(fname)}, {sql_str(lname)}, "
            f"{sql_str('Y' if rng.random() < 0.4 else 'N')}, "
            f"{rng.randint(1, 28)}, {rng.randint(1, 12)}, {birth_year}, "
            f"{sql_str(country)}, "
            f"{sql_str(f'{fname.lower()}{lname.lower()}{sk}')}, "
            f"{sql_str(f'{fname.lower()}.{lname.lower()}{sk}@example.test')}, "
            f"{date_sk(DATE_START + timedelta(days=rng.randint(0, TOTAL_DAYS)))}, "
            f"XMLTYPE({sql_str(prefs_xml)}))"
        )


# ╔════════════════════════════════════════════════════════════════════════════╗
# ║  Fact generators (large — written to 08_data_facts/*.sql, per month/year)  ║
# ╚════════════════════════════════════════════════════════════════════════════╝

def gen_store_sales_month(
    path: Path,
    year: int,
    month: int,
    rows: int,
    n_customer: int,
    n_item: int,
    n_store: int,
    n_promo: int,
    rng: random.Random,
) -> None:
    """One month of store_sales. Each month ~2.4M rows at scale 35 = ~400 MB."""
    cols = [
        'ss_sold_date_sk', 'ss_sold_time_sk', 'ss_item_sk', 'ss_customer_sk',
        'ss_cdemo_sk', 'ss_hdemo_sk', 'ss_addr_sk', 'ss_store_sk', 'ss_promo_sk',
        'ss_ticket_number', 'ss_quantity', 'ss_wholesale_cost', 'ss_list_price',
        'ss_sales_price', 'ss_ext_discount_amt', 'ss_ext_sales_price',
        'ss_ext_wholesale_cost', 'ss_ext_list_price', 'ss_ext_tax',
        'ss_coupon_amt', 'ss_net_paid', 'ss_net_paid_inc_tax', 'ss_net_profit',
    ]
    w = SqlWriter(path, 'store_sales', cols)
    ticket_base = (year - 2020) * 12_000_000 + month * 1_000_000

    days_in_month = ((date(year + (month // 12), (month % 12) + 1, 1)
                      if month < 12 else date(year + 1, 1, 1))
                     - date(year, month, 1)).days

    for i in range(rows):
        day = rng.randint(1, days_in_month)
        d = date(year, month, day)
        sold_date_sk = date_sk(d)
        sold_time_sk = rng.randint(0, 86399)
        # Customer skew: 80/20 — pick from top 20% of customer_sk 60% of the time
        if rng.random() < 0.6:
            cust = rng.randint(1, max(1, n_customer // 5))
        else:
            cust = rng.randint(1, n_customer)
        item = rng.randint(1, n_item)
        store = rng.randint(1, n_store)
        # 30% of sales tied to a promo
        promo = rng.randint(1, n_promo) if rng.random() < 0.3 else None
        qty = rng.randint(1, 10)
        wholesale = round(rng.uniform(1, 500), 2)
        list_price = round(wholesale * rng.uniform(1.2, 2.5), 2)
        sales_price = round(list_price * rng.uniform(0.6, 1.0), 2)
        ext_discount = round((list_price - sales_price) * qty, 2)
        ext_sales = round(sales_price * qty, 2)
        ext_wholesale = round(wholesale * qty, 2)
        ext_list = round(list_price * qty, 2)
        ext_tax = round(ext_sales * 0.08, 2)
        coupon = round(rng.uniform(0, 5), 2) if rng.random() < 0.15 else 0
        net_paid = round(ext_sales - coupon, 2)
        net_paid_inc_tax = round(net_paid + ext_tax, 2)
        net_profit = round(net_paid - ext_wholesale, 2)
        w.add(
            f"({sold_date_sk}, {sold_time_sk}, {item}, {cust}, "
            f"{rng.randint(1, 1920800)}, {rng.randint(1, 1920800)}, "
            f"{rng.randint(1, 50000)}, {store}, {sql_num(promo)}, "
            f"{ticket_base + i}, {qty}, {wholesale}, {list_price}, "
            f"{sales_price}, {ext_discount}, {ext_sales}, {ext_wholesale}, "
            f"{ext_list}, {ext_tax}, {coupon}, {net_paid}, "
            f"{net_paid_inc_tax}, {net_profit})"
        )
    w.close()


def gen_catalog_sales_year(
    path: Path,
    year: int,
    rows: int,
    n_customer: int,
    n_item: int,
    n_warehouse: int,
    n_promo: int,
    rng: random.Random,
) -> None:
    cols = [
        'cs_sold_date_sk', 'cs_sold_time_sk', 'cs_ship_date_sk',
        'cs_bill_customer_sk', 'cs_bill_cdemo_sk', 'cs_bill_hdemo_sk',
        'cs_bill_addr_sk', 'cs_ship_customer_sk', 'cs_ship_cdemo_sk',
        'cs_ship_hdemo_sk', 'cs_ship_addr_sk', 'cs_call_center_sk',
        'cs_catalog_page_sk', 'cs_ship_mode_sk', 'cs_warehouse_sk',
        'cs_item_sk', 'cs_promo_sk', 'cs_order_number', 'cs_quantity',
        'cs_wholesale_cost', 'cs_list_price', 'cs_sales_price',
        'cs_ext_discount_amt', 'cs_ext_sales_price', 'cs_ext_wholesale_cost',
        'cs_ext_list_price', 'cs_ext_tax', 'cs_coupon_amt', 'cs_ext_ship_cost',
        'cs_net_paid', 'cs_net_paid_inc_tax', 'cs_net_paid_inc_ship',
        'cs_net_paid_inc_ship_tax', 'cs_net_profit',
    ]
    w = SqlWriter(path, 'catalog_sales', cols)
    order_base = (year - 2020) * 50_000_000

    for i in range(rows):
        d = date(year, rng.randint(1, 12), rng.randint(1, 28))
        ship_d = d + timedelta(days=rng.randint(1, 7))
        cust = (rng.randint(1, max(1, n_customer // 5)) if rng.random() < 0.6
                else rng.randint(1, n_customer))
        item = rng.randint(1, n_item)
        qty = rng.randint(1, 8)
        wholesale = round(rng.uniform(1, 500), 2)
        list_price = round(wholesale * rng.uniform(1.2, 2.5), 2)
        sales_price = round(list_price * rng.uniform(0.6, 1.0), 2)
        ext_disc = round((list_price - sales_price) * qty, 2)
        ext_sales = round(sales_price * qty, 2)
        ext_wholesale = round(wholesale * qty, 2)
        ext_list = round(list_price * qty, 2)
        ext_tax = round(ext_sales * 0.08, 2)
        coupon = round(rng.uniform(0, 5), 2) if rng.random() < 0.15 else 0
        ext_ship = round(rng.uniform(2, 20), 2)
        net_paid = round(ext_sales - coupon, 2)
        net_paid_tax = round(net_paid + ext_tax, 2)
        net_paid_ship = round(net_paid + ext_ship, 2)
        net_paid_ship_tax = round(net_paid_tax + ext_ship, 2)
        net_profit = round(net_paid - ext_wholesale, 2)
        promo = rng.randint(1, n_promo) if rng.random() < 0.25 else None
        w.add(
            f"({date_sk(d)}, {rng.randint(0, 86399)}, {date_sk(ship_d)}, "
            f"{cust}, {rng.randint(1, 1920800)}, {rng.randint(1, 1920800)}, "
            f"{rng.randint(1, 50000)}, {cust}, {rng.randint(1, 1920800)}, "
            f"{rng.randint(1, 1920800)}, {rng.randint(1, 50000)}, "
            f"{rng.randint(1, 30)}, {rng.randint(1, 1000)}, {rng.randint(1, 20)}, "
            f"{rng.randint(1, n_warehouse)}, {item}, {sql_num(promo)}, "
            f"{order_base + i}, {qty}, {wholesale}, {list_price}, "
            f"{sales_price}, {ext_disc}, {ext_sales}, {ext_wholesale}, "
            f"{ext_list}, {ext_tax}, {coupon}, {ext_ship}, "
            f"{net_paid}, {net_paid_tax}, {net_paid_ship}, "
            f"{net_paid_ship_tax}, {net_profit})"
        )
    w.close()


def gen_web_sales_year(
    path: Path,
    year: int,
    rows: int,
    n_customer: int,
    n_item: int,
    n_warehouse: int,
    n_promo: int,
    rng: random.Random,
) -> None:
    cols = [
        'ws_sold_date_sk', 'ws_sold_time_sk', 'ws_ship_date_sk', 'ws_item_sk',
        'ws_bill_customer_sk', 'ws_bill_cdemo_sk', 'ws_bill_hdemo_sk',
        'ws_bill_addr_sk', 'ws_ship_customer_sk', 'ws_ship_cdemo_sk',
        'ws_ship_hdemo_sk', 'ws_ship_addr_sk', 'ws_web_page_sk',
        'ws_web_site_sk', 'ws_ship_mode_sk', 'ws_warehouse_sk',
        'ws_promo_sk', 'ws_order_number', 'ws_quantity', 'ws_wholesale_cost',
        'ws_list_price', 'ws_sales_price', 'ws_ext_discount_amt',
        'ws_ext_sales_price', 'ws_ext_wholesale_cost', 'ws_ext_list_price',
        'ws_ext_tax', 'ws_coupon_amt', 'ws_ext_ship_cost', 'ws_net_paid',
        'ws_net_paid_inc_tax', 'ws_net_paid_inc_ship',
        'ws_net_paid_inc_ship_tax', 'ws_net_profit',
    ]
    w = SqlWriter(path, 'web_sales', cols)
    order_base = (year - 2020) * 100_000_000

    for i in range(rows):
        d = date(year, rng.randint(1, 12), rng.randint(1, 28))
        ship_d = d + timedelta(days=rng.randint(1, 7))
        cust = (rng.randint(1, max(1, n_customer // 5)) if rng.random() < 0.6
                else rng.randint(1, n_customer))
        item = rng.randint(1, n_item)
        qty = rng.randint(1, 6)
        wholesale = round(rng.uniform(1, 500), 2)
        list_price = round(wholesale * rng.uniform(1.2, 2.5), 2)
        sales_price = round(list_price * rng.uniform(0.6, 1.0), 2)
        ext_disc = round((list_price - sales_price) * qty, 2)
        ext_sales = round(sales_price * qty, 2)
        ext_wholesale = round(wholesale * qty, 2)
        ext_list = round(list_price * qty, 2)
        ext_tax = round(ext_sales * 0.08, 2)
        coupon = round(rng.uniform(0, 5), 2) if rng.random() < 0.15 else 0
        ext_ship = round(rng.uniform(2, 20), 2)
        net_paid = round(ext_sales - coupon, 2)
        net_paid_tax = round(net_paid + ext_tax, 2)
        net_paid_ship = round(net_paid + ext_ship, 2)
        net_paid_ship_tax = round(net_paid_tax + ext_ship, 2)
        net_profit = round(net_paid - ext_wholesale, 2)
        promo = rng.randint(1, n_promo) if rng.random() < 0.25 else None
        w.add(
            f"({date_sk(d)}, {rng.randint(0, 86399)}, {date_sk(ship_d)}, {item}, "
            f"{cust}, {rng.randint(1, 1920800)}, {rng.randint(1, 1920800)}, "
            f"{rng.randint(1, 50000)}, {cust}, {rng.randint(1, 1920800)}, "
            f"{rng.randint(1, 1920800)}, {rng.randint(1, 50000)}, "
            f"{rng.randint(1, 200)}, {rng.randint(1, 30)}, {rng.randint(1, 20)}, "
            f"{rng.randint(1, n_warehouse)}, {sql_num(promo)}, "
            f"{order_base + i}, {qty}, {wholesale}, {list_price}, "
            f"{sales_price}, {ext_disc}, {ext_sales}, {ext_wholesale}, "
            f"{ext_list}, {ext_tax}, {coupon}, {ext_ship}, "
            f"{net_paid}, {net_paid_tax}, {net_paid_ship}, "
            f"{net_paid_ship_tax}, {net_profit})"
        )
    w.close()


def gen_inventory_year(
    path: Path,
    year: int,
    rows: int,
    n_item: int,
    n_warehouse: int,
    rng: random.Random,
) -> None:
    cols = ['inv_date_sk', 'inv_item_sk', 'inv_warehouse_sk', 'inv_quantity_on_hand']
    w = SqlWriter(path, 'inventory', cols)
    # Inventory snapshots are weekly per (item, warehouse). To hit row count,
    # we just sample (date, item, warehouse) tuples — TPC-DS does a Cartesian.
    for _ in range(rows):
        d = date(year, rng.randint(1, 12), rng.choice([1, 8, 15, 22]))   # weekly cadence
        w.add(
            f"({date_sk(d)}, {rng.randint(1, n_item)}, "
            f"{rng.randint(1, n_warehouse)}, {rng.randint(0, 1000)})"
        )
    w.close()


def gen_returns(
    path: Path,
    table: str,
    cols: list[str],
    rows: int,
    n_customer: int,
    n_item: int,
    rng: random.Random,
) -> None:
    """Generic returns generator — schema is similar across the three returns
    tables, columns supplied by caller."""
    w = SqlWriter(path, table, cols)
    for i in range(rows):
        d = random_date_in_range(rng, DATE_START, DATE_END)
        cust = (rng.randint(1, max(1, n_customer // 5)) if rng.random() < 0.6
                else rng.randint(1, n_customer))
        item = rng.randint(1, n_item)
        qty = rng.randint(1, 5)
        amt = round(rng.uniform(5, 500), 2)
        tax = round(amt * 0.08, 2)
        amt_tax = round(amt + tax, 2)
        fee = round(rng.uniform(0, 10), 2)
        ship = round(rng.uniform(0, 15), 2)
        cash = round(rng.uniform(0, amt), 2)
        chrg = round(amt - cash, 2)
        store_credit = round(rng.uniform(0, amt - cash - chrg if amt - cash - chrg > 0 else 0), 2)
        net_loss = round(amt + fee + ship - cash - chrg, 2)
        # Column shape varies — easiest to template per table
        if table == 'store_returns':
            w.add(
                f"({date_sk(d)}, {rng.randint(0, 86399)}, {item}, {cust}, "
                f"{rng.randint(1, 1920800)}, {rng.randint(1, 1920800)}, "
                f"{rng.randint(1, 50000)}, {rng.randint(1, 100)}, "
                f"{rng.randint(1, 50)}, {i + 1}, {qty}, {amt}, {tax}, "
                f"{amt_tax}, {fee}, {ship}, {cash}, {chrg}, {store_credit}, {net_loss})"
            )
        elif table == 'catalog_returns':
            w.add(
                f"({date_sk(d)}, {rng.randint(0, 86399)}, {item}, {cust}, "
                f"{rng.randint(1, 1920800)}, {rng.randint(1, 1920800)}, "
                f"{rng.randint(1, 50000)}, {cust}, {rng.randint(1, 1920800)}, "
                f"{rng.randint(1, 1920800)}, {rng.randint(1, 50000)}, "
                f"{rng.randint(1, 30)}, {rng.randint(1, 1000)}, {rng.randint(1, 20)}, "
                f"{rng.randint(1, 50)}, {rng.randint(1, 50)}, {i + 1}, "
                f"{qty}, {amt}, {tax}, {amt_tax}, {fee}, {ship}, {cash}, "
                f"{chrg}, {store_credit}, {net_loss})"
            )
        else:                                                            # web_returns
            w.add(
                f"({date_sk(d)}, {rng.randint(0, 86399)}, {item}, {cust}, "
                f"{rng.randint(1, 1920800)}, {rng.randint(1, 1920800)}, "
                f"{rng.randint(1, 50000)}, {cust}, {rng.randint(1, 1920800)}, "
                f"{rng.randint(1, 1920800)}, {rng.randint(1, 50000)}, "
                f"{rng.randint(1, 200)}, {rng.randint(1, 50)}, {i + 1}, "
                f"{qty}, {amt}, {tax}, {amt_tax}, {fee}, {ship}, {cash}, "
                f"{chrg}, {store_credit}, {net_loss})"
            )
    w.close()


# ╔════════════════════════════════════════════════════════════════════════════╗
# ║  Main                                                                      ║
# ╚════════════════════════════════════════════════════════════════════════════╝

@dataclass
class Plan:
    n_customer: int
    n_customer_address: int
    n_customer_demographics: int
    n_item: int
    n_store: int
    n_warehouse: int
    n_promo: int
    n_store_sales: int
    n_catalog_sales: int
    n_web_sales: int
    n_inventory: int
    n_store_returns: int
    n_catalog_returns: int
    n_web_returns: int

    @classmethod
    def from_scale(cls, scale: float) -> 'Plan':
        # customer_demographics is fixed (combinatorial, not scaled)
        return cls(
            n_customer              = int(BASE_ROWS['customer'] * scale),
            n_customer_address      = int(BASE_ROWS['customer_address'] * scale),
            n_customer_demographics = BASE_ROWS['customer_demographics'],
            n_item                  = max(100, int(BASE_ROWS['item'] * scale)),
            n_store                 = max(1, int(BASE_ROWS['store'] * scale)),
            n_warehouse             = max(1, int(BASE_ROWS['warehouse'] * scale)),
            n_promo                 = max(10, int(BASE_ROWS['promotion'] * scale)),
            n_store_sales           = int(BASE_ROWS['store_sales'] * scale),
            n_catalog_sales         = int(BASE_ROWS['catalog_sales'] * scale),
            n_web_sales             = int(BASE_ROWS['web_sales'] * scale),
            n_inventory             = int(BASE_ROWS['inventory'] * scale),
            n_store_returns         = int(BASE_ROWS['store_returns'] * scale),
            n_catalog_returns       = int(BASE_ROWS['catalog_returns'] * scale),
            n_web_returns           = int(BASE_ROWS['web_returns'] * scale),
        )


def _progress(label: str, start_t: float) -> None:
    elapsed = time.time() - start_t
    print(f"  ✓ {label}  ({elapsed:.1f}s)", flush=True)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--scale', type=float, default=35.0,
                    help='Scale factor (default 35.0 = ~50 GB; use 0.01 for smoke test)')
    ap.add_argument('--output-dir', type=Path, default=Path('D:/ora_db/sql'),
                    help='Where to write SQL files (default D:\\ora_db\\sql)')
    ap.add_argument('--seed', type=int, default=20260528,
                    help='Random seed for reproducibility (default 20260528 = demo date)')
    args = ap.parse_args()

    plan = Plan.from_scale(args.scale)
    out  = args.output_dir
    facts = out / '08_data_facts'
    facts.mkdir(parents=True, exist_ok=True)

    print(f"\nGenerating demo dataset at scale {args.scale} → {out}")
    print(f"  customer:          {plan.n_customer:>13,}")
    print(f"  item:              {plan.n_item:>13,}")
    print(f"  store_sales:       {plan.n_store_sales:>13,}")
    print(f"  catalog_sales:     {plan.n_catalog_sales:>13,}")
    print(f"  web_sales:         {plan.n_web_sales:>13,}")
    print(f"  inventory:         {plan.n_inventory:>13,}")
    print(f"  returns (total):   {plan.n_store_returns + plan.n_catalog_returns + plan.n_web_returns:>13,}")
    print()

    # ─── Phase A: small dimensions to 07_data_lookup.sql ─────────────────────────
    print("Phase A — small dimensions → 07_data_lookup.sql")
    rng = random.Random(args.seed)
    t0 = time.time()
    lookup = out / '07_data_lookup.sql'

    # date_dim
    cols_date = [
        'd_date_sk', 'd_date_id', 'd_date', 'd_month_seq', 'd_week_seq',
        'd_quarter_seq', 'd_year', 'd_dow', 'd_moy', 'd_dom', 'd_qoy',
        'd_fy_year', 'd_fy_quarter_seq', 'd_fy_week_seq', 'd_day_name',
        'd_quarter_name', 'd_holiday', 'd_weekend', 'd_following_holiday',
        'd_first_dom', 'd_last_dom',
    ]
    w = SqlWriter(lookup, 'date_dim', cols_date)
    gen_date_dim(w); w.close(); _progress(f"date_dim ({w.total:,} rows)", t0)

    # The rest of the small dimensions append to the same lookup file. Use
    # append-mode SqlWriter pattern — open once, multiple tables.
    # Easier: separate file per dim but cat them into lookup.sql at the end.
    # For simplicity, write one file per small dim and concat at the end.

    parts = []
    for tbl, cols, fn in [
        ('time_dim', [
            't_time_sk', 't_time_id', 't_time', 't_hour', 't_minute', 't_second',
            't_am_pm', 't_shift', 't_sub_shift', 't_meal_time',
        ], lambda w: gen_time_dim(w)),
        ('customer_address', [
            'ca_address_sk', 'ca_address_id', 'ca_street_number', 'ca_street_name',
            'ca_street_type', 'ca_suite_number', 'ca_city', 'ca_county',
            'ca_state', 'ca_zip', 'ca_country', 'ca_gmt_offset', 'ca_location_type',
        ], lambda w: gen_customer_address(w, plan.n_customer_address, rng)),
        ('customer_demographics', [
            'cd_demo_sk', 'cd_gender', 'cd_marital_status', 'cd_education_status',
            'cd_purchase_estimate', 'cd_credit_rating', 'cd_dep_count',
            'cd_dep_employed_count', 'cd_dep_college_count',
        ], lambda w: gen_customer_demographics(w)),
        ('store', [
            's_store_sk', 's_store_id', 's_rec_start_date', 's_rec_end_date',
            's_closed_date_sk', 's_store_name', 's_number_employees',
            's_floor_space', 's_hours', 's_manager', 's_market_id',
            's_geography_class', 's_market_desc', 's_market_manager',
            's_division_id', 's_division_name', 's_company_id', 's_company_name',
            's_street_number', 's_street_name', 's_street_type', 's_suite_number',
            's_city', 's_county', 's_state', 's_zip', 's_country', 's_gmt_offset',
            's_tax_precentage',
        ], lambda w: gen_store(w, plan.n_store, rng)),
        ('warehouse', [
            'w_warehouse_sk', 'w_warehouse_id', 'w_warehouse_name', 'w_warehouse_sq_ft',
            'w_street_number', 'w_street_name', 'w_street_type', 'w_suite_number',
            'w_city', 'w_county', 'w_state', 'w_zip', 'w_country', 'w_gmt_offset',
        ], lambda w: gen_warehouse(w, plan.n_warehouse, rng)),
        ('item', [
            'i_item_sk', 'i_item_id', 'i_rec_start_date', 'i_rec_end_date',
            'i_item_desc', 'i_long_description', 'i_current_price',
            'i_wholesale_cost', 'i_brand_id', 'i_brand', 'i_class_id',
            'i_class', 'i_category_id', 'i_category', 'i_manufact_id',
            'i_manufact', 'i_size', 'i_formulation', 'i_color', 'i_units',
            'i_container', 'i_manager_id', 'i_product_name',
        ], lambda w: gen_item(w, plan.n_item, rng)),
        ('promotion', [
            'p_promo_sk', 'p_promo_id', 'p_start_date_sk', 'p_end_date_sk',
            'p_item_sk', 'p_cost', 'p_response_target', 'p_promo_name',
            'p_channel_dmail', 'p_channel_email', 'p_channel_catalog',
            'p_channel_tv', 'p_channel_radio', 'p_channel_press',
            'p_channel_event', 'p_channel_demo', 'p_channel_details',
            'p_purpose', 'p_discount_active',
        ], lambda w: gen_promotion(w, plan.n_promo, plan.n_item, rng)),
    ]:
        t1 = time.time()
        part_path = out / f'_tmp_{tbl}.sql'
        w = SqlWriter(part_path, tbl, cols)
        fn(w); w.close()
        parts.append(part_path)
        _progress(f"{tbl} ({w.total:,} rows)", t1)

    # Concatenate all dims into one 07_data_lookup.sql
    print("  Merging dim files → 07_data_lookup.sql ...", flush=True)
    with open(lookup, 'a', encoding='utf-8') as out_f:
        for p in parts:
            out_f.write('\n')
            with open(p, 'r', encoding='utf-8') as part_f:
                # Skip the per-file pragma header (first 6 lines) so we don't
                # repeat ALTER SESSION ... statements.
                for _ in range(6):
                    part_f.readline()
                out_f.write(part_f.read())
            p.unlink()                                                  # remove temp

    # ─── Phase B: customer with XMLTYPE → 08_data_facts/customer.sql ──────────
    print("\nPhase B — customer (with XMLTYPE preferences)")
    t1 = time.time()
    cust_path = facts / 'customer.sql'
    cust_cols = [
        'c_customer_sk', 'c_customer_id', 'c_current_cdemo_sk',
        'c_current_hdemo_sk', 'c_current_addr_sk', 'c_first_shipto_date_sk',
        'c_first_sales_date_sk', 'c_salutation', 'c_first_name', 'c_last_name',
        'c_preferred_cust_flag', 'c_birth_day', 'c_birth_month', 'c_birth_year',
        'c_birth_country', 'c_login', 'c_email_address', 'c_last_review_date_sk',
        'c_preferences_xml',
    ]
    w = SqlWriter(cust_path, 'customer', cust_cols, batch=200)             # smaller batch — XMLTYPE adds bytes
    gen_customer(w, plan.n_customer, plan.n_customer_address,
                 plan.n_customer_demographics, rng)
    w.close()
    _progress(f"customer ({w.total:,} rows)", t1)

    # ─── Phase C: store_sales — one file per month, 60 files ─────────────────────
    print("\nPhase C — store_sales (60 monthly files)")
    monthly_rows = plan.n_store_sales // 60
    t1 = time.time()
    for year in range(2020, 2025):
        for month in range(1, 13):
            t2 = time.time()
            path = facts / f'sales_{year}_{month:02d}.sql'
            month_seed = args.seed + year * 100 + month                  # deterministic per file
            month_rng = random.Random(month_seed)
            gen_store_sales_month(
                path, year, month, monthly_rows,
                plan.n_customer, plan.n_item, plan.n_store, plan.n_promo,
                month_rng,
            )
            _progress(f"sales_{year}_{month:02d}  ({monthly_rows:,} rows)", t2)
    _progress(f"store_sales total ({plan.n_store_sales:,} rows)", t1)

    # ─── Phase D: catalog_sales — one file per year, 5 files ─────────────────
    print("\nPhase D — catalog_sales (5 yearly files)")
    yearly_rows = plan.n_catalog_sales // 5
    for year in range(2020, 2025):
        t2 = time.time()
        path = facts / f'catalog_{year}.sql'
        year_rng = random.Random(args.seed + year + 1000)
        gen_catalog_sales_year(
            path, year, yearly_rows,
            plan.n_customer, plan.n_item, plan.n_warehouse, plan.n_promo, year_rng,
        )
        _progress(f"catalog_{year}  ({yearly_rows:,} rows)", t2)

    # ─── Phase E: web_sales — one file per year ──────────────────────────────
    print("\nPhase E — web_sales (5 yearly files)")
    yearly_rows = plan.n_web_sales // 5
    for year in range(2020, 2025):
        t2 = time.time()
        path = facts / f'web_{year}.sql'
        year_rng = random.Random(args.seed + year + 2000)
        gen_web_sales_year(
            path, year, yearly_rows,
            plan.n_customer, plan.n_item, plan.n_warehouse, plan.n_promo, year_rng,
        )
        _progress(f"web_{year}  ({yearly_rows:,} rows)", t2)

    # ─── Phase F: inventory — one file per year ──────────────────────────────
    print("\nPhase F — inventory (5 yearly files)")
    yearly_rows = plan.n_inventory // 5
    for year in range(2020, 2025):
        t2 = time.time()
        path = facts / f'inventory_{year}.sql'
        year_rng = random.Random(args.seed + year + 3000)
        gen_inventory_year(
            path, year, yearly_rows,
            plan.n_item, plan.n_warehouse, year_rng,
        )
        _progress(f"inventory_{year}  ({yearly_rows:,} rows)", t2)

    # ─── Phase G: returns ────────────────────────────────────────────────────
    print("\nPhase G — returns (3 files)")
    for table, ncol, n in [
        ('store_returns', [
            'sr_returned_date_sk', 'sr_return_time_sk', 'sr_item_sk', 'sr_customer_sk',
            'sr_cdemo_sk', 'sr_hdemo_sk', 'sr_addr_sk', 'sr_store_sk', 'sr_reason_sk',
            'sr_ticket_number', 'sr_return_quantity', 'sr_return_amt', 'sr_return_tax',
            'sr_return_amt_inc_tax', 'sr_fee', 'sr_return_ship_cost', 'sr_refunded_cash',
            'sr_reversed_charge', 'sr_store_credit', 'sr_net_loss',
        ], plan.n_store_returns),
        ('catalog_returns', [
            'cr_returned_date_sk', 'cr_returned_time_sk', 'cr_item_sk',
            'cr_refunded_customer_sk', 'cr_refunded_cdemo_sk', 'cr_refunded_hdemo_sk',
            'cr_refunded_addr_sk', 'cr_returning_customer_sk', 'cr_returning_cdemo_sk',
            'cr_returning_hdemo_sk', 'cr_returning_addr_sk', 'cr_call_center_sk',
            'cr_catalog_page_sk', 'cr_ship_mode_sk', 'cr_warehouse_sk', 'cr_reason_sk',
            'cr_order_number', 'cr_return_quantity', 'cr_return_amount', 'cr_return_tax',
            'cr_return_amt_inc_tax', 'cr_fee', 'cr_return_ship_cost', 'cr_refunded_cash',
            'cr_reversed_charge', 'cr_store_credit', 'cr_net_loss',
        ], plan.n_catalog_returns),
        ('web_returns', [
            'wr_returned_date_sk', 'wr_returned_time_sk', 'wr_item_sk',
            'wr_refunded_customer_sk', 'wr_refunded_cdemo_sk', 'wr_refunded_hdemo_sk',
            'wr_refunded_addr_sk', 'wr_returning_customer_sk', 'wr_returning_cdemo_sk',
            'wr_returning_hdemo_sk', 'wr_returning_addr_sk', 'wr_web_page_sk',
            'wr_reason_sk', 'wr_order_number', 'wr_return_quantity', 'wr_return_amt',
            'wr_return_tax', 'wr_return_amt_inc_tax', 'wr_fee', 'wr_return_ship_cost',
            'wr_refunded_cash', 'wr_reversed_charge', 'wr_account_credit', 'wr_net_loss',
        ], plan.n_web_returns),
    ]:
        t2 = time.time()
        path = facts / f'{table}.sql'
        ret_rng = random.Random(args.seed + hash(table) % 1_000_000)
        gen_returns(path, table, ncol, n, plan.n_customer, plan.n_item, ret_rng)
        _progress(f"{table}  ({n:,} rows)", t2)

    # ─── Summary ─────────────────────────────────────────────────────────────
    total_bytes = sum(p.stat().st_size for p in out.rglob('*.sql'))
    total_files = sum(1 for _ in out.rglob('*.sql'))
    elapsed = time.time() - t0
    print(f"\n{'═' * 76}")
    print(f"  Done. {total_files} SQL files, {total_bytes / 1024**3:.2f} GB total.")
    print(f"  Wall time: {elapsed / 60:.1f} min")
    print(f"  Next: run load.bat in {out.parent}")
    print(f"{'═' * 76}\n")
    return 0


if __name__ == '__main__':
    sys.exit(main())
