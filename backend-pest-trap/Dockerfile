# 1. Gunakan base image Python 3.10 yang ringan (sesuai environment model Anda)
FROM python:3.10-slim

# 2. Tentukan folder kerja di dalam container
WORKDIR /app

# 3. Instal dependensi grafis Linux (Wajib untuk OpenCV & YOLO)
RUN apt-get update && apt-get install -y --no-install-recommends \
    libgl1 \
    libglib2.0-0 \
    && rm -rf /var/lib/apt/lists/*

# 4. Arahkan folder cache YOLO & Matplotlib ke /tmp agar aman di Hugging Face
ENV YOLO_CONFIG_DIR=/tmp/Ultralytics
ENV MPLCONFIGDIR=/tmp/matplotlib

# 5. Salin requirements dan instal library
COPY requirements.txt .
RUN pip install --upgrade pip
RUN pip install --no-cache-dir -r requirements.txt

# 6. Salin seluruh file backend (app.py, best.pt, model_forecasting.pkl)
COPY . .

# 7. Buat folder uploads dengan izin penuh untuk user non-root Hugging Face
RUN mkdir -p /app/uploads && chmod -R 777 /app/uploads

# 8. Buka port standar Hugging Face Spaces (7860)
EXPOSE 7860

# 9. Jalankan server produksi Flask menggunakan Gunicorn
CMD ["gunicorn", "--bind", "0.0.0.0:7860", "--workers", "1", "--threads", "4", "--timeout", "120", "app:app"]