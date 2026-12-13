#!/usr/bin/env bash
# Cross-compile ffmpeg + ffprobe (libx265 + libzimg/zscale) untuk Android arm64.
# Hasil: build/out/libffmpeg.so dan build/out/libffprobe.so
# CATATAN: belum pernah dijalankan; kalau gagal, kirim log error-nya untuk diperbaiki.
set -euo pipefail
: "${ANDROID_NDK_HOME:?ANDROID_NDK_HOME belum di-set}"

API=26
HOST=aarch64-linux-android
TC="$ANDROID_NDK_HOME/toolchains/llvm/prebuilt/linux-x86_64"
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
W="$ROOT/build"; PREFIX="$W/prefix"; OUT="$W/out"
mkdir -p "$W/src" "$PREFIX" "$OUT"

export PATH="$TC/bin:$PATH"
export CC="$TC/bin/${HOST}${API}-clang" CXX="$TC/bin/${HOST}${API}-clang++"
export AR=llvm-ar RANLIB=llvm-ranlib STRIP=llvm-strip NM=llvm-nm
export PKG_CONFIG_LIBDIR="$PREFIX/lib/pkgconfig" PKG_CONFIG_PATH="$PREFIX/lib/pkgconfig"

fix_pc() {
  # NDK tidak punya libstdc++/librt; pakai libc++ statis
  sed -i 's/-lstdc++/-lc++_static -lc++abi/g; s/-lrt//g; s/-lpthread//g; s/-lgcc_s//g' "$PREFIX"/lib/pkgconfig/*.pc
}

echo "=== zimg (zscale) ==="
cd "$W/src"
[ -d zimg ] || git clone --depth 1 --branch release-3.0.5 --recurse-submodules https://github.com/sekrit-twc/zimg.git
cd zimg
./autogen.sh
./configure --host=$HOST --prefix="$PREFIX" --disable-shared --enable-static --with-pic
make -j"$(nproc)"
make install
fix_pc

echo "=== x265 ==="
cd "$W/src"
[ -d x265 ] || git clone --depth 1 --branch 3.6 https://bitbucket.org/multicoreware/x265_git.git x265
build_x265() {
  rm -rf "$W/src/build-x265"
  cmake -S "$W/src/x265/source" -B "$W/src/build-x265" -G Ninja \
    -DCMAKE_TOOLCHAIN_FILE="$ANDROID_NDK_HOME/build/cmake/android.toolchain.cmake" \
    -DANDROID_ABI=arm64-v8a -DANDROID_PLATFORM=android-$API \
    -DCMAKE_INSTALL_PREFIX="$PREFIX" -DCMAKE_BUILD_TYPE=Release \
    -DENABLE_SHARED=OFF -DENABLE_CLI=OFF -DENABLE_ASSEMBLY="$1"
  cmake --build "$W/src/build-x265" -j"$(nproc)"
  cmake --install "$W/src/build-x265"
}
# coba dengan assembly NEON (jauh lebih cepat); kalau gagal, ulangi tanpa assembly
build_x265 ON || { echo "x265 + asm gagal, ulangi tanpa asm"; build_x265 OFF; }
fix_pc

echo "=== ffmpeg ==="
cd "$W/src"
[ -d ffmpeg ] || git clone --depth 1 --branch n7.1 https://github.com/FFmpeg/FFmpeg.git ffmpeg
cd ffmpeg
./configure \
  --prefix="$W/ffout" \
  --enable-cross-compile --target-os=android --arch=aarch64 --cpu=armv8-a \
  --cc="$CC" --cxx="$CXX" --ar="$AR" --ranlib="$RANLIB" --strip="$STRIP" --nm="$NM" \
  --pkg-config=pkg-config --pkg-config-flags=--static \
  --enable-gpl --enable-libx265 --enable-libzimg \
  --disable-autodetect --disable-doc --disable-debug --disable-network \
  --disable-shared --enable-static --enable-pic --disable-ffplay \
  --extra-cflags="-I$PREFIX/include -fPIE" \
  --extra-ldflags="-L$PREFIX/lib -pie" \
  --extra-libs="-lm"
make -j"$(nproc)"

cp ffmpeg  "$OUT/libffmpeg.so"
cp ffprobe "$OUT/libffprobe.so"
"$STRIP" "$OUT"/*.so
file "$OUT"/*.so
echo "Selesai -> $OUT"
