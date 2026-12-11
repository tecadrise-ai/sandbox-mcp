#!/bin/sh
mount -t proc proc /proc
mount -t sysfs sys /sys
mount -t devtmpfs dev /dev 2>/dev/null || true
mkdir -p /tmp /var/run /dev/pts /dev/shm /run /workspace
mount -t tmpfs tmpfs /tmp
mount -t tmpfs tmpfs /run
mount -t tmpfs tmpfs /dev/shm
mount -t devpts devpts /dev/pts 2>/dev/null || true
if [ -e /dev/ptmx ]; then chmod 666 /dev/ptmx; fi
ip link set lo up
IP=""
GW=""
WS_RO=""
for w in $(cat /proc/cmdline); do
  case "$w" in
    sbx_ip=*) IP=${w#*=} ;;
    sbx_gw=*) GW=${w#*=} ;;
    sbx_ws_ro=1) WS_RO=1 ;;
  esac
done
if [ -n "$IP" ]; then
  for n in $(ls /sys/class/net 2>/dev/null); do
    [ "$n" = lo ] && continue
    ip link set "$n" up
    ip addr add "$IP/24" dev "$n" 2>/dev/null || true
    if [ -n "$GW" ]; then
      ip route add default via "$GW" 2>/dev/null || true
    fi
  done
  printf 'nameserver 1.1.1.1\nnameserver 8.8.8.8\n' > /etc/resolv.conf
fi
if [ "$WS_RO" = "1" ]; then
  mount -t virtiofs -o ro hostshare /workspace 2>/tmp/virtiofs.e
else
  mount -t virtiofs hostshare /workspace 2>/tmp/virtiofs.e
fi
if grep -q hostshare /proc/mounts; then
  echo virtiofs-up
else
  echo virtiofs-fail
  cat /tmp/virtiofs.e 2>/dev/null
fi
echo net-up
modprobe vmw_vsock_virtio_transport 2>/dev/null || true
modprobe virtio_vsock 2>/dev/null || true
su -s /bin/sh agent -c /usr/local/bin/start-desktop.sh
echo desktop-ready
python3 /usr/local/bin/sbx-agent.py
exec /bin/sh
