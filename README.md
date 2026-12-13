# SDR ke HDR (APK mandiri)

Isi: app Android (WebView) yang menjalankan `sdr2hdr.py` lewat Chaquopy, plus ffmpeg arm64 (zscale + libx265) hasil build sendiri.

## Cara build (tanpa Android Studio)
1. Buat repo GitHub, push seluruh isi folder ini ke branch `main`.
2. Buka tab **Actions** -> workflow **build-apk** -> Run workflow (otomatis jalan juga tiap push).
3. Job `ffmpeg` pertama kali lama (30-60 menit), lalu di-cache.
4. Unduh artifact **sdr2hdr-apk** (isinya `app-debug.apk`), install di HP.

## Catatan
- Dolby Vision belum ada di versi ini (butuh MP4Box + dovi_tool arm64).
- Hasil konversi tersimpan di `Movies/SDR2HDR`.
- `scripts/build_ffmpeg.sh` belum pernah dites; kalau gagal, kirim log error-nya.
