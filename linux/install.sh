#!/bin/sh
# Установка Detour на обычный Linux-сервер (Debian/Ubuntu и любой другой с
# Docker): VPN-сервер (AmneziaWG и VLESS-Reality), клиенты которого выходят в
# интернет через профили и цепочки Detour, с его маршрутами.
#
#   sh install.sh [--port 51820] [--vless-port 443] [--endpoint <IP или домен>]
#                 [--panel-port 8080] [--sub-port 2096] [--sub-local] [--tls-port 4430]
#                 [--https-port 8443] [--acme-port 80] [--no-acme] [--ws-port 10080]
#                 [--xhttp-port 10081] [--xhttp-reality] [--pub-ports 40000-40009]
#                 [--panel-public] [--name detour] [--uninstall]
#
# Что делает:
#   1. проверяет Docker и грузит модули netfilter в ядро хоста (контейнер
#      пользуется ядром хоста, а сам модули грузить не может);
#   2. собирает образ из linux/Dockerfile (OpenWrt 25.12 + Detour + AmneziaWG);
#   3. запускает контейнер в своей сети. Файрвол Detour живёт в сетевом
#      пространстве контейнера и файрвол хоста не трогает;
#   4. настройки — в томах <name>-detour, -singbox, -config, -zapret: они
#      переживают пересоздание контейнера и обновление образа.
#
# Панель по умолчанию открыта только на 127.0.0.1 хоста: снаружи к ней ходят
# через SSH-туннель (ssh -L 8080:127.0.0.1:8080 root@сервер). --panel-public
# публикует её на все адреса; если учётки ещё нет, скрипт заведёт admin со
# случайным паролем и напечатает его — иначе панель достаётся первому зашедшему.
#
# Подписки клиентов (все протоколы клиента одной ссылкой) отдаёт отдельный
# веб-сервер на --sub-port, панели там нет. --sub-local публикует его только на
# 127.0.0.1 — под свой реверс-прокси с TLS (его адрес задаётся в панели);
# --sub-port 0 — без подписок.
#
# --tls-port публикует вход VLESS поверх обычного TLS на настоящем сертификате
# (там, где сеть портит Reality). Сертификат контейнер берёт из тома
# <name>-detour: server/tls/fullchain.pem и privkey.pem.
#
# --ws-port публикует на 127.0.0.1 хоста вход VLESS через WebSocket без TLS —
# под свой nginx с настоящим сайтом и сертификатом (location <путь> →
# proxy_pass http://127.0.0.1:<порт> с Upgrade). Для DPI это обычный HTTPS к
# сайту. Адрес прокси и путь задаются в панели («Свой VPN-сервер»).
# --xhttp-port — то же для входа VLESS xhttp (xray). nginx там нужен с http2:
# клиенты xhttp поверх TLS ходят по HTTP/2.
# --xhttp-reality — вход xhttp без nginx: порт --xhttp-port публикуется на все
# адреса, маскировка Reality (ключи и сайт-маска входа VLESS-Reality). Так
# xhttp проходит мобильные сети, где TLS на нестандартном порту режут.
#
# Свой домен: 80-й порт хоста (если свободен; --no-acme — не трогать)
# пробрасывается на служебный веб-сервер контейнера с одними проверками ACME —
# тогда сертификат выпускается из панели («Свой домен и защищённое
# соединение»). После выпуска панель открывается по HTTPS на --https-port
# (0 — не публиковать), подписки переходят на HTTPS, вход VLESS+TLS (если
# опубликован --tls-port) берёт тот же сертификат. --acme-port — другой порт
# хоста, если 80-й держит свой веб-сервер, который отдаёт /.well-known/ туда.
#
# --pub-ports — диапазон портов хоста (TCP и UDP), проброшенный в контейнер для
# встречного канала: роутер за CGNAT подключается к серверу клиентом AmneziaWG,
# а порт отсюда ведёт на устройство в его сети («Опубликовать порт» у клиента в
# панели). Порт вне диапазона снаружи не виден. 0 — не пробрасывать.

set -eu

NAME=detour
PORT=51820
VPORT=""
PANEL_PORT=8080
ENDPOINT=""
PANEL_PUBLIC=0
SUB_PORT=2096
SUB_LOCAL=0
TLS_PORT=0
WS_PORT=0
XHTTP_PORT=0
XHTTP_REALITY=0
HTTPS_PORT=8443
ACME=1
ACME_PORT=80
PUB_PORTS=40000-40009
UNINSTALL=0
HERE=$(cd "$(dirname "$0")" && pwd)

while [ $# -gt 0 ]; do
    case "$1" in
        --port) PORT=$2; shift 2 ;;
        --vless-port) VPORT=$2; shift 2 ;;
        --endpoint) ENDPOINT=$2; shift 2 ;;
        --panel-port) PANEL_PORT=$2; shift 2 ;;
        --panel-public) PANEL_PUBLIC=1; shift ;;
        --sub-port) SUB_PORT=$2; shift 2 ;;
        --sub-local) SUB_LOCAL=1; shift ;;
        --tls-port) TLS_PORT=$2; shift 2 ;;
        --ws-port) WS_PORT=$2; shift 2 ;;
        --xhttp-port) XHTTP_PORT=$2; shift 2 ;;
        --xhttp-reality) XHTTP_REALITY=1; shift ;;
        --https-port) HTTPS_PORT=$2; shift 2 ;;
        --no-acme) ACME=0; shift ;;
        --acme-port) ACME_PORT=$2; shift 2 ;;
        --pub-ports) PUB_PORTS=$2; shift 2 ;;
        --name) NAME=$2; shift 2 ;;
        --uninstall) UNINSTALL=1; shift ;;
        -h|--help) sed -n '2,60p' "$0"; exit 0 ;;
        *) echo "неизвестный параметр: $1" >&2; exit 2 ;;
    esac
done

say() { printf '\033[1m==>\033[0m %s\n' "$*"; }
die() { printf 'ОШИБКА: %s\n' "$*" >&2; exit 1; }

[ "$(id -u)" = 0 ] || die "запустите от root"
command -v docker >/dev/null 2>&1 || die "нужен Docker: https://docs.docker.com/engine/install/"

if [ "$UNINSTALL" = 1 ]; then
    say "Удаляю контейнер $NAME (тома с настройками остаются: docker volume rm $NAME-detour $NAME-singbox $NAME-config $NAME-zapret)"
    docker rm -f "$NAME" >/dev/null 2>&1 || true
    docker network rm "$NAME-net" >/dev/null 2>&1 || true
    rm -f /etc/modules-load.d/detour.conf
    exit 0
fi

case "$PORT" in ''|*[!0-9]*) die "--port — число" ;; esac
case "$SUB_PORT" in ''|*[!0-9]*) die "--sub-port — число" ;; esac
case "$TLS_PORT" in ''|*[!0-9]*) die "--tls-port — число" ;; esac
case "$WS_PORT" in ''|*[!0-9]*) die "--ws-port — число" ;; esac
case "$XHTTP_PORT" in ''|*[!0-9]*) die "--xhttp-port — число" ;; esac
[ "$XHTTP_REALITY" = 1 ] && [ "$XHTTP_PORT" = 0 ] && die "--xhttp-reality нужен вместе с --xhttp-port"
case "$HTTPS_PORT" in ''|*[!0-9]*) die "--https-port — число" ;; esac
case "$(uname -m)" in
    x86_64|amd64) OWRT=x86-64-25.12.7 ;;
    aarch64|arm64) OWRT=armsr-armv8-25.12.7 ;;
    *) die "архитектура $(uname -m) не поддерживается (нужна x86_64 или arm64)" ;;
esac

say "Модули ядра для перехвата трафика"
MODS="tun ip_set ip_set_hash_ip ip_set_hash_net xt_set xt_REDIRECT xt_TPROXY nft_tproxy
xt_mark xt_multiport xt_recent xt_comment xt_conntrack nf_nat nft_chain_nat iptable_nat iptable_mangle veth"
missing=""
for m in $MODS; do
    modprobe "$m" 2>/dev/null || missing="$missing $m"
done
printf '%s\n' $MODS > /etc/modules-load.d/detour.conf
[ -z "$missing" ] || echo "   не загрузились:$missing — часть функций может не работать"

if [ -z "$ENDPOINT" ]; then
    ENDPOINT=$(curl -fsS4 --max-time 8 https://api.ipify.org 2>/dev/null || true)
    [ -n "$ENDPOINT" ] || die "не удалось узнать внешний IP — укажите --endpoint"
fi
# VLESS-Reality лучше всего прячется на 443; занят на хосте — 8443.
tcp_busy() {
    if command -v ss >/dev/null 2>&1; then
        ss -Hltn "sport = :$1" 2>/dev/null | grep -q .
    else
        netstat -lnt 2>/dev/null | awk -v p=":$1" '$4 ~ p"$" { f = 1 } END { exit !f }'
    fi
}
if [ -z "$VPORT" ]; then
    VPORT=443
    # Переустановка: 443 держит наш же прежний контейнер — он сейчас уйдёт.
    if tcp_busy 443 && ! docker port "$NAME" 2>/dev/null | grep -q '^443/tcp'; then
        VPORT=8443
    fi
fi
say "Внешний адрес для клиентов: $ENDPOINT — AmneziaWG $PORT/udp, VLESS $VPORT/tcp"

say "Сборка образа (OpenWrt $OWRT + Detour + AmneziaWG) — несколько минут"
REPO=$(sed -n 's/^ARG DETOUR_REPO=//p' "$HERE/Dockerfile" | head -1)
DVER=$(curl -fsSL --max-time 15 "https://api.github.com/repos/$REPO/releases/latest" 2>/dev/null \
    | sed -n 's/.*"tag_name": *"v\{0,1\}\([^"]*\)".*/\1/p' | head -1 || true)
[ -n "$DVER" ] && say "Detour $DVER (последний релиз)"
docker build --build-arg OWRT="$OWRT" --build-arg DETOUR_VERSION="$DVER" -t "$NAME-box" "$HERE"

ADMIN_PASS=""; ADMIN_HASH=""
if [ "$PANEL_PUBLIC" = 1 ] && ! docker run --rm --entrypoint /bin/sh -v "$NAME-detour:/d" "$NAME-box" \
        -c '[ -s /d/.box/detour.auth ]'; then
    ADMIN_PASS=$(od -An -N12 -tx1 /dev/urandom | tr -d ' \n')
    ADMIN_HASH=$(printf '%s' "$ADMIN_PASS" | docker run --rm -i --entrypoint /bin/sh "$NAME-box" \
        -c 'openssl passwd -6 -stdin') || ADMIN_HASH=""
    [ -n "$ADMIN_HASH" ] || die "не удалось создать учётку панели — без неё наружу её не публикую"
fi

docker network inspect "$NAME-net" >/dev/null 2>&1 || docker network create "$NAME-net" >/dev/null
docker rm -f "$NAME" >/dev/null 2>&1 || true

PANEL_BIND=127.0.0.1:
[ "$PANEL_PUBLIC" = 1 ] && PANEL_BIND=""
set --
if [ "$SUB_PORT" != 0 ]; then
    SUB_BIND=""; [ "$SUB_LOCAL" = 1 ] && SUB_BIND=127.0.0.1:
    set -- -p "${SUB_BIND}${SUB_PORT}:${SUB_PORT}/tcp" -e DETOUR_SUB_PORT="$SUB_PORT"
fi
[ "$TLS_PORT" != 0 ] && set -- "$@" -p "$TLS_PORT:$TLS_PORT/tcp" -e DETOUR_TLS_PORT="$TLS_PORT"
# Вход WebSocket — только для реверс-прокси хоста (TLS и сайт держит он).
[ "$WS_PORT" != 0 ] && set -- "$@" -p "127.0.0.1:$WS_PORT:$WS_PORT/tcp" -e DETOUR_WS_PORT="$WS_PORT"
if [ "$XHTTP_PORT" != 0 ] && [ "$XHTTP_REALITY" = 1 ]; then
    set -- "$@" -p "$XHTTP_PORT:$XHTTP_PORT/tcp" -e DETOUR_XHTTP_PORT="$XHTTP_PORT" -e DETOUR_XHTTP_SEC=reality
elif [ "$XHTTP_PORT" != 0 ]; then
    set -- "$@" -p "127.0.0.1:$XHTTP_PORT:$XHTTP_PORT/tcp" -e DETOUR_XHTTP_PORT="$XHTTP_PORT"
fi
# Переустановка: порт держит наш же прежний контейнер — он сейчас уйдёт.
own_port() { docker port "$NAME" 2>/dev/null | grep -q "0.0.0.0:$1\$"; }
if [ "$HTTPS_PORT" != 0 ]; then
    if tcp_busy "$HTTPS_PORT" && ! own_port "$HTTPS_PORT"; then
        echo "   порт $HTTPS_PORT занят — панель по HTTPS не публикую (--https-port другой)"; HTTPS_PORT=0
    else
        set -- "$@" -p "$HTTPS_PORT:$HTTPS_PORT/tcp" -e DETOUR_HTTPS_PORT="$HTTPS_PORT"
    fi
fi
if [ "$ACME" = 1 ]; then
    if tcp_busy "$ACME_PORT" && ! own_port "$ACME_PORT"; then
        echo "   порт $ACME_PORT хоста занят — выпуск сертификата из панели недоступен (HTTP-01; см. --acme-port)"; ACME=0
    else
        set -- "$@" -p "$ACME_PORT:8088/tcp" -e DETOUR_ACME=1
    fi
fi

case "$PUB_PORTS" in
    0|'') ;;
    *-*)
        _pa=${PUB_PORTS%-*}; _pb=${PUB_PORTS#*-}
        case "$_pa$_pb" in *[!0-9]*) die "--pub-ports: ожидается диапазон вида 40000-40009" ;; esac
        [ "$_pa" -le "$_pb" ] && [ $((_pb - _pa)) -lt 200 ] || die "--pub-ports: от меньшего к большему, не больше 200 портов"
        set -- "$@" -p "$PUB_PORTS:$PUB_PORTS/tcp" -p "$PUB_PORTS:$PUB_PORTS/udp" -e DETOUR_PUB_RANGE="$PUB_PORTS" ;;
    *) die "--pub-ports: ожидается диапазон вида 40000-40009 или 0" ;;
esac

say "Запуск контейнера $NAME"
# --privileged: OpenWrt внутри управляет своим файрволом и интерфейсами (tun,
# ipset, iptables) — без него procd/fw4 не поднимутся. Сеть при этом своя.
docker run -d --name "$NAME" --hostname "$NAME" --restart unless-stopped \
    --privileged --network "$NAME-net" \
    -p "${PANEL_BIND}${PANEL_PORT}:80/tcp" -p "$PORT:$PORT/udp" -p "$VPORT:$VPORT/tcp" \
    -e DETOUR_SERVER_PORT="$PORT" -e DETOUR_VLESS_PORT="$VPORT" -e DETOUR_ENDPOINT="$ENDPOINT" -e DETOUR_PANEL_WAN="$PANEL_PUBLIC" \
    -e DETOUR_ADMIN_HASH="$ADMIN_HASH" \
    "$@" \
    -v "$NAME-detour:/etc/detour" -v "$NAME-singbox:/etc/sing-box" -v "$NAME-config:/etc/config" \
    -v "$NAME-zapret:/etc/zapret-tpws" \
    "$NAME-box" >/dev/null

i=0
until docker exec "$NAME" sh -c 'netstat -lnt 2>/dev/null | grep -q ":80 "' 2>/dev/null; do
    i=$((i + 1)); [ "$i" -gt 60 ] && die "панель не поднялась — docker logs $NAME"
    sleep 1
done

cat <<EOF

Detour запущен.

  Панель:   http://${PANEL_BIND:-<IP сервера>:}${PANEL_PORT}/detour/
EOF
[ -z "$ADMIN_PASS" ] || cat <<EOF
  Вход:     admin / $ADMIN_PASS
            (создан сейчас, больше нигде не показывается; смените в панели)
EOF
[ "$PANEL_PUBLIC" = 1 ] || cat <<EOF
            (доступна только с сервера; со своего компьютера:
             ssh -L ${PANEL_PORT}:127.0.0.1:${PANEL_PORT} root@$ENDPOINT
             и откройте http://127.0.0.1:${PANEL_PORT}/detour/)
EOF
cat <<EOF
  Дальше:   $([ -n "$ADMIN_PASS" ] || echo "задайте пароль панели, ")добавьте профиль или подписку, затем
            «Сервисы → Свой VPN-сервер» — включить и завести клиентов.
            Порты сервера уже совпадают с опубликованными ($PORT/udp, $VPORT/tcp).
  Подписки: порт $SUB_PORT/tcp (0 — выключены); ссылка — в карточке клиента.
  Домен:    $([ "$ACME" = 1 ] && echo "A-запись домена на этот сервер, затем в панели «Свой домен и защищённое соединение»; панель — https://<домен>:$HTTPS_PORT/detour/" || echo "80-й порт не проброшен — сертификат выпускать вручную")
  Удалить:  sh $0 --uninstall
EOF
