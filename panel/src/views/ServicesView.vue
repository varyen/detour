<script setup lang="ts">
/* «Сервисы и доступ» — всё, что касается роутера снаружи и самой панели:
   публикация домашних устройств в интернет, свой домен с защищённым
   соединением, уведомления в браузер, аппаратное ускорение, файл подкачки,
   резервная копия настроек и вход в панель.

   Экран собран списком областей, а не сеткой карточек: областей семь, часть из
   них на конкретном роутере вообще недоступна, и длинный список коротких строк
   переживает узкий экран лучше любой сетки. */
import { computed, onBeforeUnmount, onMounted, reactive, ref, watch } from "vue";
import ServicePanel from "@/components/services/ServicePanel.vue";
import PortmapSheet from "@/components/services/PortmapSheet.vue";
import ServerPanel from "@/components/services/ServerPanel.vue";
import CertSheet from "@/components/services/CertSheet.vue";
import DdnsPanel from "@/components/services/DdnsPanel.vue";
import RtunPanel from "@/components/services/RtunPanel.vue";
import KeenHttpsSheet from "@/components/services/KeenHttpsSheet.vue";
import PasswordSheet from "@/components/services/PasswordSheet.vue";
import PanelUsers from "@/components/services/PanelUsers.vue";
import UninstallSheet from "@/components/services/UninstallSheet.vue";
import LogPane from "@/components/journal/LogPane.vue";
import PluginManager from "@/components/plugins/PluginManager.vue";
import PluginSections from "@/components/plugins/PluginSections.vue";
import { usePluginsStore } from "@/stores/plugins";
import FormField from "@/components/services/FormField.vue";
import UiButton from "@/components/UiButton.vue";
import SwitchToggle from "@/components/SwitchToggle.vue";
import SegmentedControl from "@/components/SegmentedControl.vue";
import { overview, poll, services } from "@/api";
import type {
  DnswatchMode,
  DnswatchStatus,
  EngineConfig,
  EngineMode,
  LanClient,
  SwapStatus,
} from "@/api";
import { useStatusStore } from "@/stores/status";
import { useSessionStore } from "@/stores/session";
import { useToastStore } from "@/stores/toast";
import { useCommandStore } from "@/stores/commands";
import { useProfilesStore } from "@/stores/profiles";
import { usePowerStore } from "@/stores/power";
import { fmtAgo, fmtDate, fmtInt } from "@/lib/format";
import { useFocusTarget } from "@/lib/deeplink";
import { saveFile, savedWhere } from "@/lib/download";
import { getRegistration, swSupported } from "@/pwa";

const status = useStatusStore();
const session = useSessionStore();
const toast = useToastStore();
const profilesStore = useProfilesStore();
const commands = useCommandStore();

/* Роутер отдаёт больше полей, чем описано в общем контракте (он один на все
   разделы). Читаем их здесь явно, а не расширяем контракт ради одного экрана. */
function wide<T>(v: unknown): T {
  return v as T;
}

type PortmapMode = "https" | "vhost" | "dnat";

interface PortmapRow {
  id: string;
  name?: string;
  enabled: boolean;
  mode: PortmapMode;
  listen_port: number;
  proto: string;
  target_ip: string;
  target_port: number;
  scheme?: string;
  src?: string;
  auth_user?: string;
  auth?: boolean;
  listening?: boolean;
  /** Имя, по которому сервис виден снаружи (mode=vhost). */
  host?: string;
  xff?: boolean;
}

interface PortmapCaps {
  engine?: string;
  https_supported?: boolean;
  https_reason?: string;
  dnat_supported?: boolean;
  dnat_reason?: string;
  auth_supported?: boolean;
  auth_reason?: string;
  domain?: string;
  lan_cidr?: string;
  cert_hosts?: string[];
  mappings?: PortmapRow[];
  entries?: PortmapRow[];
}

interface CertState {
  domain?: string;
  email?: string;
  target?: string;
  expiry?: string;
  last_result?: string;
  last_error?: string;
  last_ts?: number;
}

/** Отправитель уведомлений сообщает о канале доставки строкой, а не флагом. */
interface PushCfg {
  available?: boolean;
  vapid_public?: string;
  sub_count?: number;
  bypass?: string;
}

interface CertDetect {
  acme_present?: boolean;
  http80?: string;
  target?: string;
  wan_ip?: string;
  domain?: string;
  expiry?: string;
  serving_ok?: boolean;
  serving_cn?: string;
  /** Чем подтверждался нынешний сертификат и что в него вошло сверх домена. */
  challenge?: string;
  alt_domains?: string;
  dns_provider?: string;
  dns_ready?: boolean;
  /** Linux-сервер: проброшен ли 80-й порт хоста и на каком порту панель по HTTPS. */
  box?: boolean;
  box_acme?: boolean;
  box_https_port?: number;
}

interface OffloadState {
  supported?: boolean;
  mode?: "auto" | "notify" | "off";
  last_action?: string;
  last_result?: string;
  last_sirq?: number;
  last_ts?: number;
}

interface PortmapCheck {
  target_up?: boolean;
  listening?: boolean;
  wan_packets?: number;
  note?: string;
}

interface PortmapExternal {
  verdict?: string;
  message?: string;
  wan_ip?: string;
}

/* ---------------- состояние экрана ---------------- */

const open = reactive<Record<string, boolean>>({
  engine: false,
  portmap: false,
  server: false,
  ddns: false,
  rtun: false,
  cert: false,
  push: false,
  offload: false,
  dnswatch: false,
  swap: false,
  backup: false,
  account: false,
  plugins: false,
  power: false,
});
const pluginsStore = usePluginsStore();

/* Ссылки из карточки «Сервисы и доступ» на «Обзоре»: `#/services?focus=cert`.
   Без этого ссылка приводила к списку из семи свёрнутых областей, где нужную
   ещё надо найти. */
useFocusTarget(
  (key) => {
    if (key in open) open[key] = true;
  },
  (key) => `svc-${key}`,
);

/** Какое действие сейчас выполняется: одна строка на весь экран. */
const busy = ref("");

const pm = ref<PortmapCaps | null>(null);
const clients = ref<LanClient[]>([]);
const cert = ref<CertState | null>(null);
const certInfo = ref<CertDetect | null>(null);
const pushCfg = ref<PushCfg | null>(null);
const pushSub = ref<PushSubscription | null>(null);
const pushPerm = ref<NotificationPermission>("default");
const offload = ref<OffloadState | null>(null);
const dnswatch = ref<DnswatchStatus | null>(null);
const engine = ref<EngineConfig | null>(null);
const swap = ref<SwapStatus | null>(null);

const secureContext = ref(true);
const checks = reactive<Record<string, string>>({});
const confirmDelete = ref("");
const confirmSwap = ref(false);
const swapSize = ref("512");
const swapProgress = ref("");
const importFile = ref<File | null>(null);
/* Файл разбираем сразу при выборе, а не при нажатии «Восстановить»: человек
   должен увидеть, что именно будет перезаписано, ДО перезаписи. */
const importDoc = ref<Record<string, unknown> | null>(null);
const importSections = ref<string[]>([]);
const importError = ref("");
const confirmImport = ref(false);

const sheetPortmap = ref(false);
const sheetCert = ref(false);
const sheetPassword = ref(false);
const sheetUninstall = ref(false);
const power = usePowerStore();

/* Проверка остановки: при выключенном Detour всё, что ещё живо, — остаток,
   который не снялся. При включённом тот же список просто показывает, что работает. */
const powerLeft = computed(() => (power.check?.items ?? []).filter((i) => i.n > 0));
const powerVerdict = computed(() => {
  const c = power.check;
  if (!c) return "";
  if (!c.off) return "Detour работает. После остановки здесь всё должно стать «снято».";
  return powerLeft.value.length
    ? `Не снялось: ${powerLeft.value.length}. Нажмите «Снять ещё раз».`
    : "Всё снято — от Detour на роутере ничего не работает, трафик идёт напрямую.";
});
watch(
  () => open.power,
  (o) => {
    if (o) void power.loadCheck(true);
  },
);

function stopAll() {
  if (
    !confirm(
      "Остановить Detour целиком?\n\nСнимутся все правила: VPN, обход DPI, маршруты, " +
        "устройства, проброс сервисов, расписание. Весь трафик пойдёт напрямую. " +
        "Настройки сохранятся — включить обратно можно одной кнопкой.",
    )
  )
    return;
  void power.run("off");
}
const sheetKeenHttps = ref(false);
const editing = ref<PortmapRow | null>(null);

const fileInput = ref<HTMLInputElement | null>(null);

/* ---------------- загрузка ---------------- */

async function loadPortmap() {
  pm.value = wide<PortmapCaps | null>(await services.portmapStatus());
}

async function loadCert() {
  const [s, d] = await Promise.allSettled([services.certStatus(), services.certDetect()]);
  if (s.status === "fulfilled") cert.value = wide<CertState | null>(s.value);
  if (d.status === "fulfilled") certInfo.value = wide<CertDetect | null>(d.value);
}

async function loadPush() {
  pushCfg.value = wide<PushCfg | null>(await services.pushConfig());
  await refreshPushSub();
}

async function loadEngine() {
  engine.value = await services.engineConfig();
}

async function loadOffload() {
  offload.value = wide<OffloadState | null>(await services.offloadStatus());
}

async function loadDnswatch() {
  dnswatch.value = await services.dnswatchStatus();
}

async function loadSwap() {
  swap.value = await services.swapStatus();
}

async function loadClients() {
  try {
    const r = await overview.lanClients();
    clients.value = r.clients ?? [];
  } catch {
    /* Список устройств — только подсказка для формы, без него она работает. */
  }
}

async function loadAll() {
  secureContext.value = window.isSecureContext;
  if ("Notification" in window) pushPerm.value = Notification.permission;
  if (status.isClient) {
    // в клиенте из сервисов есть только движок (и то не на телефонах)
    await Promise.allSettled([loadEngine()]);
    return;
  }
  await Promise.allSettled([
    loadPortmap(),
    loadCert(),
    loadPush(),
    loadOffload(),
    loadDnswatch(),
    loadEngine(),
    loadSwap(),
    loadClients(),
  ]);
}

/* ---------------- проброс сервисов ---------------- */

const rows = computed<PortmapRow[]>(() => pm.value?.mappings ?? pm.value?.entries ?? []);
const enabledRows = computed(() => rows.value.filter((r) => r.enabled).length);

const portmapSummary = computed(() => {
  if (!pm.value) return "Не удалось прочитать настройки";
  if (!rows.value.length) return "Снаружи ничего не опубликовано";
  return `${enabledRows.value} из ${rows.value.length} открыто наружу`;
});

const httpsSupported = computed(() => pm.value?.https_supported === true);
const dnatSupported = computed(() => pm.value?.dnat_supported === true);
const authSupported = computed(() => pm.value?.auth_supported === true);
const anyPortmapMode = computed(() => httpsSupported.value || dnatSupported.value);

function rowTitle(r: PortmapRow): string {
  return r.name || r.id;
}

function rowPath(r: PortmapRow): string {
  /* У публикации по имени порта нет — адресом служит само имя, и показывать
     «порт 443» значило бы прятать единственное, что человеку важно. */
  if (r.mode === "vhost") return `${r.host || "имя не задано"} → ${r.target_ip}:${r.target_port}`;
  const via =
    r.mode === "https"
      ? `защищённо${pm.value?.domain ? ` на ${pm.value.domain}` : ""}`
      : `${r.proto.toUpperCase().replace(" ", " и ")}`;
  return `порт ${r.listen_port} (${via}) → ${r.target_ip}:${r.target_port}`;
}

/* Ссылка на опубликованный сервис — только для защищённого режима: у проброса
   порта на другом конце может быть что угодно, не обязательно веб. Домена может
   не быть — тогда ведём на хост, по которому открыта сама панель: этот же
   роутер и отвечает на опубликованном порту. */
function rowUrl(r: PortmapRow): string {
  if (r.mode === "vhost") return r.host ? `https://${r.host}/` : "";
  if (r.mode !== "https") return "";
  const host = pm.value?.domain || location.hostname;
  return `https://${host}:${r.listen_port}/`;
}

function rowNote(r: PortmapRow): string {
  const bits: string[] = [];
  if (r.src === "lan") bits.push("только своя сеть");
  if (r.xff === false) bits.push("IP клиента не передаётся");
  if (r.auth) bits.push(`вход по паролю: ${r.auth_user}`);
  if ((r.mode === "https" || r.mode === "vhost") && r.enabled && r.listening === false) {
    bits.push("порт не слушается — нажмите «Применить заново»");
  }
  return bits.join(" · ");
}

function addPortmap() {
  editing.value = null;
  open.portmap = true;
  sheetPortmap.value = true;
}

async function onPortmapSaved() {
  toast.ok("Доступ сохранён");
  await loadPortmap();
}

function editPortmap(r: PortmapRow) {
  editing.value = r;
  sheetPortmap.value = true;
}

async function togglePortmap(r: PortmapRow, on: boolean) {
  busy.value = `pm:${r.id}`;
  try {
    await services.portmapToggle(r.id, on);
    toast.ok(on ? `${rowTitle(r)} открыт наружу` : `${rowTitle(r)} закрыт`);
    await loadPortmap();
  } catch (e) {
    toast.fromError(e, "Не удалось переключить");
  } finally {
    busy.value = "";
  }
}

async function deletePortmap(r: PortmapRow) {
  busy.value = `pm:${r.id}`;
  try {
    await services.portmapDelete(r.id);
    confirmDelete.value = "";
    delete checks[r.id];
    toast.ok(`${rowTitle(r)} удалён`);
    await loadPortmap();
  } catch (e) {
    toast.fromError(e, "Не удалось удалить");
  } finally {
    busy.value = "";
  }
}

async function applyPortmap() {
  busy.value = "pm:apply";
  try {
    await services.portmapApply();
    toast.ok("Настройки применены заново");
    await loadPortmap();
  } catch (e) {
    toast.fromError(e, "Не удалось применить настройки");
  } finally {
    busy.value = "";
  }
}

async function checkPortmap(r: PortmapRow) {
  busy.value = `check:${r.id}`;
  checks[r.id] = "Проверяю…";
  try {
    const res = wide<PortmapCheck>(await services.portmapCheck(r.id));
    const parts: string[] = [];
    parts.push(
      res.target_up
        ? `устройство ${r.target_ip}:${r.target_port} отвечает`
        : res.note || "устройство не отвечает",
    );
    if (r.mode === "https") {
      parts.push(res.listening ? "роутер слушает порт" : "роутер порт не слушает");
    }
    if (typeof res.wan_packets === "number" && res.wan_packets >= 0) {
      parts.push(`снаружи пришло пакетов: ${fmtInt(res.wan_packets)}`);
    }
    checks[r.id] = parts.join(" · ");
  } catch (e) {
    checks[r.id] = e instanceof Error ? e.message : "Проверка не удалась";
  } finally {
    busy.value = "";
  }
}

async function checkPortmapExternal(r: PortmapRow) {
  busy.value = `ext:${r.id}`;
  checks[r.id] = "Проверяю снаружи — до тридцати секунд…";
  try {
    const res = wide<PortmapExternal>(await services.portmapCheckExternal(r.id));
    checks[r.id] = res.message || res.verdict || "Проверка завершилась без ответа";
  } catch (e) {
    checks[r.id] = e instanceof Error ? e.message : "Проверка снаружи не удалась";
  } finally {
    busy.value = "";
  }
}

/* ---------------- сертификат ---------------- */

const certOk = computed(() => !!cert.value?.domain && cert.value.last_result === "ok");

const certSummary = computed(() => {
  const d = cert.value?.domain || certInfo.value?.domain;
  if (!d) return "Панель открывается только по локальному адресу";
  const exp = cert.value?.expiry || certInfo.value?.expiry;
  if (cert.value?.last_result === "error") {
    return `${d} — последняя попытка не удалась`;
  }
  return exp ? `${d} — действует до ${fmtDate(exp)}` : d;
});

const certChip = computed(() => {
  if (cert.value?.last_result === "issuing") return "выпускается";
  if (certOk.value) return "есть";
  if (cert.value?.last_result === "error") return "ошибка";
  return "нет";
});

const certTone = computed<"ok" | "warn" | "bad" | undefined>(() => {
  if (certOk.value) return "ok";
  if (cert.value?.last_result === "error") return "bad";
  return "warn";
});

const certMismatch = computed(
  () => certInfo.value?.serving_ok === false && !!certInfo.value?.serving_cn,
);

async function refreshCert() {
  busy.value = "cert";
  try {
    await loadCert();
  } finally {
    busy.value = "";
  }
}

/* ---------------- уведомления ---------------- */

async function currentRegistration(): Promise<ServiceWorkerRegistration | null> {
  if (!("serviceWorker" in navigator)) return null;
  const known = getRegistration();
  if (known) return known;
  try {
    return (await navigator.serviceWorker.getRegistration()) ?? null;
  } catch {
    return null;
  }
}

async function refreshPushSub() {
  try {
    const reg = await currentRegistration();
    pushSub.value = reg ? await reg.pushManager.getSubscription() : null;
  } catch {
    pushSub.value = null;
  }
}

/** Ключ отправителя приходит в виде base64url — браузеру нужны байты. */
function keyToBytes(b64url: string) {
  const pad = "=".repeat((4 - (b64url.length % 4)) % 4);
  const b64 = (b64url + pad).replace(/-/g, "+").replace(/_/g, "/");
  const raw = atob(b64);
  const bytes = new Uint8Array(new ArrayBuffer(raw.length));
  for (let i = 0; i < raw.length; i++) bytes[i] = raw.charCodeAt(i);
  return bytes;
}

const pushReady = computed(
  () => secureContext.value && swSupported.value && pushCfg.value?.available === true,
);

const pushSummary = computed(() => {
  if (!secureContext.value || !swSupported.value) {
    return "Нужен защищённый доступ к панели — по обычному адресу браузер их не отдаёт";
  }
  if (pushCfg.value?.available === false) return "Роутер пока не умеет их отправлять";
  if (pushPerm.value === "denied") return "Браузер запретил уведомления для этой панели";
  if (pushSub.value) return "Этот браузер получает уведомления";
  const n = pushCfg.value?.sub_count ?? 0;
  return n
    ? `Здесь выключены, на других устройствах подписок: ${fmtInt(n)}`
    : "Никто не подписан";
});

async function pushOn() {
  busy.value = "push";
  try {
    const key = pushCfg.value?.vapid_public;
    if (!key) throw new Error("Роутер не отдал ключ отправителя");
    const perm = await Notification.requestPermission();
    pushPerm.value = perm;
    if (perm !== "granted") throw new Error("Браузер не разрешил уведомления");
    const reg = await currentRegistration();
    if (!reg) {
      throw new Error("Панель ещё не готова принимать уведомления — обновите страницу");
    }
    const sub = await reg.pushManager.subscribe({
      userVisibleOnly: true,
      applicationServerKey: keyToBytes(key),
    });
    await services.pushSubscribe(sub.toJSON());
    pushSub.value = sub;
    toast.ok("Уведомления включены");
    await loadPush();
  } catch (e) {
    toast.fromError(e, "Не удалось включить уведомления");
  } finally {
    busy.value = "";
  }
}

async function pushOff() {
  busy.value = "push";
  try {
    const sub = pushSub.value;
    if (!sub) throw new Error("Подписки в этом браузере нет");
    await services.pushUnsubscribe(sub.endpoint);
    await sub.unsubscribe().catch(() => false);
    pushSub.value = null;
    toast.ok("Уведомления выключены");
    await loadPush();
  } catch (e) {
    toast.fromError(e, "Не удалось выключить уведомления");
  } finally {
    busy.value = "";
  }
}

async function pushTest() {
  busy.value = "push-test";
  try {
    const r = await services.pushTest();
    toast.ok(
      r.sent ? `Отправлено получателям: ${fmtInt(r.sent)}` : "Отправлять некому — никто не подписан",
    );
  } catch (e) {
    toast.fromError(e, "Не удалось отправить");
  } finally {
    busy.value = "";
  }
}

/* ---------------- аппаратное ускорение ---------------- */

/* ---------------- движок ---------------- */

const ENGINE_TITLE: Record<EngineMode, string> = {
  singbox: "sing-box",
  hybrid: "sing-box + mihomo для AmneziaWG",
  mihomo: "mihomo",
};

const engineMode = computed({
  get: () => engine.value?.mode ?? "hybrid",
  set: (m: EngineMode) => void setEngine(m, engine.value?.torrent_singbox ?? true),
});
const engineTorrent = computed({
  get: () => engine.value?.torrent_singbox ?? true,
  set: (v: boolean) => void setEngine(engine.value?.mode ?? "hybrid", v),
});
/** Выбран mihomo, а в работе гибрид — значит, откатился из-за запрета торрентов. */
const engineFellBack = computed(
  () => engine.value?.mode === "mihomo" && engine.value?.effective !== "mihomo",
);
const engineSummary = computed(() => {
  const e = engine.value;
  if (!e) return "";
  const now = ENGINE_TITLE[e.effective] ?? e.effective;
  return engineFellBack.value ? `сейчас ${now}: на цепочке запрещены торренты` : `в работе ${now}`;
});

async function setEngine(mode: EngineMode, torrentSingbox: boolean) {
  busy.value = "engine";
  try {
    await services.engineSet(mode, torrentSingbox);
    await loadEngine();
    toast.ok(`Движок: ${ENGINE_TITLE[engine.value?.effective ?? mode]}`);
  } catch (e) {
    toast.fromError(e, "Не удалось сменить движок");
    await loadEngine();
  } finally {
    busy.value = "";
  }
}

const offloadSupported = computed(() => offload.value?.supported === true);

const offloadMode = computed({
  get: () => offload.value?.mode ?? "auto",
  set: (m: "auto" | "notify" | "off") => void setOffload(m),
});

const offloadSummary = computed(() => {
  const s = offload.value;
  if (!s) return "";
  const when = s.last_ts ? fmtAgo(s.last_ts) : "";
  const state =
    s.last_result === "healthy"
      ? "ускорение работает"
      : s.last_result
        ? `последняя проверка: ${s.last_result}`
        : "проверок ещё не было";
  return when ? `${state}, ${when}` : state;
});

async function setOffload(mode: "auto" | "notify" | "off") {
  busy.value = "offload";
  try {
    offload.value = wide<OffloadState>(await services.offloadSet(mode));
    toast.ok(
      mode === "off"
        ? "Роутер больше не следит за ускорением"
        : mode === "notify"
          ? "Роутер предупредит, но чинить не станет"
          : "Роутер починит ускорение сам",
    );
  } catch (e) {
    toast.fromError(e, "Не удалось изменить режим");
    await loadOffload();
  } finally {
    busy.value = "";
  }
}

async function kickOffload() {
  busy.value = "offload-kick";
  try {
    await services.offloadKick();
    toast.ok("Ускоритель перезапущен");
    await loadOffload();
  } catch (e) {
    toast.fromError(e, "Не удалось перезапустить ускоритель");
  } finally {
    busy.value = "";
  }
}

/* ---------------- сторож шифрованного DNS ---------------- */

const dnswatchSupported = computed(
  () => dnswatch.value?.supported === true && dnswatch.value?.active === true,
);

const dnswatchMode = computed({
  get: () => dnswatch.value?.mode ?? "auto",
  set: (m: DnswatchMode) => void setDnswatchMode(m),
});

const dnsDisabled = computed(() => dnswatch.value?.disabled ?? []);

const dnswatchSummary = computed(() => {
  const s = dnswatch.value;
  if (!s) return "";
  const ups = s.upstreams ?? [];
  const bad = ups.filter((u) => u.code && u.code !== "200" && u.code !== "skip").length;
  const parts = [`${ups.length} ${plural(ups.length, "сервер", "сервера", "серверов")}`];
  if (bad) parts.push(`не отвечает ${bad}`);
  if (dnsDisabled.value.length) parts.push(`отключено ${dnsDisabled.value.length}`);
  return parts.join(", ");
});

function plural(n: number, one: string, few: string, many: string) {
  const m10 = n % 10;
  const m100 = n % 100;
  if (m10 === 1 && m100 !== 11) return one;
  if (m10 >= 2 && m10 <= 4 && (m100 < 12 || m100 > 14)) return few;
  return many;
}

function dnsHost(url: string) {
  return url.replace(/^[a-z]+:\/\//, "").replace(/\/dns-query$/, "");
}

function dnsState(code?: string, time?: string) {
  if (!code) return "ещё не проверялся";
  if (code === "skip") return "не проверяется";
  if (code === "200") return time ? `${Math.round(parseFloat(time) * 1000)} мс` : "отвечает";
  if (code === "000") return "нет ответа";
  return `ошибка ${code}`;
}

async function setDnswatchMode(mode: DnswatchMode) {
  busy.value = "dnswatch";
  try {
    dnswatch.value = await services.dnswatchSet({ mode });
    toast.ok(
      mode === "off"
        ? "Роутер больше не следит за DNS-серверами"
        : mode === "notify"
          ? "Роутер сообщит о неработающем сервере, но отключать не станет"
          : "Неработающий сервер роутер отключит сам",
    );
  } catch (e) {
    toast.fromError(e, "Не удалось изменить режим");
    await loadDnswatch();
  } finally {
    busy.value = "";
  }
}

async function restoreDns(url: string) {
  busy.value = `dns:${url}`;
  try {
    dnswatch.value = await services.dnswatchRestore(url);
    toast.ok(`${dnsHost(url)} снова в списке`);
  } catch (e) {
    toast.fromError(e, "Не удалось вернуть сервер");
  } finally {
    busy.value = "";
  }
}

const geo = computed(() => dnswatch.value?.geo ?? null);
const geoUrl = ref("");
const geoDomainsText = ref("");

watch(
  geo,
  (g) => {
    if (!g) return;
    geoUrl.value = g.url;
    geoDomainsText.value = (g.domains ?? []).join("\n");
  },
  { immediate: true },
);

const geoEnabled = computed({
  get: () => geo.value?.enabled === true,
  set: (v: boolean) => void setGeo(v),
});

const geoDirty = computed(() => {
  const g = geo.value;
  if (!g) return false;
  return (
    geoUrl.value.trim() !== g.url ||
    parseDomains(geoDomainsText.value).join(" ") !== (g.domains ?? []).join(" ")
  );
});

function parseDomains(text: string) {
  return text
    .split(/[\s,;]+/)
    .map((d) => d.trim().toLowerCase())
    .filter(Boolean);
}

async function setGeo(on: boolean) {
  busy.value = "geo";
  try {
    dnswatch.value = await services.dnswatchSet({ geo: on });
    toast.ok(on ? "Домены из списка идут через отдельный сервер" : "Отдельный сервер выключен");
  } catch (e) {
    toast.fromError(e, "Не удалось переключить");
    await loadDnswatch();
  } finally {
    busy.value = "";
  }
}

async function saveGeo() {
  const g = geo.value;
  if (!g) return;
  busy.value = "geo-save";
  try {
    const url = geoUrl.value.trim();
    if (url !== g.url) dnswatch.value = await services.dnswatchSet({ geo_url: url });
    const list = parseDomains(geoDomainsText.value);
    if (list.join(" ") !== (g.domains ?? []).join(" "))
      dnswatch.value = await services.dnswatchGeoDomains(list);
    toast.ok("Сохранено");
  } catch (e) {
    toast.fromError(e, "Не удалось сохранить");
  } finally {
    busy.value = "";
  }
}

async function resetGeoDomains() {
  busy.value = "geo-reset";
  try {
    dnswatch.value = await services.dnswatchGeoDomains("default");
    toast.ok("Вернул встроенный список");
  } catch (e) {
    toast.fromError(e, "Не удалось вернуть список");
  } finally {
    busy.value = "";
  }
}

async function forgetDns(url: string) {
  busy.value = `dns-forget:${url}`;
  try {
    dnswatch.value = await services.dnswatchForget(url);
  } catch (e) {
    toast.fromError(e, "Не удалось убрать запись");
  } finally {
    busy.value = "";
  }
}

/* ---------------- файл подкачки ---------------- */

const swapSupported = computed(() => swap.value?.supported === true);

const swapSummary = computed(() => {
  const s = swap.value;
  if (!s) return "";
  if (!s.exists) return "Файла подкачки нет — при нехватке памяти панель может падать";
  return `${fmtInt(s.size_mb ?? 0)} МБ${s.active ? ", используется" : ", не подключён"}`;
});

async function createSwap() {
  const size = Number(swapSize.value);
  if (!Number.isInteger(size) || size < 64 || size > 4096) {
    toast.error("Размер должен быть от 64 до 4096 МБ");
    return;
  }
  busy.value = "swap";
  swapProgress.value = "Готовлю файл — на флешке это может занять несколько минут";
  try {
    await services.swapCreate(size);
    const final = await poll(() => services.swapStatus(), {
      intervalMs: 3000,
      timeoutMs: 900_000,
      done: (s) => s?.busy !== true,
      onTick: (s) => {
        if (s) swap.value = s;
      },
    });
    swapProgress.value = "";
    if (final?.last_result === "ok") toast.ok("Файл подкачки создан и подключён");
    else toast.error(final?.last_message || "Создать файл подкачки не удалось");
  } catch (e) {
    swapProgress.value = "";
    toast.fromError(e, "Создать файл подкачки не удалось");
  } finally {
    busy.value = "";
    await loadSwap();
  }
}

async function removeSwap() {
  busy.value = "swap";
  try {
    await services.swapRemove();
    confirmSwap.value = false;
    toast.ok("Файл подкачки удалён");
    await loadSwap();
  } catch (e) {
    toast.fromError(e, "Не удалось удалить файл подкачки");
  } finally {
    busy.value = "";
  }
}

/* ---------------- резервная копия ---------------- */

function saveJson(data: unknown, name: string) {
  return saveFile(`${name}-${new Date().toISOString().slice(0, 10)}.json`, JSON.stringify(data, null, 2));
}

async function exportConfig() {
  busy.value = "export";
  try {
    const where = await saveJson(await services.exportConfig(), "detour");
    toast.ok(savedWhere(where, "Копия сохранена на устройство"));
  } catch (e) {
    toast.fromError(e, "Не удалось выгрузить настройки");
  } finally {
    busy.value = "";
  }
}

/* Полная копия: профили, подписки, цепочки, маршруты, все списки и роутерные
   настройки. Её же принимает приложение на Windows, macOS и Android. */
async function exportFull() {
  busy.value = "export-full";
  try {
    const where = await saveJson(await services.exportFull(), "detour-full");
    toast.ok(savedWhere(where, "Полная копия сохранена на устройство"));
  } catch (e) {
    toast.fromError(e, "Не удалось выгрузить полную копию");
  } finally {
    busy.value = "";
  }
}

/* Разделы, которые здесь действительно восстановятся. Всё прочее в файле
   молча пропускается, поэтому и обещать этого не нужно: показываем ровно то,
   что будет перезаписано. */
const SECTION_LABELS: Record<string, string> = {
  profiles: "VPN-профили",
  settings: "настройки панели",
  subscription: "подписка на профили",
  subscriptions: "подписки",
  chains: "цепочки",
  route_map: "отдельные маршруты",
  proxy_domains: "список доменов для VPN",
  whitelist_domains: "список исключений",
  zapret_conf: "параметры обхода DPI",
  zapret_domains: "домены для обхода DPI",
  udp_vpn_list: "список UDP через VPN",
  health_urls: "цели проверки доступности",
  egress_blocklist: "запрещённые адреса",
  ru_subnets_exclude: "исключения из российских адресов",
  autoswitch_exclude: "профили вне автопереключения",
  autoswitch_pin: "закреплённые профили",
  speedcheck_exclude: "профили без замера скорости",
  torrent_allow: "профили с разрешёнными торрентами",
  router_files: "роутерные настройки: проброс, сертификат, WAN, уведомления",
};

/* Только роутеру: у приложения нет ни tpws-параметров, ни проброса портов. */
const ROUTER_ONLY = ["zapret_conf", "router_files"];

function sectionsOf(doc: Record<string, unknown>): string[] {
  const client = status.isClient;
  const full = doc.kind === "full";
  const hasSubs = Array.isArray(doc.subscriptions) && doc.subscriptions.length > 0;
  return Object.keys(SECTION_LABELS).filter((k) => {
    const v = doc[k];
    if (client && ROUTER_ONLY.includes(k)) return false;
    /* Старая одиночная подписка берётся, только если списка подписок нет. */
    if (k === "subscription" && hasSubs) return false;
    if (Array.isArray(v)) return v.length > 0;
    /* В полной копии пустой список — тоже значение: он очистит список здесь.
       В старой копии пустая строка ничего не стирает. */
    if (typeof v === "string") return full || v.length > 0;
    if (v && typeof v === "object") return Object.keys(v).length > 0;
    return false;
  });
}

function sectionLabel(k: string): string {
  const v = importDoc.value?.[k];
  const n = Array.isArray(v) ? v.length : k === "router_files" && v && typeof v === "object" ? Object.keys(v).length : 0;
  return n ? `${SECTION_LABELS[k]} (${n})` : SECTION_LABELS[k];
}

function resetImport() {
  importFile.value = null;
  importDoc.value = null;
  importSections.value = [];
  importError.value = "";
  confirmImport.value = false;
  if (fileInput.value) fileInput.value.value = "";
}

async function pickFile(e: Event) {
  const input = e.target as HTMLInputElement;
  const file = input.files?.[0] ?? null;
  importFile.value = file;
  importDoc.value = null;
  importSections.value = [];
  importError.value = "";
  confirmImport.value = false;
  if (!file) return;
  try {
    const doc: unknown = JSON.parse(await file.text());
    if (!doc || typeof doc !== "object" || Array.isArray(doc)) {
      importError.value = "Это не файл настроек панели";
      return;
    }
    const found = sectionsOf(doc as Record<string, unknown>);
    if (!found.length) {
      importError.value = "В файле нет разделов, которые панель умеет восстанавливать";
      return;
    }
    importDoc.value = doc as Record<string, unknown>;
    importSections.value = found;
  } catch {
    importError.value = "Файл повреждён или это не JSON";
  }
}

async function importConfig() {
  const doc = importDoc.value;
  if (!doc) return;
  busy.value = "import";
  try {
    const res = await services.importConfig(doc);
    resetImport();
    if (res.warning) toast.push(res.warning, "info", 8000);
    else toast.ok("Настройки восстановлены");
    void profilesStore.load();
    void status.refresh(true);
  } catch (e) {
    toast.fromError(e, "Не удалось восстановить настройки");
  } finally {
    busy.value = "";
  }
}

/* ---------------- палитра команд ---------------- */

let unregister: (() => void) | undefined;

onMounted(async () => {
  unregister = commands.register([
    {
      id: "svc:portmap-add",
      title: "Открыть доступ к устройству снаружи",
      group: "сервисы",
      keywords: "проброс порт публикация",
      available: () => !status.isClient,
      run: () => addPortmap(),
    },
    {
      id: "svc:portmap-apply",
      title: "Применить настройки доступа заново",
      group: "сервисы",
      keywords: "проброс порт",
      available: () => !status.isClient,
      run: () => void applyPortmap(),
    },
    {
      id: "svc:ddns",
      title: "Бесплатное имя для роутера (DynDNS)",
      group: "сервисы",
      keywords: "ddns dyndns duckdns desec домен имя адрес",
      available: () => !status.isClient,
      run: () => {
        open.ddns = true;
      },
    },
    {
      id: "svc:cert",
      title: "Выпустить сертификат для своего домена",
      group: "сервисы",
      keywords: "https сертификат домен",
      available: () => !status.isClient,
      run: () => {
        open.cert = true;
        sheetCert.value = true;
      },
    },
    {
      id: "svc:push-test",
      title: "Отправить пробное уведомление",
      group: "сервисы",
      keywords: "push уведомления",
      available: () => !status.isClient && pushReady.value,
      run: () => void pushTest(),
    },
    {
      id: "svc:offload-kick",
      title: "Перезапустить аппаратное ускорение",
      group: "сервисы",
      keywords: "offload скорость",
      available: () => offloadSupported.value,
      run: () => void kickOffload(),
    },
    {
      id: "svc:export-full",
      title: "Скачать полную резервную копию",
      group: "сервисы",
      keywords: "бэкап экспорт профили подписки перенос",
      run: () => void exportFull(),
    },
    {
      id: "svc:export",
      title: "Скачать резервную копию настроек",
      group: "сервисы",
      keywords: "бэкап экспорт",
      run: () => void exportConfig(),
    },
    {
      id: "svc:power",
      title: "Остановить Detour целиком / включить обратно",
      group: "сервисы",
      keywords: "выключить всё bypass напрямую стоп пауза",
      available: () => !status.isClient,
      run: () => {
        open.power = true;
      },
    },
    {
      id: "svc:uninstall",
      title: "Удалить панель с роутера",
      group: "сервисы",
      keywords: "удаление деинсталляция снести",
      available: () => !status.isClient,
      run: () => {
        open.power = true;
        sheetUninstall.value = true;
      },
    },
    {
      id: "svc:password",
      title: "Сменить пароль от панели",
      group: "доступ",
      keywords: "логин учётная запись",
      available: () => !status.isClient,
      run: () => {
        open.account = true;
        sheetPassword.value = true;
      },
    },
  ]);
  await loadAll();
});

onBeforeUnmount(() => unregister?.());
</script>

<template>
  <div class="areas">
    <!-- ===== проброс сервисов ===== -->
    <ServicePanel
      v-if="!status.isClient"
      id="svc-portmap"
      v-model:open="open.portmap"
      icon="plug"
      title="Доступ к домашним устройствам снаружи"
      :summary="portmapSummary"
      :chip="enabledRows ? `${enabledRows} открыто` : 'закрыто'"
      :tone="enabledRows ? 'warn' : undefined"
    >
      <p class="lead">
        Роутер может пускать в дом из интернета: открыть веб-сервис по защищённому
        адресу или просто отдать наружу порт устройства. Открывайте только то, что
        действительно нужно снаружи — всё открытое видно всему интернету.
      </p>

      <p v-if="!anyPortmapMode" class="note warn">
        Сейчас открыть ничего нельзя.
        <template v-if="pm?.https_reason">Защищённый доступ: {{ pm.https_reason }}.</template>
        <template v-if="pm?.dnat_reason"> Проброс порта: {{ pm.dnat_reason }}.</template>
      </p>

      <p v-else-if="!rows.length" class="note">
        Пока ничего не опубликовано.
      </p>

      <p v-if="httpsSupported && pm?.engine" class="note faint">
        Защищённый доступ роутер выдаёт через {{ pm.engine }}<template v-if="pm?.domain">
          на домене {{ pm.domain }}</template>.
      </p>

      <div v-for="r in rows" :key="r.id" class="row">
        <SwitchToggle
          :model-value="r.enabled"
          :label="rowTitle(r)"
          :hint="rowPath(r)"
          :busy="busy === `pm:${r.id}`"
          @update:model-value="togglePortmap(r, $event)"
        />
        <p v-if="rowNote(r)" class="row-note">{{ rowNote(r) }}</p>
        <a
          v-if="rowUrl(r)"
          class="row-link"
          :href="rowUrl(r)"
          target="_blank"
          rel="noopener"
        >{{ rowUrl(r) }}</a>
        <p v-if="checks[r.id]" class="row-check">{{ checks[r.id] }}</p>
        <div class="row-actions">
          <UiButton @click="editPortmap(r)">Изменить</UiButton>
          <UiButton :busy="busy === `check:${r.id}`" @click="checkPortmap(r)">
            Проверить
          </UiButton>
          <UiButton
            v-if="r.enabled && r.src !== 'lan'"
            :busy="busy === `ext:${r.id}`"
            @click="checkPortmapExternal(r)"
          >
            Проверить снаружи
          </UiButton>
          <template v-if="confirmDelete === r.id">
            <UiButton
              variant="danger"
              :busy="busy === `pm:${r.id}`"
              @click="deletePortmap(r)"
            >
              Точно удалить
            </UiButton>
            <UiButton @click="confirmDelete = ''">Отмена</UiButton>
          </template>
          <UiButton v-else variant="danger" @click="confirmDelete = r.id">
            Удалить
          </UiButton>
        </div>
      </div>

      <p v-if="rows.length" class="note faint">
        Проверка снаружи занимает до тридцати секунд и обращается к стороннему
        сервису проверки портов. Наружу уходит только внешний адрес роутера и номер
        порта — ни домена, ни адреса устройства, ни паролей.
      </p>

      <div class="actions">
        <UiButton variant="primary" :disabled="!anyPortmapMode" @click="addPortmap">
          Добавить
        </UiButton>
        <UiButton :busy="busy === 'pm:apply'" @click="applyPortmap">
          Применить заново
        </UiButton>
      </div>
    </ServicePanel>

    <!-- ===== свой VPN-сервер ===== -->
    <ServerPanel v-model:open="open.server" />

    <!-- ===== встречный канал ===== -->
    <RtunPanel v-if="!status.isClient" v-model:open="open.rtun" />

    <!-- ===== бесплатное имя ===== -->
    <DdnsPanel
      v-if="!status.isClient"
      v-model:open="open.ddns"
      :cert-email="cert?.email ?? ''"
      @cert="loadCert"
    />

    <!-- ===== сертификат ===== -->
    <ServicePanel
      v-if="!status.isClient"
      id="svc-cert"
      v-model:open="open.cert"
      icon="lock"
      title="Свой домен и защищённое соединение"
      :summary="certSummary"
      :chip="certChip"
      :tone="certTone"
    >
      <p class="lead">
        С сертификатом панель открывается по своему домену и защищённому
        соединению. Без него браузер считает панель незащищённой и не даёт включить
        уведомления.
      </p>

      <p v-if="certMismatch" class="note warn">
        По защищённому адресу роутер сейчас отдаёт сертификат
        «{{ certInfo?.serving_cn }}», а не {{ cert?.domain }} — браузер будет ругаться.
        Попробуйте выпустить сертификат заново.
      </p>

      <p v-if="cert?.last_result === 'error' && cert?.last_error" class="note bad">
        Прошлая попытка: {{ cert.last_error }}
      </p>

      <p v-if="status.isKeenetic" class="note faint">
        На этом роутере защищённый доступ обычно уже даёт встроенный сервис имени —
        свой сертификат нужен, только если панель открывается по собственному домену.
      </p>

      <div class="actions">
        <UiButton variant="primary" @click="sheetCert = true">
          {{ certOk ? "Выпустить заново" : "Выпустить сертификат" }}
        </UiButton>
        <UiButton v-if="status.isKeenetic" @click="sheetKeenHttps = true">
          Как обойтись без сертификата
        </UiButton>
        <UiButton :busy="busy === 'cert'" @click="refreshCert">Обновить сведения</UiButton>
      </div>
    </ServicePanel>

    <!-- ===== уведомления ===== -->
    <ServicePanel
      v-if="!status.isClient"
      id="svc-push"
      v-model:open="open.push"
      icon="bell"
      title="Уведомления в браузер"
      :summary="pushSummary"
      :chip="pushSub ? 'включены' : 'выключены'"
      :tone="pushSub ? 'ok' : undefined"
    >
      <p class="lead">
        Роутер сам сообщит, если активный VPN перестал работать, если он переключился
        на запасной или если вышла новая версия панели. Уведомления приходят, даже
        когда вкладка закрыта.
      </p>

      <p v-if="!secureContext || !swSupported" class="note warn">
        Уведомления работают только при защищённом доступе к панели. Сейчас панель
        открыта по обычному адресу, и браузер их не разрешит. Выпустите сертификат
        для своего домена и заходите по нему.
      </p>
      <p v-else-if="pushCfg?.available === false" class="note warn">
        Роутер не может отправлять уведомления: на нём нет нужного средства отправки.
      </p>
      <p v-else-if="pushPerm === 'denied'" class="note warn">
        Уведомления для этой панели запрещены в настройках браузера — снимите запрет
        в свойствах сайта и вернитесь сюда.
      </p>

      <p v-if="pushCfg?.bypass === 'active'" class="note faint">
        Канал доставки уведомлений пущен мимо VPN — иначе сообщение о неработающем
        VPN не дошло бы именно тогда, когда оно нужно.
      </p>
      <p v-else-if="pushCfg?.bypass === 'inactive'" class="note warn">
        Канал доставки уведомлений пока идёт через VPN. Если активный VPN упадёт,
        уведомление об этом может не дойти — тишину нельзя считать признаком того,
        что всё в порядке. Роутер уводит канал мимо VPN сам, когда уведомления
        включают; если предупреждение осталось, выключите и включите их здесь заново.
      </p>

      <div class="actions">
        <UiButton
          v-if="!pushSub"
          variant="primary"
          :disabled="!pushReady || pushPerm === 'denied'"
          :busy="busy === 'push'"
          @click="pushOn"
        >
          Включить уведомления
        </UiButton>
        <UiButton v-else :busy="busy === 'push'" @click="pushOff">
          Выключить на этом устройстве
        </UiButton>
        <UiButton
          :disabled="!pushReady || !(pushCfg?.sub_count ?? 0)"
          :busy="busy === 'push-test'"
          @click="pushTest"
        >
          Отправить пробное
        </UiButton>
        <!-- Инструкция нужна ровно в том случае, когда уведомления недоступны:
             панель открыта по обычному адресу. Поэтому кнопка не прячется, когда
             всё остальное задизейблено. -->
        <UiButton v-if="status.isKeenetic" @click="sheetKeenHttps = true">
          Как открыть панель по HTTPS
        </UiButton>
      </div>
    </ServicePanel>

    <!-- ===== движок ===== -->
    <!-- Телефон: движок один (sing-box внутри приложения), но mihomo для
         AmneziaWG рядом есть — показать, что он на месте и какой версии. -->
    <ServicePanel
      v-if="engine && engine.supported === false"
      id="svc-engine"
      v-model:open="open.engine"
      icon="cpu"
      title="Движок VPN"
      :summary="engine.mihomo_installed ? `sing-box · AmneziaWG через mihomo ${engine.mihomo_version ?? ''}`.trim() : 'sing-box'"
      chip="sing-box"
    >
      <p class="lead">
        На телефоне весь трафик идёт через sing-box, встроенный в приложение, —
        переключать движок здесь не нужно.
      </p>
      <p v-if="engine.awg_supported === false" class="note faint">
        AmneziaWG на этой платформе недоступен: система не даёт запустить mihomo рядом с туннелем.
      </p>
      <p v-else-if="engine.mihomo_installed" class="note">
        AmneziaWG-профили работают через mihomo{{ engine.mihomo_version ? ` ${engine.mihomo_version}` : "" }},
        он входит в приложение. Такой профиль может быть только первым звеном цепочки.
      </p>
      <p v-else class="note faint">
        mihomo нет в этой сборке — AmneziaWG-профили работать не будут. Переустановите Detour свежей версией.
      </p>
    </ServicePanel>
    <ServicePanel
      v-if="engine && engine.supported !== false"
      id="svc-engine"
      v-model:open="open.engine"
      icon="cpu"
      title="Движок VPN"
      :summary="engineSummary"
      :chip="engine.effective === 'mihomo' ? 'mihomo' : 'sing-box'"
      :tone="engineFellBack ? 'warn' : undefined"
    >
      <p class="lead">
        Через какую программу идёт трафик VPN. Маршруты, списки сайтов, цепочки и
        проверки одинаково работают в любом режиме — меняется только сам движок.
      </p>

      <SegmentedControl
        v-model="engineMode"
        label="Режим"
        :busy="busy === 'engine'"
        :options="[
          { value: 'singbox', label: 'sing-box' },
          { value: 'hybrid', label: 'Гибрид' },
          { value: 'mihomo', label: 'mihomo', disabled: !engine.mihomo_installed },
        ]"
      />
      <ul class="modes">
        <li><b>sing-box</b> — как раньше. AmneziaWG-профили недоступны.</li>
        <li>
          <b>Гибрид</b> — sing-box для всего, AmneziaWG через mihomo рядом с ним.
          AmneziaWG-профиль может быть только первым звеном цепочки.
        </li>
        <li>
          <b>mihomo</b> — всё через mihomo: AmneziaWG в любом звене цепочки.
          Торренты режет только файрвол: открытое рукопожатие, uTP, DHT и
          трекеры он ловит, зашифрованный поток — нет.
        </li>
      </ul>
      <p v-if="!engine.mihomo_installed" class="note faint">
        <template v-if="status.isClient">mihomo нет в этой сборке — переустановите Detour свежим установщиком.</template>
        <template v-else>mihomo не установлен — поставьте его в «Журнал → Обновления».</template>
      </p>

      <SwitchToggle
        v-if="engine.mode === 'mihomo'"
        v-model="engineTorrent"
        class="flat"
        label="Цепочки с запретом торрентов — через sing-box"
        :busy="busy === 'engine'"
        hint="sing-box режет торренты ещё и внутри потока. Если на активной цепочке торренты запрещены, она пойдёт как в гибриде"
      />
      <p v-if="engineFellBack" class="note warn">
        Сейчас в работе гибрид: на активной цепочке торренты запрещены.
      </p>
    </ServicePanel>

    <!-- ===== аппаратное ускорение ===== -->
    <ServicePanel
      v-if="offloadSupported"
      id="svc-offload"
      v-model:open="open.offload"
      icon="bolt"
      title="Аппаратное ускорение"
      :summary="offloadSummary"
      :chip="offload?.mode === 'off' ? 'без присмотра' : 'под присмотром'"
      :tone="offload?.mode === 'off' ? 'warn' : 'ok'"
    >
      <p class="lead">
        Роутер разгоняет трафик отдельным блоком, минуя процессор. Изредка этот блок
        залипает: скорость падает до сотни мегабит и не возвращается до перезагрузки.
        Роутер умеет замечать это сам и приводить всё в порядок без перезагрузки.
      </p>

      <SegmentedControl
        v-model="offloadMode"
        label="Что делать при залипании"
        :busy="busy === 'offload'"
        :options="[
          { value: 'auto', label: 'Чинить сам' },
          { value: 'notify', label: 'Только сообщать' },
          { value: 'off', label: 'Не следить' },
        ]"
      />

      <p v-if="offload?.last_action && offload.last_action !== 'none'" class="note faint">
        Последнее действие: {{ offload.last_action }}<template v-if="offload.last_result">
          — {{ offload.last_result }}</template>
      </p>

      <!-- Доля времени процессора на обработку пакетов — единственный признак, по
           которому залипание видно снаружи: при работающем ускорителе трафик идёт
           мимо процессора, и цифра остаётся низкой. -->
      <p v-if="typeof offload?.last_sirq === 'number'" class="note faint">
        Процессор на обработке трафика при последней проверке: {{ offload.last_sirq }} %
      </p>

      <div class="actions">
        <UiButton :busy="busy === 'offload-kick'" @click="kickOffload">
          Привести в порядок сейчас
        </UiButton>
      </div>
    </ServicePanel>

    <!-- ===== сторож шифрованного DNS ===== -->
    <ServicePanel
      v-if="dnswatchSupported"
      id="svc-dnswatch"
      v-model:open="open.dnswatch"
      icon="dns"
      title="Шифрованный DNS"
      :summary="dnswatchSummary"
      :chip="dnswatch?.mode === 'off' ? 'без присмотра' : 'под присмотром'"
      :tone="dnsDisabled.length ? 'warn' : dnswatch?.mode === 'off' ? 'warn' : 'ok'"
    >
      <p class="lead">
        Роутер спрашивает адреса сайтов у нескольких DNS-серверов сразу. Если один из
        них перестаёт отвечать, запросы к нему копятся, съедают память, и роутер
        начинает тормозить и терять интернет. Роутер проверяет серверы раз в минуту и
        убирает тот, что молчит {{ dnswatch?.fails ?? 5 }} минут подряд, пока
        остальные работают. Последний сервер он не трогает никогда.
      </p>

      <SegmentedControl
        v-model="dnswatchMode"
        label="Что делать с неработающим сервером"
        :busy="busy === 'dnswatch'"
        :options="[
          { value: 'auto', label: 'Отключать' },
          { value: 'notify', label: 'Только сообщать' },
          { value: 'off', label: 'Не следить' },
        ]"
      />

      <ul v-if="dnswatch?.upstreams?.length" class="pcheck-list">
        <li v-for="u in dnswatch.upstreams" :key="u.url">
          <span class="pcheck-title mono">{{ dnsHost(u.url) }}</span>
          <span
            class="pcheck-state"
            :class="{ on: u.code === '200', left: !!u.code && u.code !== '200' && u.code !== 'skip' }"
          >{{ dnsState(u.code, u.time) }}</span>
        </li>
      </ul>

      <template v-if="dnsDisabled.length">
        <p class="note warn">Отключены роутером:</p>
        <div v-for="d in dnsDisabled" :key="d.url" class="row">
          <span class="mono">{{ dnsHost(d.url) }}</span>
          <span class="row-note">
            {{ fmtAgo(d.ts) }}: {{ d.reason }}<template v-if="d.code">. Сейчас: {{
              dnsState(d.code) }}</template>
          </span>
          <div class="row-actions">
            <UiButton :busy="busy === `dns:${d.url}`" @click="restoreDns(d.url)">
              Вернуть в список
            </UiButton>
            <UiButton :busy="busy === `dns-forget:${d.url}`" @click="forgetDns(d.url)">
              Забыть
            </UiButton>
          </div>
        </div>
      </template>

      <SwitchToggle
        v-if="geo"
        v-model="geoEnabled"
        class="flat"
        label="Отдельный DNS для ИИ-сервисов"
        :busy="busy === 'geo'"
        :hint="`Домены из списка спрашиваются только у ${dnsHost(geo.url)}: он отдаёт адрес своего прокси за границей, и сервисы, закрытые для России, открываются`"
      />

      <template v-if="geo?.enabled">
        <p v-if="geo.down" class="note warn">
          {{ dnsHost(geo.url) }} не отвечает — домены из списка временно идут через
          обычные серверы. Вернутся сами, когда он оживёт.
        </p>
        <p v-else-if="geo.code" class="note faint">
          {{ dnsHost(geo.url) }}: {{ dnsState(geo.code, geo.time) }}
        </p>

        <FormField label="Сервер" :hint="`По умолчанию — ${geo.default_url}`">
          <input v-model="geoUrl" type="url" inputmode="url" autocomplete="off" spellcheck="false" />
        </FormField>
        <FormField
          label="Домены"
          hint="По одному в строке. Поддомены входят сами: openai.com покрывает и api.openai.com"
        >
          <textarea v-model="geoDomainsText" rows="6" spellcheck="false" class="mono" />
        </FormField>
        <div class="actions">
          <UiButton :busy="busy === 'geo-save'" :disabled="!geoDirty" @click="saveGeo">
            Сохранить
          </UiButton>
          <UiButton v-if="geo.custom" :busy="busy === 'geo-reset'" @click="resetGeoDomains">
            Вернуть встроенный список
          </UiButton>
        </div>
      </template>

      <p class="note faint">
        Сами серверы меняются в веб-интерфейсе GL.iNet: Network → DNS.
      </p>
    </ServicePanel>

    <!-- ===== файл подкачки ===== -->
    <ServicePanel
      v-if="swapSupported"
      id="svc-swap"
      v-model:open="open.swap"
      icon="memory"
      title="Файл подкачки"
      :summary="swapSummary"
      :chip="swap?.active ? 'подключён' : 'нет'"
      :tone="swap?.active ? 'ok' : 'warn'"
    >
      <p class="lead">
        Оперативной памяти на этом роутере немного, и под нагрузкой система может
        снимать нужные программы. Файл подкачки на накопителе даёт запас и делает
        работу панели устойчивее.
      </p>

      <p v-if="swap?.tools === false" class="note warn">
        Не хватает системных утилит для подкачки — установите пакет swap-utils.
      </p>

      <p class="note faint">
        Свободно на накопителе: {{ fmtInt(swap?.free_mb ?? 0) }} МБ
      </p>

      <FormField v-if="!swap?.exists" label="Размер файла, МБ" hint="От 64 до 4096">
        <input
          v-model="swapSize"
          type="number"
          inputmode="numeric"
          min="64"
          max="4096"
          :disabled="busy === 'swap'"
        />
      </FormField>

      <p v-if="swapProgress" class="note live">{{ swapProgress }}</p>
      <p v-else-if="swap?.last_message" class="note faint">{{ swap.last_message }}</p>

      <div class="actions">
        <UiButton
          v-if="!swap?.exists"
          variant="primary"
          :busy="busy === 'swap'"
          :disabled="swap?.tools === false"
          @click="createSwap"
        >
          Создать
        </UiButton>
        <template v-else>
          <template v-if="confirmSwap">
            <UiButton variant="danger" :busy="busy === 'swap'" @click="removeSwap">
              Точно удалить
            </UiButton>
            <UiButton @click="confirmSwap = false">Отмена</UiButton>
          </template>
          <UiButton v-else variant="danger" @click="confirmSwap = true">
            Удалить файл
          </UiButton>
        </template>
      </div>
    </ServicePanel>

    <!-- ===== резервная копия ===== -->
    <ServicePanel
      id="svc-backup"
      v-model:open="open.backup"
      icon="archive"
      title="Резервная копия настроек"
      summary="Настройки или всё сразу — профили, подписки, маршруты — одним файлом"
    >
      <p class="lead">
        <b>Настройки</b> — параметры панели, списки доменов и обхода.
        <b>Полная копия</b> — ещё и VPN-профили, подписки, цепочки, отдельные
        маршруты, все списки<template v-if="!status.isClient">, проброс портов,
        сертификат, WAN и уведомления</template>. Её же принимает приложение на
        Windows, macOS и Android. Пароль от панели не входит ни в одну копию и
        восстановлением не меняется.
      </p>
      <p class="note warn">
        В полной копии лежат пароли и ключи VPN-профилей<template v-if="!status.isClient">
        и ключ API DNS-провайдера</template> — храните файл как пароль.
      </p>

      <input
        ref="fileInput"
        class="file"
        type="file"
        accept="application/json,.json"
        @change="pickFile"
      />

      <p v-if="importError" class="note bad">
        {{ importFile ? `Файл «${importFile.name}»: ` : "" }}{{ importError }}
      </p>

      <template v-else-if="importDoc">
        <p class="note warn">
          Из файла «{{ importFile?.name }}» будет перезаписано:
        </p>
        <ul class="sections">
          <li v-for="s in importSections" :key="s">
            {{ sectionLabel(s) }} <span class="raw">{{ s }}</span>
          </li>
        </ul>
        <p class="note faint">
          Остальное останется как есть. После восстановления
          {{ status.isClient ? "VPN перезапустится" : "роутер перезапустит VPN" }} —
          соединения на несколько секунд прервутся. Вернуть текущие списки обратно
          можно будет только из другой копии.
        </p>
      </template>

      <div class="actions">
        <UiButton variant="primary" :busy="busy === 'export-full'" @click="exportFull">
          Скачать полную копию
        </UiButton>
        <UiButton :busy="busy === 'export'" @click="exportConfig">
          Только настройки
        </UiButton>
        <template v-if="confirmImport">
          <UiButton variant="danger" :busy="busy === 'import'" @click="importConfig">
            Точно перезаписать
          </UiButton>
          <UiButton @click="confirmImport = false">Отмена</UiButton>
        </template>
        <UiButton v-else :disabled="!importDoc" @click="confirmImport = true">
          Восстановить из файла
        </UiButton>
      </div>
    </ServicePanel>

    <!-- ===== секции плагинов и сами плагины ===== -->
    <PluginSections v-if="!status.isClient && !session.vpnOnly" area="services" />
    <ServicePanel
      v-if="!status.isClient && !session.vpnOnly"
      id="svc-plugins"
      v-model:open="open.plugins"
      icon="plug"
      title="Плагины"
      :summary="
        pluginsStore.list.length
          ? `Установлено: ${pluginsStore.list.length}, включено: ${pluginsStore.list.filter((p) => p.enabled).length}`
          : 'Дополнения к панели: свои карточки, настройки и службы на роутере'
      "
      :chip="pluginsStore.list.length ? String(pluginsStore.list.length) : undefined"
    >
      <PluginManager />
    </ServicePanel>

    <!-- ===== вход в панель ===== -->
    <ServicePanel
      v-if="!status.isClient"
      id="svc-account"
      v-model:open="open.account"
      icon="key"
      title="Вход в панель и админы"
      :summary="session.user ? `Вы вошли как ${session.user}` : 'Учётная запись панели'"
    >
      <p class="lead">
        Пароль от панели хранится на роутере в зашифрованном виде. Если сменить
        логин, все открытые сессии завершатся и войти придётся заново.
      </p>

      <div class="actions">
        <UiButton variant="primary" @click="sheetPassword = true">
          Сменить логин или пароль
        </UiButton>
      </div>

      <PanelUsers v-if="open.account" />
    </ServicePanel>

    <!-- ===== остановка и удаление ===== -->
    <ServicePanel
      v-if="!status.isClient"
      id="svc-power"
      v-model:open="open.power"
      icon="power"
      title="Остановка и удаление"
      :summary="
        status.powerOff
          ? 'Detour остановлен целиком — трафик идёт напрямую'
          : 'Выключить всё разом или удалить панель с роутера'
      "
      :chip="status.powerOff ? 'остановлен' : undefined"
      :tone="status.powerOff ? 'warn' : undefined"
    >
      <p class="lead">
        Полная остановка снимает всё, что делает Detour: VPN и цепочки, обход DPI,
        маршруты и правила устройств, запрет торрентов, блокировку IPv6, проброс
        сервисов, фоновые проверки и расписание. Трафик идёт напрямую, как без
        панели. Настройки остаются на месте, остановка переживает перезагрузку и
        обновление — до тех пор, пока вы не включите Detour обратно.
      </p>

      <div class="actions">
        <UiButton
          v-if="!status.powerOff"
          variant="danger"
          :busy="power.busy === 'off'"
          :disabled="!!power.busy"
          @click="stopAll"
        >
          Остановить всё
        </UiButton>
        <UiButton
          v-else
          variant="primary"
          :busy="power.busy === 'on'"
          :disabled="!!power.busy"
          @click="power.run('on')"
        >
          Включить обратно
        </UiButton>
        <UiButton
          v-if="status.powerOff && powerLeft.length"
          variant="danger"
          :busy="power.busy === 'off'"
          :disabled="!!power.busy"
          @click="power.run('off')"
        >
          Снять ещё раз
        </UiButton>
        <UiButton :busy="power.checking" :disabled="!!power.busy" @click="power.loadCheck()">
          Проверить
        </UiButton>
      </div>

      <div v-if="power.check" class="pcheck">
        <p
          class="note"
          :class="power.check.off ? (powerLeft.length ? 'bad' : 'live') : 'faint'"
        >
          {{ powerVerdict }}
        </p>
        <ul class="pcheck-list">
          <li v-for="i in power.check.items" :key="i.id">
            <span class="pcheck-title">{{ i.title }}</span>
            <span
              class="pcheck-state"
              :class="{ on: i.n > 0 && !power.check.off, left: i.n > 0 && power.check.off }"
            >
              {{ i.n > 0 ? (power.check.off ? `осталось: ${i.n}` : `работает · ${i.n}`) : "снято" }}
            </span>
          </li>
        </ul>
      </div>

      <LogPane
        v-if="power.log && power.busy !== 'uninstall'"
        :text="power.log"
        follow
        height="180px"
      />

      <p class="lead">
        Удаление убирает панель с роутера бесследно: пакет, профили, подписки,
        списки, сертификат, расписание и строку нашего фида. Спросим дважды.
      </p>
      <div class="actions">
        <UiButton variant="danger" :disabled="!!power.busy" @click="sheetUninstall = true">
          Удалить панель…
        </UiButton>
      </div>
    </ServicePanel>
  </div>

  <PortmapSheet
    :open="sheetPortmap"
    :entry="editing"
    :used-ids="rows.map((r) => r.id)"
    :https-supported="httpsSupported"
    :https-reason="pm?.https_reason ?? ''"
    :dnat-supported="dnatSupported"
    :dnat-reason="pm?.dnat_reason ?? ''"
    :auth-supported="authSupported"
    :auth-reason="pm?.auth_reason ?? ''"
    :domain="pm?.domain ?? ''"
    :cert-hosts="pm?.cert_hosts ?? []"
    :clients="clients"
    @close="sheetPortmap = false"
    @saved="onPortmapSaved"
  />

  <CertSheet
    :open="sheetCert"
    :domain="cert?.domain ?? certInfo?.domain ?? ''"
    :email="cert?.email ?? ''"
    :http80="certInfo?.http80 ?? ''"
    :wan-ip="certInfo?.wan_ip ?? ''"
    :acme-present="certInfo?.acme_present !== false"
    :keenetic="status.isKeenetic"
    :panel-port="status.data?.panel_port"
    :challenge="certInfo?.challenge ?? ''"
    :alt-domains="certInfo?.alt_domains ?? ''"
    :box="certInfo?.box === true"
    :box-acme="certInfo?.box_acme === true"
    :box-https-port="certInfo?.box_https_port || undefined"
    @close="sheetCert = false"
    @done="loadCert"
  />

  <KeenHttpsSheet
    :open="sheetKeenHttps"
    :panel-port="status.data?.panel_port"
    @close="sheetKeenHttps = false"
  />

  <PasswordSheet :open="sheetPassword" @close="sheetPassword = false" />
  <UninstallSheet :open="sheetUninstall" @close="sheetUninstall = false" />
</template>

<style scoped>
.areas {
  display: flex;
  flex-direction: column;
  gap: 12px;
  min-width: 0;
  /* Ширину не режем: экран из таких же раскрывающихся областей, что и
     «Правила», и разная ширина колонки при переходе между ними бросается
     в глаза. Длинные тексты внутри областей ограничены сами. */
}
.lead {
  font-size: 13px;
  color: var(--dim);
}
.note {
  font-size: 12.5px;
  color: var(--dim);
  border: 1px solid var(--line);
  border-radius: var(--radius-sm);
  padding: 9px 11px;
  overflow-wrap: anywhere;
}
.note.warn {
  color: var(--warn);
  border-color: color-mix(in srgb, var(--warn) 45%, transparent);
}
.note.bad {
  color: var(--bad);
  border-color: color-mix(in srgb, var(--bad) 45%, transparent);
}
.note.live {
  color: var(--accent);
  border-color: var(--accent);
}
.note.faint {
  color: var(--faint);
  border-color: transparent;
  padding: 0 2px;
}
.actions {
  display: flex;
  gap: 8px;
  flex-wrap: wrap;
}

/* ---- проверка остановки ---- */
.pcheck {
  display: grid;
  gap: 8px;
  min-width: 0;
}
.pcheck-list {
  list-style: none;
  margin: 0;
  padding: 0;
  display: grid;
  border: 1px solid var(--line);
  border-radius: var(--radius-sm);
}
.pcheck-list li {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: 12px;
  padding: 7px 11px;
  font-size: 12.5px;
  min-width: 0;
}
.pcheck-list li + li {
  border-top: 1px solid var(--line);
}
.pcheck-title {
  color: var(--dim);
  min-width: 0;
  overflow-wrap: anywhere;
}
.pcheck-state {
  flex: none;
  color: var(--faint);
  font-variant-numeric: tabular-nums;
}
.pcheck-state.on {
  color: var(--accent);
}
.pcheck-state.left {
  color: var(--bad);
}

.mono {
  font-family: var(--mono);
  overflow-wrap: anywhere;
}

/* ---- движок ---- */
.modes {
  margin: 0;
  padding-left: 18px;
  display: grid;
  gap: 4px;
  font-size: 12.5px;
  color: var(--dim);
}
/* корень SwitchToggle — тоже .row: без этого он получил бы рамку и колонку
   строки проброса ниже */
.row.flat {
  flex-direction: row;
  border: 0;
  padding: 0;
}
.row.flat :deep(.text small) {
  font-family: inherit;
}

/* ---- строка проброса ---- */
.row {
  border: 1px solid var(--line);
  border-radius: var(--radius-sm);
  padding: 11px 12px;
  display: flex;
  flex-direction: column;
  gap: 7px;
  min-width: 0;
  background: var(--panel-2);
}
/* Название и маршрут живут внутри переключателя: вся строка — одна цель
   нажатия, а адрес читается моноширинным, как везде в панели. */
.row :deep(.lbl) {
  font-weight: 600;
}
.row :deep(.text small) {
  font-family: var(--mono);
  overflow-wrap: anywhere;
}
.row-note {
  font-size: 12px;
  color: var(--faint);
  overflow-wrap: anywhere;
}
.row-check {
  font-size: 12.5px;
  color: var(--accent);
  overflow-wrap: anywhere;
}
/* Адрес сервиса — ссылка, но живёт внутри строки с переключателем: свой
   отдельный ряд, чтобы нажатие на неё не читалось как нажатие на строку. */
.row-link {
  font-size: 12px;
  font-family: var(--mono);
  color: var(--accent);
  align-self: flex-start;
  overflow-wrap: anywhere;
}
.row-actions {
  display: flex;
  gap: 7px;
  flex-wrap: wrap;
}

/* ---- разделы в выбранной копии ---- */
.sections {
  margin: 0;
  padding-left: 18px;
  display: flex;
  flex-direction: column;
  gap: 4px;
  font-size: 12.5px;
  color: var(--dim);
  list-style: disc;
}
/* Имя раздела из файла — на случай, когда человеку нужно сверить его с копией,
   а не с нашим переводом. */
.sections .raw {
  font-family: var(--mono);
  font-size: 11.5px;
  color: var(--faint);
}

/* Поле выбора файла умеет растягивать родителя по имени файла — не даём. */
.file {
  font-size: 13px;
  color: var(--dim);
  width: 100%;
  max-width: 100%;
}
.file::file-selector-button {
  border: 1px solid var(--line-2);
  background: transparent;
  color: var(--ink);
  border-radius: var(--radius-sm);
  padding: 8px 12px;
  margin-right: 10px;
  min-height: 44px;
  font: inherit;
  font-size: 13px;
}

@media (max-width: 860px) {
  /* На телефоне в кнопку нужно попадать пальцем, а не курсором. */
  .actions :deep(.btn),
  .row-actions :deep(.btn) {
    min-height: 44px;
  }
  .row :deep(.text) {
    min-height: 44px;
    display: flex;
    flex-direction: column;
    justify-content: center;
  }
  /* Три варианта режима не влезают в строку на узком экране: пусть текст
     переносится внутри кнопок, а не обрезается вместе с последней. */
  :deep(.seg) {
    width: 100%;
  }
  :deep(.seg button) {
    flex: 1 1 auto;
    min-width: 0;
    white-space: normal;
  }
}
</style>
