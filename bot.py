"""
╔══════════════════════════════════════════════════════════╗
║       BOT AUTO ORDER NOKTEL — v3 BUTTON EDITION         ║
║   Full inline button navigation, no command typing      ║
║   Owner-only reseller management                        ║
║   Payment: HotelMurah Manual QRIS Gateway               ║
╚══════════════════════════════════════════════════════════╝
"""

import asyncio
import hashlib
import hmac
import json
import logging
import os
import re
import sqlite3
import time
import uuid
from datetime import datetime, timedelta
from contextlib import contextmanager
from playwright.sync_api import sync_playwright

import requests
from hotelmurah_gw import (
    init_hotelmurah,
    hotelmurah_buat,
    hotelmurah_cek,
)
from telegram import (
    Bot, InlineKeyboardButton, InlineKeyboardMarkup, Update
)
from telegram.ext import (
    Application, CallbackQueryHandler, CommandHandler,
    ConversationHandler, ContextTypes, MessageHandler, filters
)

# ══════════════════════════════════════════════════════
# CONFIG
# ══════════════════════════════════════════════════════
BASE_DIR = os.path.dirname(os.path.abspath(__file__))

with open(os.path.join(BASE_DIR, "config.json"), encoding="utf-8") as f:
    CFG = json.load(f)

BOT_TOKEN        = CFG["bot"]["token"]
NAMA_BOT         = CFG["bot"]["nama"]
STOK_MINIMUM     = CFG["bot"]["stok_minimum_notif"]
REQUIRE_APPROVAL = CFG["bot"]["require_approval_stok"]
OWNER_IDS        = CFG["owner"]["user_ids"]
WAJIB_JOIN       = CFG["wajib_join"]

# ── HotelMurah Manual Gateway config ──
HM_EMAIL    = CFG["hotelmurah"]["email"]
HM_PASSWORD = CFG["hotelmurah"]["password"]
HM_NO_HP    = CFG["hotelmurah"]["no_hp_dana"]
HM_EXPIRED  = CFG["hotelmurah"].get("expired_menit", 30)

# Alias agar sisa kode tidak perlu banyak berubah
PAKASIR_EXPIRED = HM_EXPIRED

MINIMAL_TOPUP    = CFG["saldo"]["minimal_topup"]
MAKSIMAL_TOPUP   = CFG["saldo"]["maksimal_topup"]
NOMINAL_CEPAT    = CFG["saldo"]["nominal_cepat"]

DB_PATH          = os.path.join(BASE_DIR, CFG["database"]["path"])
SCHEMA_PATH      = os.path.join(BASE_DIR, "schema.sql")

BANNER           = CFG.get("banner", {})
BANNER_START     = BANNER.get("start",   "")
BANNER_TOPUP     = BANNER.get("topup",   "")
BANNER_KATALOG   = BANNER.get("katalog", "")

logging.basicConfig(format="%(asctime)s | %(levelname)s | %(message)s", level=logging.INFO)
log = logging.getLogger("noktel_bot")

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# ══════════════════════════════════════════════════════
# CONVERSATION STATES
# ══════════════════════════════════════════════════════
(
    S_KAT_NEGARA, S_KAT_ID, S_KAT_BELI, S_KAT_QTY, S_KAT_KONFIRM,
    S_TU_NOMINAL, S_TU_KONFIRM,
    S_RS_NEGARA, S_RS_ID, S_RS_SPEK, S_RS_HARGA, S_RS_QTY, S_RS_KONFIRM,
    S_OW_NEGARA, S_OW_ID, S_OW_SPEK, S_OW_HARGA, S_OW_QTY, S_OW_KONFIRM,
    S_OW_SALDO_UID, S_OW_SALDO_NOM,
    S_OW_RS_UID, S_OW_RS_NAMA,
    S_OW_HAPUSSTOK,
    S_RS_HAPUSSTOK,
) = range(25)

# ══════════════════════════════════════════════════════
# DATABASE
# ══════════════════════════════════════════════════════

@contextmanager
def db():
    conn = sqlite3.connect(DB_PATH, check_same_thread=False, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db():
    with open(SCHEMA_PATH, encoding="utf-8") as f:
        sql = f.read()
    with db() as c:
        c.executescript(sql)
    log.info("Database siap.")


# ── User ──────────────────────────────────────────────
def user_upsert(uid, uname, fname):
    with db() as c:
        c.execute("""
            INSERT INTO users(user_id,username,full_name) VALUES(?,?,?)
            ON CONFLICT(user_id) DO UPDATE
            SET username=excluded.username, full_name=excluded.full_name
        """, (uid, uname or "", fname or ""))


def user_get(uid):
    with db() as c:
        r = c.execute("SELECT * FROM users WHERE user_id=?", (uid,)).fetchone()
        return dict(r) if r else None


def user_saldo(uid) -> float:
    u = user_get(uid)
    return u["saldo"] if u else 0.0


def user_tambah_saldo(uid, nominal, ket="", ref=""):
    with db() as c:
        c.execute("BEGIN IMMEDIATE")
        row = c.execute("SELECT saldo FROM users WHERE user_id=?", (uid,)).fetchone()
        sblm = row["saldo"] if row else 0
        c.execute("UPDATE users SET saldo=saldo+?, total_topup=total_topup+? WHERE user_id=?", (nominal, nominal, uid))
        c.execute("""INSERT INTO mutasi_saldo(user_id,jenis,nominal,saldo_sebelum,saldo_sesudah,keterangan,ref_id)
                     VALUES(?,?,?,?,?,?,?)""", (uid, "kredit", nominal, sblm, sblm+nominal, ket, ref))


def user_mutasi(uid, limit=8):
    with db() as c:
        rows = c.execute("SELECT * FROM mutasi_saldo WHERE user_id=? ORDER BY id DESC LIMIT ?", (uid, limit)).fetchall()
        return [dict(r) for r in rows]


def user_all_ids():
    with db() as c:
        return [r["user_id"] for r in c.execute("SELECT user_id FROM users WHERE is_banned=0").fetchall()]


def user_is_banned(uid):
    u = user_get(uid)
    return u and u["is_banned"] == 1


def user_search(query):
    with db() as c:
        try:
            uid = int(query)
            r = c.execute("SELECT * FROM users WHERE user_id=?", (uid,)).fetchone()
            if r: return dict(r)
        except ValueError:
            pass
        uname = query.lstrip("@")
        r = c.execute("SELECT * FROM users WHERE username=?", (uname,)).fetchone()
        return dict(r) if r else None


# ── Reseller ──────────────────────────────────────────
def rs_tambah(uid, uname, fname, added_by):
    with db() as c:
        c.execute("""INSERT OR IGNORE INTO resellers(user_id,username,full_name,added_by)
                     VALUES(?,?,?,?)""", (uid, uname or "", fname or "", added_by))


def rs_is(uid):
    with db() as c:
        return c.execute("SELECT 1 FROM resellers WHERE user_id=? AND is_active=1", (uid,)).fetchone() is not None


def rs_hapus(uid):
    with db() as c:
        c.execute("UPDATE resellers SET is_active=0 WHERE user_id=?", (uid,))


def rs_all():
    with db() as c:
        rows = c.execute("SELECT * FROM resellers WHERE is_active=1 ORDER BY join_date DESC").fetchall()
        return [dict(r) for r in rows]


# ── Stok ──────────────────────────────────────────────
def stok_tambah(rs_id, negara, nid, merek, model, jaringan, kondisi, garansi, spek, harga, qty, status):
    with db() as c:
        cur = c.execute("""INSERT INTO stok_noktel(reseller_id,negara,noktel_id,merek,model,jaringan,kondisi,garansi,spek_detail,harga,stok_qty,status)
                           VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (rs_id, negara, nid, merek, model, jaringan, kondisi, garansi, spek, harga, qty, status))
        c.execute("UPDATE resellers SET total_stok=total_stok+? WHERE user_id=?", (qty, rs_id))
        return cur.lastrowid


def stok_negara_list():
    with db() as c:
        rows = c.execute("SELECT DISTINCT negara FROM stok_noktel WHERE status='aktif' AND stok_qty>0 ORDER BY negara").fetchall()
        return [r["negara"] for r in rows]


def stok_id_by_negara(negara):
    with db() as c:
        rows = c.execute("SELECT DISTINCT noktel_id FROM stok_noktel WHERE negara=? AND status='aktif' AND stok_qty>0 ORDER BY noktel_id", (negara,)).fetchall()
        return [r["noktel_id"] for r in rows]


def stok_list(negara, nid):
    with db() as c:
        rows = c.execute("""SELECT s.* FROM stok_noktel s
                            WHERE s.negara=? AND s.noktel_id=? AND s.status='aktif' AND s.stok_qty>0
                            ORDER BY s.harga ASC""", (negara, nid)).fetchall()
        return [dict(r) for r in rows]


def stok_get(sid):
    with db() as c:
        r = c.execute("SELECT * FROM stok_noktel WHERE id=?", (sid,)).fetchone()
        return dict(r) if r else None


def stok_set_status(sid, status):
    with db() as c:
        c.execute("UPDATE stok_noktel SET status=? WHERE id=?", (status, sid))


def stok_rs(rs_id):
    with db() as c:
        rows = c.execute("SELECT * FROM stok_noktel WHERE reseller_id=? ORDER BY created_at DESC", (rs_id,)).fetchall()
        return [dict(r) for r in rows]


def stok_hapus(sid, rs_id):
    with db() as c:
        c.execute("DELETE FROM stok_noktel WHERE id=? AND reseller_id=?", (sid, rs_id))


def stok_pending():
    with db() as c:
        rows = c.execute("""SELECT s.*, r.full_name as rs_nama FROM stok_noktel s
                            LEFT JOIN resellers r ON s.reseller_id=r.user_id
                            WHERE s.status='pending' ORDER BY s.created_at DESC""").fetchall()
        return [dict(r) for r in rows]


def stok_total_aktif():
    with db() as c:
        return c.execute("SELECT SUM(stok_qty) as s FROM stok_noktel WHERE status='aktif'").fetchone()["s"] or 0


# ── Order ─────────────────────────────────────────────
def order_buat_atomic(oid, uid, sid, rs_id, qty, harga, total, metode) -> bool:
    with db() as c:
        c.execute("BEGIN IMMEDIATE")
        sal = c.execute("SELECT saldo FROM users WHERE user_id=?", (uid,)).fetchone()
        if not sal or sal["saldo"] < total: return False
        stk = c.execute("SELECT stok_qty, status FROM stok_noktel WHERE id=?", (sid,)).fetchone()
        if not stk or stk["stok_qty"] < qty or stk["status"] != "aktif": return False
        c.execute("UPDATE stok_noktel SET stok_qty=stok_qty-?, terjual=terjual+? WHERE id=?", (qty, qty, sid))
        sisa = c.execute("SELECT stok_qty FROM stok_noktel WHERE id=?", (sid,)).fetchone()["stok_qty"]
        if sisa <= 0:
            c.execute("UPDATE stok_noktel SET status='habis' WHERE id=?", (sid,))
        c.execute("""INSERT INTO orders(order_id,user_id,stok_id,reseller_id,qty,harga_satuan,total_harga,metode_bayar,status,completed_at)
                     VALUES(?,?,?,?,?,?,?,?,'selesai',datetime('now','localtime'))""",
                  (oid, uid, sid, rs_id, qty, harga, total, metode))
        sblm = sal["saldo"]
        c.execute("UPDATE users SET saldo=saldo-?, total_spend=total_spend+?, total_order=total_order+1 WHERE user_id=?",
                  (total, total, uid))
        c.execute("""INSERT INTO mutasi_saldo(user_id,jenis,nominal,saldo_sebelum,saldo_sesudah,keterangan,ref_id)
                     VALUES(?,?,?,?,?,?,?)""", (uid, "debit", total, sblm, sblm-total, f"Order {oid}", oid))
        return True


def order_riwayat(uid, limit=10):
    with db() as c:
        rows = c.execute("""SELECT o.*, s.merek, s.model, s.negara, s.noktel_id
                            FROM orders o LEFT JOIN stok_noktel s ON o.stok_id=s.id
                            WHERE o.user_id=? ORDER BY o.created_at DESC LIMIT ?""", (uid, limit)).fetchall()
        return [dict(r) for r in rows]


def order_count_selesai():
    with db() as c:
        return c.execute("SELECT COUNT(*) as n FROM orders WHERE status='selesai'").fetchone()["n"]


# ── Top Up ────────────────────────────────────────────
def topup_buat(tid, uid, nominal, metode, ref_url, expired_at):
    with db() as c:
        c.execute("""INSERT INTO topup(topup_id,user_id,nominal,fee,total_bayar,metode,tripay_ref,tripay_url,expired_at)
                     VALUES(?,?,?,0,?,?,?,?,?)""", (tid, uid, nominal, nominal, metode, "", ref_url, expired_at))


def topup_get(tid):
    with db() as c:
        r = c.execute("SELECT * FROM topup WHERE topup_id=?", (tid,)).fetchone()
        return dict(r) if r else None


def topup_selesai_atomic(tid) -> bool:
    with db() as c:
        c.execute("BEGIN IMMEDIATE")
        row = c.execute("SELECT user_id, nominal, status, metode FROM topup WHERE topup_id=?", (tid,)).fetchone()
        if not row or row["status"] == "berhasil": return False
        uid, nominal, metode = row["user_id"], row["nominal"], row["metode"]
        c.execute("UPDATE topup SET status='berhasil', paid_at=datetime('now','localtime') WHERE topup_id=?", (tid,))
        sal = c.execute("SELECT saldo FROM users WHERE user_id=?", (uid,)).fetchone()
        sblm = sal["saldo"] if sal else 0
        c.execute("UPDATE users SET saldo=saldo+?, total_topup=total_topup+? WHERE user_id=?", (nominal, nominal, uid))
        c.execute("""INSERT INTO mutasi_saldo(user_id,jenis,nominal,saldo_sebelum,saldo_sesudah,keterangan,ref_id)
                     VALUES(?,?,?,?,?,?,?)""", (uid, "kredit", nominal, sblm, sblm+nominal, f"Top Up {metode}", tid))
        return True


def topup_history(uid, limit=10):
    with db() as c:
        rows = c.execute("SELECT * FROM topup WHERE user_id=? ORDER BY id DESC LIMIT ?", (uid, limit)).fetchall()
        return [dict(r) for r in rows]


# ── Statistik ─────────────────────────────────────────
def stat_global():
    with db() as c:
        return {
            "order":   c.execute("SELECT COUNT(*) as n FROM orders").fetchone()["n"],
            "selesai": c.execute("SELECT COUNT(*) as n FROM orders WHERE status='selesai'").fetchone()["n"],
            "omzet":   c.execute("SELECT SUM(total_harga) as s FROM orders WHERE status='selesai'").fetchone()["s"] or 0,
            "user":    c.execute("SELECT COUNT(*) as n FROM users").fetchone()["n"],
            "reseller":c.execute("SELECT COUNT(*) as n FROM resellers WHERE is_active=1").fetchone()["n"],
            "stok":    c.execute("SELECT SUM(stok_qty) as s FROM stok_noktel WHERE status='aktif'").fetchone()["s"] or 0,
            "topup":   c.execute("SELECT SUM(nominal) as s FROM topup WHERE status='berhasil'").fetchone()["s"] or 0,
            "pending": c.execute("SELECT COUNT(*) as n FROM stok_noktel WHERE status='pending'").fetchone()["n"],
        }


# ══════════════════════════════════════════════════════
# PAKASIR PAYMENT GATEWAY
# ══════════════════════════════════════════════════════

# ── Wrapper: HotelMurah → interface sama seperti Pakasir dulu ──
# Dipanggil dari tu_proses & proses_cek_topup, tidak perlu ubah banyak

# Simpan mapping: topup_id bot → order_id hotelmurah & bytes QR
_hm_orders: dict = {}   # {topup_id: {"hm_order_id": str, "qr_bytes": bytes, "total_bayar": int}}


def pakasir_buat(topup_id: str, nominal: int, nama: str = "", email: str = "") -> dict:
    """
    Wrapper: buat order top up DANA di hotelmurah.com.
    Return interface sama seperti versi Pakasir supaya sisa kode tidak berubah banyak.
    QR bytes disimpan di _hm_orders[topup_id] untuk dikirim ke Telegram.
    """
    hasil = hotelmurah_buat(topup_id, int(nominal))
    if not hasil["ok"]:
        return {"ok": False, "msg": hasil["msg"]}

    # Simpan data order untuk polling & pengiriman QR
    _hm_orders[topup_id] = {
        "hm_order_id": hasil["order_id"],
        "qr_bytes":    hasil["qr_bytes"],
        "total_bayar": hasil["total_bayar"],
    }

    return {
        "ok":      True,
        "pay_url": hasil.get("pay_url", ""),
        "ref":     hasil["order_id"],
        # Flag khusus: bot akan kirim foto QR, bukan URL
        "has_qr":  True,
        "total_bayar": hasil["total_bayar"],
    }


def pakasir_cek(topup_id: str) -> dict:
    """
    Wrapper: cek status order di hotelmurah.com.
    """
    order_data = _hm_orders.get(topup_id)
    if not order_data:
        return {"ok": False, "msg": "Order tidak ditemukan di cache"}

    return hotelmurah_cek(order_data["hm_order_id"])


# ══════════════════════════════════════════════════════
# HELPERS
# ══════════════════════════════════════════════════════

def gen_id(prefix="NKT"):
    return f"{prefix}-{str(uuid.uuid4())[:8].upper()}"


def rp(n):
    return f"Rp {int(n):,}".replace(",", ".")


def tgl(s):
    try: return s[:16]
    except: return str(s)


def is_owner(uid): return uid in OWNER_IDS
def is_reseller(uid): return rs_is(uid)


async def cek_join(bot, uid):
    belum = []
    for ch in WAJIB_JOIN:
        try:
            m = await bot.get_chat_member(ch["id"], uid)
            if m.status in ["left", "kicked", "banned"]: belum.append(ch)
        except: belum.append(ch)
    return len(belum) == 0, belum


async def send(target, teks, kb=None, banner=None, mode="Markdown"):
    """Kirim pesan baru — pakai foto jika ada banner, fallback ke teks."""
    kwargs = dict(parse_mode=mode, reply_markup=kb)
    if banner and banner.startswith("http"):
        try:
            if hasattr(target, "reply_photo"):
                await target.reply_photo(photo=banner, caption=teks, **kwargs); return
            else:
                await target.answer()
                await target.message.reply_photo(photo=banner, caption=teks, **kwargs); return
        except: pass
    if hasattr(target, "reply_text"):
        await target.reply_text(teks, **kwargs)
    else:
        await target.message.reply_text(teks, **kwargs)


async def edit(q, teks, kb=None, mode="Markdown"):
    """Edit pesan yang sudah ada — coba caption dulu, fallback ke text."""
    kwargs = dict(parse_mode=mode, reply_markup=kb)
    try: await q.edit_message_caption(caption=teks, **kwargs)
    except:
        try: await q.edit_message_text(teks, **kwargs)
        except: pass


def fmt_stok_card(s, n):
    ikon = "🟢" if "baru" in s.get("kondisi","").lower() else "🟡"
    return (
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"*{n}. {s['merek']} {s['model']}*\n"
        f"🌍 `{s['negara']}`  •  🔢 `{s['noktel_id']}`\n"
        f"📡 {s['jaringan']}  •  {ikon} {s['kondisi']}  •  🛡️ {s['garansi']}\n"
        f"📋 _{s['spek_detail']}_\n"
        f"📦 Stok: *{s['stok_qty']}* unit  •  💰 *{rp(s['harga'])}* / unit\n"
    )


# ══════════════════════════════════════════════════════
# KEYBOARD BUILDERS
# ══════════════════════════════════════════════════════

def kb_main(uid):
    if is_owner(uid):
        return InlineKeyboardMarkup([
            [InlineKeyboardButton("🛒 Katalog",       callback_data="go_katalog"),
             InlineKeyboardButton("💳 Top Up",        callback_data="go_topup")],
            [InlineKeyboardButton("💰 Saldo & Mutasi", callback_data="go_saldo"),
             InlineKeyboardButton("📜 Riwayat Order", callback_data="go_riwayat")],
            [InlineKeyboardButton("👑 Panel Owner",   callback_data="go_owner"),
             InlineKeyboardButton("❓ Bantuan",        callback_data="go_bantuan")],
        ])
    elif is_reseller(uid):
        return InlineKeyboardMarkup([
            [InlineKeyboardButton("🛒 Katalog",         callback_data="go_katalog"),
             InlineKeyboardButton("💳 Top Up",          callback_data="go_topup")],
            [InlineKeyboardButton("💰 Saldo & Mutasi",   callback_data="go_saldo"),
             InlineKeyboardButton("📜 Riwayat Order",   callback_data="go_riwayat")],
            [InlineKeyboardButton("🤝 Panel Reseller",  callback_data="go_reseller"),
             InlineKeyboardButton("❓ Bantuan",          callback_data="go_bantuan")],
        ])
    else:
        return InlineKeyboardMarkup([
            [InlineKeyboardButton("🛒 Katalog",         callback_data="go_katalog"),
             InlineKeyboardButton("💳 Top Up",          callback_data="go_topup")],
            [InlineKeyboardButton("💰 Saldo & Mutasi",   callback_data="go_saldo"),
             InlineKeyboardButton("📜 Riwayat Order",   callback_data="go_riwayat")],
            [InlineKeyboardButton("❓ Bantuan",          callback_data="go_bantuan")],
        ])


def kb_back_main():
    return InlineKeyboardMarkup([[InlineKeyboardButton("🏠 Menu Utama", callback_data="go_main")]])


# ══════════════════════════════════════════════════════
# /start & MAIN MENU
# ══════════════════════════════════════════════════════

async def cmd_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    u = update.effective_user
    user_upsert(u.id, u.username, u.full_name)
    if user_is_banned(u.id):
        await update.message.reply_text("🚫 Akun kamu diblokir."); return

    ok, belum = await cek_join(ctx.bot, u.id)
    if not ok and WAJIB_JOIN:
        kb = [[InlineKeyboardButton(f"➡️ Join {c['nama']}", url=f"https://t.me/{c['id'].lstrip('@')}")] for c in belum]
        kb.append([InlineKeyboardButton("✅ Sudah Join", callback_data="cek_join")])
        await update.message.reply_text(
            f"👋 Halo *{u.first_name}*!\n\nKamu harus join channel berikut dulu:\n"
            + "\n".join(f"• {c['nama']}" for c in belum),
            reply_markup=InlineKeyboardMarkup(kb), parse_mode="Markdown"); return

    await kirim_menu_utama(update.message, u)


async def kirim_menu_utama(target, user):
    uid   = user.id
    data  = user_get(uid) or {}
    saldo = data.get("saldo", 0)
    tord  = data.get("total_order", 0)
    ttop  = data.get("total_topup", 0)
    jdate = data.get("join_date", "-")[:10]

    if is_owner(uid):      role = "👑 OWNER"
    elif is_reseller(uid): role = "🤝 Reseller"
    else:                  role = "👤 Member"

    stok_avail = stok_total_aktif()
    sold_total = order_count_selesai()

    teks = (
        f"╔══════════════════════╗\n"
        f"║   🏪 *{NAMA_BOT}*\n"
        f"╚══════════════════════╝\n\n"
        f"👋 Halo, *{user.full_name}*!\n\n"
        f"┌──────────────────────\n"
        f"│ 🆔 User ID   : `{uid}`\n"
        f"│ 📛 Username  : @{user.username or '-'}\n"
        f"│ 🏷️ Role      : *{role}*\n"
        f"│ 📅 Bergabung : {jdate}\n"
        f"└──────────────────────\n\n"
        f"💳 *Saldo*        : *{rp(saldo)}*\n"
        f"🛒 Total Order   : {tord}x transaksi\n"
        f"💰 Total Top Up  : {rp(ttop)}\n\n"
        f"┌──────────────────────\n"
        f"│ 📦 Stok Tersedia : {stok_avail} unit\n"
        f"│ ✅ Order Selesai : {sold_total} transaksi\n"
        f"└──────────────────────\n\n"
        f"_Pilih menu di bawah_ 👇"
    )
    await send(target, teks, kb_main(uid), BANNER_START)


async def cb_cek_join(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query; await q.answer()
    ok, belum = await cek_join(ctx.bot, q.from_user.id)
    if not ok:
        kb = [[InlineKeyboardButton(f"➡️ Join {c['nama']}", url=f"https://t.me/{c['id'].lstrip('@')}")] for c in belum]
        kb.append([InlineKeyboardButton("✅ Sudah Join", callback_data="cek_join")])
        await edit(q, f"❌ Masih belum join: {', '.join(c['nama'] for c in belum)}", InlineKeyboardMarkup(kb)); return
    await q.edit_message_text("✅ Berhasil! Ketik /start")


# ══════════════════════════════════════════════════════
# GO_ CALLBACKS — navigasi dari tombol menu utama
# ══════════════════════════════════════════════════════

async def cb_go(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query; await q.answer()
    uid  = q.from_user.id
    dest = q.data

    if dest == "go_main":
        user_upsert(uid, q.from_user.username, q.from_user.full_name)
        # Edit pesan yang ada menjadi menu utama
        data  = user_get(uid) or {}
        saldo = data.get("saldo", 0)
        tord  = data.get("total_order", 0)
        ttop  = data.get("total_topup", 0)
        jdate = data.get("join_date", "-")[:10]
        if is_owner(uid):      role = "👑 OWNER"
        elif is_reseller(uid): role = "🤝 Reseller"
        else:                  role = "👤 Member"
        teks = (
            f"╔══════════════════════╗\n"
            f"║   🏪 *{NAMA_BOT}*\n"
            f"╚══════════════════════╝\n\n"
            f"👋 Halo, *{q.from_user.full_name}*!\n\n"
            f"┌──────────────────────\n"
            f"│ 🆔 User ID   : `{uid}`\n"
            f"│ 📛 Username  : @{q.from_user.username or '-'}\n"
            f"│ 🏷️ Role      : *{role}*\n"
            f"│ 📅 Bergabung : {jdate}\n"
            f"└──────────────────────\n\n"
            f"💳 *Saldo*        : *{rp(saldo)}*\n"
            f"🛒 Total Order   : {tord}x transaksi\n"
            f"💰 Total Top Up  : {rp(ttop)}\n\n"
            f"┌──────────────────────\n"
            f"│ 📦 Stok Tersedia : {stok_total_aktif()} unit\n"
            f"│ ✅ Order Selesai : {order_count_selesai()} transaksi\n"
            f"└──────────────────────\n\n"
            f"_Pilih menu di bawah_ 👇"
        )
        await edit(q, teks, kb_main(uid))

    elif dest == "go_saldo":
        await tampil_saldo(q, q.from_user)

    elif dest == "go_riwayat":
        await tampil_riwayat(q, q.from_user)

    elif dest == "go_bantuan":
        await tampil_bantuan(q, uid)

    elif dest == "go_katalog":
        await tampil_katalog_negara(q, q.from_user)

    elif dest == "go_topup":
        await tampil_topup_menu(q, q.from_user)

    elif dest == "go_owner":
        if not is_owner(uid): await q.answer("❌ Hanya owner.", show_alert=True); return
        await tampil_panel_owner_edit(q, uid)

    elif dest == "go_reseller":
        if not is_reseller(uid) and not is_owner(uid): await q.answer("❌ Bukan reseller.", show_alert=True); return
        await tampil_panel_reseller_edit(q, q.from_user)


# ══════════════════════════════════════════════════════
# SALDO
# ══════════════════════════════════════════════════════

async def tampil_saldo(q, user):
    uid  = user.id
    data = user_get(uid) or {}
    saldo = data.get("saldo", 0)
    mutasi = user_mutasi(uid, 8)

    teks = (
        f"╔══════════════════════╗\n"
        f"║    💰 *INFO SALDO*   ║\n"
        f"╚══════════════════════╝\n\n"
        f"👤 *{user.full_name}*  •  `{uid}`\n\n"
        f"💳 *Saldo Aktif:*\n"
        f"┌──────────────────────\n"
        f"│  *{rp(saldo)}*\n"
        f"└──────────────────────\n\n"
        f"📊 *Statistik:*\n"
        f"├ 🛒 Total Order   : {data.get('total_order',0)}x\n"
        f"├ 💸 Total Belanja : {rp(data.get('total_spend',0))}\n"
        f"└ 💰 Total Top Up  : {rp(data.get('total_topup',0))}\n\n"
    )
    if mutasi:
        teks += "📋 *8 Mutasi Terakhir:*\n─────────────────────\n"
        for m in mutasi:
            ikn = "🟢 +" if m["jenis"] == "kredit" else "🔴 -"
            teks += f"{ikn}{rp(m['nominal'])}  _{m['keterangan'] or m['jenis']}_\n   `{tgl(m['created_at'])}`\n"

    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("💳 Top Up Sekarang", callback_data="go_topup")],
        [InlineKeyboardButton("📜 Riwayat Top Up",  callback_data="go_riwayattopup")],
        [InlineKeyboardButton("🏠 Menu Utama",      callback_data="go_main")],
    ])
    await edit(q, teks, kb)


async def tampil_riwayat(q, user):
    riwayat = order_riwayat(user.id)
    if not riwayat:
        await edit(q, "📜 Belum ada riwayat order.\n\nBelanja dulu di menu *Katalog*! 👇",
                   InlineKeyboardMarkup([[InlineKeyboardButton("🛒 Ke Katalog", callback_data="go_katalog"),
                                          InlineKeyboardButton("🏠 Menu Utama", callback_data="go_main")]])); return
    ikon = {"selesai": "✅", "pending": "⏳", "dibatalkan": "❌"}
    teks = f"📜 *Riwayat Order — {user.full_name}*\n\n"
    for o in riwayat:
        teks += (f"{ikon.get(o['status'],'❓')} `{o['order_id']}`\n"
                 f"   📱 {o.get('merek','-')} {o.get('model','-')} ×{o.get('qty',1)}\n"
                 f"   💰 {rp(o['total_harga'])} | {o['status']} | {tgl(o['created_at'])}\n\n")
    await edit(q, teks, InlineKeyboardMarkup([[InlineKeyboardButton("🏠 Menu Utama", callback_data="go_main")]]))


async def cb_riwayat_topup(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query; await q.answer()
    uid = q.from_user.id
    hist = topup_history(uid)
    if not hist:
        await edit(q, "💳 Belum ada riwayat top up.",
                   InlineKeyboardMarkup([[InlineKeyboardButton("🏠 Menu Utama", callback_data="go_main")]])); return
    ikon = {"berhasil": "✅", "pending": "⏳", "gagal": "❌", "expired": "⌛"}
    teks = "💳 *Riwayat Top Up*\n\n"
    for t in hist:
        teks += f"{ikon.get(t['status'],'❓')} `{t['topup_id']}`\n   {rp(t['nominal'])} | {t['metode']} | {t['status']} | {tgl(t['created_at'])}\n\n"
    await edit(q, teks, InlineKeyboardMarkup([[InlineKeyboardButton("🏠 Menu Utama", callback_data="go_main")]]))


# ══════════════════════════════════════════════════════
# TOP UP — semua via edit pesan, tidak buat pesan baru
# ══════════════════════════════════════════════════════

async def tampil_topup_menu(q, user):
    """Tampilkan menu top up — EDIT pesan yang sudah ada."""
    saldo = user_saldo(user.id)
    kb = []; row = []
    for n in NOMINAL_CEPAT:
        row.append(InlineKeyboardButton(rp(n), callback_data=f"tupick_{n}"))
        if len(row) == 3: kb.append(row); row = []
    if row: kb.append(row)
    kb.append([InlineKeyboardButton("✏️ Nominal Lain",   callback_data="tupick_custom")])
    kb.append([InlineKeyboardButton("📜 Riwayat Top Up", callback_data="go_riwayattopup")])
    kb.append([InlineKeyboardButton("🏠 Menu Utama",     callback_data="go_main")])

    teks = (
        f"╔══════════════════════╗\n"
        f"║     💳 *TOP UP*      ║\n"
        f"╚══════════════════════╝\n\n"
        f"👤 *{user.full_name}*  •  `{user.id}`\n"
        f"💰 Saldo Sekarang : *{rp(saldo)}*\n\n"
        f"📌 Min: *{rp(MINIMAL_TOPUP)}*  •  Max: *{rp(MAKSIMAL_TOPUP)}*\n\n"
        f"💳 Metode: *QRIS DANA* (via HotelMurah)\n\n"
        f"🔽 Pilih nominal atau ketik sendiri:"
    )
    await edit(q, teks, InlineKeyboardMarkup(kb))


async def cmd_topup(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    u = update.effective_user; user_upsert(u.id, u.username, u.full_name)
    # Dari command → kirim pesan baru lalu lanjut flow
    saldo = user_saldo(u.id)
    kb = []; row = []
    for n in NOMINAL_CEPAT:
        row.append(InlineKeyboardButton(rp(n), callback_data=f"tupick_{n}"))
        if len(row) == 3: kb.append(row); row = []
    if row: kb.append(row)
    kb.append([InlineKeyboardButton("✏️ Nominal Lain",   callback_data="tupick_custom")])
    kb.append([InlineKeyboardButton("🏠 Menu Utama",     callback_data="go_main")])
    teks = (
        f"╔══════════════════════╗\n"
        f"║     💳 *TOP UP*      ║\n"
        f"╚══════════════════════╝\n\n"
        f"💰 Saldo: *{rp(saldo)}*\n"
        f"📌 Min: *{rp(MINIMAL_TOPUP)}*  •  Max: *{rp(MAKSIMAL_TOPUP)}*\n"
        f"💳 Metode: *QRIS DANA* (via HotelMurah)\n\n"
        f"Pilih nominal:"
    )
    await update.message.reply_text(teks, reply_markup=InlineKeyboardMarkup(kb), parse_mode="Markdown")
    return S_TU_NOMINAL


async def tu_pick(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query; await q.answer()
    if q.data == "tupick_custom":
        await edit(q,
            f"✏️ *Masukkan nominal top up:*\n\n"
            f"Min: *{rp(MINIMAL_TOPUP)}*  •  Max: *{rp(MAKSIMAL_TOPUP)}*\n\n"
            f"Contoh: `50000`\n\n_Ketik angka lalu kirim_",
            InlineKeyboardMarkup([[InlineKeyboardButton("❌ Batal", callback_data="tu_batal")]]))
        return S_TU_NOMINAL

    try: nominal = int(q.data.replace("tupick_", ""))
    except: return ConversationHandler.END
    ctx.user_data["tu_nominal"] = nominal
    return await tu_konfirmasi_edit(q, nominal, q.from_user)


async def tu_input_manual(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    teks = update.message.text.strip().replace(".", "").replace(",", "")
    try:
        nominal = int(teks)
        if not (MINIMAL_TOPUP <= nominal <= MAKSIMAL_TOPUP): raise ValueError
    except ValueError:
        await update.message.reply_text(
            f"❌ Nominal tidak valid.\nHarus antara *{rp(MINIMAL_TOPUP)}* — *{rp(MAKSIMAL_TOPUP)}*\n\nCoba lagi:",
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("❌ Batal", callback_data="tu_batal")]]))
        return S_TU_NOMINAL
    ctx.user_data["tu_nominal"] = nominal
    # Kirim konfirmasi sebagai pesan baru (karena sebelumnya user ketik teks)
    saldo = user_saldo(update.effective_user.id)
    u = update.effective_user
    teks_konfirm = (
        f"╔══════════════════════╗\n"
        f"║ ✅ *KONFIRMASI TOP UP* ║\n"
        f"╚══════════════════════╝\n\n"
        f"👤 *{u.full_name}*  •  `{u.id}`\n"
        f"💰 Saldo Sekarang : *{rp(saldo)}*\n\n"
        f"─────────────────────\n"
        f"💳 Nominal     : *{rp(nominal)}*\n"
        f"🔧 Metode      : *QRIS DANA*\n"
        f"   (QRIS / VA / E-Wallet)\n"
        f"⏰ Kadaluarsa  : {HM_EXPIRED} menit\n"
        f"─────────────────────\n\n"
        f"Lanjut bayar?"
    )
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("✅ Lanjut Bayar", callback_data="tu_proses")],
        [InlineKeyboardButton("❌ Batal",        callback_data="tu_batal")],
    ])
    await update.message.reply_text(teks_konfirm, reply_markup=kb, parse_mode="Markdown")
    return S_TU_KONFIRM


async def tu_konfirmasi_edit(q, nominal, user):
    """Konfirmasi top up via EDIT pesan."""
    saldo = user_saldo(user.id)
    teks = (
        f"╔══════════════════════╗\n"
        f"║ ✅ *KONFIRMASI TOP UP* ║\n"
        f"╚══════════════════════╝\n\n"
        f"👤 *{user.full_name}*  •  `{user.id}`\n"
        f"💰 Saldo Sekarang : *{rp(saldo)}*\n\n"
        f"─────────────────────\n"
        f"💳 Nominal     : *{rp(nominal)}*\n"
        f"🔧 Metode      : *QRIS DANA*\n"
        f"   (QRIS / VA / E-Wallet)\n"
        f"⏰ Kadaluarsa  : {HM_EXPIRED} menit\n"
        f"─────────────────────\n\n"
        f"Lanjut bayar?"
    )
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("✅ Lanjut Bayar", callback_data="tu_proses")],
        [InlineKeyboardButton("❌ Batal",        callback_data="tu_batal")],
    ])
    await edit(q, teks, kb)
    return S_TU_KONFIRM


async def tu_proses(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query; await q.answer()
    if q.data == "tu_batal":
        await edit(q, "❌ Top up dibatalkan.",
                   InlineKeyboardMarkup([[InlineKeyboardButton("🏠 Menu Utama", callback_data="go_main")]]))
        ctx.user_data.clear(); return ConversationHandler.END

    u = q.from_user
    nominal = ctx.user_data.get("tu_nominal", 0)
    if not nominal:
        await edit(q, "❌ Sesi habis. Silakan mulai top up lagi.",
                   InlineKeyboardMarkup([[InlineKeyboardButton("💳 Top Up Lagi", callback_data="go_topup")]]))
        return ConversationHandler.END

    await edit(q, "⏳ *Membuat tagihan...*\n\nSedang login & buat order DANA di HotelMurah 🙏")

    topup_id = gen_id("TU")
    # Jalankan di thread agar tidak block event loop (requests bersifat sinkron)
    loop = asyncio.get_event_loop()
    hasil = await loop.run_in_executor(
        None,
        lambda: pakasir_buat(topup_id, int(nominal), u.full_name or u.username or "User")
    )

    if not hasil["ok"]:
        await edit(q,
            f"❌ *Gagal membuat tagihan!*\n\nError: `{hasil['msg']}`\n\nCoba lagi atau hubungi admin.",
            InlineKeyboardMarkup([
                [InlineKeyboardButton("🔄 Coba Lagi", callback_data="go_topup")],
                [InlineKeyboardButton("🏠 Menu Utama", callback_data="go_main")],
            ]))
        return ConversationHandler.END

    exp = datetime.now() + timedelta(minutes=HM_EXPIRED)
    total_bayar = hasil.get("total_bayar", nominal + 1000)
    topup_buat(topup_id, u.id, nominal, "HotelMurah-QRIS", hasil.get("pay_url", ""),
               exp.strftime("%Y-%m-%d %H:%M:%S"))

    kb_list = [
        [InlineKeyboardButton("🔄 Cek Status Pembayaran", callback_data=f"cektopup_{topup_id}")],
        [InlineKeyboardButton("💳 Top Up Lagi", callback_data="go_topup"),
         InlineKeyboardButton("🏠 Menu Utama",  callback_data="go_main")],
    ]
    caption = (
        f"╔══════════════════════╗\n"
        f"║  💳 *TAGIHAN DIBUAT!* ║\n"
        f"╚══════════════════════╝\n\n"
        f"🔖 ID Topup    : `{topup_id}`\n"
        f"💰 Nominal     : *{rp(nominal)}*\n"
        f"💵 Total Bayar : *{rp(total_bayar)}* _(termasuk admin fee)_\n"
        f"📡 Metode      : QRIS via DANA\n"
        f"⏰ Kadaluarsa  : *{exp.strftime('%H:%M')} WIB*\n\n"
        f"👇 *Scan QR di atas* dengan aplikasi e-wallet / m-banking.\n"
        f"_Saldo otomatis masuk setelah bayar selesai._"
    )

    # Kirim foto QR ke user
    from io import BytesIO
    qr_data = _hm_orders.get(topup_id, {})
    qr_bytes = qr_data.get("qr_bytes")
    try:
        if qr_bytes:
            # Hapus pesan "sedang membuat" dulu, lalu kirim foto baru dengan caption
            try:
                await q.message.delete()
            except Exception:
                pass
            await ctx.bot.send_photo(
                chat_id=u.id,
                photo=BytesIO(qr_bytes),
                caption=caption,
                parse_mode="Markdown",
                reply_markup=InlineKeyboardMarkup(kb_list),
            )
        else:
            # Fallback: kirim teks saja kalau QR tidak ada
            await edit(q, caption + "\n\n⚠️ _QR gagal dimuat. Gunakan tombol cek status._",
                       InlineKeyboardMarkup(kb_list))
    except Exception as ex:
        logger.error("Gagal kirim foto QR: %s", ex)
        await edit(q, caption, InlineKeyboardMarkup(kb_list))

    asyncio.create_task(auto_cek_topup(ctx.bot, topup_id, u.id))
    ctx.user_data.clear()
    return ConversationHandler.END


async def tu_batal_cb(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query; await q.answer()
    ctx.user_data.clear()
    await edit(q, "❌ Top up dibatalkan.",
               InlineKeyboardMarkup([[InlineKeyboardButton("🏠 Menu Utama", callback_data="go_main")]]))
    return ConversationHandler.END


async def cb_cek_topup(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query; await q.answer("🔄 Mengecek...")
    topup_id = q.data.replace("cektopup_", "")
    await proses_cek_topup(ctx.bot, topup_id, q.from_user.id, q)


async def proses_cek_topup(bot, topup_id, uid, q=None):
    topup = topup_get(topup_id)
    if not topup:
        if q: await q.answer("❌ Top up tidak ditemukan.", show_alert=True); return

    if topup["status"] == "berhasil":
        if q: await q.answer("✅ Sudah dikreditkan ke saldo!", show_alert=True); return

    hasil = pakasir_cek(topup_id)
    if not hasil["ok"]:
        if q: await q.answer(f"Gagal cek: {hasil['msg']}", show_alert=True); return

    st = hasil["status"]
    if st == "paid":
        ok = topup_selesai_atomic(topup_id)
        if not ok:
            if q: await q.answer("✅ Sudah dikreditkan!", show_alert=True); return
        saldo_baru = user_saldo(uid)
        pesan = (
            f"╔══════════════════════╗\n"
            f"║  ✅ *TOP UP BERHASIL!* ║\n"
            f"╚══════════════════════╝\n\n"
            f"🔖 ID: `{topup_id}`\n"
            f"💰 Nominal: *{rp(topup['nominal'])}*\n"
            f"💳 Saldo Sekarang: *{rp(saldo_baru)}*\n\n"
            f"Selamat berbelanja! 🛒"
        )
        try: await bot.send_message(uid, pesan, parse_mode="Markdown")
        except: pass
        if q:
            try: await edit(q, pesan, kb_back_main())
            except: pass
    elif st == "expired":
        if q: await q.answer("⌛ Tagihan kadaluarsa. Buat top up baru.", show_alert=True)
    elif st == "gagal":
        if q: await q.answer("❌ Pembayaran ditolak. Buat top up baru.", show_alert=True)
    else:
        if q: await q.answer(f"⏳ Belum dibayar (status: {st}). Selesaikan pembayaran dulu.", show_alert=True)


async def auto_cek_topup(bot, topup_id, uid):
    deadline = time.time() + (PAKASIR_EXPIRED * 60)
    await asyncio.sleep(30)
    while time.time() < deadline:
        t = topup_get(topup_id)
        if not t or t["status"] == "berhasil": return
        await proses_cek_topup(bot, topup_id, uid)
        t = topup_get(topup_id)
        if t and t["status"] == "berhasil": return
        await asyncio.sleep(30)


# ══════════════════════════════════════════════════════
# KATALOG — navigasi via edit
# ══════════════════════════════════════════════════════

async def cmd_katalog(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    u = update.effective_user; user_upsert(u.id, u.username, u.full_name)
    await _katalog_negara_msg(update.message, u)
    return S_KAT_NEGARA


async def tampil_katalog_negara(q, user):
    """Tampilkan pilihan negara — EDIT pesan yang ada."""
    negara_list = stok_negara_list()
    if not negara_list:
        await edit(q, "😔 Belum ada stok tersedia. Coba lagi nanti.",
                   InlineKeyboardMarkup([[InlineKeyboardButton("🏠 Menu Utama", callback_data="go_main")]]))
        return

    saldo = user_saldo(user.id)
    kb = []; row = []
    for ng in negara_list:
        row.append(InlineKeyboardButton(f"🌍 {ng}", callback_data=f"katng_{ng}"))
        if len(row) == 3: kb.append(row); row = []
    if row: kb.append(row)
    kb.append([InlineKeyboardButton("🏠 Menu Utama", callback_data="go_main")])

    teks = (
        f"╔══════════════════════╗\n"
        f"║    🗺️ *KATALOG*      ║\n"
        f"╚══════════════════════╝\n\n"
        f"👤 *{user.full_name}*  •  `{user.id}`\n"
        f"💳 Saldo: *{rp(saldo)}*\n\n"
        f"🌍 Pilih *Negara* Noktel:"
    )
    await edit(q, teks, InlineKeyboardMarkup(kb))


async def _katalog_negara_msg(msg, user):
    """Sama seperti di atas tapi kirim pesan baru (untuk /katalog command)."""
    negara_list = stok_negara_list()
    if not negara_list:
        await send(msg, "😔 Belum ada stok tersedia.",
                   InlineKeyboardMarkup([[InlineKeyboardButton("🏠 Menu Utama", callback_data="go_main")]]))
        return
    saldo = user_saldo(user.id)
    kb = []; row = []
    for ng in negara_list:
        row.append(InlineKeyboardButton(f"🌍 {ng}", callback_data=f"katng_{ng}"))
        if len(row) == 3: kb.append(row); row = []
    if row: kb.append(row)
    kb.append([InlineKeyboardButton("🏠 Menu Utama", callback_data="go_main")])
    teks = (
        f"╔══════════════════════╗\n"
        f"║    🗺️ *KATALOG*      ║\n"
        f"╚══════════════════════╝\n\n"
        f"👤 *{user.full_name}*  •  `{user.id}`\n"
        f"💳 Saldo: *{rp(saldo)}*\n\n"
        f"🌍 Pilih *Negara* Noktel:"
    )
    await send(msg, teks, InlineKeyboardMarkup(kb), BANNER_KATALOG)


async def kat_pilih_negara(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query; await q.answer()
    negara = q.data.replace("katng_", "")
    ctx.user_data["kat_negara"] = negara

    id_list = stok_id_by_negara(negara)
    if not id_list:
        await edit(q, f"😔 Stok *{negara}* kosong.",
                   InlineKeyboardMarkup([[InlineKeyboardButton("🔙 Kembali", callback_data="go_katalog"),
                                          InlineKeyboardButton("🏠 Menu Utama", callback_data="go_main")]])); return S_KAT_NEGARA

    kb = []; row = []
    for nid in id_list:
        row.append(InlineKeyboardButton(f"📡 {nid}", callback_data=f"katnid_{nid}"))
        if len(row) == 2: kb.append(row); row = []
    if row: kb.append(row)
    kb.append([InlineKeyboardButton("🔙 Kembali", callback_data="go_katalog"),
               InlineKeyboardButton("🏠 Menu Utama", callback_data="go_main")])

    await edit(q, f"📡 *ID Noktel — {negara}*\n\nPilih ID Noktel 👇", InlineKeyboardMarkup(kb))
    return S_KAT_ID


async def kat_pilih_id(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query; await q.answer()

    nid    = q.data.replace("katnid_", "")
    negara = ctx.user_data.get("kat_negara", "")
    ctx.user_data["kat_noktelid"] = nid

    stok_l = stok_list(negara, nid)
    if not stok_l:
        await edit(q, "😔 Stok habis.",
                   InlineKeyboardMarkup([[InlineKeyboardButton("🔙 Kembali", callback_data="go_katalog"),
                                          InlineKeyboardButton("🏠 Menu Utama", callback_data="go_main")]]))
        return S_KAT_ID

    teks = f"📋 *Stok — {negara} | {nid}*\n\n"
    kb = []
    for i, s in enumerate(stok_l, 1):
        teks += fmt_stok_card(s, i)
        kb.append([InlineKeyboardButton(f"🛒 Beli #{i} — {rp(s['harga'])}/unit", callback_data=f"katbeli_{s['id']}")])
    kb.append([InlineKeyboardButton("🔙 Kembali", callback_data=f"katng_{negara}"),
               InlineKeyboardButton("🏠 Menu Utama", callback_data="go_main")])
    await edit(q, teks, InlineKeyboardMarkup(kb))
    return S_KAT_BELI


async def kat_pilih_beli(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query; await q.answer()
    sid = int(q.data.replace("katbeli_", ""))
    s   = stok_get(sid)
    if not s or s["stok_qty"] <= 0 or s["status"] != "aktif":
        await edit(q, "😔 Stok habis atau tidak tersedia.",
                   InlineKeyboardMarkup([[InlineKeyboardButton("🔙 Kembali", callback_data=f"katng_{ctx.user_data.get('kat_negara','')}"),
                                          InlineKeyboardButton("🏠 Menu Utama", callback_data="go_main")]])); return S_KAT_BELI
    ctx.user_data["kat_stok_id"] = sid
    max_qty = min(s["stok_qty"], 10)

    kb = []; row = []
    for i in range(1, max_qty + 1):
        row.append(InlineKeyboardButton(str(i), callback_data=f"katqty_{i}"))
        if len(row) == 5: kb.append(row); row = []
    if row: kb.append(row)
    kb.append([InlineKeyboardButton("🔙 Kembali", callback_data=f"katnid_{s['noktel_id']}"),
               InlineKeyboardButton("🏠 Menu Utama", callback_data="go_main")])

    teks = (
        f"📦 *Pilih Jumlah Unit*\n\n"
        f"📱 *{s['merek']} {s['model']}*\n"
        f"🌍 `{s['negara']}`  •  ID: `{s['noktel_id']}`\n"
        f"💰 *{rp(s['harga'])}* / unit\n"
        f"📦 Tersedia: {s['stok_qty']} unit\n\n"
        f"Pilih jumlah 👇"
    )
    await edit(q, teks, InlineKeyboardMarkup(kb))
    return S_KAT_QTY


async def kat_pilih_qty(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query; await q.answer()
    qty = int(q.data.replace("katqty_", ""))
    sid = ctx.user_data.get("kat_stok_id")
    s   = stok_get(sid)
    if not s:
        await edit(q, "❌ Stok tidak ditemukan.", kb_back_main()); return ConversationHandler.END

    total = s["harga"] * qty
    saldo = user_saldo(q.from_user.id)
    ctx.user_data["kat_qty"]   = qty
    ctx.user_data["kat_total"] = total

    saldo_info = (
        f"⚠️ *Saldo tidak cukup!*\n"
        f"Saldo: {rp(saldo)}  •  Butuh: {rp(total)}\n"
        f"Top up dulu → tekan *Top Up* di bawah"
        if saldo < total
        else f"✅ Saldo cukup: *{rp(saldo)}*"
    )
    teks = (
        f"╔══════════════════════╗\n"
        f"║  📋 *KONFIRMASI ORDER* ║\n"
        f"╚══════════════════════╝\n\n"
        f"📱 *{s['merek']} {s['model']}*\n"
        f"🌍 `{s['negara']}`  •  ID: `{s['noktel_id']}`\n"
        f"📡 {s['jaringan']}  •  {s['kondisi']}  •  🛡️ {s['garansi']}\n\n"
        f"─────────────────────\n"
        f"📦 Qty   : *{qty} unit*\n"
        f"💰 Harga : {rp(s['harga'])} × {qty}\n"
        f"💵 Total : *{rp(total)}*\n"
        f"─────────────────────\n\n"
        f"{saldo_info}"
    )
    kb_rows = [[InlineKeyboardButton("✅ Bayar Pakai Saldo", callback_data="katbayar_saldo")]]
    if saldo < total:
        kb_rows.append([InlineKeyboardButton("💳 Top Up Dulu", callback_data="go_topup")])
    kb_rows.append([InlineKeyboardButton("🔙 Kembali", callback_data=f"katbeli_{sid}"),
                    InlineKeyboardButton("🏠 Menu Utama", callback_data="go_main")])
    await edit(q, teks, InlineKeyboardMarkup(kb_rows))
    return S_KAT_KONFIRM


async def kat_konfirmasi(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query; await q.answer()

    uid   = q.from_user.id
    sid   = ctx.user_data.get("kat_stok_id")
    qty   = ctx.user_data.get("kat_qty", 1)
    total = ctx.user_data.get("kat_total", 0)
    s     = stok_get(sid)
    if not s:
        await edit(q, "😔 Stok tidak ditemukan.", kb_back_main()); return ConversationHandler.END

    oid = gen_id("NKT")
    ok  = order_buat_atomic(oid, uid, sid, s["reseller_id"], qty, s["harga"], total, "saldo")

    if not ok:
        saldo_skrg = user_saldo(uid)
        stok_skrg  = stok_get(sid)
        if stok_skrg and stok_skrg["stok_qty"] < qty:
            await edit(q, "😔 Stok tidak mencukupi.", kb_back_main())
        else:
            await edit(q,
                f"❌ *Saldo tidak cukup!*\n\n"
                f"Saldo: *{rp(saldo_skrg)}*  •  Butuh: *{rp(total)}*",
                InlineKeyboardMarkup([
                    [InlineKeyboardButton("💳 Top Up Sekarang", callback_data="go_topup")],
                    [InlineKeyboardButton("🏠 Menu Utama",      callback_data="go_main")],
                ]))
        return ConversationHandler.END

    saldo_baru = user_saldo(uid)
    sisa = stok_get(sid)
    sisa_qty = sisa["stok_qty"] if sisa else 0

    teks = (
        f"╔══════════════════════╗\n"
        f"║  🎉 *ORDER BERHASIL!*  ║\n"
        f"╚══════════════════════╝\n\n"
        f"🔖 Order ID : `{oid}`\n"
        f"📱 Produk   : *{s['merek']} {s['model']}*\n"
        f"🌍 `{s['negara']}`  •  ID: `{s['noktel_id']}`\n"
        f"📦 Qty      : *{qty} unit*\n\n"
        f"─────────────────────\n"
        f"💰 Total Bayar   : *{rp(total)}*\n"
        f"💳 Saldo Tersisa : *{rp(saldo_baru)}*\n"
        f"─────────────────────\n\n"
        f"🙏 Terima kasih sudah berbelanja!"
    )
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("🛒 Belanja Lagi", callback_data="go_katalog"),
         InlineKeyboardButton("🏠 Menu Utama",  callback_data="go_main")],
    ])
    await edit(q, teks, kb)

    for oid_n in OWNER_IDS:
        try:
            await ctx.bot.send_message(oid_n,
                f"🛍️ *ORDER BARU*\n🔖 `{oid}`\n"
                f"👤 [{q.from_user.full_name}](tg://user?id={uid})  `{uid}`\n"
                f"📱 {s['merek']} {s['model']} ×{qty}\n💰 {rp(total)}", parse_mode="Markdown")
        except: pass

    if sisa_qty <= STOK_MINIMUM:
        msg_stok = f"⚠️ *Stok Menipis!*\n{s['merek']} {s['model']} | {s['negara']} — sisa *{sisa_qty}* unit"
        for oid_n in OWNER_IDS:
            try: await ctx.bot.send_message(oid_n, msg_stok, parse_mode="Markdown")
            except: pass
        try: await ctx.bot.send_message(s["reseller_id"], msg_stok, parse_mode="Markdown")
        except: pass

    ctx.user_data.clear()
    return ConversationHandler.END


async def cmd_batal(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    ctx.user_data.clear()
    await update.message.reply_text("❌ Dibatalkan.",
        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🏠 Menu Utama", callback_data="go_main")]]))
    return ConversationHandler.END


# ══════════════════════════════════════════════════════
# BANTUAN
# ══════════════════════════════════════════════════════

async def tampil_bantuan(q, uid):
    if is_owner(uid):
        extra = (
            "\n─── 👑 OWNER ───\n"
            "Akses *Panel Owner* dari menu utama\n"
            "untuk kelola reseller, stok, saldo, statistik\n"
            "dan broadcast pesan ke semua user."
        )
    elif is_reseller(uid):
        extra = (
            "\n─── 🤝 RESELLER ───\n"
            "Akses *Panel Reseller* dari menu utama\n"
            "untuk tambah stok, lihat stok, & hapus stok."
        )
    else:
        extra = (
            "\n─── ℹ️ INFO ───\n"
            "Hubungi admin jika ingin menjadi reseller."
        )

    teks = (
        f"╔══════════════════════╗\n"
        f"║   ❓ *PANDUAN BOT*    ║\n"
        f"╚══════════════════════╝\n\n"
        f"─── 👤 PEMBELI ───\n"
        f"🛒 *Katalog* — Lihat & beli noktel\n"
        f"💳 *Top Up* — Isi saldo via QRIS DANA\n"
        f"   (QRIS / VA / E-Wallet)\n"
        f"💰 *Saldo & Mutasi* — Cek saldo\n"
        f"📜 *Riwayat Order* — Histori belanja\n\n"
        f"─── 🛒 CARA BELI ───\n"
        f"1️⃣ Isi saldo via *Top Up*\n"
        f"2️⃣ Buka *Katalog*\n"
        f"3️⃣ Pilih negara → ID → produk\n"
        f"4️⃣ Pilih jumlah unit\n"
        f"5️⃣ Bayar pakai saldo (otomatis)\n"
        f"{extra}\n\n"
        f"_Semua transaksi aman & tercatat_ 🔒"
    )
    await edit(q, teks, InlineKeyboardMarkup([[InlineKeyboardButton("🏠 Menu Utama", callback_data="go_main")]]))


# ══════════════════════════════════════════════════════
# PANEL RESELLER — edit pesan
# ══════════════════════════════════════════════════════

async def tampil_panel_reseller_edit(q, user):
    uid    = user.id
    stok_l = stok_rs(uid)
    aktif  = sum(1 for s in stok_l if s["status"] == "aktif")
    pending = sum(1 for s in stok_l if s["status"] == "pending")
    habis  = sum(1 for s in stok_l if s["status"] == "habis")

    teks = (
        f"╔══════════════════════╗\n"
        f"║   🤝 *PANEL RESELLER*  ║\n"
        f"╚══════════════════════╝\n\n"
        f"👤 *{user.full_name}*  •  `{uid}`\n\n"
        f"─────────────────────\n"
        f"📦 *Stok Kamu:*\n"
        f"├ 🟢 Aktif  : {aktif} item\n"
        f"├ ⏳ Pending : {pending} item\n"
        f"├ 🔴 Habis   : {habis} item\n"
        f"└ 📊 Total   : {len(stok_l)} item\n"
        f"─────────────────────\n\n"
        f"Pilih aksi 👇"
    )
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("➕ Tambah Stok",  callback_data="rs_addstok"),
         InlineKeyboardButton("📦 Lihat Stokku", callback_data="rs_lihatstok")],
        [InlineKeyboardButton("🗑️ Hapus Stok",  callback_data="rs_hapusstok")],
        [InlineKeyboardButton("🏠 Menu Utama",   callback_data="go_main")],
    ])
    await edit(q, teks, kb)


async def tampil_panel_reseller(msg, user):
    """Kirim pesan baru — dipakai saat redirect dari handler lain."""
    uid    = user.id
    stok_l = stok_rs(uid)
    aktif  = sum(1 for s in stok_l if s["status"] == "aktif")
    pending = sum(1 for s in stok_l if s["status"] == "pending")
    habis  = sum(1 for s in stok_l if s["status"] == "habis")

    teks = (
        f"╔══════════════════════╗\n"
        f"║   🤝 *PANEL RESELLER*  ║\n"
        f"╚══════════════════════╝\n\n"
        f"👤 *{user.full_name}*  •  `{uid}`\n\n"
        f"─────────────────────\n"
        f"📦 *Stok Kamu:*\n"
        f"├ 🟢 Aktif  : {aktif} item\n"
        f"├ ⏳ Pending : {pending} item\n"
        f"├ 🔴 Habis   : {habis} item\n"
        f"└ 📊 Total   : {len(stok_l)} item\n"
        f"─────────────────────\n\n"
        f"Pilih aksi 👇"
    )
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("➕ Tambah Stok",  callback_data="rs_addstok"),
         InlineKeyboardButton("📦 Lihat Stokku", callback_data="rs_lihatstok")],
        [InlineKeyboardButton("🗑️ Hapus Stok",  callback_data="rs_hapusstok")],
        [InlineKeyboardButton("🏠 Menu Utama",   callback_data="go_main")],
    ])
    await send(msg, teks, kb)


async def cb_reseller_panel(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query; await q.answer()
    uid = q.from_user.id
    if not is_reseller(uid) and not is_owner(uid):
        await q.answer("❌ Bukan reseller.", show_alert=True); return

    if q.data == "rs_addstok":
        ctx.user_data["stok_baru"] = {}
        await edit(q,
            "📦 *Tambah Stok Noktel*\n\n"
            "Langkah 1/5 — *Kode Negara?*\n\n"
            "Contoh: `SG`, `MY`, `JP`, `US`, `ID`\n\n"
            "_Ketik /batal untuk membatalkan_",
            InlineKeyboardMarkup([[InlineKeyboardButton("❌ Batal", callback_data="rs_batal")]]))
        return

    elif q.data == "rs_lihatstok":
        stok_l = stok_rs(uid)
        if not stok_l:
            await edit(q, "📦 Belum ada stok.",
                       InlineKeyboardMarkup([[InlineKeyboardButton("➕ Tambah Stok", callback_data="rs_addstok"),
                                              InlineKeyboardButton("🏠 Menu Utama", callback_data="go_main")]])); return
        ikon = {"aktif": "🟢", "pending": "⏳", "habis": "🔴", "ditolak": "❌"}
        teks = f"📦 *Stok Milikmu ({len(stok_l)} item)*\n\n"
        for s in stok_l:
            teks += f"{ikon.get(s['status'],'⚪')} `#{s['id']}` *{s['merek']} {s['model']}*\n   🌍 {s['negara']} | 📦 {s['stok_qty']} unit | 💰 {rp(s['harga'])} | _{s['status']}_\n\n"
        await edit(q, teks, InlineKeyboardMarkup([
            [InlineKeyboardButton("🗑️ Hapus Stok",  callback_data="rs_hapusstok")],
            [InlineKeyboardButton("🔙 Panel Reseller", callback_data="go_reseller"),
             InlineKeyboardButton("🏠 Menu Utama",    callback_data="go_main")],
        ]))

    elif q.data == "rs_hapusstok":
        stok_l = stok_rs(uid)
        aktif_l = [s for s in stok_l if s["status"] in ("aktif", "habis", "pending")]
        if not aktif_l:
            await edit(q, "📦 Tidak ada stok untuk dihapus.",
                       InlineKeyboardMarkup([[InlineKeyboardButton("🔙 Kembali", callback_data="go_reseller")]])); return
        kb = []
        for s in aktif_l[:15]:
            ikon = {"aktif": "🟢", "pending": "⏳", "habis": "🔴"}.get(s["status"], "⚪")
            kb.append([InlineKeyboardButton(
                f"{ikon} #{s['id']} {s['merek']} {s['model']} ({s['stok_qty']} unit)",
                callback_data=f"rshapus_{s['id']}")])
        kb.append([InlineKeyboardButton("🔙 Kembali", callback_data="go_reseller")])
        await edit(q, "🗑️ *Pilih stok yang ingin dihapus:*", InlineKeyboardMarkup(kb))

    elif q.data.startswith("rshapus_"):
        try:
            sid = int(q.data.replace("rshapus_", ""))
            s = stok_get(sid)
            if not s or s["reseller_id"] != uid:
                await q.answer("❌ Stok tidak ditemukan / bukan milikmu.", show_alert=True); return
            stok_hapus(sid, uid)
            await q.answer(f"✅ Stok #{sid} dihapus!", show_alert=True)
            await tampil_panel_reseller_edit(q, q.from_user)
        except ValueError:
            await q.answer("❌ Error.", show_alert=True)

    elif q.data == "rs_batal":
        ctx.user_data.clear()
        await edit(q, "❌ Dibatalkan.",
                   InlineKeyboardMarkup([[InlineKeyboardButton("🔙 Panel Reseller", callback_data="go_reseller"),
                                          InlineKeyboardButton("🏠 Menu Utama", callback_data="go_main")]]))


# ── Reseller Add Stok — ConversationHandler ───────────
PANDUAN_SPEK = (
    "📋 *Format Spek* (satu pesan, tiap baris):\n\n"
    "`Merek: Samsung`\n`Model: Galaxy A54`\n`Jaringan: 4G LTE`\n"
    "`Kondisi: Baru`\n`Garansi: 1 Tahun`\n`Kapasitas: 128GB`\n"
    "`RAM: 8GB`\n`Warna: Hitam`"
)


async def rs_addstok_entry(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if not is_reseller(uid) and not is_owner(uid):
        await update.message.reply_text("❌ Kamu bukan reseller. Hubungi owner."); return ConversationHandler.END
    ctx.user_data["stok_baru"] = {}
    await update.message.reply_text(
        "📦 *Tambah Stok Noktel*\n\nLangkah 1/5 — *Kode Negara?*\n\n"
        "Contoh: `SG`, `MY`, `JP`, `US`, `ID`\n\n_/batal untuk membatalkan_",
        parse_mode="Markdown")
    return S_RS_NEGARA


async def rs_negara(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    val = update.message.text.strip().upper()
    if not re.match(r"^[A-Z]{2,5}$", val):
        await update.message.reply_text("❌ Kode negara tidak valid. Contoh: `SG`, `MY`", parse_mode="Markdown")
        return S_RS_NEGARA
    ctx.user_data["stok_baru"]["negara"] = val
    await update.message.reply_text(f"✅ Negara: *{val}*\n\nLangkah 2/5 — *ID Noktel?*\nContoh: `NKT001`, `SG-A54`", parse_mode="Markdown")
    return S_RS_ID


async def rs_nid(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    val = update.message.text.strip().upper()
    ctx.user_data["stok_baru"]["noktel_id"] = val
    await update.message.reply_text(f"✅ ID: *{val}*\n\nLangkah 3/5 — *Spek:*\n\n{PANDUAN_SPEK}", parse_mode="Markdown")
    return S_RS_SPEK


def parse_spek(teks):
    parsed = {}
    for baris in teks.splitlines():
        if ":" in baris:
            k, _, v = baris.partition(":"); parsed[k.strip().lower()] = v.strip()
    return parsed


async def rs_spek(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    spek = update.message.text.strip()
    p    = parse_spek(spek)
    s    = ctx.user_data["stok_baru"]
    s.update(merek=p.get("merek","-"), model=p.get("model","-"), jaringan=p.get("jaringan","-"),
             kondisi=p.get("kondisi","Baru"), garansi=p.get("garansi","-"), spek_detail=spek)
    await update.message.reply_text("✅ Spek OK!\n\nLangkah 4/5 — *Harga per unit?*\nContoh: `350000`", parse_mode="Markdown")
    return S_RS_HARGA


async def rs_harga(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    try:
        h = float(update.message.text.strip().replace(".", "").replace(",", ""))
        if h < 1000: raise ValueError
    except:
        await update.message.reply_text("❌ Harga tidak valid. Contoh: `350000`", parse_mode="Markdown"); return S_RS_HARGA
    ctx.user_data["stok_baru"]["harga"] = h
    await update.message.reply_text("✅ Harga OK!\n\nLangkah 5/5 — *Jumlah stok?*\nContoh: `5`", parse_mode="Markdown")
    return S_RS_QTY


async def rs_qty(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    try:
        qty = int(update.message.text.strip())
        if not (1 <= qty <= 9999): raise ValueError
    except:
        await update.message.reply_text("❌ Angka 1–9999."); return S_RS_QTY

    stok = ctx.user_data["stok_baru"]; stok["qty"] = qty
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("✅ Simpan Stok", callback_data="rs_konfirm_ya")],
        [InlineKeyboardButton("❌ Batal",       callback_data="rs_konfirm_tidak")],
    ])
    await update.message.reply_text(
        f"╔══════════════════════╗\n"
        f"║  📋 *RINGKASAN STOK*  ║\n"
        f"╚══════════════════════╝\n\n"
        f"🌍 `{stok['negara']}`  •  🔢 `{stok['noktel_id']}`\n"
        f"📱 *{stok['merek']} {stok['model']}*\n"
        f"📡 {stok['jaringan']}  •  {stok['kondisi']}  •  🛡️ {stok['garansi']}\n"
        f"💰 *{rp(stok['harga'])}* / unit\n"
        f"📦 *{qty}* unit\n\n"
        f"{'⏳ _Menunggu persetujuan owner._' if REQUIRE_APPROVAL else '✅ _Langsung aktif._'}\n\n"
        f"Konfirmasi?",
        reply_markup=kb, parse_mode="Markdown")
    return S_RS_KONFIRM


async def rs_konfirm(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query; await q.answer()
    if q.data == "rs_konfirm_tidak":
        await q.edit_message_text("❌ Dibatalkan.",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🏠 Menu Utama", callback_data="go_main")]]))
        ctx.user_data.clear(); return ConversationHandler.END

    stok = ctx.user_data.get("stok_baru", {}); u = q.from_user
    status = "pending" if REQUIRE_APPROVAL else "aktif"
    sid = stok_tambah(u.id, stok["negara"], stok["noktel_id"], stok["merek"], stok["model"],
                      stok["jaringan"], stok["kondisi"], stok["garansi"], stok["spek_detail"],
                      stok["harga"], stok["qty"], status)

    if REQUIRE_APPROVAL:
        await q.edit_message_text(
            f"✅ Stok dikirim! ID: `{sid}`\n⏳ Menunggu persetujuan owner.",
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🏠 Menu Utama", callback_data="go_main")]]))
        for oid in OWNER_IDS:
            try:
                await ctx.bot.send_message(oid,
                    f"📦 *STOK BARU — PERLU DISETUJUI*\n\n"
                    f"👤 [{u.full_name}](tg://user?id={u.id})  `{u.id}`\n"
                    f"🌍 `{stok['negara']}`  •  🔢 `{stok['noktel_id']}`\n"
                    f"📱 *{stok['merek']} {stok['model']}*\n"
                    f"💰 {rp(stok['harga'])} × {stok['qty']} unit",
                    reply_markup=InlineKeyboardMarkup([
                        [InlineKeyboardButton("✅ Setujui", callback_data=f"approve_{sid}"),
                         InlineKeyboardButton("❌ Tolak",  callback_data=f"tolak_{sid}_{u.id}")]]),
                    parse_mode="Markdown")
            except: pass
    else:
        await q.edit_message_text(
            f"🎉 Stok *AKTIF!* ID: `{sid}`\nTampil di katalog sekarang ✅",
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🏠 Menu Utama", callback_data="go_main")]]))
    ctx.user_data.clear(); return ConversationHandler.END


async def cb_approve_stok(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query; await q.answer()
    if not is_owner(q.from_user.id): await q.answer("❌ Hanya owner.", show_alert=True); return
    sid = int(q.data.replace("approve_", ""))
    s   = stok_get(sid)
    if not s: await q.edit_message_text("❌ Stok tidak ditemukan."); return
    stok_set_status(sid, "aktif")
    await q.edit_message_text(f"✅ Stok `{sid}` *AKTIF!*\n{s.get('merek','-')} {s.get('model','-')}", parse_mode="Markdown")
    try: await ctx.bot.send_message(s["reseller_id"], f"🎉 Stok disetujui!\n*{s.get('merek','-')} {s.get('model','-')}* AKTIF ✅", parse_mode="Markdown")
    except: pass


async def cb_tolak_stok(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query; await q.answer()
    if not is_owner(q.from_user.id): await q.answer("❌ Hanya owner.", show_alert=True); return
    parts = q.data.split("_"); sid = int(parts[1]); rs_uid = int(parts[2])
    s = stok_get(sid)
    stok_set_status(sid, "ditolak")
    await q.edit_message_text(f"❌ Stok `{sid}` ditolak.", parse_mode="Markdown")
    try:
        await ctx.bot.send_message(rs_uid,
            f"❌ Stokmu ditolak oleh owner.\n*{s.get('merek','-')} {s.get('model','-')}*\nHubungi owner untuk info.", parse_mode="Markdown")
    except: pass


# ══════════════════════════════════════════════════════
# PANEL OWNER — edit pesan
# ══════════════════════════════════════════════════════

async def tampil_panel_owner_edit(q, uid):
    s = stat_global()
    teks = (
        f"╔══════════════════════════╗\n"
        f"║  👑 *PANEL OWNER*         ║\n"
        f"╚══════════════════════════╝\n\n"
        f"─── 📊 STATISTIK ───\n"
        f"👥 User          : *{s['user']}*\n"
        f"🤝 Reseller Aktif: *{s['reseller']}*\n"
        f"📦 Stok Tersedia : *{s['stok']}* unit\n"
        f"⏳ Stok Pending  : *{s['pending']}* item\n\n"
        f"─── 💰 KEUANGAN ───\n"
        f"🛍️ Total Order   : *{s['order']}* ({s['selesai']} selesai)\n"
        f"💵 Total Omzet   : *{rp(s['omzet'])}*\n"
        f"💳 Total Top Up  : *{rp(s['topup'])}*\n\n"
        f"Pilih aksi 👇"
    )
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("📦 Stok Pending",    callback_data="ow_stok_pending"),
         InlineKeyboardButton("➕ Tambah Stok",     callback_data="ow_addstok")],
        [InlineKeyboardButton("👥 Kelola Reseller", callback_data="ow_kelola_rs"),
         InlineKeyboardButton("💰 Add Saldo",       callback_data="ow_addsaldo")],
        [InlineKeyboardButton("📢 Broadcast",       callback_data="ow_broadcast"),
         InlineKeyboardButton("📊 Statistik",       callback_data="ow_statistik")],
        [InlineKeyboardButton("🏠 Menu Utama",      callback_data="go_main")],
    ])
    await edit(q, teks, kb)


async def tampil_panel_owner(msg, uid):
    s = stat_global()
    teks = (
        f"╔══════════════════════════╗\n"
        f"║  👑 *PANEL OWNER*         ║\n"
        f"╚══════════════════════════╝\n\n"
        f"─── 📊 STATISTIK ───\n"
        f"👥 User          : *{s['user']}*\n"
        f"🤝 Reseller Aktif: *{s['reseller']}*\n"
        f"📦 Stok Tersedia : *{s['stok']}* unit\n"
        f"⏳ Stok Pending  : *{s['pending']}* item\n\n"
        f"─── 💰 KEUANGAN ───\n"
        f"🛍️ Total Order   : *{s['order']}* ({s['selesai']} selesai)\n"
        f"💵 Total Omzet   : *{rp(s['omzet'])}*\n"
        f"💳 Total Top Up  : *{rp(s['topup'])}*\n\n"
        f"Pilih aksi 👇"
    )
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("📦 Stok Pending",    callback_data="ow_stok_pending"),
         InlineKeyboardButton("➕ Tambah Stok",     callback_data="ow_addstok")],
        [InlineKeyboardButton("👥 Kelola Reseller", callback_data="ow_kelola_rs"),
         InlineKeyboardButton("💰 Add Saldo",       callback_data="ow_addsaldo")],
        [InlineKeyboardButton("📢 Broadcast",       callback_data="ow_broadcast"),
         InlineKeyboardButton("📊 Statistik",       callback_data="ow_statistik")],
        [InlineKeyboardButton("🏠 Menu Utama",      callback_data="go_main")],
    ])
    await send(msg, teks, kb)


async def cb_owner(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query; await q.answer()
    uid = q.from_user.id
    if not is_owner(uid): await q.answer("❌ Hanya owner.", show_alert=True); return

    data = q.data

    if data == "ow_stok_pending":
        pending = stok_pending()
        if not pending:
            await edit(q, "✅ Tidak ada stok pending.",
                       InlineKeyboardMarkup([[InlineKeyboardButton("🔙 Panel Owner", callback_data="go_owner")]])); return
        # Kirim tiap pending sebagai pesan baru (notifikasi terpisah), edit pesan utama
        await edit(q, f"📦 *{len(pending)} Stok Pending* — dikirim di bawah 👇",
                   InlineKeyboardMarkup([[InlineKeyboardButton("🔙 Panel Owner", callback_data="go_owner")]]))
        for s in pending:
            try:
                await q.message.reply_text(
                    f"📦 *STOK PENDING* `#{s['id']}`\n\n"
                    f"👤 {s.get('rs_nama','-')}  `{s['reseller_id']}`\n"
                    f"🌍 `{s['negara']}`  •  `{s['noktel_id']}`\n"
                    f"📱 *{s['merek']} {s['model']}*\n"
                    f"📡 {s['jaringan']}  •  {s['kondisi']}  •  🛡️ {s['garansi']}\n"
                    f"💰 {rp(s['harga'])} × {s['stok_qty']} unit",
                    reply_markup=InlineKeyboardMarkup([
                        [InlineKeyboardButton("✅ Setujui", callback_data=f"approve_{s['id']}"),
                         InlineKeyboardButton("❌ Tolak",  callback_data=f"tolak_{s['id']}_{s['reseller_id']}")]]),
                    parse_mode="Markdown")
            except: pass

    elif data == "ow_addstok":
        ctx.user_data["stok_baru"] = {}
        ctx.user_data["ow_addstok"] = True
        await edit(q,
            "📦 *Tambah Stok — Mode Owner* _(langsung aktif)_\n\n"
            "Langkah 1/5 — *Kode Negara?*\n\nContoh: `SG`, `MY`, `JP`, `US`, `ID`\n\n"
            "_/batal untuk membatalkan_",
            InlineKeyboardMarkup([[InlineKeyboardButton("❌ Batal", callback_data="ow_cancel")]]))

    elif data == "ow_kelola_rs":
        rs = rs_all()
        teks = f"👥 *Kelola Reseller* ({len(rs)} aktif)\n\n"
        kb   = []
        for r in rs:
            teks += f"• [{r.get('full_name','?')}](tg://user?id={r['user_id']}) — `{r['user_id']}`  📦{r.get('total_stok',0)}\n"
            kb.append([InlineKeyboardButton(
                f"🗑️ Hapus {r.get('full_name','?')[:20]}", callback_data=f"ow_hapusrs_{r['user_id']}")])
        kb.append([InlineKeyboardButton("➕ Tambah Reseller Baru", callback_data="ow_addrs")])
        kb.append([InlineKeyboardButton("🔙 Panel Owner", callback_data="go_owner")])
        await edit(q, teks, InlineKeyboardMarkup(kb))

    elif data == "ow_addrs":
        ctx.user_data["ow_addrs"] = True
        await edit(q,
            "➕ *Tambah Reseller Baru*\n\n"
            "Kirim *User ID* Telegram-nya:\n\n"
            "_Minta user ketik /start dulu supaya terdaftar._",
            InlineKeyboardMarkup([[InlineKeyboardButton("❌ Batal", callback_data="go_owner")]]))

    elif data.startswith("ow_hapusrs_"):
        try:
            rs_uid = int(data.replace("ow_hapusrs_", ""))
            rs_hapus(rs_uid)
            await q.answer(f"✅ Reseller {rs_uid} dinonaktifkan.", show_alert=True)
            rs = rs_all()
            kb = []
            for r in rs:
                kb.append([InlineKeyboardButton(f"🗑️ Hapus {r.get('full_name','?')[:20]}", callback_data=f"ow_hapusrs_{r['user_id']}")])
            kb.append([InlineKeyboardButton("➕ Tambah Reseller Baru", callback_data="ow_addrs")])
            kb.append([InlineKeyboardButton("🔙 Panel Owner", callback_data="go_owner")])
            teks = f"👥 *Kelola Reseller* ({len(rs)} aktif)\n\n"
            for r in rs:
                teks += f"• [{r.get('full_name','?')}](tg://user?id={r['user_id']}) — `{r['user_id']}`  📦{r.get('total_stok',0)}\n"
            await edit(q, teks, InlineKeyboardMarkup(kb))
        except: await q.answer("❌ Error.", show_alert=True)

    elif data == "ow_addsaldo":
        ctx.user_data["ow_addsaldo"] = True
        await edit(q,
            "💰 *Add Saldo User*\n\n"
            "Kirim *User ID* atau *@username* target:\n\n"
            "Contoh: `123456789` atau `@namauser`",
            InlineKeyboardMarkup([[InlineKeyboardButton("❌ Batal", callback_data="ow_cancel")]]))

    elif data == "ow_broadcast":
        ctx.user_data["ow_broadcast"] = True
        await edit(q,
            "📢 *Broadcast ke Semua User*\n\n"
            "Ketik pesan yang ingin dikirim:\n\n"
            "_Pesan akan dikirim ke semua user yang pernah /start_",
            InlineKeyboardMarkup([[InlineKeyboardButton("❌ Batal", callback_data="ow_cancel")]]))

    elif data == "ow_statistik":
        s = stat_global()
        await edit(q,
            f"╔══════════════════════╗\n"
            f"║   📊 *STATISTIK*      ║\n"
            f"╚══════════════════════╝\n\n"
            f"👥 Total User    : *{s['user']}*\n"
            f"🤝 Reseller Aktif: *{s['reseller']}*\n"
            f"📦 Stok Tersedia : *{s['stok']}* unit\n"
            f"⏳ Stok Pending  : *{s['pending']}*\n\n"
            f"🛍️ Total Order   : *{s['order']}*\n"
            f"✅ Order Selesai : *{s['selesai']}*\n"
            f"💵 Total Omzet   : *{rp(s['omzet'])}*\n"
            f"💳 Total Top Up  : *{rp(s['topup'])}*",
            InlineKeyboardMarkup([[InlineKeyboardButton("🔙 Panel Owner", callback_data="go_owner")]]))

    elif data == "ow_cancel":
        ctx.user_data.clear()
        await tampil_panel_owner_edit(q, uid)


# ── Owner: semua input teks ───────────────────────────
async def owner_text_handler(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    uid  = update.effective_user.id
    if not is_owner(uid): return

    ud = ctx.user_data

    if ud.get("ow_addrs") and not ud.get("ow_addrs_uid"):
        teks = update.message.text.strip()
        try:
            target_uid = int(teks.lstrip("@"))
        except ValueError:
            u_data = user_search(teks)
            if not u_data:
                await update.message.reply_text(
                    f"❌ User *{teks}* tidak ditemukan.\nPastikan sudah pernah /start bot ini.\n\nCoba lagi:",
                    parse_mode="Markdown"); return
            target_uid = u_data["user_id"]

        u_data = user_get(target_uid)
        if not u_data:
            await update.message.reply_text(
                f"❌ User `{target_uid}` belum terdaftar.\nMinta dia ketik /start dulu.\n\nCoba lagi:",
                parse_mode="Markdown"); return

        ud["ow_addrs_uid"] = target_uid
        ud["ow_addrs_nama"] = u_data.get("full_name") or u_data.get("username") or str(target_uid)
        await update.message.reply_text(
            f"👤 User ditemukan: *{ud['ow_addrs_nama']}*  `{target_uid}`\n\n"
            f"Sekarang kirim *nama/label* untuk reseller ini:",
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("❌ Batal", callback_data="ow_cancel")]]))

    elif ud.get("ow_addrs") and ud.get("ow_addrs_uid") and not ud.get("ow_addrs_done"):
        nama = update.message.text.strip()
        target_uid = ud["ow_addrs_uid"]
        u_data = user_get(target_uid)
        rs_tambah(target_uid, u_data.get("username","") if u_data else "", nama, uid)
        ud["ow_addrs_done"] = True
        await update.message.reply_text(
            f"✅ *{nama}* (`{target_uid}`) berhasil jadi reseller!",
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🔙 Panel Owner", callback_data="go_owner")]]))
        try:
            await ctx.bot.send_message(target_uid,
                f"🎉 Kamu diterima sebagai *Reseller {NAMA_BOT}*!\n\n"
                f"Akses Panel Reseller lewat /start → menu *Panel Reseller*.\n"
                f"Gunakan tombol *Tambah Stok* untuk mulai.",
                parse_mode="Markdown")
        except: pass
        ctx.user_data.clear()

    elif ud.get("ow_addsaldo") and not ud.get("ow_saldo_uid"):
        query = update.message.text.strip()
        u_data = user_search(query)
        if not u_data:
            await update.message.reply_text(
                f"❌ User *{query}* tidak ditemukan.\n\nCoba lagi (User ID atau @username):",
                parse_mode="Markdown"); return
        ud["ow_saldo_uid"]  = u_data["user_id"]
        ud["ow_saldo_nama"] = u_data.get("full_name") or u_data.get("username") or str(u_data["user_id"])
        await update.message.reply_text(
            f"👤 User: *{ud['ow_saldo_nama']}*  `{u_data['user_id']}`\n"
            f"💰 Saldo sekarang: *{rp(u_data['saldo'])}*\n\n"
            f"Kirim *nominal* yang ingin ditambahkan:\nContoh: `50000`",
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("❌ Batal", callback_data="ow_cancel")]]))

    elif ud.get("ow_addsaldo") and ud.get("ow_saldo_uid"):
        try:
            nominal = float(update.message.text.strip().replace(".", "").replace(",", ""))
            if nominal <= 0: raise ValueError
        except:
            await update.message.reply_text("❌ Nominal tidak valid. Masukkan angka positif.\nContoh: `50000`",
                                            parse_mode="Markdown"); return
        target_uid = ud["ow_saldo_uid"]
        nama = ud["ow_saldo_nama"]
        user_tambah_saldo(target_uid, nominal, f"Add saldo oleh owner {uid}", "OWNER")
        saldo_baru = user_saldo(target_uid)
        await update.message.reply_text(
            f"╔══════════════════════╗\n"
            f"║  ✅ *SALDO DITAMBAH!*  ║\n"
            f"╚══════════════════════╝\n\n"
            f"👤 *{nama}*  `{target_uid}`\n"
            f"💰 Ditambah  : *{rp(nominal)}*\n"
            f"💳 Saldo Baru: *{rp(saldo_baru)}*",
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🔙 Panel Owner", callback_data="go_owner")]]))
        try:
            await ctx.bot.send_message(target_uid,
                f"╔══════════════════════╗\n"
                f"║  💰 *SALDO MASUK!*    ║\n"
                f"╚══════════════════════╝\n\n"
                f"Saldo kamu ditambah *{rp(nominal)}* oleh admin!\n"
                f"💳 Saldo sekarang: *{rp(saldo_baru)}*\n\nSelamat berbelanja! 🛒",
                parse_mode="Markdown")
        except: pass
        ctx.user_data.clear()

    elif ud.get("ow_broadcast"):
        pesan = update.message.text.strip()
        ids   = user_all_ids()
        await update.message.reply_text(f"📤 Mengirim ke {len(ids)} user...")
        ok = fail = 0
        for u_id in ids:
            try:
                await ctx.bot.send_message(u_id, f"📢 *PENGUMUMAN*\n\n{pesan}\n\n— _{NAMA_BOT}_", parse_mode="Markdown")
                ok += 1
            except: fail += 1
            await asyncio.sleep(0.05)
        await update.message.reply_text(
            f"✅ Broadcast selesai!\n✔️ Berhasil: {ok}\n❌ Gagal: {fail}",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🔙 Panel Owner", callback_data="go_owner")]]))
        ctx.user_data.clear()

    elif ud.get("ow_addstok"):
        await ow_text_addstok(update, ctx)


async def ow_text_addstok(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    stok = ctx.user_data.get("stok_baru", {})

    if "negara" not in stok:
        val = update.message.text.strip().upper()
        if not re.match(r"^[A-Z]{2,5}$", val):
            await update.message.reply_text("❌ Kode negara tidak valid. Contoh: `SG`", parse_mode="Markdown"); return
        stok["negara"] = val
        await update.message.reply_text(f"✅ Negara: *{val}*\n\nLangkah 2/5 — *ID Noktel?*", parse_mode="Markdown")

    elif "noktel_id" not in stok:
        stok["noktel_id"] = update.message.text.strip().upper()
        await update.message.reply_text(f"✅ ID: *{stok['noktel_id']}*\n\nLangkah 3/5 — *Spek:*\n\n{PANDUAN_SPEK}", parse_mode="Markdown")

    elif "merek" not in stok:
        spek = update.message.text.strip()
        p = parse_spek(spek)
        stok.update(merek=p.get("merek","-"), model=p.get("model","-"), jaringan=p.get("jaringan","-"),
                    kondisi=p.get("kondisi","Baru"), garansi=p.get("garansi","-"), spek_detail=spek)
        await update.message.reply_text("✅ Spek OK!\n\nLangkah 4/5 — *Harga per unit?*\nContoh: `350000`", parse_mode="Markdown")

    elif "harga" not in stok:
        try:
            h = float(update.message.text.strip().replace(".", "").replace(",", ""))
            if h < 1000: raise ValueError
            stok["harga"] = h
            await update.message.reply_text("✅ Harga OK!\n\nLangkah 5/5 — *Jumlah stok?*\nContoh: `5`", parse_mode="Markdown")
        except:
            await update.message.reply_text("❌ Harga tidak valid.", parse_mode="Markdown")

    elif "qty" not in stok:
        try:
            qty = int(update.message.text.strip())
            if not (1 <= qty <= 9999): raise ValueError
            stok["qty"] = qty
            uid = update.effective_user.id
            sid = stok_tambah(uid, stok["negara"], stok["noktel_id"], stok["merek"], stok["model"],
                              stok["jaringan"], stok["kondisi"], stok["garansi"], stok["spek_detail"],
                              stok["harga"], qty, "aktif")
            await update.message.reply_text(
                f"🎉 *Stok AKTIF!* ID: `{sid}`\n\n"
                f"📱 *{stok['merek']} {stok['model']}*\n"
                f"💰 {rp(stok['harga'])} × {qty} unit\n\n"
                f"Tampil di katalog sekarang ✅",
                parse_mode="Markdown",
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🔙 Panel Owner", callback_data="go_owner")]]))
            ctx.user_data.pop("stok_baru", None)
            ctx.user_data.pop("ow_addstok", None)
        except:
            await update.message.reply_text("❌ Angka 1–9999.")


async def cmd_addstok(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if not is_reseller(uid) and not is_owner(uid):
        await update.message.reply_text("❌ Kamu bukan reseller. Hubungi owner."); return ConversationHandler.END
    ctx.user_data["stok_baru"] = {}
    await update.message.reply_text(
        "📦 *Tambah Stok*\n\nLangkah 1/5 — *Kode Negara?*\nContoh: `SG`, `MY`, `ID`\n\n_/batal untuk batal_",
        parse_mode="Markdown")
    return S_RS_NEGARA


# ══════════════════════════════════════════════════════
# MAIN
# ══════════════════════════════════════════════════════

def main():
    init_db()

    # ── Init HotelMurah Gateway ──
    try:
        init_hotelmurah(HM_EMAIL, HM_PASSWORD, HM_NO_HP, HM_EXPIRED)
        logger.info("✅ HotelMurah gateway siap.")
    except Exception as e:
        logger.error("❌ HotelMurah login GAGAL: %s", e)
        logger.error("   Periksa email/password di config.json bagian 'hotelmurah'")
        raise SystemExit(1)

    app = Application.builder().token(BOT_TOKEN).build()

    # ── Katalog conversation ──
    katalog_conv = ConversationHandler(
        entry_points=[
            CommandHandler("katalog", cmd_katalog),
            CallbackQueryHandler(
                lambda u, c: (tampil_katalog_negara(u.callback_query, u.callback_query.from_user), S_KAT_NEGARA)[1],
                pattern="^go_katalog$"
            ),
        ],
        states={
            S_KAT_NEGARA: [CallbackQueryHandler(kat_pilih_negara, pattern="^katng_")],
            S_KAT_ID:     [CallbackQueryHandler(kat_pilih_id, pattern="^katnid_")],
            S_KAT_BELI:   [CallbackQueryHandler(kat_pilih_beli, pattern="^katbeli_")],
            S_KAT_QTY:    [CallbackQueryHandler(kat_pilih_qty, pattern="^katqty_")],
            S_KAT_KONFIRM:[CallbackQueryHandler(kat_konfirmasi, pattern="^katbayar_saldo$")],
        },
        fallbacks=[
            CommandHandler("batal", cmd_batal),
            CallbackQueryHandler(lambda u, c: cmd_batal(u, c), pattern="^go_main$"),
        ],
        allow_reentry=True,
    )

    # ── Top Up conversation ──
    topup_conv = ConversationHandler(
        entry_points=[
            CommandHandler("topup", cmd_topup),
        ],
        states={
            S_TU_NOMINAL: [
                CallbackQueryHandler(tu_pick, pattern="^tupick_"),
                CallbackQueryHandler(tu_batal_cb, pattern="^tu_batal$"),
                MessageHandler(filters.TEXT & ~filters.COMMAND, tu_input_manual),
            ],
            S_TU_KONFIRM: [
                CallbackQueryHandler(tu_proses, pattern="^(tu_proses|tu_batal)$"),
            ],
        },
        fallbacks=[
            CommandHandler("batal", cmd_batal),
            CallbackQueryHandler(tu_batal_cb, pattern="^tu_batal$"),
        ],
        allow_reentry=True,
    )

    # ── Reseller Add Stok conversation ──
    rs_conv = ConversationHandler(
        entry_points=[CommandHandler("addstok", cmd_addstok)],
        states={
            S_RS_NEGARA: [MessageHandler(filters.TEXT & ~filters.COMMAND, rs_negara)],
            S_RS_ID:     [MessageHandler(filters.TEXT & ~filters.COMMAND, rs_nid)],
            S_RS_SPEK:   [MessageHandler(filters.TEXT & ~filters.COMMAND, rs_spek)],
            S_RS_HARGA:  [MessageHandler(filters.TEXT & ~filters.COMMAND, rs_harga)],
            S_RS_QTY:    [MessageHandler(filters.TEXT & ~filters.COMMAND, rs_qty)],
            S_RS_KONFIRM:[CallbackQueryHandler(rs_konfirm, pattern="^rs_konfirm_")],
        },
        fallbacks=[CommandHandler("batal", cmd_batal)],
        allow_reentry=True,
    )

    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("batal", cmd_batal))

    app.add_handler(katalog_conv)
    app.add_handler(topup_conv)
    app.add_handler(rs_conv)

    app.add_handler(CallbackQueryHandler(cb_cek_join,      pattern="^cek_join$"))
    app.add_handler(CallbackQueryHandler(cb_go,            pattern="^go_"))
    app.add_handler(CallbackQueryHandler(cb_riwayat_topup, pattern="^go_riwayattopup$"))
    app.add_handler(CallbackQueryHandler(cb_cek_topup,     pattern="^cektopup_"))
    app.add_handler(CallbackQueryHandler(cb_approve_stok,  pattern="^approve_"))
    app.add_handler(CallbackQueryHandler(cb_tolak_stok,    pattern="^tolak_"))
    app.add_handler(CallbackQueryHandler(cb_reseller_panel, pattern="^(rs_addstok|rs_lihatstok|rs_hapusstok|rshapus_|rs_batal)"))
    app.add_handler(CallbackQueryHandler(cb_owner,         pattern="^ow_"))

    app.add_handler(MessageHandler(
        filters.TEXT & ~filters.COMMAND & filters.User(OWNER_IDS),
        owner_text_handler
    ))

    log.info(f"✅ {NAMA_BOT} v3 — Button Edition (HotelMurah QRIS) berjalan!")
    app.run_polling(allowed_updates=["message", "callback_query"])


if __name__ == "__main__":
    main()
