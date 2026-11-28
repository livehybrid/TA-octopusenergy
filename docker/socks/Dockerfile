# Dante SOCKS server for the SOCKS proxy tests only; never part of the add-on.
# Three listeners (see sockd-*.conf), each its own sockd process:
#   1080  SOCKS5, no authentication
#   1081  SOCKS5, user name and password (RFC 1929) as e2euser
#   1082  SOCKS4 only, no authentication
# Each one accepts only its own protocol version, so a test that gets through
# 1082 really spoke SOCKS4 and one through 1080 or 1081 really spoke SOCKS5.
# Dante 1.4.3 does not implement SOCKS4a (remote DNS for SOCKS4), so that
# variant is covered by the host-side tests only.
FROM alpine:3.21@sha256:bc21487101ae47172509130ee1092cc273a831968d64b617776d1f69c81e42ab
# dante-server is in the community repository (enabled in the alpine image).
RUN apk add --no-cache dante-server~=1.4.3
# Dante checks the username method against the system password database.
# '@' and ':' in the password prove the add-ons' URL quoting; chpasswd splits
# its input at the first ':' only.
RUN adduser -D -H -s /sbin/nologin e2euser && echo 'e2euser:e2e-p@ss:word' | chpasswd
COPY sockd-open5.conf sockd-auth5.conf sockd-open4.conf /etc/
COPY entrypoint.sh /entrypoint.sh
RUN chmod 755 /entrypoint.sh
EXPOSE 1080 1081 1082
HEALTHCHECK --interval=5s --timeout=3s --retries=20 CMD nc -z 127.0.0.1 1080 && nc -z 127.0.0.1 1081 && nc -z 127.0.0.1 1082
CMD ["/entrypoint.sh"]
