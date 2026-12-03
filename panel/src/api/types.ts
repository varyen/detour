/* Формы ответов detour-api. Описано то, что панель действительно читает;
   поля, которые бэкенд отдаёт «на всякий случай», намеренно не тянем. */

export type Platform = "openwrt" | "keenetic" | "windows" | "macos" | "android" | "ios";
export type RoutingMode = "proxy-list" | "all-except";
export type SingboxMode = "single" | "multi";
export type BypassMode = "off" | "zapret" | "zapret2";
export type UdpVpnMode = "off" | "list" | "all";
export type HealthState = "ok" | "slow" | "dead" | "unknown";

export interface Binaries {
  bins_version?: string;
  singbox_version?: string;
  singbox_present?: boolean;
  tpws_present?: boolean;
  tpws_version?: string;
  nfqws2_present?: boolean;
  nfqws2_version?: string;
  nfqws2_supported?: boolean;
  /** mihomo — сайдкар AmneziaWG; ставится по кнопке, поэтому может отсутствовать. */
  mihomo_present?: boolean;
  mihomo_version?: string;
}

export interface SingboxStatus {
  running: boolean;
  pid?: number | string;
  port?: number;
  enabled?: boolean;
  allvpn?: boolean;
  domains?: number;
  ips?: number;
  entries?: number;
  ipset_count?: number;
  ipset_members?: number;
  active_profile?: string;
  active_type?: string;
  external_ip?: string;
  external_ip_checked?: number;
  external_ip_refreshing?: boolean;
  active_chain?: string[];
  routing_mode?: RoutingMode;
  singbox_mode?: SingboxMode;
  route_targets?: number;
  self_intercept?: string[];
}

export interface ZapretStatus {
  running: boolean;
  pid?: number | string;
  port?: number;
  enabled?: boolean;
  domains?: number;
  ips?: number;
  ipset_count?: number;
  args?: string;
}

export interface SystemStatus {
  mptcp?: string | number;
  uptime?: string;
  memory?: string;
  disk_free?: string;
  cpu?: string;
  cpu_cores?: number;
}

/* Состояние WAN-порта. Поля описаны по реальному ответу detour-api: прежний
   вариант (iface/speed/warn) не совпадал с бэкендом ни одним именем, и читать по
   нему было нечего. `degraded` — единственный признак, по которому стоит
   кричать: `peer_limited` значит лишь «сосед медленнее нашего порта», это
   норма. */
export interface WanLink {
  ok?: boolean;
  supported?: boolean;
  wan_if?: string;
  speed_mbps?: number;
  duplex?: string;
  operstate?: string;
  port_max_mbps?: number;
  expected_mbps?: number;
  peer_limited?: boolean;
  degraded?: boolean;
  /** Готовая формулировка проблемы с бэкенда — панель её не пересобирает. */
  diagnosis?: string;
  advice?: string;
  last_ts?: number;
  /** Аплинков больше одного. */
  multi?: boolean;
  count?: number;
  /** Все аплинки, от меньшей метрики к большей. */
  uplinks?: WanUplink[];
}

/* Один аплинк. Плоские поля WanLink описывают только тот канал, который прямо
   сейчас держит маршрут по умолчанию — второй в них не помещается, поэтому
   бэкенд отдаёт ещё и полный массив (внутри того же wan_link, чтобы не менять
   CGI).

   `up` и `carrier` — РАЗНЫЕ вещи, и различие диагностическое: carrier=1 при
   up=false значит «провод воткнут, но адреса от провайдера нет».
   speed_mbps/duplex при carrier=0 намеренно обнулены: VLAN-интерфейс наследует
   скорость родительского свича и иначе рапортует 10 Гбит на мёртвом канале. */
export interface WanUplink {
  id: string;
  label: string;
  iface: string;
  phy_if?: string;
  /** Держит маршрут по умолчанию прямо сейчас. */
  active?: boolean;
  /** Поднят по данным netifd: сконфигурирован и получил адрес. */
  up?: boolean;
  /** Адрес есть, но балансировщик пометил маршрут `dead` — канал не проходит.
      Без этого признака `up && !active` читается как «исправный резерв», хотя
      резерва нет: адрес от провайдера ещё не значит транзит в интернет. */
  route_dead?: boolean;
  proto?: string;
  ip?: string;
  gateway?: string;
  metric?: number;
  /** Вес в балансировщике (kmwan). 0 — веса нет или балансировщик отсутствует. */
  weight?: number;
  carrier?: number;
  speed_mbps?: number;
  duplex?: string;
  operstate?: string;
  partner_max_mbps?: number;
  port_max_mbps?: number;
  expected_mbps?: number;
  best_speed_mbps?: number;
  peer_limited?: boolean;
  degraded?: boolean;
  diagnosis?: string;
}

export interface StatusResponse {
  platform: Platform;
  panel_port?: number;
  version?: string;
  binaries: Binaries;
  singbox: SingboxStatus;
  zapret: ZapretStatus;
  system: SystemStatus;
  wan_link?: WanLink;
  /** Свой dnsmasq Keenetic (S50detour-dns). На OpenWrt `managed: false`. */
  dns?: { managed: boolean; running: boolean; error: string };
  /** Панель остановлена целиком (detour-power off): все правила сняты. */
  power_off?: boolean;
}

/** Что делать устройствам с «Фильтром HTTPS», пока прокси не отвечает. */
export type FilterFallback = "direct" | "block";

/** Сторож «Фильтра HTTPS» (`detour-filter status`). */
export interface FilterStatus {
  fallback: FilterFallback;
  devices: {
    mac: string;
    /** хост:порт прокси, без учётки */
    proxy: string;
    /** unknown — ещё не проверялся */
    state: "up" | "down" | "unknown";
    since: number;
  }[];
}

/** Корневой сертификат фильтра (`detour-filter ca-info`). */
export interface FilterCa {
  present: boolean;
  /** SHA-256 в виде «AA:BB:…» */
  sha256?: string;
  subject?: string;
  /** ГГГГ-ММ-ДД; пусто, если на роутере нет openssl */
  not_after?: string;
  /** откуда: «хост:порт» прокси или «загружен вручную» */
  source?: string;
  from?: "adguard" | "manual";
  ts?: number;
}

/** Ответ `filter_ca`: сертификат и страница установки в локальной сети. */
export interface FilterCaResponse {
  ok: boolean;
  ca: FilterCa;
  url: string;
}

export interface ProfileSummary {
  id: string;
  type: string;
  name: string;
  group?: string;
  routing_mode?: string;
  autoswitch?: boolean;
  speedcheck?: boolean;
  /**
   * Разрешены ли на профиле торренты. Дефолт — `false`: провайдеры массово
   * запрещают P2P, поэтому разрешение включается вручную и только там, где оно
   * точно допустимо. Соответственно `undefined` тоже читается как «нельзя».
   */
  torrents?: boolean;
  /**
   * Закреплён ли профиль. Закреплённые — отдельная группа автопереключения:
   * упав на закреплённом, роутер ищет замену только среди закреплённых.
   */
  pinned?: boolean;
  /**
   * ISO-код страны эндпоинта (`NL`, `DE`, …) из кэша detour-geo. Пусто, если
   * скан ещё не прошёл или адрес не нашёлся в базе — панель в этом случае
   * просто не показывает флаг, а не рисует «неизвестно».
   */
  cc?: string;
}

/**
 * Ответ `torrent_status`: блокировка торрентов на текущем профиле.
 * `enforcing` — стоят ли правила прямо сейчас; `profile` — из-за какого профиля
 * цепочки (первый без разрешения). `last_event` появляется, когда счётчики
 * выросли: именно его панель показывает как «торрент заблокирован».
 */
/** Что делать с торрентами на профиле, где они запрещены. */
export type TorrentActionMode = "block" | "direct" | "via";

export interface TorrentAction {
  ok: boolean;
  mode: TorrentActionMode;
  /** id профиля «для торрентов» (mode=via). */
  via: string;
  /** На нём торренты всё ещё разрешены — иначе роутер откатится в запрет. */
  via_ok: boolean;
  /** Канал в интернет для торрентов (id detour-wanpin), пусто — как роутер (роутер, с 2.18.0). */
  uplink?: string;
  /** Правила меток каналов стоят — без них выбор канала ничего не меняет. */
  uplink_pinned?: boolean;
  uplinks?: TorrentUplink[];
}

export interface TorrentUplink {
  id: string;
  iface: string;
  /** Канал поднят и есть шлюз. */
  usable: boolean;
  ip: string;
}

export interface TorrentStatus {
  enforcing?: boolean;
  /** Действие, которое реально применено сейчас (с откатами в block). */
  action?: TorrentActionMode;
  via?: string;
  via_name?: string;
  /** Канал, через который реально идут торренты (пусто — как роутер). */
  uplink?: string;
  profile?: string;
  profile_name?: string;
  /** Суммарно отброшено пакетов с момента установки правил. */
  hits?: number;
  /** LAN-адреса, которых поймали (живут 30 минут). */
  clients?: string[];
  /** Разбивка по сигнатурам: utp-syn / dht-query / udp-tracker / bt-handshake. */
  by_signature?: Record<string, number>;
  last_event?: {
    ts: number;
    profile: string;
    profile_name: string;
    packets: number;
    clients: string;
    signatures: string;
  } | null;
}

/** Ответ `geo_status`: состояние кэша стран (detour-geo). */
export interface GeoStatus {
  supported?: boolean;
  /** unix-время последнего успешного скана. */
  updated?: number;
  /** сколько профилей в кэше и у скольких из них определилась страна. */
  count?: number;
  known?: number;
  url?: string;
  error?: string;
  /** Условие лицензии CC-BY базы DB-IP — панель обязана показать ссылку. */
  attribution?: string;
  attribution_url?: string;
}

export interface ProfilesListResponse {
  profiles: ProfileSummary[];
  active?: string;
  active_chain?: string[];
}

export interface Chain {
  id: string;
  name: string;
  hops: string[];
}

export interface ChainsResponse {
  chains: Chain[];
}

export interface PingResult {
  rtt?: number;
  ok?: boolean;
  ts?: number;
  server?: string;
  method?: "icmp" | "tcp" | "none";
}

export interface PingStatusResponse {
  now: number;
  results: Record<string, PingResult>;
}

export interface HealthResult {
  ok?: boolean;
  ts?: number;
  rtt?: number;
  dl?: number;
  delays?: number[];
  /** socks/http-профиль проверку не прошёл, но тот же адрес отвечает по этому
      протоколу — почти наверняка в профиле выбран не тот протокол. */
  alt?: "http" | "socks5";
  /** Ответ движка на неудачный замер (приложение): почему профиль не прошёл. */
  err?: string;
}

export interface HealthStatusResponse {
  now: number;
  supported?: boolean;
  /** Приложение на телефоне: проверяется только подключённый профиль. */
  active_only?: boolean;
  enabled?: boolean;
  auto_switch?: boolean;
  speed?: boolean;
  speed_bytes?: number;
  urls?: { label: string; url: string }[];
  /** Последнее авто-переключение: id профилей и время. null — переключений не было. */
  switch?: { from?: string; to?: string; ts?: number } | null;
  results: Record<string, HealthResult>;
}

export interface BypassStatus {
  /** Выбранный движок (persistent). Не путать с running: движок может быть
      выбран и при этом остановлен — штатное состояние после bypass_stop или
      после ребута без автозапуска. */
  mode: BypassMode;
  /** detour-bypass пишет 0/1, а не true/false — сравнивать с true нельзя. */
  autostart?: number | boolean;
  /** Какой движок реально в памяти. Это СТРОКА («none», если ни один): как
      boolean оно всегда истинно, и «не запущен» превращается в «запущен». */
  running?: BypassMode | "none";
  /** Авторитетный признак: учитывает и платформу, и наличие бинарника nfqws2
      (binaries.nfqws2_supported проверяет только платформу). */
  zapret2_supported?: boolean;
  /** Почему zapret2 недоступен: нет бинарника или нет NFQUEUE в ядре/iptables. */
  zapret2_reason?: "" | "keenetic" | "no_binary" | "no_nfqueue";
  platform?: Platform;
  /** Номер очереди NFQUEUE и число отданных в неё пакетов — только для zapret2. */
  qnum?: number;
  queued?: number;
  /** Строка стратегии nfqws2 (одна строка аргументов). */
  strategy?: string;
}

export interface UdpVpnResponse {
  mode: UdpVpnMode;
  supported: boolean;
  /** Почему недоступно: no_kmod — нет модуля xt_TPROXY, no_ext — нет расширения iptables. */
  reason?: string;
  list?: string;
}

export interface UpdateChannelState {
  update_available?: boolean;
  available_version?: string;
  current_version?: string;
  upstream?: string;
  upstream_newer?: boolean;
  changelog_b64?: string;
  checked?: number;
  error?: string;
  /**
   * Время последней проверки — СТРОКА ISO-8601 («2026-08-10T15:00:14Z»), как её
   * пишет detour-update в свой state-файл. Не unix-секунды: fmtAgo() принимать
   * это напрямую не может, дату надо сначала разобрать.
   */
  last_check?: string;
  /**
   * Дальше — поля сырого state-файла обновлятора. Их отдают `*_update_status` и
   * `*_update_check` (они просто `cat`-ят файл), тогда как `updates_overview`
   * приводит всё к именам выше. Поэтому у ответа на ручную проверку версии
   * лежат в current/available, а вердикт приходится считать самому.
   */
  status?: string;
  message?: string;
  current?: string;
  available?: string;
}

export interface UpdatesOverview {
  /** Клиент: сводка сама запустила устаревшую проверку, итог будет позже. */
  checking?: boolean;
  panel?: UpdateChannelState;
  singbox?: UpdateChannelState;
  tpws?: UpdateChannelState;
  nfqws2?: UpdateChannelState;
  mihomo?: UpdateChannelState;
}

/** Один пункт проверки остановки: сколько «живых» штук (0 — снято). */
export interface PowerCheckItem {
  id: string;
  title: string;
  n: number;
}
export interface PowerCheck {
  ok?: boolean;
  off: boolean;
  items: PowerCheckItem[];
}

/* ---------- VPN-сервер (AmneziaWG на роутере) ---------- */

export type ServerClientMode = "full" | "lan";

/** rx — пришло от клиента (его отдача), tx — ушло к клиенту (его загрузка). */
export interface ServerClient {
  id: string;
  enabled: boolean;
  name: string;
  ip: string;
  mode: ServerClientMode;
  created: number;
  /** Есть ключи AmneziaWG / uuid VLESS (нет — вход на платформе недоступен). */
  awg?: boolean;
  vless?: boolean;
  /** Маршрут клиента (роутер): "" — правила роутера, "direct", "vpn:<профиль|цепочка>". */
  route?: string;
  /** Логин админа панели, который завёл клиента; пусто — главный админ. */
  owner?: string;
  /** Адрес клиента в домашней сети (режим «Адреса домашней сети», роутер с 2.19.0). */
  lan_ip?: string;
  /** В LAN есть устройство с тем же адресом. */
  lan_conflict?: boolean;
  online: boolean;
  handshake: number;
  handshake_ago: number;
  last_seen: number;
  /** Живые счётчики ядра — скорость считается по их разнице между опросами. */
  rx: number;
  tx: number;
  remote: string;
  session_start: number;
  session_rx: number;
  session_tx: number;
  day_rx: number;
  day_tx: number;
  month_rx: number;
  month_tx: number;
  total_rx: number;
  total_tx: number;
}

export interface ServerStatus {
  ok: boolean;
  platform?: Platform;
  supported: boolean;
  reason?: string;
  /** Подсказка о бэкенде (Keenetic: userspace медленнее встроенного WireGuard). */
  note?: string;
  /** false — объём и скорость AWG-клиентов роутер не видит (встроенный WireGuard KeeneticOS с ускорением). */
  awg_traffic?: boolean;
  installed: boolean;
  can_install: boolean;
  configured: boolean;
  enabled: boolean;
  running: boolean;
  /** Приложение: работает ли движок — без него сервер не поднимается. */
  engine_running?: boolean;
  /** Интерфейс сервера в vpn_redirect_ifaces — клиенты получают маршруты роутера. */
  routed: boolean;
  /** Вход AmneziaWG включён / поднят (нет поля — старый роутер или приложение: только AWG). */
  awg_enabled?: boolean;
  awg_running?: boolean;
  /** Вход VLESS-Reality (только роутер, с 2.7.0). */
  vless?: ServerVless;
  /** Подписки клиентов (только роутер, с 2.11.0). */
  sub?: ServerSub;
  iface: string;
  port: number;
  net: string;
  server_ip: string;
  endpoint: string;
  endpoint_effective: string;
  wan_ip: string;
  /** Внешний адрес серый (CGNAT/частный) — снаружи до сервера не достучаться. */
  wan_private: boolean;
  panel_domain: string;
  dns: string;
  mtu: number;
  pubkey: string;
  /** Канал выхода клиентов: auto — как роутер, all — по очереди, иначе id канала (роутер, с 2.9.0). */
  uplink?: string;
  /** Правила меток каналов (detour-wanpin) стоят — без них выбор канала ничего не меняет. */
  uplink_pinned?: boolean;
  uplinks?: ServerUplink[];
  /** Адреса домашней сети для клиентов (роутер, с 2.19.0). */
  lanaddr?: ServerLanAddr;
  clients: ServerClient[];
  /** Встречный канал: порты сервера, ведущие в туннель клиента (с 2.22.0). */
  publish?: ServerPublish[];
  /** Сервер в контейнере: снаружи доступны только эти порты («40000-40009»). */
  pub_range?: string;
  /** Адрес, по которому публикации видны снаружи. */
  pub_host?: string;
  now: number;
}

export type PubProto = "tcp" | "udp" | "both";

/** Порт сервера → тот же порт клиента в туннеле; дальше его ведёт detour-rtun клиента. */
export interface ServerPublish {
  id: string;
  client: string;
  client_name: string;
  proto: PubProto;
  port: number;
  enabled: boolean;
  /** Включена, а клиент включён и с ключами AmneziaWG. */
  active: boolean;
  note: string;
}

/** Перевод пришедшего по встречному каналу порта на устройство домашней сети. */
export interface RtunMap {
  id: string;
  proto: PubProto;
  port: number;
  ip: string;
  dport: number;
  enabled: boolean;
  note: string;
}

export interface RtunStatus {
  ok?: boolean;
  /** false — платформа не умеет (Keenetic) или пакет старый. */
  supported?: boolean;
  /** not_installed — нет AmneziaWG; keenetic; not_shipped. */
  reason?: string;
  enabled?: boolean;
  configured?: boolean;
  up?: boolean;
  /** direct — AmneziaWG напрямую; vless — UDP туннеля внутри VLESS-Reality (мобильные сети). */
  transport?: "direct" | "vless";
  /** Сервер VLESS из сохранённой ссылки («host:port»), пусто — ссылки нет. */
  vless?: string;
  vless_up?: boolean;
  server?: string;
  address?: string;
  server_ip?: string;
  lan_ip?: string;
  handshake?: number;
  /** Секунд с последнего рукопожатия; -1 — ещё не было. */
  handshake_ago?: number;
  rx?: number;
  tx?: number;
  maps?: RtunMap[];
}

/** Клиент получает свой адрес из LAN: NAT 1:1 + proxy-ARP, конфиги клиентов не меняются. */
export interface ServerLanAddr {
  enabled: boolean;
  /** Правила стоят. */
  active: boolean;
  /** Сеть LAN, пусто — у LAN нет IPv4. */
  cidr: string;
  router: string;
  /** Действующий диапазон (заданный или автоматический). */
  from: string;
  to: string;
  auto: boolean;
  /** Пул DHCP; пусто — не узнать или DHCP выключен. */
  pool_from: string;
  pool_to: string;
  /** Заданный диапазон перестал годиться — взят автоматический. */
  invalid: boolean;
  error: string;
}

export interface ServerUplink {
  id: string;
  iface: string;
  /** Канал поднят и есть шлюз. */
  usable: boolean;
  ip: string;
  /** Серый адрес на интерфейсе — принимать клиентов этот канал не может. */
  private: boolean;
}

export interface ServerVless {
  supported: boolean;
  reason: string;
  /** Не хватает ip-full, и он есть в фиде — ставится кнопкой «Установить». */
  can_install: boolean;
  enabled: boolean;
  running: boolean;
  port: number;
  /** Сайт, под который маскируется сервер (Reality). */
  sni: string;
  pubkey: string;
  short_id: string;
  net: string;
  /** Вход VLESS поверх обычного TLS на настоящем сертификате (с 2.15.0). */
  tls?: ServerVlessTls;
  /** Вход VLESS через WebSocket (за реверс-прокси или на своём TLS, с 2.17.0). */
  ws?: ServerVlessWs;
  /** Вход VLESS xhttp на xray, за тем же реверс-прокси, что и WebSocket (с 2.17.0). */
  xhttp?: ServerVlessXhttp;
}

export interface ServerVlessXhttp {
  enabled: boolean;
  active: boolean;
  running: boolean;
  /** xray установлен (ставится «Установить недостающее»). */
  installed: boolean;
  port: number;
  /** Порт в ссылках: за прокси — его, иначе свой. */
  public_port?: number;
  path: string;
  /** Маскировка своего входа: reality / tls; proxy — за реверс-прокси (2.17.3+). */
  security?: "reality" | "tls" | "proxy";
  /** Адрес в ссылках клиентов. */
  host?: string;
  /** Сайт-маска Reality у xhttp (2.17.5+). */
  sni?: string;
  /** Профиль «XHTTP ротация» в подписке: packet-up + xmux (2.20.0+). */
  rotation?: boolean;
  reason: string;
}

export interface ServerVlessWs {
  enabled: boolean;
  /** Включён и есть куда подключаться (адрес прокси или сертификат). */
  active: boolean;
  /** Порт, на котором слушает сам вход. */
  port: number;
  /** Путь WebSocket — секрет, по нему прокси отличает туннель от сайта. */
  path: string;
  /** Адрес реверс-прокси «хост[:порт]»; пусто — вход сам держит TLS. */
  public: string;
  /** Хост и порт в ссылках клиентов (итоговые). */
  host: string;
  public_port: number;
  reason: string;
}

export interface ServerVlessTls {
  enabled: boolean;
  /** Включён, есть сертификат и домен — вход реально слушает. */
  active: boolean;
  port: number;
  /** Домен, на который выписан сертификат (итоговый). */
  domain: string;
  /** Явно заданный домен; пусто — берётся домен панели. */
  domain_set: string;
  cert: boolean;
  /** Почему включённый вход не работает. */
  reason: string;
}

export interface ServerSub {
  enabled: boolean;
  /** Отдельный веб-сервер подписок запущен. */
  running: boolean;
  port: number;
  /** Отдаёт по HTTPS на сертификате панели. */
  https: boolean;
  /** Свой адрес подписок (реверс-прокси); пусто — base собирается сам. */
  url: string;
  base: string;
}

export interface ServerSession {
  id: string;
  start: number;
  end: number;
  rx: number;
  tx: number;
  remote: string;
}

export interface ServerSettingsPatch {
  enabled?: boolean;
  awg?: boolean;
  vless?: boolean;
  port?: number;
  vport?: number;
  sni?: string;
  net?: string;
  endpoint?: string;
  dns?: string;
  mtu?: number;
  uplink?: string;
  sub?: boolean;
  sport?: number;
  suburl?: string;
  vtls?: boolean;
  tport?: number;
  tdomain?: string;
  ws?: boolean;
  wsport?: number;
  wspath?: string;
  wspub?: string;
  xhttp?: boolean;
  xhport?: number;
  xhpath?: string;
  xhsec?: "reality" | "tls" | "proxy";
  xhsni?: string;
  xhrot?: boolean;
  lanaddr?: boolean;
  /** «192.168.1.200-192.168.1.230» или "" — автоматически. */
  lanrange?: string;
}

export interface ApplyLogResponse {
  ok?: boolean;
  done?: boolean;
  rc?: number;
  log?: string;
}

/**
 * Подписка так, как её хранит роутер: один файл на подписку в
 * /etc/detour/subscriptions/<id>.json. Имена полей — те, что реально пишет и
 * читает CGI (title/autoupdate/interval_hours), а не привычные name/enabled.
 * Панель обязана сохранять и незнакомые поля записи (last_*), иначе правка в
 * форме затрёт то, что проставил refresh.
 */
export interface Subscription {
  id: string;
  url: string;
  title?: string;
  group?: string;
  autoupdate?: boolean;
  interval_hours?: number;
  apply_routing?: boolean;
  user_agent?: string;
  user_agent_preset?: string;
  last_refresh?: number;
  last_status?: string;
  last_error?: string;
  last_saved?: number;
  last_removed?: number;
  /** Старые написания: встречаются в записях, сделанных прежней панелью. */
  name?: string;
  enabled?: boolean;
  interval?: number;
  count?: number;
}

export interface PortmapEntry {
  id: string;
  name?: string;
  enabled: boolean;
  /** vhost — публикация по имени: делит :443 с панелью, различается по SNI. */
  mode: "https" | "vhost" | "dnat";
  listen_port: number;
  proto: string;
  target_ip: string;
  target_port: number;
  scheme?: string;
  src?: string;
  user?: string;
  /** Имя в интернете; только для mode=vhost. */
  host?: string;
  /** Передавать ли приложению IP клиента (X-Forwarded-For). По умолчанию да. */
  xff?: boolean;
}

export interface PortmapStatus {
  ok: boolean;
  platform?: Platform;
  engine?: string;
  https_supported?: boolean;
  https_reason?: string;
  dnat_supported?: boolean;
  dnat_reason?: string;
  entries?: PortmapEntry[];
  /** SAN установленного сертификата: по нему видно, какие имена уже покрыты. */
  cert_hosts?: string[];
}

/** Одно поле провайдера DNS-01; секреты приходят замаскированными. */
export interface CertDnsVar {
  name: string;
  value?: string;
  required?: boolean;
}

export type DdnsProvider = "duckdns" | "desec";

/** Бесплатное динамическое имя (detour-ddns). Токен наружу не отдаётся. */
export interface DdnsStatus {
  ok?: boolean;
  supported?: boolean;
  platform?: string;
  box?: boolean;
  providers?: DdnsProvider[];
  enabled?: boolean;
  provider?: DdnsProvider | "";
  domain?: string;
  token_set?: boolean;
  /** Имя в домашней сети ведёт прямо на роутер. */
  lan?: boolean;
  wildcard?: boolean;
  lan_ip?: string;
  last_result?: "ok" | "error" | "";
  last_error?: string;
  last_ip?: string;
  last_ts?: number;
  /** Напрямую провайдер не пустил — адрес ушёл через активный VPN. */
  via_vpn?: boolean;
  /** Адрес канала приватный, а снаружи виден другой — роутер за чужим NAT. */
  cgnat?: boolean;
  iface_ip?: string;
  /** На какое имя выпущен нынешний сертификат. */
  cert_domain?: string;
  curl?: boolean;
}

export interface CertDnsStatus {
  ok?: boolean;
  provider?: string;
  providers?: string[];
  plugin?: string;
  plugin_present?: boolean;
  ready?: boolean;
  /** Значения ТЕКУЩЕГО провайдера (секреты замаскированы). */
  vars?: CertDnsVar[];
  /** Поля каждого провайдера — форма перерисовывается без похода на роутер. */
  schema?: Record<string, CertDnsVar[]>;
}

export interface CertStatus {
  ok?: boolean;
  domain?: string;
  email?: string;
  expiry?: string;
  state?: string;
  running?: boolean;
  error?: string;
  log?: string;
}

/** Какой движок держит трафик (`engine_config`). */
export type EngineMode = "singbox" | "hybrid" | "mihomo";
export interface EngineConfig {
  /** Выбранный режим. */
  mode: EngineMode;
  /** В режиме mihomo цепочка с запретом торрентов идёт через sing-box. */
  torrent_singbox: boolean;
  /** Что работает прямо сейчас: mihomo мог откатиться в гибрид из-за торрентов. */
  effective: EngineMode;
  singbox_installed: boolean;
  mihomo_installed: boolean;
  /** Клиент на телефоне: движок только sing-box, переключателя нет. */
  supported?: boolean;
  /** Версия mihomo — сайдкара AmneziaWG (клиент). */
  mihomo_version?: string | null;
  /** AmneziaWG вообще доступен (на iOS нет). */
  awg_supported?: boolean;
}

/** Сайдкар mihomo для AmneziaWG-профилей (`awg_status`). */
export interface AwgStatus {
  installed: boolean;
  version: string;
  running: boolean;
  platform: string;
  profiles: { id: string; port: number }[];
}

export interface WarpStatus {
  ok: boolean;
  supported: boolean;
  profiles?: { id: string; name?: string; verified?: boolean }[];
  last?: { state?: string; error?: string; ts?: number };
}

export interface SwapStatus {
  ok: boolean;
  supported: boolean;
  exists?: boolean;
  active?: boolean;
  size_mb?: number;
  free_mb?: number;
  swappiness?: number;
  tools?: boolean;
  busy?: boolean;
  last_result?: string;
  last_message?: string;
}

export interface OffloadStatus {
  ok: boolean;
  supported: boolean;
  mode?: "auto" | "notify" | "off";
  state?: string;
}

export type DnswatchMode = "auto" | "notify" | "off";

/* Сторож серверов шифрованного DNS (dnsproxy GL.iNet). code — HTTP-код последней
   пробы ("000" — нет ответа за 5 с), time — секунды строкой, как отдаёт curl. */
export interface DnswatchUpstream {
  url: string;
  code?: string;
  time?: string;
  streak?: number;
}

export interface DnswatchDisabled {
  url: string;
  ts: number;
  reason?: string;
  code?: string;
}

export interface DnswatchStatus {
  ok: boolean;
  supported: boolean;
  active?: boolean;
  mode?: DnswatchMode;
  fails?: number;
  last_ts?: number;
  upstreams?: DnswatchUpstream[];
  disabled?: DnswatchDisabled[];
  geo?: DnswatchGeo;
}

/* Гео-DNS: домены из списка спрашиваются только у отдельного сервера.
   applied — строка стоит в конфиге dnsproxy; down — сервер молчит, домены
   временно идут через общий список; custom — список свой, а не встроенный. */
export interface DnswatchGeo {
  enabled: boolean;
  url: string;
  default_url?: string;
  applied?: boolean;
  down?: boolean;
  code?: string;
  time?: string;
  streak?: number;
  custom?: boolean;
  domains?: string[];
}

export type WanpinMode = "auto" | "on" | "off";

/* Привязка входящих соединений к каналу, которым они пришли. Отдельный запрос,
   а не часть status: нужна только на экране с каналами и меняется редко. */
export interface WanpinPin {
  id: string;
  iface: string;
  ip?: string;
  gateway?: string;
  /** Метка connmark этого канала — показываем только в диагностике. */
  mark?: string;
  table?: number;
  /** Канал, который наши публичные сервисы считают своим адресом. */
  public?: boolean;
}

export interface WanpinStatus {
  ok?: boolean;
  mode?: WanpinMode;
  /** Правила реально стоят в файрволе (в режиме auto при одном канале — нет). */
  installed?: boolean;
  public?: string;
  /** Непустая строка = список интерфейсов со строгим rp_filter, он молча роняет
      входящие пакеты на «неправильном» канале и выглядит как поломка привязки. */
  rp_filter_strict?: string;
  pins?: WanpinPin[];
}

export interface RulistStatus {
  ok?: boolean;
  supported: boolean;
  source?: "maxmind" | "rir";
  auto?: boolean;
  enabled?: boolean;
  count?: number;
  updated?: number;
}

export interface HostsStatus {
  ok?: boolean;
  enabled?: boolean;
  url?: string;
  count?: number;
  updated?: number;
  exclude_enabled?: boolean;
  custom_enabled?: boolean;
  secure_dns_mode?: string;
  secure_dns_list?: string;
}

export interface PushConfig {
  ok: boolean;
  available: boolean;
  vapid_public?: string;
  sub_count?: number;
  bypass?: boolean;
}

export interface LanClient {
  ip: string;
  host?: string;
  mac?: string;
}

/** Ленты схемы потока. Пока считаются по conntrack, позже — по счётчикам nft. */
export interface TrafficLanes {
  direct: number;
  vpn: number;
  bypass: number;
  total: number;
  /** true — точные счётчики файрвола, false — оценка по числу соединений. */
  exact: boolean;
}
