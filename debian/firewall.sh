#!/bin/sh
# Lets the tunnel's traffic through the server's own firewall. The SNApp server filters the
# tunnel itself (only published ports, see xmrsnapp/firewall.py), so the whole interface is
# allowed here. No port on the public address is opened: the server only makes outgoing
# connections. Usage: firewall.sh open|close
IF=xmrsnapp0
case "${1:-}" in open|close) ;; *) echo "usage: firewall.sh open|close" >&2; exit 1 ;; esac
if command -v ufw >/dev/null 2>&1; then
    if [ "$1" = open ]; then ufw allow in on $IF comment xmr-llarp-snapp >/dev/null 2>&1 || true
    else ufw delete allow in on $IF >/dev/null 2>&1 || true; fi
elif command -v firewall-cmd >/dev/null 2>&1 && firewall-cmd --state >/dev/null 2>&1; then
    if [ "$1" = open ]; then a=add; else a=remove; fi
    firewall-cmd --quiet --permanent --zone=trusted --$a-interface=$IF || true
    firewall-cmd --quiet --reload || true
elif command -v iptables >/dev/null 2>&1 && [ -f /etc/iptables/rules.v4 ]; then
    if [ "$1" = open ]; then iptables -C INPUT -i $IF -j ACCEPT 2>/dev/null || iptables -I INPUT -i $IF -j ACCEPT || true
    else while iptables -D INPUT -i $IF -j ACCEPT 2>/dev/null; do :; done; fi
    if command -v netfilter-persistent >/dev/null 2>&1; then netfilter-persistent save >/dev/null 2>&1 || true
    else iptables-save > /etc/iptables/rules.v4 || true; fi
fi
exit 0
