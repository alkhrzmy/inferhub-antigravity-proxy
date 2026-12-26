#!/usr/bin/env bash
# Generate a local root CA and a TLS server certificate for the InferHub Antigravity proxy.
# Output goes to ${PROXY_DIR:-$HOME/.inferhub-proxy}. macOS requires leaf certs valid <= 825 days.
set -euo pipefail

PROXY_DIR="${PROXY_DIR:-$HOME/.inferhub-proxy}"
HOST="ih-proxy.localhost.localdomain.in"

if [ "$(uname -s)" != "Darwin" ]; then
  echo "This helper targets macOS." >&2
  exit 1
fi

umask 077
mkdir -p "$PROXY_DIR"
chmod 700 "$PROXY_DIR"
cd "$PROXY_DIR"

if [ -s ca.pem ] && [ -s ca.key ] && [ -s server.pem ] && [ -s server.key ]; then
  echo "Certificates already exist in $PROXY_DIR (keeping existing files)."
  exit 0
fi

echo "Generating root CA and server certificate in $PROXY_DIR ..."
openssl req -x509 -newkey rsa:2048 -nodes -sha256 -days 3650 \
  -keyout ca.key -out ca.pem \
  -subj "/CN=InferHub Intercept Root CA/O=InferHub/C=ID"

openssl req -newkey rsa:2048 -nodes -sha256 \
  -keyout server.key -out server.csr \
  -subj "/CN=$HOST"

cat > server.ext <<EOF
basicConstraints=CA:FALSE
keyUsage=digitalSignature,keyEncipherment
extendedKeyUsage=serverAuth
subjectAltName=DNS:$HOST,DNS:*.$HOST,DNS:generativelanguage.googleapis.com,DNS:*.generativelanguage.googleapis.com
EOF

# macOS rejects leaf certificates valid for more than 825 days (errSecCertificateValidityPeriodTooLong).
openssl x509 -req -in server.csr -CA ca.pem -CAkey ca.key -CAcreateserial \
  -out server.pem -days 825 -sha256 -extfile server.ext

openssl verify -CAfile ca.pem server.pem
echo "Done: $PROXY_DIR/ca.pem and $PROXY_DIR/server.pem"
