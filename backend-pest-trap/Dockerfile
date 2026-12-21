# 1. Gunakan base image Python 3.10 yang ringan (sesuai environment model Anda)
FROM python:3.10-slim

# 2. Tentukan folder kerja di dalam container
WORKDIR /app

# 3. Instal dependensi grafis Linux (Wajib untuk OpenCV & YOLO)
RUN apt-get update && apt-get install -y --no-install-recommends \
    libgl1 \
    libglib2.0-0 \
    && rm -rf /var/lib/apt/lists/*

# 4. Arahkan folder cache YOLO & Matplotlib ke /tmp
ENV YOLO_CONFIG_DIR=/tmp/Ultralytics
ENV MPLCONFIGDIR=/tmp/matplotlib

# 5. Upgrade pip (versi terkunci) lalu instal library
COPY requirements.txt .
RUN pip install --no-cache-dir --only-binary :all: pip==26.3.1
RUN pip install --no-cache-dir -r requirements.txt

# 6. Salin hanya file backend yang diperlukan (app.py, best.pt, model_forecasting.pkl)
COPY app.py best.pt model_forecasting.pkl ./

# 7. Buat folder uploads dengan izin aman
RUN mkdir -p /app/uploads && chmod -R 755 /app/uploads

# 8. Buka port 5000 sesuai konfigurasi frontend, ESP32-CAM, dan docker-compose
EXPOSE 5000

# 9. Jalankan server produksi Flask menggunakan Gunicorn di port 5000
CMD ["gunicorn", "--bind", "0.0.0.0:5000", "--workers", "1", "--threads", "4", "--timeout", "120", "app:app"]