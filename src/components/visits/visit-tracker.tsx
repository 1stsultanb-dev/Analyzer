"use client";

/**
 * Учёт посещений: просмотр страницы → `POST /api/v1/site/seen`, уход со
 * страницы → `POST /api/v1/site/left` с активным временем и прокруткой.
 * Отчёт из этого собирает бэкенд (`backend/app/visits`) и раз в три дня
 * дописывает в Google-таблицу.
 *
 * Посетитель — это браузер: случайный id в localStorage и в cookie первой
 * стороны (переживёт очистку одного из двух). Визит — работа на сайте до
 * 30 минут тишины или до прихода по новой рекламной метке. Отпечатков браузера
 * (canvas, WebGL, аудио) нет намеренно: это скрытая слежка, а не учёт.
 *
 * Время на странице считается только пока вкладка видна и присылается
 * нарастающим итогом: повтор не удвоит, а уход с вкладки и возврат продолжат
 * тот же счёт. Запросы — `sendBeacon`: страница их не ждёт и уход не тормозит.
 *
 * Компонент ничего не рисует. Ошибки глотает: учёт не может сломать страницу.
 */
import { usePathname } from "next/navigation";
import { useEffect } from "react";

const BASE = "/api/backend/api/v1/site";
const VISITOR_KEY = "an:visitor";
const VISIT_KEY = "an:visit";
const VISITOR_COOKIE = "an_vid";
const VISIT_IDLE_MS = 30 * 60 * 1000;
const ID = /^[A-Za-z0-9_-]{8,64}$/;
const CLICK_IDS = ["gclid", "gbraid", "wbraid", "yclid", "fbclid", "ttclid", "msclkid", "vkclid"];
const UTM = ["source", "medium", "campaign", "term", "content"] as const;

type Page = {
  id: string;
  visit: string;
  visitor: string;
  path: string;
  startedAt: number;
  engagedMs: number;
  visibleSince: number | null;
  scroll: number;
};

/** Состояние живёт в модуле, а не в компоненте: двойной эффект React в
 *  разработке и перемонтирование не должны заводить второй просмотр. */
const state: { page: Page | null; firstLoad: boolean; device: Record<string, unknown> | null } = {
  page: null,
  firstLoad: true,
  device: null,
};

function newId(): string {
  try {
    return crypto.randomUUID().replace(/-/g, "");
  } catch {
    return (
      Date.now().toString(36) +
      Math.random().toString(36).slice(2) +
      Math.random().toString(36).slice(2)
    ).slice(0, 32);
  }
}

function read(key: string): string | null {
  try {
    return localStorage.getItem(key);
  } catch {
    return null;
  }
}

function write(key: string, value: string): void {
  try {
    localStorage.setItem(key, value);
  } catch {
    /* приватный режим или запрет хранилища — обойдёмся cookie */
  }
}

function visitorId(): string {
  let id = read(VISITOR_KEY);
  if (!id || !ID.test(id)) {
    const match = document.cookie.match(new RegExp(`(?:^|; )${VISITOR_COOKIE}=([A-Za-z0-9_-]{8,64})`));
    id = match?.[1] ?? newId();
  }
  write(VISITOR_KEY, id);
  const secure = location.protocol === "https:" ? "; Secure" : "";
  document.cookie = `${VISITOR_COOKIE}=${id}; Max-Age=${400 * 86400}; Path=/; SameSite=Lax${secure}`;
  return id;
}

function campaignOf(params: URLSearchParams): string {
  const parts = UTM.map((key) => params.get(`utm_${key}`) ?? "");
  const click = CLICK_IDS.find((key) => params.has(key)) ?? "";
  return [...parts.slice(0, 3), click].join("|").replace(/^\|+$/, "");
}

/** Текущий визит: продолжить или начать новый. */
function visitId(params: URLSearchParams): string {
  const now = Date.now();
  const campaign = state.firstLoad ? campaignOf(params) : "";
  let saved: { id: string; last: number; campaign: string } | null = null;
  try {
    saved = JSON.parse(read(VISIT_KEY) ?? "null");
  } catch {
    saved = null;
  }
  const fresh =
    !saved ||
    !ID.test(saved.id ?? "") ||
    now - (saved.last ?? 0) > VISIT_IDLE_MS ||
    (campaign !== "" && campaign !== saved.campaign);
  const next = fresh ? { id: newId(), last: now, campaign } : { ...saved!, last: now };
  write(VISIT_KEY, JSON.stringify(next));
  return next.id;
}

function touchVisit(): void {
  try {
    const saved = JSON.parse(read(VISIT_KEY) ?? "null");
    if (saved?.id) write(VISIT_KEY, JSON.stringify({ ...saved, last: Date.now() }));
  } catch {
    /* нечего продлевать */
  }
}

function send(kind: "seen" | "left", body: object): void {
  const json = JSON.stringify(body);
  try {
    if (navigator.sendBeacon?.(`${BASE}/${kind}`, new Blob([json], { type: "application/json" }))) return;
  } catch {
    /* ниже — запасной путь */
  }
  fetch(`${BASE}/${kind}`, {
    method: "POST",
    body: json,
    headers: { "Content-Type": "application/json" },
    keepalive: true,
    credentials: "same-origin",
  }).catch(() => {});
}

/** Что известно об устройстве. Собирается один раз за загрузку страницы. */
async function describeDevice(): Promise<Record<string, unknown>> {
  if (state.device) return state.device;
  const nav = navigator as Navigator & {
    userAgentData?: {
      mobile?: boolean;
      platform?: string;
      getHighEntropyValues?: (hints: string[]) => Promise<Record<string, unknown>>;
    };
    connection?: { effectiveType?: string; downlink?: number; rtt?: number; saveData?: boolean };
    deviceMemory?: number;
    globalPrivacyControl?: boolean;
  };

  let hints: Record<string, unknown> = {};
  try {
    const data = nav.userAgentData;
    if (data) {
      hints = { mobile: data.mobile, platform: data.platform };
      const high = await Promise.race([
        data.getHighEntropyValues?.(["platformVersion", "model", "architecture", "bitness", "fullVersionList"]),
        new Promise<undefined>((resolve) => setTimeout(() => resolve(undefined), 400)),
      ]);
      if (high) {
        hints = {
          ...hints,
          platformVersion: high.platformVersion,
          model: high.model,
          architecture: high.architecture,
          bitness: high.bitness,
          brands: Array.isArray(high.fullVersionList)
            ? (high.fullVersionList as { brand: string; version: string }[])
                .filter((b) => !/Not.?A.?Brand/i.test(b.brand))
                .map((b) => `${b.brand} ${b.version}`)
                .join(", ")
            : undefined,
        };
      }
    }
  } catch {
    /* подсказки не обязательны */
  }

  const navEntry = performance.getEntriesByType?.("navigation")?.[0] as PerformanceNavigationTiming | undefined;
  const loadMs = navEntry
    ? Math.round(navEntry.loadEventEnd > 0 ? navEntry.loadEventEnd : navEntry.domContentLoadedEventEnd)
    : undefined;
  const media = (query: string) => {
    try {
      return window.matchMedia(query).matches;
    } catch {
      return false;
    }
  };

  state.device = {
    screen: `${screen.width}x${screen.height}`,
    viewport: `${window.innerWidth}x${window.innerHeight}`,
    lang: navigator.language,
    langs: Array.from(navigator.languages ?? []).slice(0, 10),
    tz: Intl.DateTimeFormat().resolvedOptions().timeZone ?? "",
    touch: navigator.maxTouchPoints ?? 0,
    conn: nav.connection?.effectiveType ?? "",
    scheme: media("(prefers-color-scheme: dark)") ? "dark" : "light",
    load_ms: loadMs && loadMs > 0 ? loadMs : undefined,
    hints,
    extra: {
      dpr: window.devicePixelRatio,
      colorDepth: screen.colorDepth,
      cores: navigator.hardwareConcurrency,
      memoryGb: nav.deviceMemory,
      downlinkMbps: nav.connection?.downlink,
      rttMs: nav.connection?.rtt,
      saveData: nav.connection?.saveData,
      reducedMotion: media("(prefers-reduced-motion: reduce)"),
      installedApp: media("(display-mode: standalone)"),
      cookies: navigator.cookieEnabled,
      dnt: navigator.doNotTrack === "1",
      gpc: nav.globalPrivacyControl === true,
      webdriver: navigator.webdriver === true,
      tzOffsetMin: -new Date().getTimezoneOffset(),
      navType: navEntry?.type,
      ttfbMs: navEntry ? Math.round(navEntry.responseStart) : undefined,
    },
  };
  return state.device;
}

/** Откуда пришли — только если снаружи. Переход внутри сайта источником не считается. */
function externalReferrer(): string {
  try {
    const ref = document.referrer;
    return ref && new URL(ref).hostname !== location.hostname ? ref.slice(0, 2000) : "";
  } catch {
    return "";
  }
}

function engagedSeconds(page: Page): number {
  const live = page.visibleSince !== null ? Date.now() - page.visibleSince : 0;
  return Math.round((page.engagedMs + live) / 100) / 10;
}

function reportLeft(page: Page | null): void {
  if (!page) return;
  send("left", {
    v: page.visitor,
    s: page.visit,
    p: page.id,
    engaged: engagedSeconds(page),
    scroll: Math.min(100, Math.round(page.scroll)),
  });
}

function measureScroll(): void {
  const page = state.page;
  if (!page) return;
  const doc = document.documentElement;
  const height = Math.max(doc.scrollHeight, document.body?.scrollHeight ?? 0);
  const seen = window.scrollY + window.innerHeight;
  const depth = height > 0 ? Math.min(100, (seen / height) * 100) : 100;
  if (depth > page.scroll) page.scroll = depth;
}

async function startPage(pathname: string): Promise<void> {
  const previous = state.page;
  // Тот же путь в ту же секунду — двойной эффект React, а не новый просмотр.
  if (previous && previous.path === pathname && Date.now() - previous.startedAt < 1000) return;
  reportLeft(previous);

  const params = new URLSearchParams(location.search);
  const visitor = visitorId();
  const visit = visitId(params);
  const page: Page = {
    id: newId(),
    visit,
    visitor,
    path: pathname,
    startedAt: Date.now(),
    engagedMs: 0,
    visibleSince: document.visibilityState === "visible" ? Date.now() : null,
    scroll: 0,
  };
  state.page = page;

  const first = state.firstLoad;
  state.firstLoad = false;
  const utm = Object.fromEntries(
    UTM.map((key) => [key, params.get(`utm_${key}`) ?? ""]).filter(([, value]) => value),
  );
  const referrer = first ? externalReferrer() : "";

  const device = await describeDevice();
  requestAnimationFrame(measureScroll);
  send("seen", {
    v: visitor,
    s: visit,
    p: page.id,
    host: location.hostname,
    // Только путь, без query: в адресе бывают приглашения с телефоном и
    // токены сброса пароля, им не место в отчёте. Метки UTM идут отдельно.
    path: pathname,
    title: document.title,
    ref: referrer,
    utm: first ? utm : {},
    click: first ? CLICK_IDS.filter((key) => params.has(key)) : [],
    ...device,
  });
}

let listening = false;

function listen(): void {
  if (listening) return;
  listening = true;
  let frame = 0;
  window.addEventListener(
    "scroll",
    () => {
      if (frame) return;
      frame = requestAnimationFrame(() => {
        frame = 0;
        measureScroll();
      });
    },
    { passive: true },
  );
  document.addEventListener("visibilitychange", () => {
    const page = state.page;
    if (!page) return;
    if (document.visibilityState === "hidden") {
      if (page.visibleSince !== null) {
        page.engagedMs += Date.now() - page.visibleSince;
        page.visibleSince = null;
      }
      touchVisit();
      reportLeft(page);
    } else if (page.visibleSince === null) {
      page.visibleSince = Date.now();
      touchVisit();
    }
  });
  window.addEventListener("pagehide", () => reportLeft(state.page));
}

export function VisitTracker() {
  const pathname = usePathname();

  useEffect(() => {
    listen();
    startPage(pathname || "/").catch(() => {});
  }, [pathname]);

  return null;
}
