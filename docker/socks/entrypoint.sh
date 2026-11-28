#!/bin/sh
# SOCKS_ONLY_HOSTS="alias=target ...": add each alias to this container's
# /etc/hosts with target's address. Only this container can resolve the alias,
# so a client that reaches it through the proxy must have let the proxy
# resolve the name (socks5h, "remote DNS").
for pair in $SOCKS_ONLY_HOSTS; do
  alias=${pair%%=*}
  ip=$(getent hosts "${pair#*=}" | awk '{ print $1; exit }')
  [ -n "$ip" ] || { echo "SOCKSLOG cannot resolve ${pair#*=}"; exit 1; }
  echo "$ip $alias" >> /etc/hosts
done
# One sockd per listener. Every log line goes to stdout prefixed
# "SOCKSLOG listener=<name>", so the tests read them with `docker logs`.
# If any sockd exits, the container exits with it.
for l in open5 auth5 open4; do
  (sockd -f /etc/sockd-$l.conf -p /tmp/sockd-$l.pid 2>&1; echo "sockd $l exited $?") |
    awk -v l="$l" '{ print "SOCKSLOG listener=" l " " $0; fflush() }' &
done
wait -n 2>/dev/null || wait
exit 1
