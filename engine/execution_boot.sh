#!/bin/sh
# PID 1 inside the optional, networkless guest. Never run on the controller.
set -eu
test "$$" = 1
export PATH=/usr/sbin:/usr/bin:/sbin:/bin HOME=/root
/bin/busybox --install -s /bin
mount -t proc proc /proc
mount -t sysfs sys /sys
mount -t devtmpfs devtmpfs /dev
exec >/dev/console 2>&1
trap 'poweroff -f' EXIT
modprobe virtio_mmio || true
modprobe virtio_blk
modprobe virtio-rng || true
modprobe squashfs
mkdir /unit /squash
mount -t tmpfs -o size=1300m tmpfs /unit
cd /unit
tar xf /dev/vda
mkdir -p proc sys dev run tmp var/lib/docker usr/lib/modules
mount -t proc proc proc
mount -t sysfs sys sys
mount -t devtmpfs devtmpfs dev
mkdir -p dev/pts dev/shm
mount -t devpts devpts dev/pts
mount -t tmpfs tmpfs dev/shm
mount -t cgroup2 none sys/fs/cgroup
mount -r -t squashfs /dev/vdb /squash
mount -o bind /squash/modules usr/lib/modules
mkdir input
cd input
tar xf /dev/vdc
cd /
exec switch_root /unit /usr/bin/python3 -IB /input/execution_guest.py
