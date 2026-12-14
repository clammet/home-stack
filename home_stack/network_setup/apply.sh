#!/bin/bash
set -euo pipefail
umask 077

exec 9>/run/lock/home-stack-setup.lock
flock -n 9
test -f /var/lib/home-stack-bootstrap/enrolled
test ! -f /etc/home-stack/config.json
# The transaction can see the root home subvolume when it starts.
bundle=$(mktemp -d /root/.home-stack-setup.XXXXXX)
trap 'rm -rf -- "$bundle"' EXIT
tar -xf - -C "$bundle"
transactional-update --non-interactive run /bin/bash -eu -c '
    cd "$1"
    bash script
    systemctl disable home-stack-bootstrap.service
    rm -f /etc/systemd/system/home-stack-bootstrap.service \
        /etc/systemd/system-preset/00-home-stack-bootstrap.preset \
        /etc/ssh/sshd_config.d/01-home-stack-bootstrap.conf \
        /etc/NetworkManager/system-connections/home-stack-bootstrap.nmconnection
    rm -rf /etc/home-stack-bootstrap
' home-stack-setup "$bundle"
printf 'Home Stack is staged. The Pi will reboot and pull its containers.\n'
systemd-run --unit=home-stack-setup-reboot --on-active=5s /usr/bin/systemctl reboot
