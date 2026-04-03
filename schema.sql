-- ============================================================
-- DATABASE SCHEMA — Bot Auto Order Noktel
-- Jalankan otomatis saat bot pertama kali dijalankan
-- ============================================================

CREATE TABLE IF NOT EXISTS users (
    user_id         INTEGER PRIMARY KEY,
    username        TEXT    DEFAULT '',
    full_name       TEXT    DEFAULT '',
    saldo           REAL    DEFAULT 0,
    total_order     INTEGER DEFAULT 0,
    total_topup     REAL    DEFAULT 0,
    total_spend     REAL    DEFAULT 0,
    join_date       TEXT    DEFAULT (datetime('now','localtime')),
    is_banned       INTEGER DEFAULT 0
);

CREATE TABLE IF NOT EXISTS resellers (
    user_id         INTEGER PRIMARY KEY,
    username        TEXT    DEFAULT '',
    full_name       TEXT    DEFAULT '',
    added_by        INTEGER,
    join_date       TEXT    DEFAULT (datetime('now','localtime')),
    is_active       INTEGER DEFAULT 1,
    total_stok      INTEGER DEFAULT 0,
    total_sold      INTEGER DEFAULT 0,
    total_pendapatan REAL   DEFAULT 0
);

CREATE TABLE IF NOT EXISTS stok_noktel (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    reseller_id     INTEGER NOT NULL,
    negara          TEXT    NOT NULL,
    noktel_id       TEXT    NOT NULL,
    merek           TEXT    DEFAULT '',
    model           TEXT    DEFAULT '',
    jaringan        TEXT    DEFAULT '',
    kondisi         TEXT    DEFAULT 'Baru',
    garansi         TEXT    DEFAULT '',
    spek_detail     TEXT    DEFAULT '',
    harga           REAL    NOT NULL,
    stok_qty        INTEGER DEFAULT 1,
    status          TEXT    DEFAULT 'pending',
    terjual         INTEGER DEFAULT 0,
    created_at      TEXT    DEFAULT (datetime('now','localtime')),
    FOREIGN KEY (reseller_id) REFERENCES resellers(user_id)
);

CREATE TABLE IF NOT EXISTS orders (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id        TEXT    UNIQUE NOT NULL,
    user_id         INTEGER NOT NULL,
    stok_id         INTEGER NOT NULL,
    reseller_id     INTEGER NOT NULL,
    qty             INTEGER DEFAULT 1,
    harga_satuan    REAL    NOT NULL,
    total_harga     REAL    NOT NULL,
    metode_bayar    TEXT    DEFAULT 'saldo',
    status          TEXT    DEFAULT 'pending',
    created_at      TEXT    DEFAULT (datetime('now','localtime')),
    completed_at    TEXT,
    FOREIGN KEY (user_id)     REFERENCES users(user_id),
    FOREIGN KEY (stok_id)     REFERENCES stok_noktel(id),
    FOREIGN KEY (reseller_id) REFERENCES resellers(user_id)
);

CREATE TABLE IF NOT EXISTS topup (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    topup_id        TEXT    UNIQUE NOT NULL,
    user_id         INTEGER NOT NULL,
    nominal         REAL    NOT NULL,
    fee             REAL    DEFAULT 0,
    total_bayar     REAL    NOT NULL,
    metode          TEXT    DEFAULT '',
    tripay_ref      TEXT    DEFAULT '',
    tripay_url      TEXT    DEFAULT '',
    qr_string       TEXT    DEFAULT '',
    status          TEXT    DEFAULT 'pending',
    created_at      TEXT    DEFAULT (datetime('now','localtime')),
    paid_at         TEXT,
    expired_at      TEXT,
    FOREIGN KEY (user_id) REFERENCES users(user_id)
);

CREATE TABLE IF NOT EXISTS mutasi_saldo (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id         INTEGER NOT NULL,
    jenis           TEXT    NOT NULL,
    nominal         REAL    NOT NULL,
    saldo_sebelum   REAL    NOT NULL,
    saldo_sesudah   REAL    NOT NULL,
    keterangan      TEXT    DEFAULT '',
    ref_id          TEXT    DEFAULT '',
    created_at      TEXT    DEFAULT (datetime('now','localtime')),
    FOREIGN KEY (user_id) REFERENCES users(user_id)
);

CREATE TABLE IF NOT EXISTS log_notif (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id         INTEGER,
    jenis           TEXT,
    pesan           TEXT,
    sent_at         TEXT    DEFAULT (datetime('now','localtime'))
);

CREATE INDEX IF NOT EXISTS idx_stok_negara   ON stok_noktel(negara, status);
CREATE INDEX IF NOT EXISTS idx_stok_reseller ON stok_noktel(reseller_id);
CREATE INDEX IF NOT EXISTS idx_orders_user   ON orders(user_id);
CREATE INDEX IF NOT EXISTS idx_topup_user    ON topup(user_id);
CREATE INDEX IF NOT EXISTS idx_mutasi_user   ON mutasi_saldo(user_id);
