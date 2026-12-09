#!/bin/sh
set -eu
store=/etc/loom-mobile/tls
live=/etc/letsencrypt/live/loom-mobile-ip
certbot=/opt/loom-mobile/venv/bin/certbot
if [ ! -s "$live/fullchain.pem" ]; then
  "$certbot" certonly --standalone --non-interactive --agree-tos --register-unsafely-without-email --preferred-profile shortlived --ip-address "${SERVER_IP:?Set SERVER_IP}" --cert-name loom-mobile-ip
else
  "$certbot" renew --cert-name loom-mobile-ip --quiet
fi
if ! cmp -s "$store/chain.pem" "$live/fullchain.pem" || ! cmp -s "$store/key.pem" "$live/privkey.pem"; then
  install -m 0600 "$live/privkey.pem" "$store/key.new"
  install -m 0644 "$live/fullchain.pem" "$store/chain.new"
  mv "$store/key.new" "$store/key.pem"
  mv "$store/chain.new" "$store/chain.pem"
  systemctl restart loom-mobile
fi
