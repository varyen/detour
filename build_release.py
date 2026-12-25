#!/usr/bin/env python3
"""Build a signed detour release as an OpenWrt .ipk package.

Usage:
    python3 build_release.py --version 1.0.11 [--notes '...'] [--from-git]
    python3 build_release.py --version 1.0.11 --publish
    python3 build_release.py --version 1.0.11 --publish-existing

Output:
    releases/v<version>/detour_<version>_all.ipk            (+ .ipk.sig)
    releases/v<version>/detour-keenetic_<version>_all.ipk   (+ .ipk.sig)
    releases/v<version>/detour-client-<platform>_<version>_*    (+ .sig; из releases/client)
    releases/v<version>/RELEASE_NOTES.md

sing-box is NOT bundled here. The panel package installs on its own, then its
postinst bootstraps our opkg feed and pulls sing-box + tpws-zapret in the
background via detour-update. The distro feed is stuck on sing-box 1.8.10, which
would break the panel's 1.13.x config schema.

`.ipk` is the standard OpenWrt package format: a gzipped tar containing
`debian-binary`, `control.tar.gz`, and `data.tar.gz`. The `.ipk.sig` file is
a usign(1)-compatible detached signature; the router verifies it before
calling `opkg install`.

Trust chain:
    1. usign -V -p <pinned pubkey> -x <ipk>.sig -m <ipk>
       → validates the package payload against keys/release.usign.pub
         (pinned at /etc/opkg/keys/<keyid> and /etc/detour/release.usign.pub)
    2. opkg install /tmp/<package>.ipk
       → applies the package, runs postinst (which preserves
         /etc/detour.auth + user state if already present).
"""
import argparse
import hashlib
import io
import json
import os
import subprocess
import sys
import tarfile
from datetime import datetime, timezone

# Local module — produces usign-format signatures compatible with the router's
# `usign -V`. Cross-validated end-to-end on the home BE9300.
from usign_compat import sign_file

# Сборщик APKv2 — второй формат пакета для OpenWrt 25.12+ (apk-tools 3).
import apk_pkg

HERE = os.path.dirname(os.path.abspath(__file__))
KEY_PUB_USIGN = os.path.join(HERE, "keys", "release.usign.pub")
KEY_SEC_USIGN = os.path.join(HERE, "keys", "release.usign.sec")
ROUTER_FILES = os.path.join(HERE, "router_files")
BACKUP_HOME = os.path.join(HERE, "router-backup")
RELEASES_DIR = os.path.join(HERE, "releases")

PACKAGE_NAME = "detour"
# Packaged as `Architecture: all` on purpose. The fleet is mixed but uniformly
# aarch64 (home BE9300 = ipq53xx reports `aarch64_cortex-a53_neon-vfpv4`; router2
# GL-MT6000 = MT7986 reports a DIFFERENT string and used to reject an
# arch-pinned package with "incompatible with the architectures configured").
# The bundled binaries are portable across aarch64 (sing-box = static Go,
# tpws-zapret = static musl), so a single `all` package installs on every router
# via LuCI/opkg AND lets the self-updater (which picks the lone `.ipk` asset,
# not by arch) work everywhere. Override per-arch with DETOUR_ARCH if a
# non-aarch64 device ever joins.
PACKAGE_ARCH = os.environ.get("DETOUR_ARCH", "all")

# Runtime dependencies declared in `control`. Keep only packages that must be
# present BEFORE the panel can start. sing-box + tpws-zapret are intentionally
# NOT hard Depends anymore: first install must succeed even when our custom feed
# was not pre-seeded yet, and postinst then bootstraps that feed and installs the
# runtime binaries in the background.
DEPENDS = "lua, lua-cjson, curl, openssl-util, dnsmasq-full, kmod-ipt-ipset, ipset"
# apk-прошивки (OpenWrt 25.12+) — всегда fw4 без iptables, а перехват трафика
# сделан на нём. В opkg-Depends этого не внести: на fw3 iptables-nft конфликтует
# с legacy-iptables, там недостающее ставит `detour-update netfilter-ensure`.
# dnsmasq-full apk сам ставит вместо штатного dnsmasq (provides dnsmasq).
APK_DEPENDS = DEPENDS + ", iptables-nft, iptables-mod-tproxy, kmod-ipt-nat"

MAINTAINER = "Maintainer <you@example.com>"
DESCRIPTION = "Sing-box + zapret-tpws management panel for OpenWrt routers."

# Self-hosted opkg feed serving sing-box (build_feed.py → varyen/detour@feed).
# Keep in sync with build_feed.py and deploy_router.py / detour-update.
FEED_NAME = "detour"
FEED_URL = "https://raw.githubusercontent.com/varyen/detour/feed/aarch64"
FEED_LINE = f"src/gz {FEED_NAME} {FEED_URL}"

# Paths that hold USER state on the router — VPN profiles, panel auth,
# subscription config, generated configs. The package never ships anything
# that lands at one of these paths; postinst is responsible for seeding any
# defaults that aren't already present (e.g. /etc/detour.auth on first
# install). Enforced at build time below.
PROTECTED_PATHS = (
    "etc/sing-box/profiles/",
    "etc/sing-box/profiles",
    "etc/sing-box/settings.json",
    "etc/sing-box/config.json",
    "etc/sing-box/proxy-domains.list",
    "etc/sing-box/whitelist-domains.list",
    "etc/zapret-tpws/domains.list",
    "etc/zapret-tpws.conf",
    "etc/detour.auth",            # panel login (postinst seeds default if absent)
    "etc/detour/update.conf",     # GH token (deployed by deploy_router.py)
    "etc/detour/version",         # set by postinst on install
    "etc/detour/subscription.json",
    "etc/sing-box/route-map.list",     # per-profile routing rules (user state)
    "etc/sing-box/chains.json",        # именованные цепочки (пользовательское состояние)
    "etc/sing-box/ru-subnets.list",         # downloaded by detour-rulist, never shipped
    "etc/sing-box/ru-subnets-exclude.list",  # operator's exceptions to that list
)


def _is_protected(path):
    p = path.lstrip("/")
    for prot in PROTECTED_PATHS:
        if p == prot or p.startswith(prot.rstrip("/") + "/"):
            return True
    return False


# (source_parts, archive_relative_path, mode) — archive_relative_path is what
# ends up at the corresponding location on the router after `opkg install`.
#
# The release ships ONE OpenWrt package: `detour` (PANEL_FILES). NEITHER binary
# is bundled — the panel postinst bootstraps our opkg feed and then installs
# sing-box + tpws-zapret through detour-update. Panel updates stay tiny AND a
# panel upgrade never touches the opkg-owned /usr/bin/{sing-box,tpws-zapret}.
PANEL_FILES = [
    (("router_files", "sing-box.initd"), "etc/init.d/sing-box", 0o755),
    (("router_files", "zapret-tpws.initd"), "etc/init.d/zapret-tpws", 0o755),
    (("router_files", "firewall.lan_mark_fallback"), "etc/firewall.lan_mark_fallback", 0o755),
    (
        ("router-backup", "etc", "hotplug.d", "iface", "99-proxy-guard"),
        "etc/hotplug.d/iface/99-proxy-guard",
        0o755,
    ),
    (("router-backup", "etc", "sysctl.d", "99-mptcp.conf"), "etc/sysctl.d/99-mptcp.conf", 0o644),
    (("router_files", "base64-shim.sh"), "usr/bin/base64", 0o755),
    (("router_files", "detour-bootstrap-install"), "usr/sbin/detour-bootstrap-install", 0o755),
    (("router_files", "detour-harden"), "usr/sbin/detour-harden", 0o755),
    # Переустановка после прошивки: postinst копирует в /etc/uci-defaults.
    (("router_files", "detour-restore"), "usr/share/detour/detour-restore", 0o755),
    (("router_files", "detour-update"), "usr/sbin/detour-update", 0o755),
    (("router_files", "subscription-refresh"), "usr/sbin/subscription-refresh", 0o755),
    (("router_files", "vpn-keepalive"), "usr/sbin/vpn-keepalive", 0o755),
    (("router_files", "detour-ping"), "usr/sbin/detour-ping", 0o755),
    (("router_files", "detour-health"), "usr/sbin/detour-health", 0o755),
    (("router_files", "detour-diagnose-vpn"), "usr/sbin/detour-diagnose-vpn", 0o755),
    (("router_files", "detour-push"), "usr/sbin/detour-push", 0o755),
    (("router_files", "detour-cert"), "usr/sbin/detour-cert", 0o755),
    # Cloudflare WARP: регистрирует бесплатное устройство и кладёт его обычным
    # wireguard-профилем (последний хоп цепочки → выход из дата-центра в CF).
    (("router_files", "detour-warp"), "usr/sbin/detour-warp", 0o755),
    # AmneziaWG: сайдкар mihomo (сам mihomo — отдельный пакет фида, ставится по
    # кнопке; без него detour-awg и init-скрипт — no-op).
    (("router_files", "detour-awg"), "usr/sbin/detour-awg", 0o755),
    (("router_files", "detour-awg.initd"), "etc/init.d/detour-awg", 0o755),
    # Перевод конфига sing-box → mihomo для режима движка «mihomo».
    (("router_files", "sb2mihomo.lua"), "usr/share/detour/sb2mihomo.lua", 0o644),
    (("router_files", "detour-backup.lua"), "usr/share/detour/detour-backup.lua", 0o644),
    (("router_files", "detour-meter"), "usr/sbin/detour-meter", 0o755),
    (("router_files", "detour-offload"), "usr/sbin/detour-offload", 0o755),
    # Сторож серверов шифрованного DNS GL (dnsproxy): мёртвый DoH-сервер копит
    # зависшие соединения до OOM — убираем его из списка. Без dnsproxy — no-op.
    (("router_files", "detour-dnswatch"), "usr/sbin/detour-dnswatch", 0o755),
    # Публикация LAN-сервисов наружу (HTTPS-реверс-прокси на nginx / DNAT через uci).
    (("router_files", "detour-portmap"), "usr/sbin/detour-portmap", 0o755),
    (("router_files", "detour-wan-link"), "usr/sbin/detour-wan-link", 0o755),
    # Ответ на входящее соединение уходит тем же каналом, что и пришёл (connmark
    # + таблица на аплинк). Без него балансировка kmwan ломает проброс портов,
    # HTTPS-панель и продление сертификата. При одном канале — no-op.
    (("router_files", "detour-wanpin"), "usr/sbin/detour-wanpin", 0o755),
    (("router_files", "detour-hosts"), "usr/sbin/detour-hosts", 0o755),
    (("router_files", "detour-hosts.initd"), "etc/init.d/detour-hosts", 0o755),
    # Managed RU-subnet block of the all-except direct list (own file + refresher).
    (("router_files", "detour-rulist"), "usr/sbin/detour-rulist", 0o755),
    (("router_files", "detour-geo"), "usr/sbin/detour-geo", 0o755),
    # Бесплатное динамическое имя (DuckDNS / deSEC) + сертификат на него по DNS-01.
    (("router_files", "detour-ddns"), "usr/sbin/detour-ddns", 0o755),
    # Встречный канал: туннель AmneziaWG к своему VPN-серверу + перевод портов на LAN.
    (("router_files", "detour-rtun"), "usr/sbin/detour-rtun", 0o755),
    (("router_files", "detour-trafficlog"), "usr/sbin/detour-trafficlog", 0o755),
    # Пер-профильный запрет торрентов: nft-матчеры uTP/DHT/трекеров перед nat
    # REDIRECT + счётчики, по которым панель показывает, кого и чем поймали.
    (("router_files", "detour-torrent"), "usr/sbin/detour-torrent", 0o755),
    (("router_files", "detour-filter"), "usr/sbin/detour-filter", 0o755),
    # DPI-bypass engine switch (off|zapret|zapret2) + its boot applier.
    (("router_files", "detour-bypass"), "usr/sbin/detour-bypass", 0o755),
    (("router_files", "detour-bypass.initd"), "etc/init.d/detour-bypass", 0o755),
    # Полная остановка панели («полный bypass») и её бесследное удаление.
    (("router_files", "detour-power"), "usr/sbin/detour-power", 0o755),
    # Консоль роутера в панели (ttyd по запросу, одноразово, только LAN).
    (("router_files", "detour-console"), "usr/sbin/detour-console", 0o755),
    # Реестр и рантайм плагинов (сами плагины — отдельные пакеты detour-plugin-*).
    (("router_files", "detour-plugin"), "usr/sbin/detour-plugin", 0o755),
    # Свой VPN-сервер (AmneziaWG на kmod из фида прошивки) с маршрутами роутера.
    (("router_files", "detour-server"), "usr/sbin/detour-server", 0o755),
    (("router_files", "detour-sub"), "usr/share/detour/sub-www/cgi-bin/sub", 0o755),
    (("router_files", "detour-server.initd"), "etc/init.d/detour-server", 0o755),
    # Набор singbox_vpnservers: серверы всех профилей мимо перехвата.
    (("router_files", "detour-vpnservers"), "usr/sbin/detour-vpnservers", 0o755),
    # Syslog log-bridge: tails Detour's log files → `logger` so a remote-log
    # target captures them. Gated by the log_to_syslog setting (off by default).
    (("router_files", "detour-logbridge"), "usr/sbin/detour-logbridge", 0o755),
    (("router_files", "detour-logbridge.initd"), "etc/init.d/detour-logbridge", 0o755),
    (("router_files", "detour-api"), "www/cgi-bin/detour-api", 0o755),
    # Страница установки сертификата «Фильтра HTTPS» — без входа в панель.
    (("router_files", "detour-ca"), "www/cgi-bin/detour-ca", 0o755),
    # Старая однофайловая панель — переехала на /detour-old/ (главной стала Vue).
    # favicon.svg раньше не паковался вообще, хотя sw.js ссылался на него в
    # уведомлениях — иконка молча не грузилась; теперь кладём рядом.
    (("router_files", "index.html"), "www/detour-old/index.html", 0o644),
    (("router_files", "sw.js"), "www/detour-old/sw.js", 0o644),
    (("router_files", "favicon.svg"), "www/detour-old/favicon.svg", 0o644),
    # NOTE: tpws-zapret is NOT bundled here anymore — first install bootstraps it
    # from the opkg feed in the background, same as sing-box.
    # Pin our public key in two places: opkg's standard keyring (so future opkg
    # ecosystem tooling sees it) AND a stable path the updater knows about.
    (("keys", "release.usign.pub"), "etc/detour/release.usign.pub", 0o644),
]

# The protected-path sanity check scans the package's full file set.
# --- новая панель (Vue + PWA) -------------------------------------------------
# Собранная панель лежит в panel/dist и теперь ставится ГЛАВНОЙ — в /www/detour/,
# то есть открывается по привычному адресу /detour/. Старая однофайловая панель
# сдвинута на /detour-old/ и держится там ещё один релизный цикл: если в новой
# что-то не дотянуто, управление роутером не теряется. Промежуточного адреса
# /detour-next/ больше нет — он не редиректится, а просто исчезает.
# Имена файлов с хешом, поэтому кеш-бастинг решается сам собой, а opkg при
# обновлении сам подчистит ассеты прошлой версии (их нет в новом списке).
PANEL_NEXT_DIR = os.path.join("panel", "dist")
PANEL_NEXT_DEST = "www/detour"


def check_panel_build(version):
    """Отказать, если panel/dist собран из другой версии.

    В сборку зашита версия из VERSION (define в vite.config.ts): панель сверяет
    её с версией пакета на роутере, чтобы поймать залипший в кеше старый
    index.html. Уехавший в релиз dist с чужой версией сломал бы ровно эту
    проверку — ловим расхождение здесь, а не на роутере.
    """
    stamp = os.path.join(HERE, PANEL_NEXT_DIR, "build.json")
    if not os.path.isfile(stamp):
        die("panel/dist собран без build.json — пересобери: cd panel && npm run build")
    with open(stamp, "r", encoding="utf-8") as f:
        built = (json.load(f) or {}).get("version")
    if built != version:
        die("panel/dist собран из версии %s, а пакуется %s\n"
            "  Обнови VERSION и пересобери: cd panel && npm run build" % (built, version))


def panel_next_files(dest_prefix=PANEL_NEXT_DEST):
    """Файлы собранной Vue-панели одним списком (source_parts, dest, mode)."""
    root = os.path.join(HERE, PANEL_NEXT_DIR)
    if not os.path.isdir(root):
        die("нет собранной панели: " + root + "\n"
            "  Собери её: cd panel && npm ci && npm run build")
    entries = []
    for dirpath, _dirnames, filenames in os.walk(root):
        for name in sorted(filenames):
            full = os.path.join(dirpath, name)
            rel = os.path.relpath(full, root).replace(os.sep, "/")
            parts = tuple([PANEL_NEXT_DIR] + rel.split("/"))
            entries.append((parts, dest_prefix + "/" + rel, 0o644))
    if not entries:
        die("panel/dist пуст — сборка панели не выполнялась")
    return sorted(entries, key=lambda e: e[1])


FILES_IN_PACKAGE = PANEL_FILES

# The opkg-keyring path uses the key fingerprint as the filename. Read it
# from the actual key at build time so the two never drift.
def _opkg_keyring_path():
    from usign_compat import load_public_key
    keynum, _ = load_public_key(KEY_PUB_USIGN)
    return f"etc/opkg/keys/{keynum.hex()}"


def die(msg):
    print(f"ERROR: {msg}", file=sys.stderr)
    sys.exit(1)


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def check_shebang_eol(file_entries):
    """Отказать, если в пакет попал скрипт с CRLF.

    Ядро Linux берёт интерпретатор из шебанга ДОСЛОВНО до перевода строки и не
    отбрасывает `\\r`: файл с `#!/bin/sh\\r` не запускается вовсе («not found»),
    а если его всё же скормить ash — тот спотыкается на каждой строке. Ровно так
    молча не работал detour-bootstrap-install: postинст звал его в фоне с
    выводом в /dev/null, поэтому первичная установка sing-box/tpws просто не
    происходила и никто этого не видел. Проверка дешёвая — делаем её на каждой
    сборке, чтобы редактор на Windows больше не мог этого повторить.
    """
    bad = []
    for parts, dest, _mode in file_entries:
        src = resolve_source(parts)
        with open(src, "rb") as f:
            head = f.read(4096)
        if head.startswith(b"#!") and b"\r\n" in head:
            bad.append(dest)
    if bad:
        die("в пакет попали скрипты с CRLF (шебанг `#!...\\r` не запустится на роутере):\n  "
            + "\n  ".join(bad)
            + "\n  Почини переводы строк: python -c \"...\" или dos2unix, и коммить с LF")


def resolve_source(parts):
    p = os.path.join(HERE, *parts)
    if not os.path.isfile(p):
        die(f"missing source file: {p}")
    return p


def parse_version(v):
    if v.startswith("v"):
        v = v[1:]
    parts = v.split(".")
    if len(parts) != 3 or not all(p.isdigit() for p in parts):
        die(f"version must be X.Y.Z, got {v!r}")
    return v


# ============ ipk assembly ============

def _add_bytes_to_tar(tar, archive_path, content, mode):
    info = tarfile.TarInfo(name=archive_path)
    info.size = len(content)
    info.mode = mode
    info.uid = info.gid = 0
    info.uname = info.gname = "root"
    info.mtime = int(datetime.now(timezone.utc).timestamp())
    tar.addfile(info, io.BytesIO(content))


def _add_file_to_tar(tar, src, archive_path, mode):
    info = tar.gettarinfo(src, arcname=archive_path)
    info.mode = mode
    info.uid = info.gid = 0
    info.uname = info.gname = "root"
    with open(src, "rb") as f:
        tar.addfile(info, f)


def maintainer_scripts(version):
    """Maintainer-скрипты пакета — ОДИН источник на оба формата.

    Их дословно переиспользует и `.ipk` (postinst/prerm/postrm), и `.apk`
    (.post-install/.post-upgrade/.pre-upgrade/.pre-deinstall/.post-deinstall).
    Поэтому внутри нельзя звать `opkg` без проверки: на OpenWrt 25.12+ его нет.
    """
    # postinst runs after files are placed. It seeds first-install state without
    # ever overwriting state that already exists, so upgrades preserve the user's
    # panel auth, GH token, subscription config, etc.
    postinst = f"""#!/bin/sh
# detour postinst — runs after opkg unpacks the package.
set +e

LOG=/var/log/detour-install.log
mkdir -p /var/log 2>/dev/null
exec >> "$LOG" 2>&1
set -x
echo "=== detour postinst start version={version} pid=$$ args:$* ==="

VERSION="{version}"

# 1) Seed /etc/detour defaults on first install (preserve on upgrade).
mkdir -p /etc/detour
echo "$VERSION" > /etc/detour/version

# Per-group subscription metadata directory. Each subscription is stored as
# /etc/detour/subscriptions/<id>.json (v2 schema). The Lua refresh helper
# falls back to /etc/detour/subscription.json (single, legacy) when this
# directory has no .json files yet, so upgrades from older installs are safe.
mkdir -p /etc/detour/subscriptions
chmod 0700 /etc/detour/subscriptions

# 1a) On a brand-new install the panel auth file is absent. The web UI
# detects that via the panel_setup_status action and shows a one-time
# "set username + password" form instead of the login screen.
# We intentionally do NOT seed credentials here — the operator picks them.

# 1a') Переезд с proxy-admin (имя пакета до 1.2). Сам пакет opkg уже удалил по
# Conflicts/Replaces, а его состояние осталось. Формат учётки тот же (crypt $6$).
if [ -d /etc/proxy-admin ] || [ -f /etc/proxy-admin.auth ]; then
    for f in /etc/proxy-admin/subscriptions/*.json; do
        [ -f "$f" ] || continue
        [ -e "/etc/detour/subscriptions/${{f##*/}}" ] || cp -p "$f" /etc/detour/subscriptions/
    done
    chmod 0600 /etc/detour/subscriptions/*.json 2>/dev/null
    if [ -s /etc/proxy-admin.auth ] && [ ! -s /etc/detour.auth ]; then
        cp -p /etc/proxy-admin.auth /etc/detour.auth
        chmod 0600 /etc/detour.auth
    fi
    # Старый config.json (sniff в inbound) sing-box 1.13 не принимает: демон
    # живёт, но не слушает. Без файла detour-bootstrap-install соберёт новый.
    [ -f /etc/sing-box/config.json ] && mv -f /etc/sing-box/config.json /etc/sing-box/config.json.proxy-admin
    rm -rf /etc/proxy-admin /etc/proxy-admin.auth /www/proxy-admin /var/log/proxy-admin-update.log \\
        /etc/uci-defaults/99-proxy-admin-restore /var/proxy-admin-backup
    [ -f /etc/sysupgrade.conf ] && grep -v 'proxy-admin' /etc/sysupgrade.conf > /etc/sysupgrade.conf.new \\
        && mv /etc/sysupgrade.conf.new /etc/sysupgrade.conf
    # Старый proxy-admin-update после `opkg install` кладёт пакет в
    # /etc/proxy-admin/installed.ipk и тем самым создаёт каталог заново.
    ( sleep 20; rm -rf /etc/proxy-admin ) </dev/null >/dev/null 2>&1 &
    logger -t detour "postinst: перенесено состояние proxy-admin"
fi

# 1b) Register our state files with sysupgrade so they survive a flash of
# the router firmware. /lib/upgrade/keep.d/ is wiped by the new firmware,
# so we manage a marker-delimited block inside /etc/sysupgrade.conf (which
# is itself preserved by default, being under /etc).
SYSUP=/etc/sysupgrade.conf
BEGIN='# === detour keeplist (managed: do not edit between markers) ==='
END='# === end detour keeplist ==='
mkdir -p /etc
touch "$SYSUP"
# Strip any previous block and re-add a fresh one. POSIX-portable awk.
awk -v B="$BEGIN" -v E="$END" '
    $0 == B {{ skip = 1; next }}
    $0 == E {{ skip = 0; next }}
    !skip {{ print }}
' "$SYSUP" > "$SYSUP.new"
cat >> "$SYSUP.new" <<KEEP
$BEGIN
/etc/detour.auth
/etc/detour/
/etc/sing-box/profiles/
/etc/sing-box/settings.json
/etc/sing-box/proxy-domains.list
/etc/sing-box/whitelist-domains.list
/etc/sing-box/udp-vpn.list
/etc/sing-box/health-urls.list
/etc/sing-box/route-map.list
/etc/sing-box/chains.json
/etc/sing-box/autoswitch-exclude.list
/etc/sing-box/autoswitch-pin.list
/etc/sing-box/torrent-allow.list
/etc/sing-box/ru-subnets.list
/etc/sing-box/ru-subnets-exclude.list
/etc/zapret-tpws.conf
/etc/zapret-tpws/domains.list
/etc/uci-defaults/99-detour-restore
/root/.acme.sh/
$END
KEEP
mv "$SYSUP.new" "$SYSUP"

# 1c) Переустановка после прошивки (см. шапку detour-restore). Сам скрипт живёт
# в keeplist (строка выше) и не удаляется после загрузки — иначе к моменту
# прошивки его уже не было бы.
mkdir -p /etc/uci-defaults
cp -f /usr/share/detour/detour-restore /etc/uci-defaults/99-detour-restore
chmod 0755 /etc/uci-defaults/99-detour-restore

# 1d) update.conf placeholder (deploy_router.py overwrites with real token).
if [ ! -f /etc/detour/update.conf ]; then
    cat > /etc/detour/update.conf <<'CONF'
# Auto-generated placeholder. Public repo — self-update works as-is.
# deploy_router.py overwrites this with a GH_TOKEN for private repos / publishing.
# Owner/repo MUST stay set: an empty GH_OWNER=/GH_REPO= would override the
# detour-update defaults and break self-update.
GH_OWNER=varyen
GH_REPO=detour
GH_TOKEN=
AUTO_CHECK=1
CONF
    chmod 0600 /etc/detour/update.conf
fi

# 1e) Снести промежуточный адрес новой панели. Файлы, которые клал opkg, он
# удалит сам (их нет в новом списке), но deploy_panel_next.py во время разработки
# лил dist туда же напрямую — этих файлов opkg не знает и не тронет.
rm -rf /www/detour-next

# 1f) apk считает /etc защищённым путём: если init на диске отличается от того,
# что записано за пакетом, свежий кладётся рядом как .apk-new, а старый остаётся.
# Так на 2.1.4–2.2.0 оставался штатный init родного sing-box, затёрший наш
# (sing-box не стартовал, трафик шёл мимо VPN). Наши init — код, не конфиг.
for f in /etc/init.d/sing-box.apk-new /etc/init.d/zapret-tpws.apk-new /etc/init.d/detour-*.apk-new; do
    [ -f "$f" ] || continue
    mv -f "$f" "${{f%.apk-new}}"
    logger -t detour "postinst: взят новый ${{f%.apk-new}} вместо изменённого"
done

# 2) Make sure shell scripts are executable (opkg honours data.tar.gz mode bits,
# this is defence in depth).
chmod 0755 /etc/init.d/sing-box /etc/init.d/zapret-tpws \\
    /etc/firewall.lan_mark_fallback /etc/hotplug.d/iface/99-proxy-guard \\
    /usr/sbin/detour-bootstrap-install \
    /usr/sbin/detour-update /usr/sbin/subscription-refresh \\
    /usr/sbin/vpn-keepalive /usr/sbin/detour-ping /usr/sbin/detour-health \\
    /usr/sbin/detour-push /usr/sbin/detour-cert /usr/sbin/detour-warp /usr/sbin/detour-meter /usr/sbin/detour-offload /usr/sbin/detour-dnswatch /usr/sbin/detour-portmap /usr/sbin/detour-hosts /etc/init.d/detour-hosts \\
    /usr/sbin/detour-rulist /usr/sbin/detour-torrent /usr/sbin/detour-filter \\
    /usr/sbin/detour-bypass /etc/init.d/detour-bypass /usr/sbin/detour-power \\
    /usr/sbin/detour-logbridge /etc/init.d/detour-logbridge \\
    /usr/sbin/detour-awg /etc/init.d/detour-awg \\
    /usr/sbin/detour-server /etc/init.d/detour-server \\
    /www/cgi-bin/detour-api /www/cgi-bin/detour-ca 2>/dev/null

# 2b) Seed the health-check target list on first install (preserved on upgrade
# via the keeplist + this guard). detour-health/health_urls fall back to built-in
# defaults if it's missing, but seeding makes the panel's target editor non-empty.
if [ ! -f /etc/sing-box/health-urls.list ]; then
    mkdir -p /etc/sing-box
    cat > /etc/sing-box/health-urls.list <<'HURLS'
# Цели проверки работоспособности VPN: "Название|https://адрес" на строку
# ('#'/пустые игнорируются; название необязательно). Профиль «рабочий»,
# только если открылись ВСЕ цели. Список редактируется в панели.
YouTube|https://www.youtube.com/generate_204
YouTube видео|https://redirector.googlevideo.com/generate_204
Google|https://www.google.com/generate_204
HURLS
fi

# 2b') Seed the UDP-через-VPN target list on first install (preserved on upgrade via
# the keeplist + this guard). Only used when udp_vpn_mode=list (default off). The
# Discord voice range is seeded so, if the operator switches to list mode, voice
# already works. OpenWrt only (Keenetic has no TPROXY; the CGI/UI gate it off).
if [ ! -f /etc/sing-box/udp-vpn.list ]; then
    mkdir -p /etc/sing-box
    cat > /etc/sing-box/udp-vpn.list <<'UDPL'
# UDP через VPN — какой UDP заворачивать в активный VPN через TPROXY.
# Действует в режиме «По списку». Форматы (комментарии // и #):
#   1.2.3.4            — весь UDP к этому IP
#   1.2.3.4:8211       — только порт 8211 у этого IP (диапазон 8211-8250)
#   10.0.0.0/24        — подсеть
#   game.example.com   — домен (весь UDP к его адресам)
#   :27015             — порт с любого адреса
19294:19344            // Discord voice (Cloudflare) — голос через VPN
UDPL
fi

# 2c) Pre-generate the VAPID keypair for Web Push (lazy-generated otherwise on the
# first push_config / alert). Lives in /etc/detour (keeplist-preserved); harmless
# if openssl is unavailable — the panel just reports push unavailable.
[ -x /usr/sbin/detour-push ] && /usr/sbin/detour-push ensure-keys >/dev/null 2>&1

# 2d) First-install bootstrap for the self-hosted feed + runtime binaries.
# The panel package intentionally installs before our custom feed exists.
# After opkg returns, detach a worker that adds the feed and installs sing-box +
# tpws-zapret via the freshly-installed detour-update. The helper itself is a
# no-op when feed + packages are already present.
if [ -x /usr/sbin/detour-bootstrap-install ]; then
    ( sleep 5; /usr/sbin/detour-bootstrap-install ) </dev/null >/dev/null 2>&1 &
fi

# 2d') Закрыть LuCI и /ubus там, где наружу смотрит панель. С задержкой и в
# фоне: рестарт uhttpd/nginx оборвал бы запрос панели, из которой идёт обновление.
if [ -x /usr/sbin/detour-harden ]; then
    ( sleep 8; /usr/sbin/detour-harden --restart ) </dev/null >/dev/null 2>&1 &
fi

# 2e) Migrate GL.iNet Secure DNS to have fallback (add Google DoH).
# GeoHide DoH alone can cause SERVFAIL on transient timeouts. Since GL dnsproxy
# uses upstream-mode=parallel, adding a second upstream acts as a fast fallback.
if [ "$(uci -q get gl-dns-v2.@dns[0].mode)" = "secure" ] && [ "$(uci -q get gl-dns-v2.@dns[0].provider)" = "manual" ]; then
    LIST="$(uci -q get gl-dns-v2.@dns[0].secure_manual_list)"
    if (echo "$LIST" | grep -q "dns.geohide.ru") && ! (echo "$LIST" | grep -q "dns.google"); then
        uci del gl-dns-v2.@dns[0].secure_manual_list
        uci add_list gl-dns-v2.@dns[0].secure_manual_list='https://dns.geohide.ru:444/dns-query'
        uci add_list gl-dns-v2.@dns[0].secure_manual_list='https://dns.google/dns-query'
        uci set gl-dns-v2.@dns[0].config_syn=1
        uci commit gl-dns-v2
        /etc/init.d/gl_dns boot >/dev/null 2>&1
    fi
fi

# 3) Enable + (re)start services, but HONOUR the operator's «Автозапуск» choice
# so a panel REINSTALL never resurrects a service the user turned off. The panel
# writes /etc/detour/autostart.{{singbox,zapret}} (1|0) on toggle; /etc/detour is
# preserved across upgrades, so the flag survives. Absent flag = first install =
# default ON (legacy behaviour). Errors are non-fatal: a fresh OpenWrt might lack
# uci defaults for sing-box; the operator can manually start.
detour_apply_autostart() {{   # $1 init.d path, $2 autostart flag file
    if [ "$(cat "$2" 2>/dev/null)" = "0" ]; then
        "$1" disable >/dev/null 2>&1
        "$1" stop >/dev/null 2>&1
    else
        "$1" enable >/dev/null 2>&1
        "$1" restart >/dev/null 2>&1
    fi
}}
# prerm left the KEEPFW flag for the upgrade gap. `restart` sets its own; a real
# stop (autostart off) must not find a fresh one and keep the REDIRECTs.
rm -f /tmp/.singbox-keepfw
detour_apply_autostart /etc/init.d/sing-box /etc/detour/autostart.singbox
# The DPI-bypass switch (detour-bypass) OWNS the zapret/zapret2 engine lifecycle.
# Only fall back to the legacy standalone zapret-tpws autostart when the switch was
# never used (no bypass.mode persisted) — otherwise it would double-start tpws.
if [ ! -f /etc/detour/bypass.mode ]; then
    detour_apply_autostart /etc/init.d/zapret-tpws /etc/detour/autostart.zapret
fi
# Register the bypass boot applier (always enabled) and re-apply the persisted
# mode now (no-op unless autostart=1) so an upgrade restores the active engine.
/etc/init.d/detour-bypass enable >/dev/null 2>&1
[ -x /usr/sbin/detour-bypass ] && /usr/sbin/detour-bypass boot >/dev/null 2>&1
# detour-hosts: boot hook that re-applies the dnsmasq addn-hosts snippet (tmpfs
# is wiped on reboot). `start` is a no-op when the feature is disabled and only
# touches dnsmasq when its config (preserved in /etc/detour) was left enabled.
/etc/init.d/detour-hosts enable >/dev/null 2>&1
/etc/init.d/detour-hosts start >/dev/null 2>&1
# Syslog log-bridge: always register the boot symlink (so the choice survives a
# reboot), but its start_service self-gates on the log_to_syslog setting — so this
# is a no-op until the operator enables it in the panel. restart picks up the new
# script on upgrade and re-starts only if the (keeplist-preserved) setting is on.
/etc/init.d/detour-logbridge enable >/dev/null 2>&1
/etc/init.d/detour-logbridge restart >/dev/null 2>&1
# AmneziaWG-сайдкар: no-op без mihomo и без AWG-профилей.
/etc/init.d/detour-awg enable >/dev/null 2>&1
/etc/init.d/detour-awg restart >/dev/null 2>&1
# VPN-сервер: no-op, пока не включён. start, а не restart — apply через
# syncconf не рвёт сессии клиентов, которые, возможно, и ставят это обновление.
/etc/init.d/detour-server enable >/dev/null 2>&1
/etc/init.d/detour-server start >/dev/null 2>&1

# 3f) Seed the HW-offload watchdog config on first install only (keeplist-preserved, so
# a user's later choice survives upgrades). Default: auto-recover a wedged QCA accelerator.
[ -f /etc/detour/offload.conf ] || echo 'MODE=auto' > /etc/detour/offload.conf

# 3g) Re-apply the published-services config. portmap.conf lives in the keeplist, but
# its GENERATED artefacts do not: a firmware sysupgrade wipes /etc/nginx/conf.d and the
# uci firewall rules, and the post-sysupgrade restore path lands right here (it re-runs
# `opkg install`). Without this the mappings would still be listed in the panel while
# nothing actually listened. No-op when nothing is published.
if [ -s /etc/detour/portmap.conf ] && [ -x /usr/sbin/detour-portmap ]; then
    /usr/sbin/detour-portmap apply >/dev/null 2>&1
fi

# 4) Install/refresh cron entries for self-update + subscription-refresh.
# subscription-refresh ticks hourly; the script itself decides which subscriptions
# are due based on their per-subscription `interval_hours` (default 24h) + the
# `autoupdate` flag, so running every hour is cheap when nothing is configured.
#
# The 6h auto-check runs `check-all` (panel + sing-box + tpws + nfqws2) so the
# panel can blink any stale version chip. It is ON by default; opt out by setting
# AUTO_CHECK=0 in update.conf. The toggle survives upgrades — prerm strips the
# cron line and we re-add it here unless explicitly disabled.
AUTO_CHECK=$(sed -n 's/^AUTO_CHECK=//p' /etc/detour/update.conf 2>/dev/null | tail -1)
( crontab -l 2>/dev/null | grep -v 'detour-update' | grep -v 'proxy-admin-update' | grep -v 'subscription-refresh' | grep -v 'vpn-keepalive' | grep -v 'detour-ping' | grep -v 'detour-health' | grep -v 'detour-hosts' | grep -v 'detour-offload' | grep -v 'detour-dnswatch' | grep -v 'detour-wan-link' | grep -v 'detour-rulist' | grep -v 'detour-geo' | grep -v 'detour-ddns' | grep -v 'detour-rtun' | grep -v 'detour-trafficlog' | grep -v 'detour-torrent' | grep -v 'detour-filter' | grep -v 'detour-server' | grep -v 'detour-plugin'
  [ "$AUTO_CHECK" = "0" ] || echo "0 */6 * * * /usr/sbin/detour-update check-all >/var/log/detour-update.log 2>&1"
  echo "17 * * * * /usr/sbin/subscription-refresh >/var/log/subscription-refresh.log 2>&1"
  echo "*/5 * * * * /usr/sbin/vpn-keepalive >/dev/null 2>&1"
  echo "* * * * * /usr/sbin/detour-ping >/dev/null 2>&1"
  echo "*/2 * * * * /usr/sbin/detour-health tick >/dev/null 2>&1"
  # Active-only functional check — re-launched EVERY minute; each run self-paces a
  # 30-60s loop (ACTIVE_LOOP_BUDGET) so the active VPN is re-checked sub-minute. It
  # uses a distinct throwaway-config name, so tick's reap_orphans can't kill its
  # in-flight sing-box and the old odd/even-minute split is no longer needed.
  echo "* * * * * /usr/sbin/detour-health active >/dev/null 2>&1"
  echo "23 */12 * * * /usr/sbin/detour-hosts refresh-cron >/var/log/detour-hosts.log 2>&1"
  # Managed RU-subnet list. Runs twice a day but self-limits to a weekly refresh
  # (and no-ops entirely when auto is off), so a missed window still catches up.
  echo "41 4 * * * /usr/sbin/detour-rulist update-cron >/var/log/detour-rulist.log 2>&1"
  # Страна эндпоинта каждого профиля. Ежедневный запуск дешёвый: скан качает
  # 11 МБ базы, только если появились НЕизвестные адреса (новая подписка), а
  # полное обновление — раз в 30 дней (STALE_AFTER внутри detour-geo).
  echo "34 5 * * * /usr/sbin/detour-geo update-cron >/var/log/detour-geo.log 2>&1"
  # Динамическое имя: адрес шлётся, только если сменился (и раз в сутки для
  # верности); выключено → выход сразу. Заодно восстанавливает запись в /tmp/hosts.
  echo "*/5 * * * * /usr/sbin/detour-ddns tick >/dev/null 2>&1"
  # Встречный канал: поднять упавший туннель, переразрешить адрес сервера. Не
  # настроен → выход сразу.
  echo "* * * * * /usr/sbin/detour-rtun tick >/dev/null 2>&1"
  # Временной ряд трафика для графика: снимок раз в минуту. Стоит ~60 мс (0.1%
  # ядра), пишет в tmpfs, на флеш сбрасывает свёрнутый час раз в час.
  echo "* * * * * /usr/sbin/detour-trafficlog tick >/dev/null 2>&1"
  # Торренты на профиле, где они запрещены: раз в минуту читаем счётчики nft-цепочки
  # и, если они выросли, пишем событие для панели + шлём один Web Push на эпизод.
  # Правил нет → tick выходит сразу, так что на «разрешающем» профиле это бесплатно.
  echo "* * * * * /usr/sbin/detour-torrent tick >/dev/null 2>&1"
  # «Фильтр HTTPS» устройств: жив ли внешний прокси (цикл 10 с внутри минуты). Без
  # устройств с фильтром выходит сразу.
  echo "* * * * * /usr/sbin/detour-filter tick >/dev/null 2>&1"
  # Статистика клиентов VPN-сервера: трафик, сессии. Сервер выключен → выход сразу.
  echo "* * * * * /usr/sbin/detour-server tick >/dev/null 2>&1"
  # Периодические задачи плагинов: интервалы — в их манифестах, срок решает detour-plugin.
  echo "* * * * * /usr/sbin/detour-plugin tick >/dev/null 2>&1"
  # HW-offload watchdog — QCA/ipq53xx only; a safe no-op on non-QCA hardware. Detects a
  # wedged NSS/PPE accelerator (LAN<->WAN forwarding fell to the CPU → ~100 Mbit until a
  # reboot) and recovers it in place. Mode lives in /etc/detour/offload.conf (default auto).
  echo "* * * * * /usr/sbin/detour-offload tick >/dev/null 2>&1"
  # Сторож DoH-серверов dnsproxy GL: нет dnsproxy или DNS не в режиме «secure» → выход сразу.
  echo "* * * * * /usr/sbin/detour-dnswatch tick >/dev/null 2>&1"
    # WAN PHY watchdog — warns when the physical uplink negotiated below 1 Gbps.
    # This is a cable/peer-port/copper-path problem; unlike offload, no software kick fixes it.
    echo "* * * * * /usr/sbin/detour-wan-link tick >/dev/null 2>&1"
) | crontab -
/etc/init.d/cron enable >/dev/null 2>&1
/etc/init.d/cron restart >/dev/null 2>&1

# 4b) Первый скан стран — в фоне и только если кэша ещё нет. Без него флаги и
# фильтр по стране появились бы лишь со следующим ночным тиком cron, а держать
# opkg install на загрузке 11 МБ базы нельзя.
if [ ! -s /etc/detour/geo.db ] && [ -x /usr/sbin/detour-geo ]; then
    ( /usr/sbin/detour-geo scan >/dev/null 2>&1 & ) &
fi

# 5) Drop our usign public key into opkg's standard keyring directory so the
# OpenWrt opkg ecosystem also trusts it (the file is shipped by the payload,
# we just make sure the dir mode is correct). Skipped on apk-based OpenWrt —
# there is no /etc/opkg there, and detour-update falls back to the key it
# always ships at /etc/detour/release.usign.pub.
if [ -d /etc/opkg ]; then
    mkdir -p /etc/opkg/keys
    chmod 0755 /etc/opkg/keys
fi

# 6) Панель была остановлена целиком (detour-power off) — обновление её не
# «оживляет»: init-скрипты уже no-op по маркеру, а cron-строки, которые шаг 4
# только что вернул, и проброс сервисов снимаются здесь снова.
if [ -f /etc/detour/power.off ] && [ -x /usr/sbin/detour-power ]; then
    /usr/sbin/detour-power reassert >/dev/null 2>&1
fi

echo "detour $VERSION installed."
echo "=== detour postinst end version=$VERSION pid=$$ ==="
exit 0
"""

    prerm = """#!/bin/sh
# detour prerm — runs before files are removed.
set +e

LOG=/var/log/detour-install.log
mkdir -p /var/log 2>/dev/null
exec >> "$LOG" 2>&1
set -x
echo "=== detour prerm start pid=$$ args:$* ==="

# Stop services so opkg can replace the binaries cleanly. On an UPGRADE the
# firewall must stay up (the KEEPFW flag makes stop_service skip its teardown):
# the gap until postinst restarts us then fails CLOSED — LAN hits dead sing-box
# ports and gets no internet — instead of every flow, routes included, going
# direct and staying pinned there in conntrack long after the upgrade. opkg
# passes "upgrade"; apk's pre-upgrade passes two versions, pre-deinstall one.
case "$1" in
    upgrade) : > /tmp/.singbox-keepfw ;;
    remove|purge) ;;
    *) [ -n "$2" ] && : > /tmp/.singbox-keepfw ;;
esac
/etc/init.d/sing-box stop >/dev/null 2>&1
# Stop the syslog log-bridge (tail|logger followers) so they don't linger.
[ -x /etc/init.d/detour-logbridge ] && /etc/init.d/detour-logbridge stop >/dev/null 2>&1
[ -x /etc/init.d/detour-awg ] && /etc/init.d/detour-awg stop >/dev/null 2>&1
# VPN-сервер на обновлении не гасим: панель могут обновлять через него же.
case "$1" in
    remove|purge)
        [ -x /usr/sbin/detour-server ] && /usr/sbin/detour-server down >/dev/null 2>&1
        [ -x /usr/sbin/detour-rtun ] && /usr/sbin/detour-rtun down >/dev/null 2>&1
        ip link del dsrv0 2>/dev/null ;;
esac
# Stop the bypass engine (nfqws2/tpws + its firewall) WITHOUT changing the
# persisted mode — postinst re-applies it. Falls back to a direct tpws stop.
[ -x /usr/sbin/detour-bypass ] && /usr/sbin/detour-bypass stop >/dev/null 2>&1
/etc/init.d/zapret-tpws stop >/dev/null 2>&1
# Drop the dnsmasq addn-hosts snippet (on a full removal it must not linger; on
# upgrade the new postinst's `start` re-applies it from the preserved config).
/etc/init.d/detour-hosts stop >/dev/null 2>&1

# Снять reply-routing по аплинкам: ip rule и таблицы маршрутизации живут вне
# пакета и после удаления остались бы висеть, отправляя помеченный трафик в
# пустоту.
[ -x /usr/sbin/detour-wanpin ] && /usr/sbin/detour-wanpin clear >/dev/null 2>&1

# Strip our cron entries (the postinst of the new version will re-add them
# during upgrade; on a full removal they're correctly gone).
crontab -l 2>/dev/null | grep -v 'detour-update' \\
                      | grep -v 'subscription-refresh' \\
                      | grep -v 'vpn-keepalive' \\
                      | grep -v 'detour-ping' \\
                      | grep -v 'detour-health' \\
                      | grep -v 'detour-hosts' \\
                      | grep -v 'detour-offload' \\
                      | grep -v 'detour-dnswatch' \\
                      | grep -v 'detour-wan-link' \\
                      | grep -v 'detour-rulist' \\
                      | grep -v 'detour-geo' \\
                      | grep -v 'detour-ddns' \\
                      | grep -v 'detour-rtun' \\
                      | grep -v 'detour-trafficlog' \\
                      | grep -v 'detour-torrent' \\
                      | grep -v 'detour-filter' \\
                      | grep -v 'detour-server' \\
                      | grep -v 'detour-plugin' \\
                      | crontab - 2>/dev/null
echo "=== detour prerm end pid=$$ args:$* ==="
exit 0
"""

    # postrm tidies up trailing state files when the package is fully removed.
    postrm = """#!/bin/sh
# detour postrm — invoked after removal (when $1 == "remove") or upgrade.
set +e
case "$1" in
    remove|abort-install|disappear)
        # User state stays: /etc/detour.auth, /etc/sing-box/profiles/,
        # /etc/detour/subscription.json — operator can wipe manually.
        rm -f /etc/detour/version
        # Иначе он поставил бы удалённую панель обратно после прошивки.
        rm -f /etc/uci-defaults/99-detour-restore
        ;;
esac
exit 0
"""

    return {"postinst": postinst, "prerm": prerm, "postrm": postrm}


def build_control_tar_gz(version, installed_size):
    """Return bytes of the control.tar.gz inner archive."""
    control = (
        f"Package: {PACKAGE_NAME}\n"
        f"Version: {version}\n"
        f"Depends: {DEPENDS}\n"
        # Пакет до переименования. opkg с этой парой сам удаляет proxy-admin
        # (его prerm/postrm + файлы) и забирает общие файлы без file clash.
        f"Conflicts: proxy-admin\n"
        f"Replaces: proxy-admin\n"
        f"Source: https://github.com/varyen/detour\n"
        f"License: MIT\n"
        f"Section: net\n"
        f"Priority: optional\n"
        f"Maintainer: {MAINTAINER}\n"
        f"Architecture: {PACKAGE_ARCH}\n"
        f"Installed-Size: {installed_size}\n"
        f"Description: {DESCRIPTION}\n"
    )
    scripts = maintainer_scripts(version)

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz", format=tarfile.USTAR_FORMAT) as tar:
        # opkg looks for these names at the root of control.tar.gz with `./` prefix.
        _add_bytes_to_tar(tar, "./control", control.encode("utf-8"), 0o644)
        _add_bytes_to_tar(tar, "./postinst", scripts["postinst"].encode("utf-8"), 0o755)
        _add_bytes_to_tar(tar, "./prerm", scripts["prerm"].encode("utf-8"), 0o755)
        _add_bytes_to_tar(tar, "./postrm", scripts["postrm"].encode("utf-8"), 0o755)
        # conffiles is intentionally empty: we never ship files that should be
        # preserved across upgrades (user state lives in PROTECTED_PATHS which we
        # never ship; postinst seeds /etc/detour.auth on first install only).
    return buf.getvalue()


def _add_dir_to_tar(tar, archive_path, mode=0o755):
    info = tarfile.TarInfo(name=archive_path)
    info.type = tarfile.DIRTYPE
    info.mode = mode
    info.uid = info.gid = 0
    info.uname = info.gname = "root"
    info.mtime = int(datetime.now(timezone.utc).timestamp())
    tar.addfile(info)


def build_data_tar_gz(file_entries):
    """Return bytes of data.tar.gz containing the payload tree at root.

    Emits explicit directory entries for every parent dir, shallowest first, so
    opkg can create them on a clean system. Without them, extracting a file into
    a not-yet-existing dir fails with `wfopen: .../file: No such file or
    directory` (e.g. /etc/detour/release.usign.pub on a pristine install)."""
    dirs = set()
    for _, dest_rel, _ in file_entries:
        parts = dest_rel.strip("/").split("/")
        for i in range(1, len(parts)):
            dirs.add("/".join(parts[:i]))
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz", format=tarfile.USTAR_FORMAT) as tar:
        for d in sorted(dirs):
            _add_dir_to_tar(tar, "./" + d + "/")
        for src_parts, dest_rel, mode in file_entries:
            src = resolve_source(src_parts)
            _add_file_to_tar(tar, src, "./" + dest_rel, mode)
    return buf.getvalue()


def build_ipk(pkg_name, version, file_entries, out_dir, *, inject_keyring):
    """Build the panel .ipk. Returns (ipk_path, installed_size_bytes)."""
    # 0. Sanity: no protected path (user state) may sneak into the payload.
    bad = [d for _, d, _ in file_entries if _is_protected(d)]
    if bad:
        die(f"{pkg_name}: package contains protected paths (user state):\n  "
            + "\n  ".join(bad))

    check_shebang_eol(file_entries)

    # 1. Optionally inject the opkg keyring file (path depends on key
    #    fingerprint) — only the panel ships the verification key.
    file_entries = list(file_entries)
    if inject_keyring:
        file_entries.append((("keys", "release.usign.pub"), _opkg_keyring_path(), 0o644))

    # 2. Compute installed size for control metadata.
    installed_size = sum(os.path.getsize(resolve_source(p)) for p, _, _ in file_entries)

    # 3. Assemble control.tar.gz and data.tar.gz.
    control_tgz = build_control_tar_gz(version, installed_size)
    data_tgz = build_data_tar_gz(file_entries)
    debian_binary = b"2.0\n"

    # 4. Wrap into the outer .ipk (a gzipped tar containing those three blobs).
    ipk_name = f"{pkg_name}_{version}_{PACKAGE_ARCH}.ipk"
    ipk_path = os.path.join(out_dir, ipk_name)
    with tarfile.open(ipk_path, "w:gz", format=tarfile.USTAR_FORMAT) as tar:
        _add_bytes_to_tar(tar, "./debian-binary", debian_binary, 0o644)
        _add_bytes_to_tar(tar, "./control.tar.gz", control_tgz, 0o644)
        _add_bytes_to_tar(tar, "./data.tar.gz", data_tgz, 0o644)

    return ipk_path, installed_size


# ============ apk assembly (OpenWrt 25.12+ / apk-tools 3) ============
#
# OpenWrt 25.12 сменил opkg на apk-tools 3, и наш `.ipk` там не ставится вовсе:
# `apk add` отвечает «v2 package format error». Поэтому релиз несёт ВТОРОЙ файл
# того же содержимого в формате APKv2 — см. apk_pkg.py. Источник файлов, версия
# и maintainer-скрипты у обоих пакетов общие, расходятся только упаковка,
# имена скриптов и строка архитектуры (`all` у opkg ⇄ `noarch` у apk).

# Ревизия внутри одной версии: apk сравнивает «1.57.0-r0». Бампать нужно, только
# если пришлось перевыпустить пакет БЕЗ смены версии панели.
APK_RELEASE = int(os.environ.get("DETOUR_APK_RELEASE", "0"))
APK_ARCH = os.environ.get("DETOUR_APK_ARCH", apk_pkg.NOARCH)


def build_apk(pkg_name, version, file_entries, out_dir):
    """Собрать панель в формате APKv2. Возвращает (путь, installed_size)."""
    bad = [d for _, d, _ in file_entries if _is_protected(d)]
    if bad:
        die(f"{pkg_name}: package contains protected paths (user state):\n  "
            + "\n  ".join(bad))

    check_shebang_eol(file_entries)

    # Ключ opkg-кольца (/etc/opkg/keys/<keyid>) здесь НЕ кладём: на apk-роутере
    # каталога /etc/opkg нет, а detour-update и так проверяет подпись ключом из
    # /etc/detour/release.usign.pub, который пакет несёт всегда.
    scripts = maintainer_scripts(version)
    postrm_lines = scripts["postrm"].split("\n")
    # apk передаёт в скрипт версию, а не opkg-действие. `.post-deinstall`
    # вызывается ТОЛЬКО при удалении (на обновление apk зовёт `.post-upgrade`),
    # поэтому подставляем действие, которое ждёт тело скрипта.
    apk_postrm = "\n".join(
        [postrm_lines[0], "set -- remove   # apk: .post-deinstall = только удаление"]
        + postrm_lines[1:]
    )

    apk_path = os.path.join(out_dir, f"{pkg_name}_{version}_{APK_ARCH}.apk")
    return apk_pkg.build_apk(
        apk_path,
        pkgname=pkg_name,
        version=version,
        release=APK_RELEASE,
        arch=APK_ARCH,
        description=DESCRIPTION,
        url="https://github.com/varyen/detour",
        license_="MIT",
        maintainer=MAINTAINER,
        depends=apk_pkg.parse_depends(APK_DEPENDS),
        # Родной sing-box из фида OpenWrt несёт свой /etc/init.d/sing-box (UCI,
        # enabled=0) по тому же пути, что и наш. Без replaces `apk add
        # --force-overwrite sing-box` отбирал файл у панели: sing-box не стартовал,
        # правил перехвата не было, трафик шёл мимо VPN. С replaces файл остаётся
        # за detour и при установке sing-box после панели.
        replaces=["sing-box"],
        file_entries=[(resolve_source(p), dest, mode)
                      for p, dest, mode in file_entries],
        scripts={
            "post-install": scripts["postinst"],
            # apk на обновлении зовёт post-upgrade и НЕ зовёт post-install —
            # значит тот же самый скрипт нужен под обоими именами.
            "post-upgrade": scripts["postinst"],
            # Аналог opkg prerm: остановить службы до того, как файлы заменят.
            "pre-upgrade": scripts["prerm"],
            "pre-deinstall": scripts["prerm"],
            "post-deinstall": apk_postrm,
        },
    )


def sign_ipk(ipk_path):
    """Produce <ipk>.sig as a usign(1)-compatible detached signature.

    Одинаково применимо к `.ipk` и `.apk` — подпись открепленная, формат
    пакета для неё безразличен."""
    if not os.path.isfile(KEY_SEC_USIGN):
        die(f"usign secret key missing at {KEY_SEC_USIGN} — generate it with "
            f"`usign -G -s {KEY_SEC_USIGN} -p {KEY_PUB_USIGN}`")
    sig_path = ipk_path + ".sig"
    sign_file(ipk_path, KEY_SEC_USIGN, sig_path)
    return sig_path


# ============ клиент (client/) ============

# Сборки клиента лежат в releases/client под именами своих сборщиков, в релиз
# они уезжают как detour-client-<платформа>_… Префикс detour-client- выбран
# намеренно: роутерный detour-update ищет ассеты по ^detour_ и ^detour-keenetic_,
# и Android-.apk под именем detour_* старые панели на OpenWrt 25.12 приняли бы
# за свой пакет.
CLIENT_DIR = os.path.join(RELEASES_DIR, "client")


def client_artifacts(version):
    """[(платформа, исходный путь, имя в релизе)] для найденных сборок версии."""
    found = []
    exe = os.path.join(CLIENT_DIR, f"detour-setup-{version}.exe")
    if os.path.isfile(exe):
        found.append(("windows", exe, f"detour-client-windows_{version}_x64-setup.exe"))
    dmg = os.path.join(CLIENT_DIR, f"Detour-{version}.dmg")
    if os.path.isfile(dmg):
        found.append(("macos", dmg, f"detour-client-macos_{version}_x64.dmg"))
    if os.path.isdir(CLIENT_DIR):
        prefix = f"detour-client-android_{version}_"
        for n in sorted(os.listdir(CLIENT_DIR)):
            if n.startswith(prefix) and n.endswith(".apk"):
                found.append(("android", os.path.join(CLIENT_DIR, n), n))
    return found


def add_client(version, out_dir, required):
    import shutil
    arts = client_artifacts(version)
    have = {p for p, _, _ in arts}
    missing = [p for p in required if p not in have]
    if missing:
        die(f"нет клиентских сборок {version} для: {', '.join(missing)} "
            f"(ищу в {CLIENT_DIR}); --client-platforms сужает список")
    out = []
    for platform, src, name in arts:
        dst = os.path.join(out_dir, name)
        shutil.copyfile(src, dst)
        sig = sign_ipk(dst)
        print(f"  [{platform}] {name}  ({os.path.getsize(dst):,} B, sha256 {sha256_file(dst)[:16]}...)")
        out.append((platform, dst, sig))
    return out


# ============ git/notes ============

def read_changelog_notes(version):
    """Pull the `## [X.Y.Z] — date` section out of CHANGELOG.md.

    This is the DEFAULT source of release notes. Without it a release published
    without --notes/--from-git got the literal placeholder "(no notes)" as its
    GitHub body — and that body is exactly what the panel shows in «Что нового»,
    so every self-update modal read "(no notes)" while a fully written changelog
    section sat in the repo.

    The heading is matched on the version only: the dash and the date differ
    between entries (em dash, hyphen, none at all).
    """
    path = os.path.join(HERE, "CHANGELOG.md")
    if not os.path.isfile(path):
        return ""
    try:
        with open(path, "r", encoding="utf-8") as f:
            lines = f.read().splitlines()
    except Exception:
        return ""
    out, taking = [], False
    for line in lines:
        if line.startswith("## "):
            # `## [1.45.0] — 2026-08-11` / `## 1.45.0`: take everything after the
            # matching heading up to the next version heading.
            head = line[3:].strip()
            if taking:
                break
            ver = head.split("]")[0].lstrip("[").split()[0] if head else ""
            if ver == version:
                taking = True
            continue
        if taking:
            out.append(line)
    return "\n".join(out).strip()


def read_git_log_for_notes(version):
    try:
        # encoding=utf-8: git emits UTF-8; without this, text=True decodes with the
        # Windows ANSI codepage (cp1251) and Cyrillic / em-dash commit subjects
        # turn into mojibake in the release notes.
        prev = subprocess.run(
            ["git", "describe", "--tags", "--abbrev=0", "--match", "v*"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", cwd=HERE,
        )
        prev_tag = prev.stdout.strip() if prev.returncode == 0 else None
        rng = f"{prev_tag}..HEAD" if prev_tag else "HEAD"
        log = subprocess.run(
            ["git", "log", "--no-merges", "--pretty=format:- %s", rng],
            capture_output=True, text=True, encoding="utf-8", errors="replace", cwd=HERE,
        )
        return log.stdout.strip()
    except Exception:
        return ""


# ============ GitHub publish ============

def _load_github_config():
    # CI / headless path (feed auto-publish GitHub Action): env vars take
    # precedence so no routers.local.json needs to be checked in. Set
    # DETOUR_PUBLISH_TOKEN (a PAT with Contents: Read+Write) and optionally
    # DETOUR_GH_OWNER / DETOUR_GH_REPO (default varyen/detour).
    env_token = (
        os.environ.get("DETOUR_PUBLISH_TOKEN")
        or os.environ.get("FEED_PUBLISH_TOKEN")
    )
    if env_token:
        owner = os.environ.get("DETOUR_GH_OWNER") or "varyen"
        repo = os.environ.get("DETOUR_GH_REPO") or "detour"
        return owner, repo, env_token
    candidates = [
        os.environ.get("ROUTERS_CONFIG") or "",
        os.path.join(HERE, "routers.local.json"),
        os.path.join(HERE, "routers.json"),
    ]
    cfg_path = next((p for p in candidates if p and os.path.isfile(p)), None)
    if not cfg_path:
        die("routers.local.json not found — needed for --publish")
    with open(cfg_path, "r", encoding="utf-8") as f:
        cfg = json.load(f)
    gh = cfg.get("github") or {}
    owner = gh.get("owner") or ""
    repo = gh.get("repo") or ""
    token = gh.get("publish_token") or gh.get("token") or ""
    if not owner or not repo:
        die("routers.local.json: github.owner / .repo must be set for --publish")
    if not token:
        die("routers.local.json: set github.token or .publish_token (PAT with Contents: Read+Write)")
    return owner, repo, token


def _gh_request(method, url, token, *, data=None, content_type=None, expected_status=None):
    import urllib.request, urllib.error, http.client, time
    hdrs = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "User-Agent": "detour-release-publisher/3.0",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    body = data
    if data is not None and not isinstance(data, (bytes, bytearray)):
        body = json.dumps(data).encode("utf-8")
        hdrs["Content-Type"] = "application/json"
    if content_type:
        hdrs["Content-Type"] = content_type
    # The GitHub API/CDN intermittently resets TLS on throttled/censored RU links
    # (WinError 10054 mid-handshake/upload). Retry transient network errors —
    # HTTPError is a real HTTP response (carries the status we want), so it is NOT
    # retried. Mirrors detour-update's gh_curl_retry resilience.
    attempts = 5
    for attempt in range(1, attempts + 1):
        req = urllib.request.Request(url, data=body, method=method, headers=hdrs)
        try:
            with urllib.request.urlopen(req, timeout=180) as resp:
                status, raw = resp.status, resp.read()
            break
        except urllib.error.HTTPError as e:
            status, raw = e.code, e.read()
            break
        except (urllib.error.URLError, ConnectionError, TimeoutError,
                http.client.HTTPException, OSError) as e:
            if attempt == attempts:
                die(f"GitHub API {method} {url} failed after {attempts} attempts: {e}")
            print(f"[publish] network error ({e}); retry {attempt}/{attempts - 1}...")
            time.sleep(3)
    try:
        parsed = json.loads(raw.decode("utf-8")) if raw else None
    except Exception:
        parsed = raw
    if expected_status is not None and status not in expected_status:
        msg = parsed if isinstance(parsed, (dict, list)) else (raw[:300] if raw else "")
        die(f"GitHub API {method} {url} → {status}: {msg}")
    return status, parsed


def publish_to_github(version, out_dir):
    owner, repo, token = _load_github_config()
    tag = f"v{version}"
    api = f"https://api.github.com/repos/{owner}/{repo}"
    print(f"\n[publish] target: {owner}/{repo} (tag {tag})")

    status, release = _gh_request("GET", f"{api}/releases/tags/{tag}", token,
                                  expected_status={200, 404})
    # RELEASE_NOTES.md is UTF-8 (Russian) — MUST read it as utf-8, otherwise on a
    # Windows build host Python decodes it with the ANSI codepage (cp1251) and the
    # GitHub release body comes out as mojibake ("Р±РѕР»СЊС€Рµ").
    notes_path = os.path.join(out_dir, "RELEASE_NOTES.md")
    body = open(notes_path, encoding="utf-8").read() if os.path.isfile(notes_path) else ""
    # Guard: never ship a body carrying the Unicode replacement char (U+FFFD) — it's
    # a sure sign the notes got mangled (read with the wrong codepage, or passed via
    # --notes on a non-UTF-8 console). Abort with a clear message instead.
    if chr(0xFFFD) in body:
        die("RELEASE_NOTES.md is corrupted - contains U+FFFD (replacement char). "
            f"Re-write {notes_path} as UTF-8 (or fix the --notes source) and re-run.")
    if status == 404:
        payload = {
            "tag_name": tag, "name": tag, "body": body,
            "draft": False, "prerelease": False, "generate_release_notes": False,
        }
        _, release = _gh_request("POST", f"{api}/releases", token, data=payload,
                                 expected_status={201})
        print(f"[publish] created release {tag}")
    else:
        print(f"[publish] reusing existing release {tag} (id={release['id']})")
        # Refresh the body so re-publishing fixes/updates the description.
        if body:
            _gh_request("PATCH", f"{api}/releases/{release['id']}", token,
                        data={"body": body}, expected_status={200})
            print(f"[publish] updated release notes for {tag}")

    # Post-publish verify: re-read the stored body from GitHub and confirm the notes
    # round-tripped intact. U+FFFD -> hard fail (encoding corruption); a benign
    # reformat -> warning only. Catches any transport/encoding surprise before we
    # treat the release as done.
    if body:
        _, _check = _gh_request("GET", f"{api}/releases/tags/{tag}", token,
                                expected_status={200})
        _stored = _check.get("body") or ""
        if chr(0xFFFD) in _stored:
            die("published release body contains U+FFFD - encoding corruption on "
                f"publish: {_check.get('html_url', tag)}")
        elif _stored.replace("\r\n", "\n").strip() != body.replace("\r\n", "\n").strip():
            print("[publish] WARNING: stored release body differs from RELEASE_NOTES.md "
                  "(GitHub may have normalised it - verify the release page)")
        else:
            print("[publish] release notes verified intact (UTF-8 round-trip OK)")

    upload_url = release["upload_url"].split("{", 1)[0]
    existing = {a["name"]: a["id"] for a in (release.get("assets") or [])}

    # Upload every package (+ .sig) in out_dir: the panel .ipk (opkg OpenWrt),
    # the same panel as .apk (OpenWrt 25.12+ / apk-tools 3) and the Keenetic .ipk.
    # sing-box ships via the opkg feed (build_feed.py), not as a release asset.
    assets_to_upload = sorted(
        os.path.join(out_dir, n) for n in os.listdir(out_dir)
        if n.endswith((".ipk", ".ipk.sig", ".apk", ".apk.sig"))
        or n.startswith("detour-client-")
    )
    if not assets_to_upload:
        die(f"no package artefacts in {out_dir} — build first")
    upload_names = {os.path.basename(p) for p in assets_to_upload}
    # Wipe legacy artefacts left over from earlier release schemes (tarball+manifest
    # and the detour-bins / detour-full split).
    legacy_names = {
        f"detour-v{version}.tar.gz", "manifest.json", "manifest.json.sig",
        f"detour-full-v{version}.tar.gz",
    }
    for name, aid in existing.items():
        if name in legacy_names or name in upload_names:
            print(f"[publish] removing existing asset {name}")
            _gh_request("DELETE", f"{api}/releases/assets/{aid}", token,
                        expected_status={204})

    for path in assets_to_upload:
        name = os.path.basename(path)
        size = os.path.getsize(path)
        if name.endswith(".ipk"):
            ctype = "application/x-debian-package"
        elif name.startswith("detour-client-") and name.endswith(".apk"):
            ctype = "application/vnd.android.package-archive"
        else:
            ctype = "application/octet-stream"
        print(f"[publish] uploading {name} ({size} bytes)...")
        with open(path, "rb") as f:
            data = f.read()
        _, asset = _gh_request("POST", upload_url + f"?name={name}", token,
                               data=data, content_type=ctype,
                               expected_status={201})
        print(f"[publish]   -> {asset.get('browser_download_url') or asset.get('url')}")

    print(f"\n[publish] release URL: {release['html_url']}")
    return release["html_url"]


# ============ main ============

def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--version", required=True, help="Panel release version, e.g. 1.3.0")
    ap.add_argument("--notes", default=None, help="Release notes (plain text)")
    ap.add_argument("--from-git", action="store_true",
                    help="Derive notes from git log since previous tag")
    ap.add_argument("--no-changelog", action="store_true",
                    help="Don't fall back to the CHANGELOG.md section for this version")
    ap.add_argument("--publish", action="store_true",
                    help="After building, upload all artefacts to GH release v<version>")
    ap.add_argument("--publish-existing", action="store_true",
                    help="Skip build — only upload existing releases/v<version>/ artefacts")
    ap.add_argument("--allow-existing", action="store_true",
                    help="Don't fail if releases/v<version>/ already exists — overwrite it")
    ap.add_argument("--no-keenetic", action="store_true",
                    help="Skip the Keenetic/Entware .ipk (built into the same release by default)")
    ap.add_argument("--client-platforms", default="windows,macos,android",
                    help="Клиентские сборки, без которых релиз не собирается (через запятую); "
                         "пустая строка — клиент не класть")
    args = ap.parse_args()
    client_required = [p for p in args.client_platforms.split(",") if p.strip()]

    version = parse_version(args.version)
    out_dir = os.path.join(RELEASES_DIR, f"v{version}")

    if args.publish_existing:
        panel_ipk = os.path.join(out_dir, f"{PACKAGE_NAME}_{version}_{PACKAGE_ARCH}.ipk")
        if not os.path.isfile(panel_ipk):
            die(f"missing {panel_ipk} — build first")
        if not os.path.isfile(panel_ipk + ".sig"):
            die(f"missing {panel_ipk}.sig — re-build or run sign step")
        print(f"=== Publishing existing v{version} from {out_dir} ===")
        publish_to_github(version, out_dir)
        print("\n=== DONE ===")
        return

    if os.path.exists(out_dir):
        if args.allow_existing:
            import shutil as _sh
            _sh.rmtree(out_dir)
        else:
            die(f"release dir already exists: {out_dir} — pass --allow-existing or rm -rf")
    os.makedirs(out_dir, exist_ok=False)

    # Приоритет: явные --notes → git log (--from-git) → секция CHANGELOG.md.
    # Последнее — умолчание, а не запасной вариант: заметки к релизу уже написаны
    # в CHANGELOG, и именно их читает панель в «Что нового».
    notes = args.notes
    if not notes and args.from_git:
        notes = read_git_log_for_notes(version)
    if not notes and not args.no_changelog:
        notes = read_changelog_notes(version)
        if notes:
            print(f"[notes] taken from CHANGELOG.md section [{version}] "
                  f"({len(notes.splitlines())} lines)")
        else:
            print(f"[notes] WARNING: CHANGELOG.md has no section for {version} — "
                  f"the release body will say «(no notes)»")

    built = []  # (label, ipk_path, sig_path)
    print(f"=== Building detour v{version} ===")
    print(f"Output: {out_dir}")

    # --- panel (slim; sing-box + tpws-zapret both come from the opkg feed) ---
    print("\n[panel] Assembling .ipk ...")
    # Vue-панель добавляется здесь, а не в константе: без собранного panel/dist
    # модуль должен спокойно импортироваться (его тянут другие скрипты).
    check_panel_build(version)
    panel_files = PANEL_FILES + panel_next_files()
    panel_ipk, panel_size = build_ipk(PACKAGE_NAME, version, panel_files, out_dir,
                                      inject_keyring=True)
    print(f"  {panel_ipk}  ({os.path.getsize(panel_ipk):,} B on disk, "
          f"installed {panel_size:,} B, sha256 {sha256_file(panel_ipk)[:16]}...)")
    panel_sig = sign_ipk(panel_ipk)
    print(f"  signed: {panel_sig}")
    built.append(("panel", panel_ipk, panel_sig))

    # --- тот же пакет в формате APKv2 (OpenWrt 25.12+ ушёл с opkg на apk) ---
    print("\n[panel] Assembling .apk (apk-tools 3 / OpenWrt 25.12+) ...")
    panel_apk, panel_apk_size = build_apk(PACKAGE_NAME, version, panel_files, out_dir)
    print(f"  {panel_apk}  ({os.path.getsize(panel_apk):,} B on disk, "
          f"installed {panel_apk_size:,} B, sha256 {sha256_file(panel_apk)[:16]}...)")
    panel_apk_sig = sign_ipk(panel_apk)
    print(f"  signed: {panel_apk_sig}")
    built.append(("panel/apk", panel_apk, panel_apk_sig))

    # --- Keenetic/Entware .ipk (same release, same source: router_files/) ---
    keenetic_ipk = None
    if not args.no_keenetic:
        print("\n[keenetic] Assembling Entware .ipk ...")
        import importlib.util
        _ks = importlib.util.spec_from_file_location(
            "keenetic_build_ipk", os.path.join(HERE, "keenetic", "build-ipk.py"))
        _km = importlib.util.module_from_spec(_ks)
        _ks.loader.exec_module(_km)
        keenetic_ipk, keenetic_sig, keenetic_size = _km.build(version, out_dir)
        print(f"  {keenetic_ipk}  ({os.path.getsize(keenetic_ipk):,} B on disk, "
              f"installed {keenetic_size:,} B)")
        print(f"  signed: {keenetic_sig}" if keenetic_sig else "  (UNSIGNED)")
        built.append(("keenetic", keenetic_ipk, keenetic_sig))

    client = []
    if client_required:
        print("\n[client] Collecting client builds ...")
        client = add_client(version, out_dir, client_required)
        built += [(f"client/{p}", path, sig) for p, path, sig in client]

    # --- release notes ---
    print("\n[notes] Writing release notes ...")
    notes_path = os.path.join(out_dir, "RELEASE_NOTES.md")
    with open(notes_path, "w", encoding="utf-8") as f:
        f.write(f"# detour v{version}\n\n")
        f.write(notes or "(no notes)")
        f.write("\n\n## Packages\n\n")
        f.write(f"- `{os.path.basename(panel_ipk)}` — panel for **opkg-based** OpenWrt/GL.iNet "
                "(≤ 24.10). On first install it bootstraps the detour feed and then pulls sing-box + tpws-zapret automatically.\n")
        f.write(f"- `{os.path.basename(panel_apk)}` — the SAME panel for **apk-based** OpenWrt "
                "(25.12+, apk-tools 3). Identical contents; sing-box comes from the distro feed there.\n")
        if keenetic_ipk:
            f.write(f"- `{os.path.basename(keenetic_ipk)}` — Keenetic/Entware (mipsel) package "
                    "(on first install it bootstraps our mipsel feed and then pulls sing-box + tpws-zapret automatically; nothing bundled).\n")
        if client:
            client_desc = {
                "windows": "Windows 10/11 x64 — установщик: служба + приложение, sing-box внутри; "
                           "движок обхода DPI (winws2) ставится из приложения",
                "macos": "macOS (Intel; на Apple Silicon — через Rosetta) — образ диска с Detour.app; "
                         "после копирования в «Программы» службу ставит "
                         "`sudo /Applications/Detour.app/Contents/MacOS/detour-svc install`",
                "android": "Android 7+ — APK, VPN через VpnService, tpws внутри",
            }
            f.write("\n## Клиент для устройств\n\n"
                    "Та же панель, но маршрутизирует само устройство (sing-box в режиме TUN), "
                    "роутер не нужен. Сборки не подписаны сертификатами Microsoft/Apple — "
                    "SmartScreen и Gatekeeper покажут предупреждение.\n\n")
            for p, path, _sig in client:
                f.write(f"- `{os.path.basename(path)}` — {client_desc[p]}.\n")
        f.write("\n## Binaries (sing-box + tpws-zapret)\n\n")
        f.write(
            "Neither binary is bundled — after the panel package lands, its postinst "
            f"adds our feed (`{FEED_LINE}` on OpenWrt; `feed/mipsel` on Keenetic) and installs sing-box + tpws-zapret in the background via detour-update. Build/publish the feed with "
            "`python3 build_feed.py --version <sb-ver> --tpws-version <zapret-ver> --publish`.\n"
        )
        f.write("\n## Install\n\n")
        f.write(
            "### Fresh (SSH)\n\n"
            f"```\n# OpenWrt/GL.iNet с opkg (≤ 24.10)\nopkg install /tmp/{os.path.basename(panel_ipk)}\n\n"
            f"# OpenWrt 25.12+ (apk-tools 3)\napk add --allow-untrusted /tmp/{os.path.basename(panel_apk)}\n```\n\n"
            "The panel then bootstraps the feed and pulls sing-box + tpws-zapret itself.\n\n"
            "### Panel update (existing install)\n\n"
            f"LuCI → Software → Upload `{os.path.basename(panel_ipk)}`, or the panel's "
            "self-update, or `detour-update apply`.\n\n"
            "### Binary updates\n\n"
            "Panel → version chip → «Обновление». sing-box: `detour-update bins-apply` "
            "(`opkg upgrade sing-box`); tpws-zapret: `detour-update tpws-apply` "
            "(`opkg upgrade tpws-zapret`).\n"
        )
    print(f"  {notes_path}")

    if args.publish:
        publish_to_github(version, out_dir)

    print("\n=== DONE ===")
    for label, ipk, _sig in built:
        print(f"  [{label}] {os.path.basename(ipk)}")
    if not args.publish:
        print(f"\nUpload to GH release v{version}: --publish (or --publish-existing later)")


if __name__ == "__main__":
    main()
