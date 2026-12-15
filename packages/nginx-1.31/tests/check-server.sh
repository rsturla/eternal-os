#!/usr/bin/env bash
set -euo pipefail

http_port=$2
tls_port=$((http_port + 10))
work=$(mktemp -d)
chmod 0755 "$work"
mkdir "$work/html"
printf 'eternal nginx test\n' > "$work/html/index.html"
openssl req -x509 -newkey rsa:2048 -nodes -days 1 \
  -subj /CN=localhost -addext subjectAltName=DNS:localhost \
  -keyout "$work/key.pem" -out "$work/cert.pem"
cat > "$work/nginx.conf" <<EOF
pid $work/nginx.pid;
error_log stderr;
events {}
http {
    access_log off;
    client_body_temp_path $work/client_temp;
    proxy_temp_path $work/proxy_temp;
    fastcgi_temp_path $work/fastcgi_temp;
    uwsgi_temp_path $work/uwsgi_temp;
    scgi_temp_path $work/scgi_temp;
    server {
        listen 127.0.0.1:$http_port;
        listen 127.0.0.1:$tls_port ssl;
        server_name localhost;
        http2 on;
        ssl_certificate $work/cert.pem;
        ssl_certificate_key $work/key.pem;
        root $work/html;
        location = /status { stub_status; }
        location ~ ^/regex/[0-9]+$ { return 200 "pcre works\n"; }
    }
}
EOF
nginx -t -e stderr -c "$work/nginx.conf"
nginx -e stderr -c "$work/nginx.conf" -g 'daemon off;' &
server=$!
trap 'kill -QUIT "$server"; wait "$server"; rm -rf "$work"' EXIT

request() {
    curl --fail --silent --show-error --noproxy '*' \
        --retry 5 --retry-connrefused --retry-delay 1 --max-time 10 "$@"
}

tls=(--cacert "$work/cert.pem" --resolve "localhost:$tls_port:127.0.0.1")
case "${1:-}" in
    http)
        request "http://127.0.0.1:$http_port/" > "$work/body"
        test "$(cat "$work/body")" = 'eternal nginx test'
        ;;
    https)
        request "${tls[@]}" "https://localhost:$tls_port/" > "$work/body"
        test "$(cat "$work/body")" = 'eternal nginx test'
        ;;
    http2)
        protocol=$(request "${tls[@]}" --http2 --output "$work/body" \
            --write-out '%{http_version}' "https://localhost:$tls_port/")
        test "$protocol" = 2
        test "$(cat "$work/body")" = 'eternal nginx test'
        ;;
    status)
        request "http://127.0.0.1:$http_port/status" > "$work/body"
        grep -Fq 'Active connections:' "$work/body"
        ;;
    regex)
        request "http://127.0.0.1:$http_port/regex/42" > "$work/body"
        test "$(cat "$work/body")" = 'pcre works'
        ;;
    *) exit 2 ;;
esac
