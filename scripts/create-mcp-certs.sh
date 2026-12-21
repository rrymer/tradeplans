#!/bin/bash
# Run locally on the signing Mac, outside any synced directory.
set -euo pipefail
umask 077
openssl_bin=${OPENSSL:-openssl}
case "$("$openssl_bin" version)" in
  "OpenSSL 3."*) ;;
  *) echo "Use OpenSSL 3 (set OPENSSL to the executable path)." >&2; exit 1 ;;
esac
mkdir "${1:?Specify a new private output directory}"
cd "$1"
mkdir pc
"$openssl_bin" req -x509 -newkey rsa:3072 -sha256 -days 3650 \
  -subj '/CN=TradePlans Local MCP CA' -keyout ca.key -out pc/ca.crt \
  -addext 'basicConstraints=critical,CA:TRUE,pathlen:0' \
  -addext 'keyUsage=critical,keyCertSign,cRLSign' \
  -addext 'subjectKeyIdentifier=hash'
for role in server client; do
  cat > "$role.ext" <<EOF
basicConstraints=critical,CA:FALSE
keyUsage=critical,digitalSignature,keyEncipherment
extendedKeyUsage=${role}Auth
subjectKeyIdentifier=hash
authorityKeyIdentifier=keyid,issuer
EOF
  if [[ "$role" == server ]]; then
    echo 'subjectAltName=IP:127.0.0.1' >> "$role.ext"
  fi
  "$openssl_bin" req -new -newkey rsa:3072 -noenc -sha256 \
    -subj "/CN=TradePlans MCP $role" -keyout "pc/$role.key" -out "$role.csr"
  "$openssl_bin" x509 -req -sha256 -days 365 -in "$role.csr" \
    -CA pc/ca.crt -CAkey ca.key -CAserial ca.srl -CAcreateserial \
    -extfile "$role.ext" -out "pc/$role.crt"
done
"$openssl_bin" verify -CAfile pc/ca.crt -purpose sslserver -verify_ip 127.0.0.1 pc/server.crt
"$openssl_bin" verify -CAfile pc/ca.crt -purpose sslclient pc/client.crt
"$openssl_bin" x509 -in pc/ca.crt -noout -sha256 -fingerprint
echo "Transfer only the five files inside pc/ via a protected channel. Keep ca.key offline."
