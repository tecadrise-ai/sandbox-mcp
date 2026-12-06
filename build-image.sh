#!/bin/bash
# Build the Alpine guest disk from official minirootfs. No prior image required.
set -euo pipefail
export PATH=/usr/sbin:/usr/bin:/sbin:/bin

ALPINE_VERSION=${ALPINE_VERSION:-3.21}
ARCH=${ARCH:-x86_64}
SIZE=${SIZE:-4G}
OUT=${OUT:-/var/lib/sandbox-mcp/base/alpine.ext4}
FORCE=${FORCE:-0}
PLAYWRIGHT_CORE_VER=${PLAYWRIGHT_CORE_VER:-1.52.0}

PACKAGES=${PACKAGES:-"bash curl git ca-certificates procps sudo socat python3 nodejs npm chromium ttf-freefont font-noto xvfb x11vnc openbox xdotool iproute2 kmod dbus"}

log(){ printf '[%s | %s | %s]: %s\n' "$(date '+%Y-%m-%d %H:%M:%S.%3N')" "$1" "$2" "${3:-}"; }

if [[ $(id -u) -ne 0 ]]; then
  log build FAILED "run as root"
  exit 1
fi

need=""
for t in curl sha256sum mkfs.ext4 mount chroot tar; do
  if ! command -v "$t" >/dev/null 2>&1; then
    need="$need $t"
  fi
done
if [[ -n $need ]]; then
  log build FAILED "missing host tools:$need"
  exit 1
fi

resolve_patch() {
  local ver=$1
  case $ver in
    *.*.*) printf '%s' "$ver" ;;
    *.*)
      local html names
      html=$(curl -fsSL "https://dl-cdn.alpinelinux.org/alpine/v${ver}/releases/${ARCH}/")
      names=$(printf '%s' "$html" | grep -oE "alpine-minirootfs-${ver}\\.[0-9]+-${ARCH}\\.tar\\.gz" | sed "s/alpine-minirootfs-//;s/-${ARCH}\\.tar\\.gz//" | sort -t. -k1,1n -k2,2n -k3,3n | tail -1)
      if [[ -z $names ]]; then
        log alpine FAILED "could not find a minirootfs for ${ver} ${ARCH}"
        exit 1
      fi
      printf '%s' "$names"
      ;;
    *)
      log alpine FAILED "ALPINE_VERSION must be like 3.21 or 3.21.9"
      exit 1
      ;;
  esac
}

FULL_VER=$(resolve_patch "$ALPINE_VERSION")
MM=$(printf '%s' "$FULL_VER" | cut -d. -f1-2)
TARBALL="alpine-minirootfs-${FULL_VER}-${ARCH}.tar.gz"
BASE_URL="https://dl-cdn.alpinelinux.org/alpine/v${MM}/releases/${ARCH}"
URL="${BASE_URL}/${TARBALL}"
SHA_URL="${URL}.sha256"

if [[ -e $OUT && $FORCE != 1 ]]; then
  log build FAILED "refusing to overwrite ${OUT} (set FORCE=1)"
  exit 1
fi

outdir=$(dirname "$OUT")
mkdir -p "$outdir"
tmpimg="${OUT}.tmp.$$"
work=$(mktemp -d /tmp/sbx-img.XXXXXX)
mnt=$(mktemp -d /tmp/sbx-mnt.XXXXXX)
mounted=0
binds=0

cleanup() {
  if [[ $binds -eq 1 ]]; then
    umount -l "$mnt/dev" "$mnt/proc" "$mnt/sys" 2>/dev/null || true
    binds=0
  fi
  if [[ $mounted -eq 1 ]]; then
    umount -l "$mnt" 2>/dev/null || true
    mounted=0
  fi
  rmdir "$mnt" 2>/dev/null || true
  rm -rf "$work" 2>/dev/null || true
  rm -f "$tmpimg"
}
trap cleanup EXIT

log build START "alpine ${FULL_VER} ${ARCH} size=${SIZE} out=${OUT}"
t0=$(date +%s)

log download START "$URL"
curl -fsSL -o "$work/$TARBALL" "$URL"
curl -fsSL -o "$work/$TARBALL.sha256" "$SHA_URL"
(cd "$work" && sha256sum -c "$TARBALL.sha256")
log download DONE "sha256 ok"

log disk START "truncate ${SIZE} + mkfs.ext4"
truncate -s "$SIZE" "$tmpimg"
mkfs.ext4 -F -q -L sandbox "$tmpimg"
mount -o loop "$tmpimg" "$mnt"
mounted=1
tar -x -C "$mnt" -f "$work/$TARBALL"
mkdir -p "$mnt/dev" "$mnt/proc" "$mnt/sys" "$mnt/tmp" "$mnt/run" "$mnt/workspace" "$mnt/usr/local/bin"
mount --bind /dev "$mnt/dev"
mount -t proc proc "$mnt/proc"
mount -t sysfs sys "$mnt/sys"
binds=1
printf 'nameserver 1.1.1.1\nnameserver 8.8.8.8\n' > "$mnt/etc/resolv.conf"
printf 'https://dl-cdn.alpinelinux.org/alpine/v%s/main\nhttps://dl-cdn.alpinelinux.org/alpine/v%s/community\n' "$MM" "$MM" > "$mnt/etc/apk/repositories"
log disk DONE

log apk START "$PACKAGES"
chroot "$mnt" /bin/sh -c "apk update >/dev/null && apk add --no-cache $PACKAGES"
log apk DONE

log playwright START "playwright-core@${PLAYWRIGHT_CORE_VER}"
chroot "$mnt" /bin/sh -c "npm install -g playwright-core@${PLAYWRIGHT_CORE_VER} && npm cache clean --force"
log playwright DONE

if ! chroot "$mnt" id agent >/dev/null 2>&1; then
  chroot "$mnt" adduser -D -s /bin/bash -u 1000 agent
fi
mkdir -p "$mnt/home/agent" "$mnt/workspace"
chroot "$mnt" chown -R agent:agent /home/agent
log user DONE "agent uid 1000"

cat > "$mnt/usr/local/bin/start-desktop.sh" <<'DESK'
#!/bin/sh
export DISPLAY=:0 HOME=/home/agent
mkdir -p /tmp/.X11-unix
Xvfb :0 -screen 0 1280x720x24 >/tmp/xvfb.log 2>&1 &
sleep 2
openbox >/tmp/openbox.log 2>&1 &
x11vnc -display :0 -forever -shared -nopw -listen 0.0.0.0 -rfbport 5900 >/tmp/vnc.log 2>&1 &
sleep 1
rm -f /home/agent/.chromium/SingletonLock /home/agent/.chromium/SingletonSocket /home/agent/.chromium/SingletonCookie
chromium --no-sandbox --no-first-run --disable-gpu --disable-dev-shm-usage --disable-features=site-per-process --remote-debugging-address=127.0.0.1 --remote-debugging-port=9222 --remote-allow-origins=* --user-data-dir=/tmp/chromium-user about:blank >/tmp/chromium.log 2>&1 &
DESK
chmod 755 "$mnt/usr/local/bin/start-desktop.sh"

log verify START
for b in bash curl git node npm python3 chromium Xvfb x11vnc openbox xdotool socat sudo; do
  p=$(chroot "$mnt" /bin/sh -c "command -v $b" 2>/dev/null || true)
  echo "  $b: ${p:-MISSING}"
  if [[ -z ${p:-} ]]; then
    log verify FAILED "missing $b"
    exit 1
  fi
done
chroot "$mnt" /bin/sh -c 'node -v; python3 -V; chromium --version'
chroot "$mnt" /sbin/apk info | sort > "$work/final-apk.txt"
log verify DONE "packages $(wc -l < "$work/final-apk.txt")"

umount -l "$mnt/dev" "$mnt/proc" "$mnt/sys" 2>/dev/null || true
binds=0
umount "$mnt"
mounted=0
sync
mv -f "$tmpimg" "$OUT"
tmpimg=""
chmod 644 "$OUT"
ls -lh "$OUT"
du -h "$OUT" | awk '{print "du: "$0}'
t1=$(date +%s)
log build DONE "seconds=$((t1-t0)) alpine=${FULL_VER} out=${OUT}"
echo "=== packages ==="
cat "$work/final-apk.txt"
