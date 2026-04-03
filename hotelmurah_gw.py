"""
╔══════════════════════════════════════════════════════════════╗
║   HotelMurah Manual Payment Gateway                         ║
║   Alur: Login → Order Top Up DANA → Ambil QR → Cek Status   ║
╚══════════════════════════════════════════════════════════════╝

Cara kerja:
1. Login ke hotelmurah.com pakai email/password owner
2. Buat order top up DANA sejumlah nominal ke nomor HP owner
3. Ambil URL QR code (QRIS) dari halaman pembayaran
4. User Telegram scan QR tersebut → uang masuk ke DANA owner
5. Bot polling cek status order sampai berhasil / expired

Catatan penting:
- Ini adalah "manual gateway" — bot acting as owner di hotelmurah.com
- Dana masuk ke DANA owner, bukan langsung ke saldo bot
- Cocok untuk skala kecil/testing sebelum punya merchant gateway sendiri
"""

import re
import time
import logging
import requests
from io import BytesIO
from urllib.parse import urljoin
from bs4 import BeautifulSoup
from playwright.sync_api import sync_playwright

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

BASE_URL = "https://www.hotelmurah.com"

# ─────────────────────────────────────────────
# Session management (satu session untuk semua)
# ─────────────────────────────────────────────

_session: requests.Session | None = None
_session_email: str = ""
_session_pass: str = ""
_session_no_hp: str = ""
_expired_menit: int = 30


def init_hotelmurah(email: str, password: str, no_hp_dana: str, expired_menit: int = 30):
    """
    Inisialisasi gateway. Panggil sekali saat bot start.

    Args:
        email:        Email akun hotelmurah.com owner
        password:     Password akun
        no_hp_dana:   Nomor HP DANA owner (format: 08xxxx) — tujuan top up
        expired_menit: Timeout tagihan (default 30)
    """
    global _session_email, _session_pass, _session_no_hp, _expired_menit
    _session_email = email
    _session_pass = password
    _session_no_hp = no_hp_dana
    _expired_menit = expired_menit
    # Login saat init
    _get_session(force=True)


def _get_session(force: bool = False) -> requests.Session:
    """Return session yang sudah login. Re-login jika belum/diminta."""
    global _session
    if _session is None or force:
        _session = _login(_session_email, _session_pass)
    return _session


def _login(email: str, password: str) -> requests.Session:
    sess = requests.Session()

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True, 
        args=["--no-sandbox"])
        page = browser.new_page()

        page.goto("https://www.hotelmurah.com/member/login")

        # isi form
        page.fill('input[name="email"]', email)
        page.fill('input[name="password"]', password)

        # klik login
        page.click('button[type="submit"]')

        # tunggu redirect / login selesai
        page.wait_for_timeout(5000)

        # ambil cookies
        cookies = page.context.cookies()

        browser.close()

    # inject cookies ke requests
    for c in cookies:
        sess.cookies.set(c['name'], c['value'])

    # kasih header biar konsisten
    sess.headers.update({
        "User-Agent": "Mozilla/5.0",
        "Accept": "text/html,application/xhtml+xml",
    })

    logger.info("[HotelMurah] Login via Playwright berhasil")

    return sess
   
def _extract_csrf(html: str) -> str | None:
    soup = BeautifulSoup(html, "html.parser")

    # cari semua input
    inputs = soup.find_all("input")

    for inp in inputs:
        name = inp.get("name", "")
        if "_token" in name.lower():
            return inp.get("value")

    return None

# ─────────────────────────────────────────────
# Core: buat order top up DANA
# ─────────────────────────────────────────────

def hotelmurah_buat(topup_id: str, nominal: int) -> dict:
    """
    Buat order top up DANA di hotelmurah.com.

    Returns:
        {
            "ok": True,
            "qr_url":   "https://...",   # URL gambar QR untuk ditampilkan ke user
            "qr_bytes": bytes,           # Bytes gambar QR (langsung kirim ke Telegram)
            "order_id": "P12345678",     # Order ID dari hotelmurah
            "total_bayar": 2000,         # Nominal + admin fee
            "pay_url":  "https://...",   # URL halaman pembayaran (opsional)
        }
        atau
        {"ok": False, "msg": "..."}
    """
    # Dana top up harus kelipatan 1000 dan minimal 1000
    if nominal < 1000:
        return {"ok": False, "msg": "Nominal minimal Rp 1.000"}

    sess = _get_session()

    try:
        result = _buat_order(sess, nominal, topup_id)
        return result
    except Exception as e:
        logger.warning("[HotelMurah] Error buat order, coba re-login: %s", e)
        # Coba re-login sekali
        try:
            _get_session(force=True)
            sess = _get_session()
            result = _buat_order(sess, nominal, topup_id)
            return result
        except Exception as e2:
            logger.error("[HotelMurah] Gagal setelah re-login: %s", e2)
            return {"ok": False, "msg": str(e2)}


def _buat_order(sess: requests.Session, nominal: int, topup_id: str) -> dict:
    """Internal: navigasi hotelmurah.com untuk buat order DANA."""

    # 1. GET halaman top up DANA
    dana_page = f"{BASE_URL}/pulsa/ewallet/dana"
    r = sess.get(dana_page, timeout=15)
    r.raise_for_status()

    csrf = _extract_csrf(r.text)
    if not csrf:
        raise RuntimeError("Tidak bisa ambil CSRF dari halaman DANA")

    # 2. Submit nomor HP dan pilih nominal
    #    Hotelmurah pakai POST ke /pulsa/ewallet/proses atau serupa
    #    Kita perlu tahu endpoint-nya dari form action
    form_action = _extract_form_action(r.text, default=f"{BASE_URL}/pulsa/ewallet/order")

    payload_order = {
        "_token":   csrf,
        "phone":    _session_no_hp,
        "nominal":  str(nominal),
        "provider": "dana",
        # Beberapa versi site pakai field berbeda:
        "product_code": f"DANA{nominal // 1000}",
        "ref_id":   topup_id,
    }

    r2 = sess.post(form_action, data=payload_order, timeout=20, allow_redirects=True)
    r2.raise_for_status()

    # 3. Halaman konfirmasi / pilih metode pembayaran
    #    Kita pilih QRIS otomatis
    csrf2 = _extract_csrf(r2.text)
    pay_action = _extract_form_action(r2.text, default=f"{BASE_URL}/pulsa/ewallet/payment")

    # Coba ambil harga total dari halaman
    total_bayar = _extract_total(r2.text) or (nominal + 1000)

    # Extract order_id dari HTML (biasanya ada di hidden input atau URL)
    order_id_site = _extract_order_id(r2.text) or topup_id

    if csrf2:
        payload_pay = {
            "_token":         csrf2,
            "payment_method": "qris",
            "order_id":       order_id_site,
        }
        r3 = sess.post(pay_action, data=payload_pay, timeout=20, allow_redirects=True)
        r3.raise_for_status()
        pay_html = r3.text
        pay_url = r3.url
    else:
        pay_html = r2.text
        pay_url = r2.url

    # 4. Ambil URL gambar QR dari halaman pembayaran
    qr_url = _extract_qr_url(pay_html, pay_url)
    if not qr_url:
        raise RuntimeError("Gagal menemukan URL QR code di halaman pembayaran hotelmurah.com")

    # 5. Download bytes gambar QR
    qr_resp = sess.get(qr_url, timeout=15)
    qr_resp.raise_for_status()
    qr_bytes = qr_resp.content

    # Simpan order_id dari URL terakhir jika belum dapat
    final_order_id = _extract_order_id(pay_html) or order_id_site

    logger.info(
        "[HotelMurah] Order dibuat: order_id=%s nominal=%s total=%s",
        final_order_id, nominal, total_bayar
    )

    return {
        "ok":         True,
        "qr_url":     qr_url,
        "qr_bytes":   qr_bytes,
        "order_id":   final_order_id,
        "total_bayar": total_bayar,
        "pay_url":    pay_url,
    }


# ─────────────────────────────────────────────
# Core: cek status order
# ─────────────────────────────────────────────

def hotelmurah_cek(order_id_site: str) -> dict:
    """
    Cek status order di hotelmurah.com.

    Returns:
        {"ok": True, "status": "paid"|"pending"|"expired"|"gagal"}
        atau {"ok": False, "msg": "..."}
    """
    sess = _get_session()
    try:
        return _cek_status(sess, order_id_site)
    except Exception as e:
        try:
            _get_session(force=True)
            return _cek_status(_get_session(), order_id_site)
        except Exception as e2:
            return {"ok": False, "msg": str(e2)}


def _cek_status(sess: requests.Session, order_id_site: str) -> dict:
    """
    Cek status via halaman riwayat atau endpoint status hotelmurah.
    Hotelmurah tidak punya API status publik, jadi kita scrape halaman riwayat.
    """
    # Coba endpoint JSON check dulu (kadang ada)
    try:
        r = sess.get(
            f"{BASE_URL}/pulsa/ewallet/check/{order_id_site}",
            timeout=10
        )
        if r.headers.get("content-type", "").startswith("application/json"):
            data = r.json()
            status_raw = (
                data.get("status") or
                data.get("transaction_status") or
                data.get("data", {}).get("status") or ""
            ).lower()
            return {"ok": True, "status": _normalize_status(status_raw)}
    except Exception:
        pass

    # Fallback: scrape halaman riwayat
    try:
        r2 = sess.get(f"{BASE_URL}/member/history", timeout=10)
        html = r2.text
        # Cari order_id di tabel riwayat
        # Biasanya ada pattern: <td>P12345678</td>...<td>BERHASIL</td>
        pattern = re.compile(
            rf"{re.escape(order_id_site)}.*?(?:BERHASIL|SUCCESS|berhasil|success|PENDING|pending|GAGAL|gagal|EXPIRED|expired)",
            re.DOTALL | re.IGNORECASE
        )
        m = pattern.search(html)
        if m:
            chunk = m.group(0).lower()
            if "berhasil" in chunk or "success" in chunk:
                return {"ok": True, "status": "paid"}
            if "gagal" in chunk or "failed" in chunk or "cancel" in chunk:
                return {"ok": True, "status": "gagal"}
            if "expired" in chunk or "kadaluarsa" in chunk:
                return {"ok": True, "status": "expired"}
            return {"ok": True, "status": "pending"}
    except Exception as e:
        logger.warning("[HotelMurah] Gagal cek riwayat: %s", e)

    # Fallback: anggap masih pending
    return {"ok": True, "status": "pending"}


def _normalize_status(s: str) -> str:
    if s in ("paid", "success", "berhasil", "settlement", "complete"):
        return "paid"
    if s in ("expired", "expire", "kadaluarsa"):
        return "expired"
    if s in ("failed", "cancel", "deny", "gagal"):
        return "gagal"
    return "pending"


# ─────────────────────────────────────────────
# HTML parsing helpers
# ─────────────────────────────────────────────

def _extract_form_action(html: str, default: str) -> str:
    m = re.search(r'<form[^>]+action="([^"]+)"', html, re.IGNORECASE)
    if m:
        action = m.group(1)
        if action.startswith("http"):
            return action
        return urljoin(BASE_URL, action)
    return default


def _extract_qr_url(html: str, page_url: str) -> str | None:
    """
    Cari URL gambar QR dari halaman pembayaran hotelmurah.
    Biasanya ada di <img src="...qr..."> atau data-src.
    """
    patterns = [
        r'<img[^>]+(?:src|data-src)="([^"]*(?:qr|qris|barcode)[^"]*)"',
        r'<img[^>]+(?:src|data-src)="([^"]*\.(?:png|jpg|jpeg|svg)[^"]*)"[^>]*(?:class|id)="[^"]*(?:qr|qris|code)[^"]*"',
        r'(?:qr_url|qr_image|qris_url)\s*[:=]\s*["\']([^"\']+)["\']',
        r'(?:src|href)="([^"]*(?:qr|qris)[^"]*\.(?:png|jpg|svg|jpeg))"',
    ]
    for pat in patterns:
        m = re.search(pat, html, re.IGNORECASE)
        if m:
            url = m.group(1)
            if url.startswith("data:"):
                return None  # Base64 inline — handle terpisah
            if not url.startswith("http"):
                url = urljoin(BASE_URL, url)
            return url

    # Coba cari semua img tag dan filter yang kemungkinan QR
    imgs = re.findall(r'<img[^>]+src="([^"]+)"', html, re.IGNORECASE)
    for img in imgs:
        lower = img.lower()
        if any(k in lower for k in ["qr", "qris", "barcode", "payment"]):
            if not img.startswith("http"):
                img = urljoin(BASE_URL, img)
            return img

    return None


def _extract_total(html: str) -> int | None:
    """Cari total harga dari HTML."""
    patterns = [
        r'Total\s+Harga[^:]*:\s*Rp\s*([\d.,]+)',
        r'total_harga["\s]*[:=]["\s]*([\d]+)',
        r'(?:Total|total)[^<]*<[^>]*>Rp\s*([\d.,]+)',
    ]
    for pat in patterns:
        m = re.search(pat, html, re.IGNORECASE)
        if m:
            try:
                return int(m.group(1).replace(".", "").replace(",", ""))
            except Exception:
                pass
    return None


def _extract_order_id(html: str) -> str | None:
    """Cari order ID (P + angka) dari HTML."""
    # Format order ID hotelmurah: P + 8 digit
    m = re.search(r'\b(P\d{7,10})\b', html)
    if m:
        return m.group(1)
    # Juga cek di URL redirect
    m2 = re.search(r'order[_\-]?id["\s=:]+["\']?(P\d{7,10})', html, re.IGNORECASE)
    if m2:
        return m2.group(1)
    return None


# ─────────────────────────────────────────────
# Utility: ambil bytes QR dari base64 inline
# ─────────────────────────────────────────────

def extract_inline_qr(html: str) -> bytes | None:
    """Jika QR disajikan sebagai base64 inline image."""
    import base64
    m = re.search(r'src="data:image/(?:png|jpeg|jpg);base64,([^"]+)"', html, re.IGNORECASE)
    if m:
        try:
            return base64.b64decode(m.group(1))
        except Exception:
            pass
    return None
