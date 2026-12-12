"""MySQL storage - the same data as the Excel tabs, in one table `products` (STORAGE=mysql in .env).

Every product of every supplier is one row: the same columns as the Excel file (FIXED_COLUMNS of core/excel.py).
DbSheet behaves exactly like excel.SupplierSheet (same methods, same "row" numbers = the row id), so the rest
of the program does not know which storage it writes to. Every add/change is committed right away.

Settings (.env):  STORAGE=mysql  MYSQL_HOST=localhost  MYSQL_PORT=3306  MYSQL_USER=...  MYSQL_PASSWORD=...
                  MYSQL_DATABASE=supplier_scraper
"""
import logging

import config
from core import excel as X

log = logging.getLogger("db")

# column name in the table for every Excel label
COLS = [(key, label) for key, label in X.FIXED_COLUMNS]
LABEL_TO_COL = {label: key for key, label in COLS}
SHORT = {"shopify_id": 64, "supplier": 40, "sku": 191, "currency": 10, "variant_count": 20, "image_count": 20,
         "weight": 40, "price": 40, "shopify_price": 40, "rrp": 40, "ean": 64, "scraped_at": 40, "synced_at": 40}


def _ddl(dialect):
    cols = []
    for key, _ in COLS:
        if key in SHORT:
            cols.append(f"`{key}` VARCHAR({SHORT[key]}) NOT NULL DEFAULT ''")
        elif key in ("url", "shopify_status", "handle"):
            cols.append(f"`{key}` VARCHAR(1000) NOT NULL DEFAULT ''")
        else:
            cols.append(f"`{key}` LONGTEXT")
    if dialect == "mysql":
        return [f"""CREATE TABLE IF NOT EXISTS products (
            `id` INT AUTO_INCREMENT PRIMARY KEY,
            {", ".join(cols)},
            `updated_at` TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
            INDEX idx_supplier (`supplier`), INDEX idx_shopify (`shopify_id`), INDEX idx_sku (`sku`)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci"""]
    return [f"CREATE TABLE IF NOT EXISTS products (`id` INTEGER PRIMARY KEY AUTOINCREMENT, {', '.join(cols)}, "
            f"`updated_at` TEXT DEFAULT CURRENT_TIMESTAMP)",
            "CREATE INDEX IF NOT EXISTS idx_supplier ON products(`supplier`)"]


class Database:
    """Small wrapper: MySQL (PyMySQL) on the server; sqlite only for tests. SQL is written with %s."""

    def __init__(self, conn=None, dialect="mysql"):
        self.dialect = dialect
        self.conn = conn or self._connect()
        for sql in _ddl(dialect):
            self.execute(sql)
        self.commit()

    @staticmethod
    def _connect():
        try:
            import pymysql
        except ImportError:
            raise SystemExit("STORAGE=mysql needs the PyMySQL package: .venv/bin/pip install -r requirements.txt")
        try:
            return pymysql.connect(host=config.MYSQL_HOST, port=config.MYSQL_PORT, user=config.MYSQL_USER,
                                   password=config.MYSQL_PASSWORD, database=config.MYSQL_DATABASE,
                                   charset="utf8mb4", autocommit=False)
        except pymysql.MySQLError as e:
            raise SystemExit(f"Cannot connect to MySQL ({e}). Check MYSQL_* in .env and that MySQL is running.")

    def execute(self, sql, params=()):
        if self.dialect != "mysql":
            sql = sql.replace("%s", "?")
        for attempt in range(2):
            try:
                cur = self.conn.cursor()
                cur.execute(sql, params)
                return cur
            except Exception as e:      # MySQL closed an idle connection: reconnect once
                if attempt == 0 and self.dialect == "mysql" and "gone away" in str(e).lower() + repr(e).lower():
                    self.conn.ping(reconnect=True)
                    continue
                raise

    def commit(self):
        self.conn.commit()

    def close(self):
        try:
            self.conn.commit()
            self.conn.close()
        except Exception:
            pass


_shared = {}


def database():
    if "db" not in _shared:
        _shared["db"] = Database()
    return _shared["db"]


class DbSheet:
    """The supplier's products in MySQL - same interface as excel.SupplierSheet."""

    def __init__(self, supplier, fresh=False, db=None):
        self.supplier = supplier
        self.db = db or database()
        self.in_backup = False
        self.backup = ""
        self.pending = 0
        self.new_tab = False
        if fresh:
            self.db.execute("DELETE FROM products WHERE supplier=%s", (supplier,))
            self.db.commit()
            log.warning("[%s] all rows of this supplier deleted from the database (--fresh)", supplier)
        names = ["id"] + [k for k, _ in COLS]
        cur = self.db.execute(f"SELECT {', '.join('`%s`' % n for n in names)} FROM products "
                              f"WHERE supplier=%s ORDER BY id", (supplier,))
        self._rows = {}     # id -> {label: value}  (kept in memory like the Excel sheet)
        for rec in cur.fetchall():
            self._rows[rec[0]] = {label: ("" if v is None else v) for (k, label), v in zip(COLS, rec[1:])}
        self._reindex()
        log.info("Database: %s - '%s' has %d products", config.MYSQL_DATABASE, supplier, self.count)

    def _reindex(self):
        self.known_urls = {d.get(X.URL_LABEL) for d in self._rows.values() if d.get(X.URL_LABEL)}
        self.known_skus = {str(d.get("SKU")).strip().lower() for d in self._rows.values()
                           if str(d.get("SKU") or "").strip()}
        self.count = len(self.known_urls)

    # ---- the same methods as excel.SupplierSheet
    def start(self):
        pass

    def is_known(self, product):
        return X.ExcelSheet.is_known(self, product)

    def _variant_skus(self):
        return X.ExcelSheet._variant_skus(self)

    def covered_by(self, product):
        return X.ExcelSheet.covered_by(self, product)

    def mark_covered_rows(self, row, product):
        return X.ExcelSheet.mark_covered_rows(self, row, product)

    def waiting_rows(self):
        return X.ExcelSheet.waiting_rows(self)

    def add(self, product):
        d = X._values(product)
        values = {k: X._cell(d.get(k)) for k, _ in COLS}
        values["supplier"] = self.supplier
        keys = list(values)
        cur = self.db.execute(f"INSERT INTO products ({', '.join('`%s`' % k for k in keys)}) "
                              f"VALUES ({', '.join(['%s'] * len(keys))})", tuple(values[k] for k in keys))
        self.db.commit()
        rid = cur.lastrowid
        self._rows[rid] = {label: values[k] for k, label in COLS}
        self.known_urls.add(product.url)
        if (product.sku or "").strip():
            self.known_skus.add(product.sku.strip().lower())
        self.count += 1
        return rid

    def rows(self):
        for rid in sorted(self._rows):
            d = self._rows[rid]
            if any(v not in (None, "") for v in d.values()):
                yield rid, dict(d)

    def row(self, r):
        return dict(self._rows.get(r, {}))

    def set(self, r, label, value, save=False):
        col = LABEL_TO_COL.get(label)
        if not col or r not in self._rows:
            return
        v = X._cell(value)
        self.db.execute(f"UPDATE products SET `{col}`=%s WHERE id=%s", (v, r))
        self.db.commit()
        self._rows[r][label] = v

    def remove_rows(self, rows):
        rows = [r for r in set(rows) if r in self._rows]
        for r in rows:
            self.db.execute("DELETE FROM products WHERE id=%s", (r,))
            del self._rows[r]
        self.db.commit()
        self._reindex()
        return len(rows)

    def flush(self):
        self.db.commit()
        return True

    def close(self):
        try:
            self.db.commit()
        except Exception as e:
            log.error("final database commit failed: %s", e)


# ---- moving data between Excel and MySQL
def import_excel(path, replace=False, db=None):
    """Copy every supplier tab of an Excel file into the database. Suppliers already in the database are
    skipped (replace=True deletes their rows first). Returns {supplier: rows imported}."""
    from openpyxl import load_workbook
    db = db or database()
    wb = load_workbook(path, read_only=True)
    done = {}
    for name in wb.sheetnames:
        if name not in config.SUPPLIERS:
            log.info("tab '%s' skipped (not a supplier)", name)
            continue
        cur = db.execute("SELECT COUNT(*) FROM products WHERE supplier=%s", (name,))
        have = cur.fetchone()[0]
        if have and not replace:
            log.warning("[%s] already has %d rows in the database - skipped (use --replace to overwrite)", name, have)
            continue
        if have:
            db.execute("DELETE FROM products WHERE supplier=%s", (name,))
        it = wb[name].iter_rows(values_only=True)
        header = [str(h) if h is not None else "" for h in next(it, [])]
        n = 0
        for rec in it:
            d = dict(zip(header, rec))
            if not any(v not in (None, "") for v in d.values()):
                continue
            values = {k: X._cell(d.get(label)) for k, label in COLS}
            values["supplier"] = name
            keys = list(values)
            db.execute(f"INSERT INTO products ({', '.join('`%s`' % k for k in keys)}) "
                       f"VALUES ({', '.join(['%s'] * len(keys))})", tuple(values[k] for k in keys))
            n += 1
        db.commit()
        done[name] = n
        log.info("[%s] %d rows copied from Excel into the database", name, n)
    return done


def export_excel(path, db=None):
    """Write every supplier's rows from the database into an Excel file (one tab per supplier)."""
    from openpyxl import Workbook
    db = db or database()
    wb = Workbook()
    wb.remove(wb.active)
    labels = [label for _, label in COLS]
    for name in config.SUPPLIERS:
        cur = db.execute(f"SELECT {', '.join('`%s`' % k for k, _ in COLS)} FROM products WHERE supplier=%s "
                         f"ORDER BY id", (name,))
        recs = cur.fetchall()
        if not recs:
            continue
        ws = wb.create_sheet(name)
        ws.append(labels)
        for c in ws[1]:
            c.font, c.fill = X.HEAD_FONT, X.HEAD_FILL
        for rec in recs:
            ws.append(["" if v is None else v for v in rec])
        ws.freeze_panes = "E2"
        log.info("[%s] %d rows exported", name, len(recs))
    if not wb.sheetnames:
        wb.create_sheet("empty")
    wb.save(path)
    return path

