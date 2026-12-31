import json
import math
import os
import pickle
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from urllib import error as urllib_error
from urllib import parse as urllib_parse
from urllib import request as urllib_request

import pandas as pd
from dotenv import load_dotenv
from flask import Flask, jsonify, request, send_from_directory
from flask_bcrypt import Bcrypt
from flask_cors import CORS
from flask_jwt_extended import (
    JWTManager,
    create_access_token,
    get_jwt_identity,
    verify_jwt_in_request,
)
from flask_sqlalchemy import SQLAlchemy
from sqlalchemy import func, text
from ultralytics import YOLO

# 1. Muat Variabel Rahasia dari file .env
load_dotenv()

app = Flask(__name__)  # NOSONAR: REST API stateless berbasis JWT Bearer, bukan form cookie

# 2. Konfigurasi CORS & Database
allowed_origins = [
    origin.strip()
    for origin in os.getenv(
        "CORS_ORIGINS", "http://localhost:5173,http://localhost:3000"
    ).split(",")
    if origin.strip()
]
CORS(app, resources={r"/*": {"origins": allowed_origins}})
app.config["SQLALCHEMY_DATABASE_URI"] = os.getenv("DATABASE_URL")
app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False
app.config["JWT_SECRET_KEY"] = os.getenv("JWT_SECRET_KEY", "fallback_secret_key")
app.config["JWT_ACCESS_TOKEN_EXPIRES"] = timedelta(hours=24)

# Konfigurasi Folder Upload
UPLOAD_FOLDER = "uploads"
os.makedirs(UPLOAD_FOLDER, exist_ok=True)
app.config["UPLOAD_FOLDER"] = UPLOAD_FOLDER

# Inisialisasi
db = SQLAlchemy(app)
bcrypt = Bcrypt(app)
jwt = JWTManager(app)

# ==========================================
# KONFIGURASI ZONA WAKTU INDONESIA (WIB)
# ==========================================
tz_id = timezone(timedelta(hours=7))


def get_wib_time():
    """Mengembalikan waktu saat ini di WIB dalam format naive datetime
    agar kompatibel dengan tipe kolom db.DateTime standar"""
    return datetime.now(tz_id).replace(tzinfo=None)


# ==========================================
# HELPER WHATSAPP GATEWAY (FONNTE)
# ==========================================
FONNTE_API_URL = "https://api.fonnte.com/send"


def normalize_whatsapp_number(raw_phone):
    """Membersihkan nomor HP dan mengubahnya ke format internasional 628xxx."""
    digits = re.sub(r"\D", "", str(raw_phone or ""))
    if len(digits) < 9:
        return None
    if digits.startswith("0"):
        return f"62{digits[1:]}"
    if digits.startswith("8"):
        return f"62{digits}"
    return digits


def send_whatsapp_fonnte(no_telepon, message):
    """Mengirim pesan WhatsApp lewat API Fonnte. Mengembalikan tuple (sukses, detail)."""
    token = os.getenv("FONNTE_TOKEN", "").strip()
    if not token or token == "ISI_TOKEN_FONNTE_ANDA_DISINI":
        print("ℹ️ FONNTE_TOKEN belum diisi, pengiriman WhatsApp dilewati.")
        return False, "FONNTE_TOKEN belum dikonfigurasi di file .env"

    target = normalize_whatsapp_number(no_telepon)
    if not target:
        print(f"⚠️ Nomor WhatsApp tidak valid: {no_telepon}")
        return False, "Nomor WhatsApp pengguna belum valid"

    payload = urllib_parse.urlencode(
        {
            "target": target,
            "message": message,
            "countryCode": "62",
        }
    ).encode("utf-8")

    req = urllib_request.Request(
        FONNTE_API_URL,
        data=payload,
        headers={
            "Authorization": token,
            "Content-Type": "application/x-www-form-urlencoded",
            "User-Agent": "SmartPestTrap-AIoT/1.0",
        },
        method="POST",
    )

    try:
        with urllib_request.urlopen(req, timeout=15) as resp:
            raw_body = resp.read().decode("utf-8", errors="replace")
            try:
                parsed = json.loads(raw_body)
            except json.JSONDecodeError:
                parsed = {"raw": raw_body}

            is_ok = resp.status == 200 and parsed.get("status", True) is not False
            if is_ok:
                print(f"✅ WhatsApp berhasil dikirim ke {target}")
                return True, parsed
            print(f"⚠️ Fonnte menolak pengiriman ke {target}: {parsed}")
            return False, parsed
    except urllib_error.URLError as err:
        print(f"❌ Gagal mengirim WhatsApp ke {target}: {err}")
        return False, str(err)
    except Exception as err:
        print(f"❌ Error tak terduga saat kirim WhatsApp ke {target}: {err}")
        return False, str(err)


def send_whatsapp_async(no_telepon, message):
    """Menjalankan pengiriman WhatsApp di background thread agar API tetap responsif."""
    thread = threading.Thread(
        target=send_whatsapp_fonnte,
        args=(no_telepon, message),
        daemon=True,
    )
    thread.start()


def notify_owner_pest_alert(perangkat, resolved_node_id, pesan, now_wib):
    """Mengirim notifikasi WhatsApp lonjakan hama ke pemilik perangkat jika diaktifkan."""
    if not perangkat:
        return
    owner = db.session.get(User, perangkat.id_user)
    if owner and owner.notif_trap_wa is not False:
        waktu_tampil = now_wib.strftime("%d %b %Y, %H:%M")
        pesan_wa = (
            "⚠️ *PERINGATAN SMART PEST TRAP*\n\n"
            f"Halo {owner.nama_lengkap},\n"
            f"{pesan}\n\n"
            f"• Perangkat: {resolved_node_id}\n"
            f"• Waktu: {waktu_tampil} WIB\n\n"
            "Segera periksa kondisi lahan dan yellow sticky trap Anda melalui dashboard web."
        )
        send_whatsapp_async(owner.no_telepon, pesan_wa)


def notify_owner_daily_report(id_user, pesan_laporan):
    """Mengirim ringkasan laporan harian ke WhatsApp user jika diaktifkan."""
    owner = db.session.get(User, id_user)
    if owner and owner.notif_report_wa is not False:
        pesan_wa = (
            "📊 *LAPORAN HARIAN SMART PEST TRAP*\n\n"
            f"Halo {owner.nama_lengkap},\n"
            f"{pesan_laporan}\n\n"
            "Pantau detail riwayat tangkapan di dashboard Smart Pest Trap."
        )
        send_whatsapp_async(owner.no_telepon, pesan_wa)


# ==========================================
# LOAD MODEL AI (YOLO & FORECASTING)
# ==========================================
model_yolo = None
model_rf = None
fitur_rf = None

try:
    model_yolo = YOLO("best.pt")
    print("✅ Model YOLO berhasil dimuat!")
except Exception as e:
    print(f"❌ Gagal memuat model YOLO: {e}")

try:
    with open("model_forecasting.pkl", "rb") as f:
        paket_forecasting = pickle.load(f)
        model_rf = paket_forecasting["model"]
        fitur_rf = paket_forecasting["fitur"]
    print("✅ Model Forecasting berhasil dimuat!")
except Exception as e:
    print(f"❌ Gagal memuat model Forecasting: {e}")


# ==========================================
# 1. MODEL DATABASE (Tabel-tabel)
# ==========================================
class User(db.Model):
    __tablename__ = "users"
    id_user = db.Column(db.Integer, primary_key=True, autoincrement=True)
    nama_lengkap = db.Column(db.String(255), nullable=False)
    no_telepon = db.Column(db.String(20), nullable=False)
    email = db.Column(db.String(255), unique=True, nullable=False)
    password = db.Column(db.String(255), nullable=False)
    role = db.Column(db.String(50), default="Petani")
    notif_trap_app = db.Column(db.Boolean, default=True)
    notif_trap_wa = db.Column(db.Boolean, default=True)
    notif_report_app = db.Column(db.Boolean, default=True)
    notif_report_wa = db.Column(db.Boolean, default=True)
    created_at = db.Column(db.DateTime, default=get_wib_time)


class PerangkatIoT(db.Model):
    __tablename__ = "perangkat_iot"
    id_device = db.Column(db.String(50), primary_key=True)
    id_user = db.Column(db.Integer, db.ForeignKey("users.id_user"), nullable=False)
    mac_address = db.Column(db.String(50), unique=True, nullable=False)
    lokasi_lahan = db.Column(db.String(255), nullable=False)
    status_aktif = db.Column(db.String(20), default="aktif")
    batas_ambang = db.Column(db.Integer, nullable=False)


class DetectionLog(db.Model):
    __tablename__ = "detection_logs"
    id_log = db.Column(db.Integer, primary_key=True, autoincrement=True)
    image_filename = db.Column(db.String(255), nullable=False)
    pest_count = db.Column(db.Integer, nullable=False)
    node_id = db.Column(db.String(50), default="ESP32-CAM-01")
    timestamp = db.Column(db.DateTime, default=get_wib_time)


class Alerts(db.Model):
    __tablename__ = "alerts"
    id_alert = db.Column(db.Integer, primary_key=True, autoincrement=True)
    id_log = db.Column(db.Integer, db.ForeignKey("detection_logs.id_log"), nullable=False)
    pesan_alert = db.Column(db.Text, nullable=False)
    status_baca = db.Column(db.String(20), default="unread")
    waktu_alert = db.Column(db.DateTime, default=get_wib_time)


class ForecastingLog(db.Model):
    __tablename__ = "forecasting_logs"
    id_prediksi = db.Column(db.Integer, primary_key=True, autoincrement=True)
    id_log = db.Column(db.Integer, db.ForeignKey("detection_logs.id_log"), nullable=True)
    tanggal_prediksi = db.Column(db.Date, nullable=False)
    jumlah_prediksi = db.Column(db.Float, nullable=False)
    waktu_kalkulasi = db.Column(db.DateTime, default=get_wib_time)


def ensure_notification_columns():
    """Memastikan kolom preferensi notifikasi tersedia di tabel users PostgreSQL."""
    alter_statements = [
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS notif_trap_app BOOLEAN DEFAULT TRUE",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS notif_trap_wa BOOLEAN DEFAULT TRUE",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS notif_report_app BOOLEAN DEFAULT TRUE",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS notif_report_wa BOOLEAN DEFAULT TRUE",
    ]
    with app.app_context():
        try:
            for stmt in alter_statements:
                db.session.execute(text(stmt))
            db.session.commit()
            print("✅ Kolom preferensi notifikasi tabel users siap!")
        except Exception as err:
            db.session.rollback()
            print(f"⚠️ Peringatan sinkronisasi kolom notifikasi: {err}")


ensure_notification_columns()


# ==========================================
# HELPER KEPEMILIKAN PERANGKAT PER USER
# ==========================================
def get_request_user_id():
    """Mengambil id_user dari query string, JSON body, atau JWT Bearer token."""
    raw_id = request.args.get("id_user")
    if not raw_id and request.is_json:
        body = request.get_json(silent=True) or {}
        raw_id = body.get("id_user")

    if raw_id is not None and str(raw_id).strip() != "":
        try:
            return int(raw_id)
        except (ValueError, TypeError):
            pass

    try:
        verify_jwt_in_request(optional=True)
        identity = get_jwt_identity()
        if identity is not None:
            return int(identity)
    except Exception:
        pass

    return None


def get_user_devices_and_node_ids(id_user):
    """Mengembalikan daftar perangkat milik id_user dan kumpulan node_id/mac_address (uppercase)."""
    if id_user is None:
        return [], []

    user_devices = PerangkatIoT.query.filter_by(id_user=id_user).all()
    allowed_ids = set()
    for dev in user_devices:
        if dev.id_device:
            allowed_ids.add(dev.id_device.strip().upper())
        if dev.mac_address:
            allowed_ids.add(dev.mac_address.strip().upper())

    return user_devices, list(allowed_ids)


# ==========================================
# HELPER & SCHEDULER LAPORAN HARIAN (00:00 WIB)
# ==========================================
def generate_daily_report_for_user(id_user, allowed_node_ids=None):
    """Membuat laporan harian (data kemarin) untuk 1 user jika belum ada,
    lalu mengirimkannya ke web (alerts) dan WhatsApp secara bersamaan."""
    if allowed_node_ids is None:
        _, allowed_node_ids = get_user_devices_and_node_ids(id_user)

    if not allowed_node_ids:
        return False

    kemarin = get_wib_time().date() - timedelta(days=1)
    judul_laporan = f"Laporan Harian {kemarin.strftime('%d %b %Y')}"

    laporan_exist = (
        Alerts.query.join(DetectionLog, Alerts.id_log == DetectionLog.id_log)
        .filter(
            Alerts.pesan_alert.like(f"%{judul_laporan}%"),
            func.upper(DetectionLog.node_id).in_(allowed_node_ids),
        )
        .first()
    )
    if laporan_exist:
        return False

    total_kemarin = (
        db.session.query(func.sum(DetectionLog.pest_count))
        .filter(
            func.date(DetectionLog.timestamp) == kemarin,
            func.upper(DetectionLog.node_id).in_(allowed_node_ids),
        )
        .scalar()
        or 0
    )

    log_terbaru = (
        DetectionLog.query.filter(
            func.upper(DetectionLog.node_id).in_(allowed_node_ids)
        )
        .order_by(DetectionLog.id_log.desc())
        .first()
    )
    if not log_terbaru:
        return False

    pesan_laporan = (
        f"[{judul_laporan}] Laporan monitoring harian telah tersedia. "
        f"Total hama yang terdeteksi kemarin adalah sebanyak {int(total_kemarin)} ekor."
    )
    new_report = Alerts(id_log=log_terbaru.id_log, pesan_alert=pesan_laporan)
    db.session.add(new_report)
    db.session.commit()
    notify_owner_daily_report(id_user, pesan_laporan)
    return True


def generate_all_daily_reports():
    """Menjalankan pembuatan dan pengiriman laporan harian untuk seluruh pemilik perangkat."""
    created_count = 0
    skipped_count = 0
    with app.app_context():
        try:
            user_rows = db.session.query(PerangkatIoT.id_user).distinct().all()
            for (uid,) in user_rows:
                try:
                    if generate_daily_report_for_user(uid):
                        created_count += 1
                    else:
                        skipped_count += 1
                except Exception as user_err:
                    db.session.rollback()
                    print(f"⚠️ Gagal membuat laporan harian untuk user {uid}: {user_err}")
        except Exception as err:
            db.session.rollback()
            print(f"❌ Gagal menjalankan batch laporan harian: {err}")
        finally:
            db.session.remove()

    print(
        f"🕛 Batch Laporan Harian selesai: {created_count} dikirim, {skipped_count} dilewati."
    )
    return {"created": created_count, "skipped": skipped_count}


def _daily_report_scheduler_loop():
    """Loop background yang mengecek laporan harian saat startup dan tepat setiap 00:00 WIB."""
    time.sleep(10)
    generate_all_daily_reports()

    while True:
        now = get_wib_time()
        next_midnight = (now + timedelta(days=1)).replace(
            hour=0, minute=0, second=5, microsecond=0
        )
        sleep_seconds = max(1.0, (next_midnight - now).total_seconds())
        time.sleep(sleep_seconds)

        # Pastikan waktu benar-benar sudah melewati 00:00:05 WIB
        if get_wib_time() < next_midnight:
            remaining = (next_midnight - get_wib_time()).total_seconds()
            if remaining > 0:
                time.sleep(remaining + 0.5)

        generate_all_daily_reports()


_scheduler_started = False


def start_daily_report_scheduler():
    """Menyalakan thread scheduler laporan harian 00:00 WIB sekali saja."""
    global _scheduler_started
    if _scheduler_started:
        return

    is_debug = os.getenv("FLASK_DEBUG", "false").lower() == "true"
    if is_debug and os.environ.get("WERKZEUG_RUN_MAIN") != "true":
        return

    _scheduler_started = True
    thread = threading.Thread(
        target=_daily_report_scheduler_loop,
        name="DailyReportMidnightWIB",
        daemon=True,
    )
    thread.start()
    print("✅ Scheduler Laporan Harian otomatis (00:00 WIB) aktif!")


# ==========================================
# FUNGSI HELPER FORECASTING HARIAN (7 HARI)
# ==========================================
def hitung_forecasting_besok(id_log_terbaru=None, allowed_node_ids=None):
    """Menghitung peramalan hama untuk besok berdasarkan riwayat tangkapan 7 hari terakhir
    dari perangkat milik user terkait."""
    if model_rf is None or fitur_rf is None:
        raise RuntimeError("Model forecasting belum dimuat.")

    if allowed_node_ids is not None and len(allowed_node_ids) == 0:
        return None

    hari_ini = get_wib_time().date()
    tujuh_hari_lalu = hari_ini - timedelta(days=6)

    query_harian = db.session.query(
        func.date(DetectionLog.timestamp).label("tanggal"),
        func.sum(DetectionLog.pest_count).label("total_hama"),
    ).filter(
        func.date(DetectionLog.timestamp) >= tujuh_hari_lalu,
        func.date(DetectionLog.timestamp) <= hari_ini,
    )

    if allowed_node_ids is not None:
        query_harian = query_harian.filter(
            func.upper(DetectionLog.node_id).in_(allowed_node_ids)
        )

    rekap_harian = query_harian.group_by(func.date(DetectionLog.timestamp)).all()

    peta_harian = {}
    for row in rekap_harian:
        tgl = row.tanggal
        if isinstance(tgl, str):
            tgl = datetime.strptime(tgl, "%Y-%m-%d").date()
        elif isinstance(tgl, datetime):
            tgl = tgl.date()
        peta_harian[tgl] = int(row.total_hama or 0)

    riwayat_7_hari = [
        peta_harian.get(hari_ini - timedelta(days=i), 0) for i in range(6, -1, -1)
    ]

    # Hitung fitur dari hari-hari yang sudah memiliki data aktif agar hari kosong (0)
    # sebelum alat dipasang dan hari ini yang baru berjalan pagi tidak merusak prediksi
    hari_aktif = [v for v in riwayat_7_hari if v > 0]
    if hari_aktif:
        rolling_aktif = sum(hari_aktif) / len(hari_aktif)
        lag_1_efektif = max(riwayat_7_hari[-1], riwayat_7_hari[-2])
        lag_7_efektif = (
            riwayat_7_hari[0] if riwayat_7_hari[0] > 0 else round(rolling_aktif, 2)
        )
    else:
        rolling_aktif = 0.0
        lag_1_efektif = 0
        lag_7_efektif = 0

    besok = hari_ini + timedelta(days=1)
    X_besok = pd.DataFrame(
        [
            {
                "lag_1": lag_1_efektif,
                "lag_7": lag_7_efektif,
                "rolling_7": round(rolling_aktif, 2),
                "hari_dalam_minggu": besok.weekday(),
                "hari": besok.weekday(),
            }
        ]
    )

    ramalan = max(0.0, round(float(model_rf.predict(X_besok[fitur_rf])[0]), 2))

    # Fallback jika model Random Forest masih mengembalikan 0 padahal ada tangkapan aktif
    if math.isclose(ramalan, 0.0) and hari_aktif:
        ramalan = round((0.6 * lag_1_efektif) + (0.4 * rolling_aktif), 2)

    if allowed_node_ids is not None:
        if id_log_terbaru is None:
            return None
        prediksi_exist = (
            ForecastingLog.query.join(
                DetectionLog, ForecastingLog.id_log == DetectionLog.id_log
            )
            .filter(
                ForecastingLog.tanggal_prediksi == besok,
                func.upper(DetectionLog.node_id).in_(allowed_node_ids),
            )
            .first()
        )
    else:
        prediksi_exist = ForecastingLog.query.filter_by(tanggal_prediksi=besok).first()

    if prediksi_exist:
        prediksi_exist.jumlah_prediksi = ramalan
        prediksi_exist.waktu_kalkulasi = get_wib_time()
        if id_log_terbaru is not None:
            prediksi_exist.id_log = id_log_terbaru
    else:
        new_forecast = ForecastingLog(
            id_log=id_log_terbaru,
            tanggal_prediksi=besok,
            jumlah_prediksi=ramalan,
            waktu_kalkulasi=get_wib_time(),
        )
        db.session.add(new_forecast)

    db.session.commit()
    return {
        "tanggal_prediksi": str(besok),
        "riwayat_7_hari": riwayat_7_hari,
        "jumlah_prediksi": ramalan,
    }


# ==========================================
# 2. API ENDPOINTS (LOGIN & REGISTER)
# ==========================================
@app.route("/", methods=["GET"])
def index():
    return jsonify({"message": "Backend Smart Pest Trap API berjalan!"}), 200


@app.route("/register", methods=["POST", "OPTIONS"])
def register():
    if request.method == "OPTIONS":
        return jsonify({"message": "CORS Preflight OK"}), 200
    data = request.get_json()
    if not data or not all(
        k in data for k in ("nama_lengkap", "no_telepon", "email", "password")
    ):
        return jsonify({"error": "Harap isi semua data"}), 400

    existing_user = User.query.filter_by(email=data["email"]).first()
    if existing_user:
        return jsonify({"error": "Email sudah terdaftar."}), 409

    hashed_password = bcrypt.generate_password_hash(data["password"]).decode("utf-8")
    new_user = User(
        nama_lengkap=data["nama_lengkap"],
        no_telepon=data["no_telepon"],
        email=data["email"],
        password=hashed_password,
    )
    try:
        db.session.add(new_user)
        db.session.commit()
        return jsonify({"message": "Registrasi berhasil!"}), 201
    except Exception as e:
        db.session.rollback()
        return jsonify({"error": str(e)}), 500


@app.route("/login", methods=["POST", "OPTIONS"])
def login():
    if request.method == "OPTIONS":
        return jsonify({"message": "CORS Preflight OK"}), 200
    data = request.get_json()
    if not data or not data.get("email") or not data.get("password"):
        return jsonify({"error": "Email dan password wajib diisi"}), 400

    user = User.query.filter_by(email=data["email"]).first()
    if user and bcrypt.check_password_hash(user.password, data["password"]):
        access_token = create_access_token(
            identity=str(user.id_user),
            additional_claims={"role": user.role, "nama": user.nama_lengkap},
        )
        return (
            jsonify(
                {
                    "message": "Login berhasil!",
                    "token": access_token,
                    "user": {
                        "id_user": user.id_user,
                        "nama_lengkap": user.nama_lengkap,
                        "email": user.email,
                        "no_telepon": user.no_telepon,
                        "role": user.role,
                    },
                }
            ),
            200,
        )
    return jsonify({"error": "Email atau password salah!"}), 401


# ==========================================
# 3. API ENDPOINTS (IoT & AI)
# ==========================================
@app.route("/upload-detect", methods=["POST"])
def upload_and_detect():
    if "image" not in request.files:
        return (
            jsonify({"error": "Tidak ada file gambar (key: 'image') yang dikirim"}),
            400,
        )

    file = request.files["image"]
    if file.filename == "":
        return jsonify({"error": "Nama file kosong"}), 400

    # Ambil identitas node/MAC dari form, query, atau header ESP32-CAM
    raw_identifier = (
        request.form.get("node_id")
        or request.form.get("id_device")
        or request.form.get("mac_address")
        or request.form.get("mac")
        or request.args.get("node_id")
        or request.args.get("mac_address")
        or request.headers.get("X-Node-ID")
        or request.headers.get("X-Mac-Address")
        or ""
    ).strip()

    perangkat = None
    if raw_identifier:
        upper_id = raw_identifier.upper()
        perangkat = PerangkatIoT.query.filter(
            (func.upper(PerangkatIoT.id_device) == upper_id)
            | (func.upper(PerangkatIoT.mac_address) == upper_id)
        ).first()

    resolved_node_id = (
        perangkat.id_device
        if perangkat
        else (raw_identifier if raw_identifier else "ESP32-CAM-01")
    )

    if file:
        now_wib = get_wib_time()
        waktu_sekarang = now_wib.strftime("%Y%m%d_%H%M%S")
        filename = f"{waktu_sekarang}_esp32cam.jpg"

        filepath = os.path.join(app.config["UPLOAD_FOLDER"], filename)
        file.save(filepath)

        try:
            results = model_yolo(filepath)
            pest_count = len(results[0].boxes)

            new_log = DetectionLog(
                image_filename=filename,
                pest_count=pest_count,
                node_id=resolved_node_id,
            )
            db.session.add(new_log)
            db.session.commit()

            batas_ambang = perangkat.batas_ambang if perangkat else 50
            if pest_count >= batas_ambang:
                lokasi_str = f" ({perangkat.lokasi_lahan})" if perangkat else ""
                pesan = f"Waspada! Terdeteksi lonjakan {pest_count} ekor hama di area lahan Anda{lokasi_str}."
                new_alert = Alerts(id_log=new_log.id_log, pesan_alert=pesan)
                db.session.add(new_alert)
                db.session.commit()
                notify_owner_pest_alert(perangkat, resolved_node_id, pesan, now_wib)

            # Perbarui forecasting otomatis setiap ada tangkapan baru dari ESP32-CAM
            try:
                if perangkat:
                    _, user_nodes = get_user_devices_and_node_ids(perangkat.id_user)
                    hitung_forecasting_besok(
                        id_log_terbaru=new_log.id_log,
                        allowed_node_ids=user_nodes,
                    )
                else:
                    hitung_forecasting_besok(id_log_terbaru=new_log.id_log)
            except Exception as forecast_err:
                db.session.rollback()
                print(f"⚠️ Gagal auto-update forecasting saat upload: {forecast_err}")

            return (
                jsonify(
                    {
                        "message": "Gambar berhasil diproses dan disimpan!",
                        "filename": filename,
                        "node_id": resolved_node_id,
                        "pest_count_aktual": pest_count,
                    }
                ),
                200,
            )

        except Exception as e:
            db.session.rollback()
            return jsonify({"error": f"Gagal memproses deteksi: {str(e)}"}), 500


@app.route("/api/forecasting/hitung", methods=["POST", "GET"])
def trigger_forecasting():
    """Endpoint khusus untuk menghitung/memperbarui ramalan harian dari 7 hari terakhir"""
    try:
        id_user = get_request_user_id()
        if id_user is not None:
            _, allowed_node_ids = get_user_devices_and_node_ids(id_user)
            if not allowed_node_ids:
                return (
                    jsonify({"message": "Belum ada perangkat terdaftar.", "data": None}),
                    200,
                )
            log_terbaru = (
                DetectionLog.query.filter(
                    func.upper(DetectionLog.node_id).in_(allowed_node_ids)
                )
                .order_by(DetectionLog.id_log.desc())
                .first()
            )
            id_log = log_terbaru.id_log if log_terbaru else None
            hasil = hitung_forecasting_besok(
                id_log_terbaru=id_log, allowed_node_ids=allowed_node_ids
            )
        else:
            log_terbaru = DetectionLog.query.order_by(DetectionLog.id_log.desc()).first()
            id_log = log_terbaru.id_log if log_terbaru else None
            hasil = hitung_forecasting_besok(id_log_terbaru=id_log)

        return (
            jsonify(
                {
                    "message": "Forecasting harian berhasil diperbarui!",
                    "data": hasil,
                }
            ),
            200,
        )
    except Exception as e:
        db.session.rollback()
        return jsonify({"error": f"Gagal menghitung forecasting: {str(e)}"}), 500


# ==========================================
# 4. API ENDPOINTS (ADMIN DASHBOARD)
# ==========================================
@app.route("/api/admin/perangkat", methods=["GET", "POST", "OPTIONS"])
def manage_perangkat():
    if request.method == "OPTIONS":
        return jsonify({"message": "CORS Preflight OK"}), 200

    if request.method == "GET":
        perangkat = PerangkatIoT.query.all()
        users_map = {u.id_user: u.nama_lengkap for u in User.query.all()}
        hasil = [
            {
                "id_device": p.id_device,
                "id_user": p.id_user,
                "nama_user": users_map.get(p.id_user, "Tidak diketahui"),
                "mac_address": p.mac_address,
                "lokasi_lahan": p.lokasi_lahan,
                "status_aktif": p.status_aktif,
            }
            for p in perangkat
        ]
        return jsonify(hasil), 200

    if request.method == "POST":
        data = request.get_json() or {}
        mac_address = (data.get("mac_address") or "").strip().upper()
        lokasi_lahan = (data.get("lokasi_lahan") or "").strip()
        id_user = data.get("id_user")

        if (
            not mac_address
            or not lokasi_lahan
            or id_user is None
            or str(id_user).strip() == ""
        ):
            return (
                jsonify(
                    {
                        "error": "MAC Address, Lokasi Lahan, dan User ID wajib diisi!"
                    }
                ),
                400,
            )

        try:
            id_user_int = int(id_user)
        except (ValueError, TypeError):
            return jsonify({"error": "User ID harus berupa angka yang valid!"}), 400

        owner = db.session.get(User, id_user_int)
        if not owner:
            return (
                jsonify({"error": f"User dengan ID {id_user_int} tidak ditemukan!"}),
                404,
            )

        if PerangkatIoT.query.filter(
            func.upper(PerangkatIoT.mac_address) == mac_address
        ).first():
            return jsonify({"error": "MAC Address sudah terdaftar!"}), 409

        existing_nums = []
        for p in PerangkatIoT.query.all():
            if p.id_device and p.id_device.startswith("DEV-"):
                try:
                    existing_nums.append(int(p.id_device.split("-")[1]))
                except ValueError:
                    pass
        next_num = (max(existing_nums) + 1) if existing_nums else 1
        id_device = f"DEV-{next_num:03d}"

        new_device = PerangkatIoT(
            id_device=id_device,
            id_user=id_user_int,
            mac_address=mac_address,
            lokasi_lahan=lokasi_lahan,
            batas_ambang=50,
        )
        try:
            db.session.add(new_device)
            db.session.commit()
            return (
                jsonify(
                    {
                        "message": f"Perangkat {id_device} berhasil didaftarkan untuk {owner.nama_lengkap} (ID: {id_user_int})!"
                    }
                ),
                201,
            )
        except Exception as e:
            db.session.rollback()
            return jsonify({"error": str(e)}), 500


@app.route("/api/admin/users", methods=["GET", "POST", "OPTIONS"])
def manage_users():
    if request.method == "OPTIONS":
        return jsonify({"message": "CORS Preflight OK"}), 200

    if request.method == "GET":
        users = User.query.all()
        hasil = [
            {
                "id_user": u.id_user,
                "nama_lengkap": u.nama_lengkap,
                "email": u.email,
                "role": u.role,
            }
            for u in users
        ]
        return jsonify(hasil), 200

    if request.method == "POST":
        data = request.get_json()
        nama = data.get("nama_lengkap")
        email = data.get("email")
        role = data.get("role")
        password = data.get("password")

        if not nama or not email or not role or not password:
            return jsonify({"error": "Semua kolom wajib diisi!"}), 400

        if User.query.filter_by(email=email).first():
            return jsonify({"error": "Email sudah digunakan!"}), 409

        hashed_password = bcrypt.generate_password_hash(password).decode("utf-8")

        new_user = User(
            nama_lengkap=nama,
            email=email,
            role=role,
            no_telepon="-",
            password=hashed_password,
        )
        try:
            db.session.add(new_user)
            db.session.commit()
            return jsonify({"message": f"Akun {role} berhasil dibuat!"}), 201
        except Exception as e:
            db.session.rollback()
            return jsonify({"error": str(e)}), 500


# ==========================================
# 5. API ENDPOINTS (USER DASHBOARD)
# ==========================================
@app.route("/api/user/dashboard", methods=["GET", "OPTIONS"])
def user_dashboard():
    if request.method == "OPTIONS":
        return jsonify({"message": "CORS Preflight OK"}), 200

    try:
        id_user = get_request_user_id()
        user_devices, allowed_node_ids = get_user_devices_and_node_ids(id_user)

        # Jika user tidak dikenali atau belum memiliki perangkat yang didaftarkan admin
        if not allowed_node_ids:
            return (
                jsonify(
                    {
                        "summary": {
                            "total_hama_hari_ini": 0,
                            "status_lahan": "Aman",
                            "total_perangkat": 0,
                            "perangkat_online": 0,
                        },
                        "grafik": [],
                        "forecasting": [],
                    }
                ),
                200,
            )

        # Perbarui forecasting harian khusus dari perangkat milik user ini
        try:
            log_terbaru = (
                DetectionLog.query.filter(
                    func.upper(DetectionLog.node_id).in_(allowed_node_ids)
                )
                .order_by(DetectionLog.id_log.desc())
                .first()
            )
            hitung_forecasting_besok(
                id_log_terbaru=log_terbaru.id_log if log_terbaru else None,
                allowed_node_ids=allowed_node_ids,
            )
        except Exception as forecast_err:
            db.session.rollback()
            print(f"⚠️ Peringatan update forecasting otomatis: {forecast_err}")

        total_devices = len(user_devices)
        online_devices = sum(
            1 for d in user_devices if d.status_aktif == "aktif"
        )

        today = get_wib_time().date()
        today_hama = (
            db.session.query(func.sum(DetectionLog.pest_count))
            .filter(
                func.date(DetectionLog.timestamp) == today,
                func.upper(DetectionLog.node_id).in_(allowed_node_ids),
            )
            .scalar()
            or 0
        )

        status_lahan = "Aman" if today_hama < 100 else "Waspada"

        tujuh_hari_lalu = today - timedelta(days=6)

        grafik_query = (
            db.session.query(
                func.date(DetectionLog.timestamp).label("tanggal"),
                func.sum(DetectionLog.pest_count).label("total_hama"),
            )
            .filter(
                func.date(DetectionLog.timestamp) >= tujuh_hari_lalu,
                func.upper(DetectionLog.node_id).in_(allowed_node_ids),
            )
            .group_by(func.date(DetectionLog.timestamp))
            .order_by(func.date(DetectionLog.timestamp).asc())
            .all()
        )

        nama_hari_id = ["Senin", "Selasa", "Rabu", "Kamis", "Jumat", "Sabtu", "Minggu"]
        grafik_data = []
        for row in grafik_query:
            tanggal_obj = row.tanggal
            if isinstance(tanggal_obj, str):
                tanggal_obj = datetime.strptime(tanggal_obj, "%Y-%m-%d").date()

            hari_index = tanggal_obj.weekday()
            nama_hari = nama_hari_id[hari_index]

            grafik_data.append(
                {
                    "tanggal": str(tanggal_obj),
                    "hari": nama_hari,
                    "total": int(row.total_hama),
                }
            )

        forecast_logs = (
            ForecastingLog.query.join(
                DetectionLog, ForecastingLog.id_log == DetectionLog.id_log
            )
            .filter(func.upper(DetectionLog.node_id).in_(allowed_node_ids))
            .order_by(
                ForecastingLog.waktu_kalkulasi.desc(),
                ForecastingLog.id_prediksi.desc(),
            )
            .limit(5)
            .all()
        )

        forecast_data = []
        for f in forecast_logs:
            forecast_data.append(
                {
                    "tanggal_prediksi": str(f.tanggal_prediksi),
                    "jumlah_prediksi": float(f.jumlah_prediksi),
                    "waktu_kalkulasi": (
                        f.waktu_kalkulasi.isoformat() if f.waktu_kalkulasi else ""
                    ),
                }
            )

        return (
            jsonify(
                {
                    "summary": {
                        "total_hama_hari_ini": today_hama,
                        "status_lahan": status_lahan,
                        "total_perangkat": total_devices,
                        "perangkat_online": online_devices,
                    },
                    "grafik": grafik_data,
                    "forecasting": forecast_data,
                }
            ),
            200,
        )

    except Exception as e:
        return jsonify({"error": str(e)}), 500


# ==========================================
# 6. API ENDPOINTS (LOG HAMA & IMAGE VIEWER)
# ==========================================
@app.route("/uploads/<path:filename>")
def serve_image(filename):
    return send_from_directory(app.config["UPLOAD_FOLDER"], filename)


@app.route("/api/user/logs", methods=["GET", "OPTIONS"])
def get_user_logs():
    if request.method == "OPTIONS":
        return jsonify({"message": "CORS Preflight OK"}), 200

    try:
        id_user = get_request_user_id()
        _, allowed_node_ids = get_user_devices_and_node_ids(id_user)

        if not allowed_node_ids:
            return (
                jsonify(
                    {
                        "logs": [],
                        "total_hama_3_hari": 0,
                        "status": "Aman",
                    }
                ),
                200,
            )

        tiga_hari_lalu = get_wib_time() - timedelta(days=3)
        logs = (
            DetectionLog.query.filter(
                DetectionLog.timestamp >= tiga_hari_lalu,
                func.upper(DetectionLog.node_id).in_(allowed_node_ids),
            )
            .order_by(DetectionLog.timestamp.desc())
            .all()
        )

        hasil = []
        total_hama = 0
        for log in logs:
            total_hama += log.pest_count
            hasil.append(
                {
                    "id_log": log.id_log,
                    "image_filename": log.image_filename,
                    "image_url": f"https://smart-pest-trap-api.indonesiacentral.cloudapp.azure.com/uploads/{log.image_filename}",
                    "pest_count": log.pest_count,
                    "node_id": log.node_id,
                    "timestamp": log.timestamp.isoformat(),
                }
            )

        return (
            jsonify(
                {
                    "logs": hasil,
                    "total_hama_3_hari": total_hama,
                    "status": "Aman" if total_hama < 100 else "Waspada",
                }
            ),
            200,
        )

    except Exception as e:
        return jsonify({"error": str(e)}), 500


# ==========================================
# 7. API ENDPOINTS (NOTIFIKASI & LAPORAN HARIAN)
# ==========================================
@app.route("/api/user/notifications", methods=["GET", "POST", "OPTIONS"])
def user_notifications():
    if request.method == "OPTIONS":
        return jsonify({"message": "CORS Preflight OK"}), 200

    try:
        id_user = get_request_user_id()
        _, allowed_node_ids = get_user_devices_and_node_ids(id_user)

        if not allowed_node_ids:
            return jsonify({"alerts": [], "unread_count": 0}), 200

        # Fallback: pastikan laporan harian kemarin sudah terbuat jika belum jalan di scheduler
        generate_daily_report_for_user(id_user, allowed_node_ids)

        if request.method == "POST":
            data = request.get_json() or {}
            if data.get("action") == "read_all":
                unread_alerts = (
                    Alerts.query.join(
                        DetectionLog, Alerts.id_log == DetectionLog.id_log
                    )
                    .filter(
                        Alerts.status_baca == "unread",
                        func.upper(DetectionLog.node_id).in_(allowed_node_ids),
                    )
                    .all()
                )
                for a in unread_alerts:
                    a.status_baca = "read"
                db.session.commit()
                return jsonify({"message": "Semua notifikasi ditandai dibaca"}), 200

            if data.get("id_alert"):
                alert = (
                    Alerts.query.join(
                        DetectionLog, Alerts.id_log == DetectionLog.id_log
                    )
                    .filter(
                        Alerts.id_alert == data["id_alert"],
                        func.upper(DetectionLog.node_id).in_(allowed_node_ids),
                    )
                    .first()
                )
                if alert:
                    alert.status_baca = "read"
                    db.session.commit()
                    return jsonify({"message": "Notifikasi ditandai dibaca"}), 200

        alerts = (
            Alerts.query.join(DetectionLog, Alerts.id_log == DetectionLog.id_log)
            .filter(func.upper(DetectionLog.node_id).in_(allowed_node_ids))
            .order_by(Alerts.waktu_alert.desc())
            .all()
        )
        hasil = []
        unread_count = 0
        for a in alerts:
            if a.status_baca == "unread":
                unread_count += 1
            hasil.append(
                {
                    "id_alert": a.id_alert,
                    "id_log": a.id_log,
                    "pesan_alert": a.pesan_alert,
                    "status_baca": a.status_baca,
                    "waktu_alert": a.waktu_alert.isoformat(),
                }
            )

        return jsonify({"alerts": hasil, "unread_count": unread_count}), 200

    except Exception as e:
        db.session.rollback()
        return jsonify({"error": str(e)}), 500


@app.route("/api/user/test-whatsapp", methods=["POST", "OPTIONS"])
def test_whatsapp():
    """Endpoint bantu untuk mengetes pengiriman WhatsApp ke nomor user terdaftar."""
    if request.method == "OPTIONS":
        return jsonify({"message": "CORS Preflight OK"}), 200

    id_user = get_request_user_id()
    if id_user is None:
        return jsonify({"error": "Parameter id_user wajib dikirim"}), 400

    user = db.session.get(User, id_user)
    if not user:
        return jsonify({"error": "User tidak ditemukan"}), 404

    pesan_tes = (
        "✅ *TES NOTIFIKASI SMART PEST TRAP*\n\n"
        f"Halo {user.nama_lengkap},\n"
        "Integrasi notifikasi WhatsApp Anda sudah aktif dan terhubung dengan sistem."
    )
    ok, detail = send_whatsapp_fonnte(user.no_telepon, pesan_tes)
    if ok:
        return (
            jsonify(
                {
                    "message": f"Pesan tes WhatsApp berhasil dikirim ke {user.no_telepon}",
                    "detail": detail,
                }
            ),
            200,
        )
    return jsonify({"error": "Gagal mengirim pesan WhatsApp", "detail": detail}), 502


@app.route("/api/user/trigger-daily-report", methods=["POST", "OPTIONS"])
def trigger_daily_report():
    """Endpoint bantu untuk menjalankan pengecekan laporan harian secara manual."""
    if request.method == "OPTIONS":
        return jsonify({"message": "CORS Preflight OK"}), 200

    summary = generate_all_daily_reports()
    return (
        jsonify(
            {
                "message": "Pengecekan laporan harian selesai dijalankan.",
                "summary": summary,
            }
        ),
        200,
    )


# ==========================================
# 8. API ENDPOINTS (PENGATURAN PROFIL)
# ==========================================
@app.route("/api/user/profile/<int:id_user>", methods=["GET", "PUT", "OPTIONS"])
def manage_profile(id_user):
    if request.method == "OPTIONS":
        return jsonify({"message": "CORS Preflight OK"}), 200

    user = db.session.get(User, id_user)
    if not user:
        return jsonify({"error": "User tidak ditemukan"}), 404

    if request.method == "GET":
        return (
            jsonify(
                {
                    "id_user": user.id_user,
                    "nama_lengkap": user.nama_lengkap,
                    "no_telepon": user.no_telepon,
                    "email": user.email,
                    "notif_trap_app": (
                        True if user.notif_trap_app is None else bool(user.notif_trap_app)
                    ),
                    "notif_trap_wa": (
                        True if user.notif_trap_wa is None else bool(user.notif_trap_wa)
                    ),
                    "notif_report_app": (
                        True
                        if user.notif_report_app is None
                        else bool(user.notif_report_app)
                    ),
                    "notif_report_wa": (
                        True
                        if user.notif_report_wa is None
                        else bool(user.notif_report_wa)
                    ),
                }
            ),
            200,
        )

    if request.method == "PUT":
        data = request.get_json() or {}
        if "nama_lengkap" in data:
            user.nama_lengkap = data["nama_lengkap"]
        if "no_telepon" in data:
            user.no_telepon = data["no_telepon"]
        if "notif_trap_app" in data:
            user.notif_trap_app = bool(data["notif_trap_app"])
        if "notif_trap_wa" in data:
            user.notif_trap_wa = bool(data["notif_trap_wa"])
        if "notif_report_app" in data:
            user.notif_report_app = bool(data["notif_report_app"])
        if "notif_report_wa" in data:
            user.notif_report_wa = bool(data["notif_report_wa"])

        try:
            db.session.commit()
            return jsonify({"message": "Profil berhasil diperbarui!"}), 200
        except Exception as e:
            db.session.rollback()
            return jsonify({"error": str(e)}), 500


# Aktifkan scheduler otomatis pukul 00:00 WIB saat aplikasi dimuat oleh Gunicorn/Flask
start_daily_report_scheduler()


if __name__ == "__main__":
    with app.app_context():
        db.create_all()
    app.run(
        host=os.getenv("APP_HOST", "127.0.0.1"),
        port=int(os.getenv("APP_PORT", "5000")),
        debug=os.getenv("FLASK_DEBUG", "false").lower() == "true",
    )