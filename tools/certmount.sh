#!/system/bin/sh
# 自举式把 mitmproxy CA 挂载到 Android 系统证书目录（覆盖 Android 7-14 与 init/zygote 命名空间）
CERT_NAME="${1:-c8750f0d.0}"
SRC=/data/local/tmp/cacerts

mkdir -p "$SRC" 2>/dev/null || true

# 确定源系统证书目录（保留全部系统原有根证书，防止关闭代理后 HTTPS 断网）
BASE_CACERTS=""
if [ -d /apex/com.android.conscrypt/cacerts ] && [ "$(ls /apex/com.android.conscrypt/cacerts 2>/dev/null | wc -l)" -ge 10 ]; then
  BASE_CACERTS=/apex/com.android.conscrypt/cacerts
elif [ -d /system/etc/security/cacerts ]; then
  BASE_CACERTS=/system/etc/security/cacerts
fi

if [ "$(ls "$SRC" 2>/dev/null | wc -l)" -lt 10 ] && [ -n "$BASE_CACERTS" ]; then
  cp -f "$BASE_CACERTS"/* "$SRC"/ 2>/dev/null || true
fi

if [ -f "/data/local/tmp/$CERT_NAME" ]; then
  cp -f "/data/local/tmp/$CERT_NAME" "$SRC/$CERT_NAME" 2>/dev/null || true
fi

chmod 755 "$SRC" 2>/dev/null || true
chmod 644 "$SRC"/* 2>/dev/null || true
chcon u:object_r:system_file:s0 "$SRC"/* 2>/dev/null || true

for DST in /system/etc/security/cacerts /apex/com.android.conscrypt/cacerts; do
  if [ ! -d "$DST" ]; then
    continue
  fi
  if [ ! -f "$DST/$CERT_NAME" ] || ! cmp -s "$SRC/$CERT_NAME" "$DST/$CERT_NAME" 2>/dev/null; then
    mount -o bind "$SRC" "$DST" 2>&1 && echo "OK self $DST" || echo "FAIL self $DST"
  else
    echo "SKIP self $DST (already mounted)"
  fi
  for p in 1 $(pidof zygote 2>/dev/null) $(pidof zygote64 2>/dev/null) $(pidof webview_zygote 2>/dev/null); do
    if nsenter -t "$p" -m -- cmp -s "$SRC/$CERT_NAME" "$DST/$CERT_NAME" 2>/dev/null; then
      echo "SKIP $p $DST"
      continue
    fi
    if nsenter -t "$p" -m -- mount -o bind "$SRC" "$DST" 2>/dev/null; then
      echo "OK $p $DST"
    else
      echo "FAIL $p $DST"
    fi
  done
done

echo "--- verify ---"
for DST in /system/etc/security/cacerts /apex/com.android.conscrypt/cacerts; do
  if [ ! -d "$DST" ]; then
    continue
  fi
  for p in 1 $(pidof zygote 2>/dev/null) $(pidof zygote64 2>/dev/null) $(pidof webview_zygote 2>/dev/null); do
    n=$(nsenter -t "$p" -m -- ls "$DST" 2>/dev/null | wc -l)
    h=$(nsenter -t "$p" -m -- ls "$DST/$CERT_NAME" 2>/dev/null)
    echo "pid $p $DST: count=$n mitm=$h"
  done
done
