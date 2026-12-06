#!/bin/bash
# Fetch pinned host binaries into /opt/sandbox-mcp/bin.
set -euo pipefail
export PATH=/usr/sbin:/usr/bin:/sbin:/bin

DEST=${DEST:-/opt/sandbox-mcp/bin}
CH_VER=${CH_VER:-v55.0}
KERNEL_TAG=${KERNEL_TAG:-ch-release-v7.2.8-20261125}
# GitLab virtio-fs/virtiofsd releases ship source archives only (checked: no
# static linux-amd64 binary on v1.15.0). Distro package: Debian/Ubuntu
# "virtiofsd" (Noble: 1.10.0). Copied into DEST when present.

log(){ printf '[%s | %s | %s]: %s\n' "$(date '+%Y-%m-%d %H:%M:%S.%3N')" "$1" "$2" "${3:-}"; }

if [[ $(id -u) -ne 0 ]]; then
  log fetch FAILED "run as root"
  exit 1
fi
if ! command -v curl >/dev/null 2>&1; then
  log fetch FAILED "missing curl"
  exit 1
fi

CH_NAME=cloud-hypervisor
CH_ASSET="${CH_NAME}-static"
CH_URL="https://github.com/cloud-hypervisor/cloud-hypervisor/releases/download/${CH_VER}/${CH_ASSET}"
KERN_URL="https://github.com/cloud-hypervisor/linux/releases/download/${KERNEL_TAG}/vmlinux-x86_64"

mkdir -p "$DEST"
work=$(mktemp -d /tmp/sbx-hv.XXXXXX)
trap 'rm -rf "$work"' EXIT

fetch() {
  local url=$1 dest=$2
  log download START "$url"
  code=$(curl -fsSL -o "$dest" -w '%{http_code}' "$url" || true)
  if [[ $code != 200 && $code != 000 ]]; then
    if [[ ! -s $dest ]]; then
      log download FAILED "HTTP ${code} ${url}"
      exit 1
    fi
  fi
  if [[ ! -s $dest ]]; then
    log download FAILED "empty file from ${url}"
    exit 1
  fi
  log download DONE "$(ls -lh "$dest" | awk '{print $5}')"
}

# Checksum files are not published next to these assets (HEAD of *.sha256 is 404).
fetch "$CH_URL" "$work/$CH_ASSET"
chmod 755 "$work/$CH_ASSET"
mv -f "$work/$CH_ASSET" "$DEST/$CH_NAME"

fetch "$KERN_URL" "$work/vmlinux-x86_64"
chmod 644 "$work/vmlinux-x86_64"
mv -f "$work/vmlinux-x86_64" "$DEST/vmlinux"

VFS=""
for p in /usr/libexec/virtiofsd /usr/lib/qemu/virtiofsd /usr/bin/virtiofsd; do
  if [[ -x $p ]]; then
    VFS=$p
    break
  fi
done
if [[ -z $VFS ]]; then
  if command -v apt-get >/dev/null 2>&1; then
    log virtiofsd START "no GitLab static binary; installing distro package virtiofsd"
    DEBIAN_FRONTEND=noninteractive apt-get install -y virtiofsd >/tmp/sbx-virtiofsd-apt.log
    for p in /usr/libexec/virtiofsd /usr/lib/qemu/virtiofsd /usr/bin/virtiofsd; do
      if [[ -x $p ]]; then
        VFS=$p
        break
      fi
    done
  fi
fi
if [[ -z $VFS ]]; then
  log virtiofsd FAILED "no usable prebuilt binary on gitlab.com/virtio-fs/virtiofsd; install the distro package 'virtiofsd' (Debian/Ubuntu) and re-run"
  exit 1
fi
cp -a "$VFS" "$DEST/virtiofsd"
chmod 755 "$DEST/virtiofsd"
log virtiofsd DONE "from ${VFS}"

log versions START
"$DEST/$CH_NAME" --version || true
"$DEST/virtiofsd" --version 2>&1 | head -5 || true
echo "kernel: ${KERNEL_TAG} $(ls -lh "$DEST/vmlinux" | awk '{print $5}')"
log fetch DONE "$DEST"
ls -l "$DEST/$CH_NAME" "$DEST/vmlinux" "$DEST/virtiofsd"
