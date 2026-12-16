import {
  addressHits, addressWindowText, buildAddressIndex, clusterMapPoints, exactMapPoints, incidentCountdown,
  incidentInPeriod, incidentMatchesId, incidentStatus, incidentTimes, kinds, launchDigestEvents,
  launchMap, mapTheme, nextTransition, readIncidents, repairLaunchPoint, shareLink, shareTimelineLink,
  pointsAtScale, searchAddresses, streetBounds, unexpired, updateStamp, visibleMapLines, weeklyRoadState,
} from "./core.js?v=__MAP_REVISION__";
import { calendarLink } from "./calendar.js?v=__MAP_REVISION__";
import {
  corridorCaps, heatCells, heatComposition, heatOverview, keepsBoundaryInHeat, layerView,
  timelineBands, timelineInstant, timelineLabel, timelineStepAt, timelineSteps,
} from "./layer-views.js?v=__MAP_REVISION__";
import { setupPlaces } from "./places.js?v=__MAP_REVISION__";
import { loadSnapshot, snapshotNotice, snapshotRefreshDue } from "./snapshots.js?v=__MAP_REVISION__";
import { addressWatch, watchedIncidents } from "./address-watch.js?v=__MAP_REVISION__";

const byId = (id) => document.getElementById(id);
const input = byId("address-query");
const searchResults = byId("address-results");
const eventList = byId("event-list");
const feedback = byId("feedback");
const mapFrame = byId("map").parentElement;
const heatLegend = byId("heat-legend");
const layerButtons = [...byId("layer-filter").querySelectorAll("button")];
const periodButtons = [...byId("incident-periods").querySelectorAll("button")];
const timelineInput = byId("timeline-time");
const announcementBody = byId("announcement-body");
const announcementToggle = byId("toggle-announcements");
const selectedPreview = byId("selected-preview");
const watchPanel = byId("address-watch");
const heatDialog = byId("heat-dialog");
const watch = addressWatch();
const telegram = globalThis.Telegram?.WebApp;
const initialRoute = launchMap(location.search, telegram?.initDataUnsafe?.start_param);
const digestIds = launchDigestEvents(location.search, telegram?.initDataUnsafe?.start_param);
const center = [44.8186, 20.4609];
const region = [[44.22, 19.65], [45.23, 21.35]];
const mobile = matchMedia("(max-width: 740px)");
const animate = !matchMedia("(prefers-reduced-motion: reduce)").matches;
const enabled = new Set(Object.keys(kinds));
const state = {
  incidents: [],
  period: null,
  layerView: "detail",
  timelineOrigin: 0,
  timelineStep: 0,
  selected: "",
  selectedRepairPoint: null,
  expandedRepairSites: new Set(),
  previewArchive: "",
  refocusEvent: "",
  keepSelectedInView: false,
  address: null,
  index: null,
  loaded: false,
  loadFailed: false,
  deepPending: initialRoute.mode === "incidents" ? initialRoute.id : "",
  digestIds,
  mode: "",
  stamp: "",
  watchStamp: null,
  loading: false,
  map: null,
  eventLayer: null,
  pointLayer: null,
  mapItems: [],
  vectorKey: "",
  addressLayer: null,
  focusNote: "",
  tileStatus: "loading",
};

const statuses = {
  active: "Действует",
  planned: "Запланировано",
  between: "Между окнами",
  unknown: "Время уточняется",
  closed: "Завершено",
};
const statusOrder = { active: 0, planned: 1, between: 2, unknown: 3, closed: 4 };

function installTheme() {
  const key = "relocant-map-theme";
  const button = byId("map-theme");
  const options = ["auto", "light", "dark"];
  const labels = { auto: "Авто", light: "День", dark: "Ночь" };
  let preference = "auto";
  try {
    const saved = localStorage.getItem(key);
    if (options.includes(saved)) preference = saved;
  } catch { /* The Telegram webview can disable local storage. */ }
  const apply = () => {
    const theme = mapTheme(preference);
    const changed = theme !== document.documentElement.dataset.theme;
    document.documentElement.dataset.theme = theme;
    button.firstElementChild.textContent = theme === "dark" ? "☾" : "☀";
    button.lastElementChild.textContent = labels[preference];
    button.setAttribute("aria-label", `Тема карты: ${labels[preference]}. Переключить`);
    if (changed) renderPoints(viewClock());
  };
  button.addEventListener("click", () => {
    preference = options[(options.indexOf(preference) + 1) % options.length];
    try { localStorage.setItem(key, preference); } catch { /* Keep the session preference. */ }
    apply();
  });
  document.addEventListener("visibilitychange", () => { if (!document.hidden) apply(); });
  setInterval(() => { if (!document.hidden && preference === "auto") apply(); }, 30_000);
  apply();
}

const mapColor = (kind) => document.documentElement.dataset.theme === "dark" ? kinds[kind].night : kinds[kind].color;

function installLayerView() {
  const key = "relocant-city-layer-view";
  const menu = byId("layer-view");
  const summary = menu.querySelector("summary");
  const options = [...menu.querySelectorAll("[data-view]")];
  const labels = {
    detail: "Дома и границы", corridor: "Отрезки улиц", heat: "Тепловая карта", timeline: "По времени",
  };
  const apply = () => {
    menu.dataset.view = state.layerView;
    byId("layer-view-current").textContent = ` · ${labels[state.layerView]}`;
    for (const option of options) {
      option.setAttribute("aria-pressed", String(option.dataset.view === state.layerView));
    }
    byId("incident-periods").hidden = inTimeline();
    byId("incident-timeline").hidden = !inTimeline();
    clearInvisibleSelection();
    render();
    scheduleClock();
  };
  try { state.layerView = layerView(localStorage.getItem(key)); } catch { /* Session only. */ }
  const requested = new URLSearchParams(location.search).get("view");
  if (requested !== null) state.layerView = layerView(requested);
  const origin = Date.now();
  const sharedStep = timelineStepAt(origin, initialRoute.timelineAt);
  if (sharedStep) {
    state.layerView = "timeline";
    state.timelineOrigin = origin;
    state.timelineStep = sharedStep;
  } else if (inTimeline() && (initialRoute.id || digestIds.length)) {
    state.layerView = "detail";
  }
  for (const option of options) {
    option.addEventListener("click", () => {
      if (state.layerView !== option.dataset.view) state.timelineStep = 0;
      state.layerView = layerView(option.dataset.view);
      try { localStorage.setItem(key, state.layerView); } catch { /* Session only. */ }
      menu.open = false;
      summary.focus({ preventScroll: true });
      state.map?.closePopup();
      apply();
    });
  }
  document.addEventListener("pointerdown", (event) => {
    if (menu.open && !menu.contains(event.target)) menu.open = false;
  });
  menu.addEventListener("keydown", (event) => {
    if (event.key !== "Escape" || !menu.open) return;
    menu.open = false;
    summary.focus({ preventScroll: true });
  });
  apply();
  return apply;
}

const inTimeline = () => state.layerView === "timeline";
const viewPeriod = () => inTimeline() ? 0 : state.period;
const viewClock = (now = Date.now()) => inTimeline() && state.timelineStep
  ? timelineInstant(state.timelineOrigin, state.timelineStep) : now;
const futureFrame = () => inTimeline() && state.timelineStep > 0;

function renderTimeline(realNow) {
  if (!inTimeline()) return;
  if (viewClock(realNow) <= realNow) {
    state.timelineStep = 0;
    state.timelineOrigin = realNow;
  }
  const origin = state.timelineOrigin;
  const end = timelineInstant(origin, timelineSteps);
  const selected = viewClock(realNow);
  const label = timelineLabel(selected, !state.timelineStep);
  timelineInput.value = String(state.timelineStep);
  timelineInput.setAttribute("aria-valuetext", label);
  byId("timeline-label").textContent = label;
  byId("timeline-reset").hidden = !state.timelineStep;
  const bands = timelineBands(state.incidents.filter(inDigest), origin, end);
  const percent = (time) => `${(time - origin) / (end - origin) * 100}%`;
  const icons = [];
  const tracks = [];
  for (const [kind, details] of Object.entries(kinds)) {
    if (!enabled.has(kind)) continue;
    const icon = make("span", "", details.icon);
    const track = make("div", "timeline-track");
    track.dataset.kind = kind;
    for (const [start, finish] of bands.get(kind) ?? []) {
      const segment = make("span", "timeline-segment");
      segment.style.left = percent(start);
      segment.style.right = `${(end - finish) / (end - origin) * 100}%`;
      track.append(segment);
    }
    icons.push(icon);
    tracks.push(track);
  }
  if (tracks.length) {
    const cursor = make("i", "timeline-cursor");
    cursor.style.left = percent(selected);
    tracks.push(cursor);
  }
  byId("timeline-icons").replaceChildren(...icons);
  byId("timeline-bands").replaceChildren(...tracks);
}

function make(tag, className = "", text = "") {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text) node.textContent = text;
  return node;
}

function link(url, text) {
  const node = make("a", "", text);
  node.href = url;
  node.target = "_blank";
  node.rel = "noopener noreferrer";
  return node;
}

function readJSON(path, options) {
  return fetch(path, options).then((response) => {
    if (!response.ok) throw new Error("Данные недоступны");
    return response.json();
  });
}

function setupMap() {
  const leaflet = globalThis.L;
  if (!leaflet) {
    byId("reset-map").hidden = true;
    showMapNote();
    return;
  }
  const map = leaflet.map("map", {
    maxBounds: region, minZoom: 9, maxZoom: 19, zoomAnimation: animate,
    fadeAnimation: animate, markerZoomAnimation: animate, attributionControl: true,
  }).setView(center, 12);
  state.map = map;
  map.attributionControl.setPrefix(false);
  const tiles = leaflet.tileLayer("https://tile.openstreetmap.org/{z}/{x}/{y}.png", {
    maxZoom: 19,
    noWrap: true,
    bounds: region,
    attribution: '© <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a>',
  }).addTo(map);
  tiles.on("tileerror", () => {
    state.tileStatus = "unavailable";
    showMapNote();
  });
  tiles.on("tileload", () => {
    if (state.tileStatus !== "loaded") {
      state.tileStatus = "loaded";
      showMapNote();
    }
  });
  setTimeout(() => {
    if (state.tileStatus === "loading") {
      state.tileStatus = "unavailable";
      showMapNote();
    }
  }, 12000);
  state.eventLayer = leaflet.layerGroup().addTo(map);
  state.pointLayer = leaflet.layerGroup().addTo(map);
  state.addressLayer = leaflet.layerGroup().addTo(map);
  map.on("zoomend", renderPointClusters);
  function stopFollowingSelection() {
    state.refocusEvent = "";
    state.keepSelectedInView = false;
  }
  map.on("dragstart", stopFollowingSelection);
  mapFrame.addEventListener("pointerdown", stopFollowingSelection, { capture: true });
  mapFrame.addEventListener("wheel", stopFollowingSelection, { passive: true });
  new ResizeObserver(() => {
    const selected = mobile.matches && state.mode === "incidents" && !state.address
      && state.keepSelectedInView && state.incidents.find((incident) => incident.id === state.selected);
    if (selected) focusIncident(selected);
    else map.invalidateSize({ pan: false });
  }).observe(mapFrame);
  byId("reset-map").addEventListener("click", () => {
    stopFollowingSelection();
    map.setView(center, 12, { animate });
    state.focusNote = "";
    showMapNote();
  });
  showMapNote();
}

function showMapNote() {
  const tileNote = state.tileStatus === "unavailable" ? "Подложка временно недоступна."
    : state.tileStatus === "loading" ? "Загружаем подложку карты." : "";
  const text = !state.map
    ? "Карта недоступна. Список объявлений открыт ниже."
    : [state.focusNote, tileNote].filter(Boolean).join(" ");
  const note = byId("map-message");
  note.textContent = text;
  note.hidden = !text;
}

function inDigest(incident) {
  return !state.digestIds.length || state.digestIds.some((id) => incidentMatchesId(incident, id));
}

function visibleIncidents(now) {
  return state.incidents.filter((incident) => enabled.has(incident.kind)
    && inDigest(incident)
    && (showsArchived(incident) || incidentStatus(incident, now) !== "closed"))
    .map((incident) => incidentInPeriod(incident, now, viewPeriod())).filter(Boolean);
}

function showsArchived(incident) {
  return state.previewArchive === incident.id;
}

function orderedIncidents(now) {
  return visibleIncidents(now).sort((a, b) => {
    if (a.id === state.selected) return -1;
    if (b.id === state.selected) return 1;
    const hit = Number(Boolean(addressHits(b, state.address).length))
      - Number(Boolean(addressHits(a, state.address).length));
    return hit || statusOrder[incidentStatus(a, now)] - statusOrder[incidentStatus(b, now)]
      || (b.published ?? b.start ?? 0) - (a.published ?? a.start ?? 0);
  });
}

function addressLabel(address) {
  return address.number ? `${address.street}, ${address.number}` : address.street;
}

function repairSiteLabel(point) {
  return point.label.replace(/^Место ремонта:\s*/i, "") || point.label;
}

function repairSiteList(incident) {
  const details = make("details", "event-scope repair-sites");
  details.append(make("summary", "", `Места ремонта · ${incident.points.length}`));
  details.open = state.expandedRepairSites.has(incident.id);
  details.addEventListener("toggle", () => {
    if (!details.isConnected) return;
    if (details.open) state.expandedRepairSites.add(incident.id);
    else state.expandedRepairSites.delete(incident.id);
  });
  const list = make("ul", "repair-site-list");
  for (const point of incident.points) {
    const row = make("li");
    const button = make("button", "repair-site-button", repairSiteLabel(point));
    button.type = "button";
    button.addEventListener("click", () => openEvent(incident, { fromCard: true, repairPoint: point }));
    row.append(button);
    list.append(row);
  }
  details.append(list);
  return details;
}

function eventCard(incident, now) {
  const card = make("article", "event-card");
  card.dataset.kind = incident.kind;
  card.dataset.id = incident.id;
  card.dataset.selected = String(state.selected === incident.id);
  const status = incidentStatus(incident, now);
  const dateOnly = incident.roadDatesOnly;
  const meta = make("div", "event-meta");
  const category = make("span", "event-type");
  const dot = make("i", "", kinds[incident.kind].icon);
  dot.setAttribute("aria-hidden", "true");
  category.append(dot, kinds[incident.kind].label);
  const badge = make("span", "event-state", futureFrame() ? (dateOnly ? "На эту дату" : "На это время")
    : status === "planned" ? "⏰ Запланировано"
    : status === "closed" ? "Архив"
    : dateOnly && status === "unknown" ? "День работ" : statuses[status]);
  badge.dataset.status = status;
  meta.append(category, badge);
  const heading = make("h3");
  const title = make("button", "event-focus", incident.title);
  title.type = "button";
  title.setAttribute("aria-pressed", card.dataset.selected);
  title.addEventListener("click", () => {
    openEvent(incident, { fromCard: true });
  });
  heading.append(title);
  card.append(meta, heading);
  const countdown = make("p", "event-countdown", futureFrame() ? "" : incidentCountdown(incident, now));
  countdown.hidden = !countdown.textContent;
  card.append(countdown);

  const times = incidentTimes(incident);
  const districts = incident.waterDistricts;
  const tiedSegments = new Set();
  if (times.length === 1 && !districts.length) card.append(make("p", "event-when", times[0]));
  if (times.length > 1 && !districts.length) {
    const details = make("details", "event-when");
    const label = dateOnly ? "Дни работ" : "Время работ";
    details.append(make("summary", "", `${label} · ${times.length}`));
    const windows = make("ul", "event-windows");
    for (const time of times) windows.append(make("li", "", time));
    details.append(windows);
    card.append(details);
  }
  for (const district of districts) {
    const group = make("div", "event-scope");
    if (!unexpired(district.window, now)) group.dataset.expired = "true";
    group.append(make("strong", "", district.municipality),
      make("p", "event-when", addressWindowText(district.window)));
    if (district.boundary.length) {
      group.append(make("p", "", district.boundary.join(" · ")),
        make("p", "", "На карте отмечены подтверждённые участки границы квартала."));
    }
    if (district.wholeStreets.length) group.append(make("p", "", district.wholeStreets.join(" · ")));
    if (district.neighborhoods.length) {
      group.append(make("p", "", `Районы по сообщению источника · ${district.neighborhoods.join(" · ")}`));
    }
    for (const segment of district.segments) {
      tiedSegments.add(JSON.stringify(segment));
      const extent = segment.start && segment.end ? ` от ${segment.start} до ${segment.end}` : "";
      group.append(make("p", "", `${segment.street}${extent}`));
    }
    card.append(group);
  }
  for (const segment of incident.segments) {
    if (tiedSegments.has(JSON.stringify(segment))) continue;
    const extent = segment.start && segment.end ? ` от ${segment.start} до ${segment.end}` : "";
    const district = segment.municipality ? ` · ${segment.municipality}` : "";
    card.append(make("p", "event-scope", `${segment.street}${extent}${district}`));
  }
  for (const line of incident.lines) {
    if (line.scope) card.append(make("p", "event-scope", line.label));
  }
  for (const settlement of incident.settlements) {
    const scope = settlement.parent ? `${settlement.name} · часть ${settlement.parent}`
      : settlement.name;
    card.append(make("p", "event-scope", `${scope} · ${settlement.municipality} · ${addressWindowText(settlement.window)}`));
  }
  if (incident.reportedScope) {
    card.append(make("p", "event-scope", incident.reportedScope));
    if (incident.kind === "water") {
      card.append(make("p", "event-scope",
        "Точки обозначают населённые пункты. Точные границы не указаны."));
    }
  }
  if (incident.repairSite) {
    card.append(make("p", "event-scope", "Точные границы отключения неизвестны."),
      repairSiteList(incident));
  }
  if (roadOrientation(incident)) {
    card.append(make("p", "event-scope", incident.schemeBounds
      ? "Метки показывают улицы. Границы работ уточняйте на схеме секретариата."
      : "Точные границы участка не подтверждены."));
  }
  if (incident.settlements.length && !incident.areas.some((area) => area.scope === "settlement")) {
    card.append(make("p", "event-scope", "Граница указанной территории не подтверждена."));
  }
  if (incident.addresses.length) {
    const matches = new Set(addressHits(incident, state.address));
    const addresses = make("details", "event-scope");
    addresses.open = Boolean(matches.size || state.selected === incident.id);
    const caption = incident.kind === "water" ? "Дома на участке"
      : incident.ranges.length ? "Дома из списка и диапазонов" : "Адреса в объявлении";
    addresses.append(make("summary", "", `${caption} · ${incident.addresses.length}`));
    const list = make("ul");
    for (const address of incident.addresses) {
      const district = address.municipality ? ` · ${address.municipality}` : "";
      const time = addressWindowText(address.window);
      const row = make("li", matches.has(address) ? "event-address-hit" : "",
        `${addressLabel(address)}${district}${time ? ` · ${time}` : ""}`);
      if (!unexpired(address.window, now)) row.dataset.expired = "true";
      list.append(row);
    }
    addresses.append(list);
    card.append(addresses);
  }
  if (incident.ranges.length) {
    const ranges = make("details", "event-scope");
    ranges.append(make("summary", "", `Диапазоны в источнике · ${incident.ranges.length}`));
    const list = make("ul");
    for (const range of incident.ranges) {
      list.append(make("li", "", `${addressLabel(range)} · ${range.municipality} · ${addressWindowText(range.window)}`));
    }
    ranges.append(list);
    card.append(ranges);
  }
  const links = make("div", "event-links");
  links.append(link(incident.source, "Источник ↗"));
  const repairPoint = incident.id === state.selected ? state.selectedRepairPoint : null;
  const share = futureFrame()
    ? shareTimelineLink(incident.id,
      `${incident.title} · ${timelineLabel(now, false)} по Белграду`, now, repairPoint)
    : shareLink(incident.id, incident.title, false, repairPoint);
  if (share) links.append(link(share, "Поделиться ↗"));
  const calendar = calendarLink(incident, Date.now());
  if (calendar) links.append(calendar);
  if (incident.officialMap && incident.officialMap !== incident.source) {
    links.append(link(incident.officialMap,
      incident.kind === "road" ? "Схема секретариата ↗" : "Официальная карта ↗"));
  }
  card.append(links);
  return card;
}

function renderList(now) {
  const items = orderedIncidents(now);
  const count = byId("event-count");
  count.textContent = state.loaded ? String(items.length) : "";
  updateCityCount(Date.now());
  eventList.replaceChildren(...items.map((item) => eventCard(item, now)));
  const selected = items.find((item) => item.id === state.selected);
  selectedPreview.hidden = !selected;
  if (selected) {
    selectedPreview.dataset.kind = selected.kind;
    selectedPreview.querySelector("i").textContent = kinds[selected.kind].icon;
    byId("selected-title").textContent = selected.title;
  }
  byId("selected-countdown").textContent = selected && !futureFrame() ? incidentCountdown(selected, now) : "";
  const message = state.loadFailed
    ? state.loaded ? snapshotNotice(state.stamp) : "Список объявлений недоступен. Повторите загрузку при подключении."
    : state.deepPending && state.loaded ? "Карточка недоступна. Архив городских работ — до 14 дней."
      : !state.loaded ? "Загружаем данные."
        : !items.length ? inTimeline() ? "На это время работ в выбранных слоях нет."
          : state.period === null ? "В выбранных слоях пока нет объявлений."
          : "На выбранный период объявлений нет." : "";
  feedback.textContent = message;
  feedback.hidden = !message;
}

function updateCityCount(now) {
  byId("city-tab-count").textContent = state.loaded
    ? String(state.incidents.filter((incident) => incidentStatus(incident, now) !== "closed").length) : "";
}

function roadOrientation(incident) {
  return incident.kind === "road" && !incident.lines.length && !incident.areas.length;
}

const roadGeometryNote = "Точный участок на карте не подтверждён. Подробности в объявлении.";

function bindFeature(layer, group, incident, label, window, fromRegister) {
  const popup = make("div");
  popup.append(make("strong", "", incident.title));
  if (label && label !== incident.title) popup.append(make("p", "", label));
  if (window) {
    const time = incident.startDay !== null && incident.endDay !== null
      ? incidentTimes(incident)[0] : addressWindowText(window);
    popup.append(make("p", "", time));
  } else if (incident.roadSchedule) {
    const when = incidentCountdown(incident, viewClock());
    if (when) popup.append(make("p", "", when));
  }
  if (roadOrientation(incident)) {
    popup.append(make("p", "", `Ориентир. ${roadGeometryNote}`));
    if (incident.schemeBounds) popup.append(link(incident.officialMap, "Схема секретариата ↗"));
  }
  popup.append(link(incident.source, "Источник ↗"));
  if (fromRegister) {
    const credit = make("p");
    credit.append(link("https://data.gov.rs/sr/datasets/adresni-registar/", "Координаты · реестр Сербии ↗"));
    popup.append(credit);
  }
  layer.bindPopup(popup).on("click", () => {
    state.selected = incident.id;
    state.selectedRepairPoint = null;
    if (incidentStatus(incident, Date.now()) !== "closed") state.previewArchive = "";
    state.refocusEvent = "";
    state.focusNote = "";
    showMapNote();
    renderList(viewClock());
  }).addTo(group);
}

function pointStatus(point) {
  const { incident, now, archived } = point;
  const window = point.window || point.address?.window;
  if (archived) return "closed";
  if (window) return now < window.start ? "planned" : now < window.end ? "active" : "closed";
  return incidentStatus(incident, now);
}

function incidentChoices(incidents, choose = openEvent) {
  const list = make("ul");
  for (const incident of incidents) {
    const row = make("li");
    const button = make("button", "", incident.title);
    button.type = "button";
    button.addEventListener("click", () => choose(incident));
    row.append(button);
    list.append(row);
  }
  return list;
}

function drawCluster(points, zoom) {
  const leaflet = globalThis.L;
  const [first] = points;
  const location = [first.lat, first.lon];
  const kindsInCluster = new Set(points.map(({ incident }) => incident.kind));
  const badge = make("span", "map-cluster-count");
  badge.setAttribute("aria-hidden", "true");
  const symbols = make("span", "cluster-symbols");
  for (const kind of kindsInCluster) {
    const symbol = make("i", "", kinds[kind].icon);
    symbol.dataset.kind = kind;
    symbols.append(symbol);
  }
  badge.append(symbols, make("b", "", String(points.length)));
  if (kindsInCluster.size === 1) badge.dataset.kind = first.incident.kind;
  badge.dataset.status = points.some((point) => pointStatus(point) === "active") ? "active" : "planned";
  const title = `${[...kindsInCluster].map((kind) => kinds[kind].label).join(", ")} · ${points.length} меток`;
  const size = mobile.matches ? 46 : 42;
  const icon = leaflet.divIcon({
    className: "map-cluster", html: badge, iconSize: [size, size],
  });
  const marker = leaflet.marker(location, { icon, title, alt: title, riseOnHover: true });
  marker.on("add", () => marker.getElement()?.setAttribute("aria-label", title));

  const sameLocation = points.every((point) => point.lat === first.lat && point.lon === first.lon);
  if (zoom < state.map.getMaxZoom() && !sameLocation) {
    marker.on("click", () => {
      const next = Math.min(zoom + 2, state.map.getMaxZoom());
      const bounds = leaflet.latLngBounds(points.map(({ lat, lon }) => [lat, lon]));
      if (state.map.getBoundsZoom(bounds, false, [70, 70]) > zoom) {
        state.map.fitBounds(bounds, { padding: [35, 35], maxZoom: next, animate });
      } else {
        state.map.setView(location, next, { animate });
      }
    });
  } else {
    const popup = make("div", "map-cluster-popup");
    popup.append(make("strong", "", title));
    const incidents = new Map(points.map(({ incident }) => [incident.id, incident]));
    popup.append(incidentChoices(incidents.values()));
    marker.bindPopup(popup);
  }
  marker.addTo(state.pointLayer);
}

function roadLineWeight(zoom, selected) {
  return Math.max(7, 7 + (zoom - 13) * 2) + (selected ? 3 : 0);
}

function drawHeatCell(cell, zoom) {
  const leaflet = globalThis.L;
  const { incidents } = cell;
  const composition = heatComposition(incidents, Object.keys(kinds));
  const heading = `Объявления в этой зоне · ${incidents.length}`;
  const breakdown = composition.map(({ kind, count }) => `${kinds[kind].label} · ${count}`).join(", ");
  const title = `${heading}. ${breakdown}`;
  const surface = make("span", "heat-cell");
  surface.setAttribute("aria-hidden", "true");
  if (composition.length === 1) surface.style.setProperty("--heat-color", mapColor(composition[0].kind));
  if (composition.length > 1) {
    const stops = composition.map(({ kind, start, end }) => `${mapColor(kind)} ${start}% ${end}%`);
    surface.style.setProperty("--heat-ring", `conic-gradient(${stops.join(", ")})`);
  }
  surface.style.setProperty("--heat-opacity", String(Math.min(.78, .30 + incidents.length * .11)));
  const symbols = make("span", "cluster-symbols");
  for (const { kind } of composition) {
    const symbol = make("i", "", kinds[kind].icon);
    symbol.dataset.kind = kind;
    symbols.append(symbol);
  }
  surface.append(symbols, make("b", "", String(incidents.length)));
  const size = mobile.matches ? 44 : 38;
  const icon = leaflet.divIcon({ className: "heat-marker", html: surface, iconSize: [size, size] });
  const position = state.map.unproject([cell.x, cell.y], zoom);
  const marker = leaflet.marker(position, { icon, title, alt: title });
  marker.on("add", () => marker.getElement()?.setAttribute("aria-label", title));
  if (incidents.length === 1) {
    marker.on("click", () => openEvent(incidents[0]));
  } else {
    marker.on("click", () => {
      byId("heat-dialog-title").textContent = heading;
      byId("heat-dialog-breakdown").textContent = breakdown;
      byId("heat-dialog-choices").replaceChildren(incidentChoices(incidents, (incident) => {
        heatDialog.close();
        openEvent(incident);
      }));
      heatDialog.showModal();
    });
  }
  marker.addTo(state.pointLayer);
}

function drawCorridorCaps(item, project) {
  const weekly = weeklyRoadState(item.incident, item.now);
  for (const { coordinates, boundary, window } of item.lines) {
    if (boundary) continue;
    const faded = item.archived || weekly === "planned" || !unexpired(window, item.now);
    for (const cap of corridorCaps(coordinates, project)) {
      globalThis.L.circleMarker(cap, {
        radius: 4, color: mapColor(item.incident.kind), weight: 2,
        fillColor: "#fffdf6", fillOpacity: faded ? .58 : .94, opacity: faded ? .54 : .95,
        interactive: false, className: "outage-line-cap",
      }).addTo(state.pointLayer);
    }
  }
}

function renderPointClusters() {
  if (!state.map || state.mode !== "incidents") return;
  const leaflet = globalThis.L;
  const zoom = state.map.getZoom();
  const project = (coordinates) => state.map.project(coordinates, zoom);
  const precise = Boolean(state.address || state.digestIds.length || state.previewArchive);
  const overview = heatOverview(state.layerView, zoom, precise);
  renderVectors(overview, zoom);
  state.pointLayer.clearLayers();
  const markers = [];
  const density = [];
  const densityLines = [];
  let heatBoundaries = false;
  for (const item of state.mapItems) {
    const { incident, lines, areas, points, roadPaths, archived, now } = item;
    for (const path of roadPaths) {
      path.setStyle({ weight: roadLineWeight(zoom, incident.id === state.selected) });
    }
    if (state.layerView === "corridor" && zoom >= 15) drawCorridorCaps(item, project);
    const aggregate = overview && incident.id !== state.selected;
    const exactLines = aggregate && weeklyRoadState(incident, now) !== "planned"
      ? lines.filter((line) => !line.boundary) : [];
    densityLines.push(...exactLines.map(({ coordinates }) => ({ coordinates, incident })));
    const markerLines = aggregate ? lines.filter((line) => line.boundary) : lines;
    const markerAreas = aggregate ? areas.filter((area) => !keepsBoundaryInHeat(area)) : areas;
    heatBoundaries ||= markerAreas.length < areas.length;
    for (const point of pointsAtScale(points, markerLines, markerAreas, zoom, project)) {
      const target = aggregate && !point.approximate ? density : markers;
      target.push({ ...point, incident, archived, now });
    }
  }
  const cells = heatCells(density, project, densityLines);
  heatLegend.hidden = !cells.length && !heatBoundaries;
  heatLegend.textContent = [
    ...(cells.length ? ["Круги — число объявлений, секторы — виды работ"] : []),
    ...(heatBoundaries ? ["Заливка — граница района или посёлка"] : []),
  ].join(" · ");
  for (const cell of cells) drawHeatCell(cell, zoom);
  for (const group of clusterMapPoints(markers, project, mobile.matches ? 49 : 43)) {
    if (group.length > 1) {
      drawCluster(group, zoom);
      continue;
    }
    const [point] = group;
    const { lat, lon, label, address, window, fromRegister, incident } = point;
    const selected = incident.id === state.selected;
    const marker = make("span", "incident-pin", kinds[incident.kind].icon);
    marker.dataset.kind = incident.kind;
    marker.dataset.status = pointStatus(point);
    marker.dataset.selected = String(selected);
    if (point.approximate) marker.classList.add("incident-pin-reference");
    marker.setAttribute("aria-hidden", "true");
    const size = selected ? 29 : 24;
    const icon = leaflet.divIcon({ className: "incident-marker", html: marker,
      iconSize: [size, size], iconAnchor: [size / 2, size / 2] });
    const displayLabel = point.approximate ? `${label} · ориентир` : label;
    bindFeature(leaflet.marker([lat, lon], { icon, title: `${kinds[incident.kind].label} · ${displayLabel}` }),
      state.pointLayer, incident, displayLabel, window || address?.window, fromRegister);
  }
}

function renderVectors(overview, zoom) {
  const key = `${state.layerView}/${overview}/${state.selected}`;
  if (key === state.vectorKey) return;
  state.vectorKey = key;
  const leaflet = globalThis.L;
  const corridor = state.layerView === "corridor";
  const trafficChangeColor = document.documentElement.dataset.theme === "dark"
    ? "#ffbf62" : "#946007";
  state.eventLayer.clearLayers();
  for (const item of state.mapItems) {
    const { incident, lines, areas, archived, now } = item;
    item.roadPaths = [];
    const selected = incident.id === state.selected;
    const boundariesOnly = overview && !selected;
    const color = mapColor(incident.kind);
    const road = incident.kind === "road";
    const weekly = weeklyRoadState(incident, now);
    for (const { coordinates, label, window, boundary, scope } of boundariesOnly ? [] : lines) {
      const expired = archived || !unexpired(window, now);
      const sidewalk = scope === "sidewalk";
      const style = road
        ? { opacity: expired ? .30 : selected || corridor ? .68 : .48, weight: roadLineWeight(zoom, selected) }
        : { opacity: expired ? .48 : .94, weight: selected || corridor ? 8 : 5 };
      if (weekly === "planned" && !expired) style.opacity = selected ? .52 : .28;
      const className = sidewalk ? "outage-sidewalk" : road ? "outage-road" : "outage-line";
      const path = leaflet.polyline(coordinates, {
        color: scope === "traffic_change" ? trafficChangeColor : color,
        ...style, lineCap: "round", lineJoin: "round",
        ...(weekly && weekly !== "active" ? { dashArray: "6 7" } : {}),
        ...(boundary ? { dashArray: "5 7", weight: selected ? 6 : 4 } : {}),
        ...(sidewalk ? { dashArray: "2 6", weight: selected ? 5 : 4, opacity: expired ? .45 : .95 } : {}),
        className,
      });
      bindFeature(path, state.eventLayer, incident, label, window);
      if (road && !boundary && !sidewalk) item.roadPaths.push(path);
    }
    for (const area of areas) {
      if (boundariesOnly && !keepsBoundaryInHeat(area)) continue;
      const expired = archived || !unexpired(area.window, now);
      const fill = road ? selected ? .51 : .42 : area.scope === "settlement" ? .24 : selected ? .68 : .49;
      bindFeature(leaflet.polygon(area.rings, {
        color, fillColor: color, weight: selected ? 2.8 : 1.8,
        opacity: expired ? .50 : road ? .60 : .92,
        fillOpacity: expired ? .12 : boundariesOnly ? .18 : corridor ? fill * .64 : fill,
        className: road ? "outage-road" : `outage-${area.scope}`,
      }), state.eventLayer, incident, area.label, area.window);
    }
  }
}

function renderPoints(now) {
  if (!state.map || state.mode !== "incidents") return;
  state.vectorKey = "";
  state.mapItems = visibleIncidents(now).map((incident) => {
    const includeExpired = showsArchived(incident);
    return {
      incident, now, archived: incidentStatus(incident, now) === "closed",
      lines: visibleMapLines(incident, now, includeExpired),
      areas: incident.areas.filter((area) => unexpired(area.window, now, includeExpired)),
      points: exactMapPoints(state.index, incident, now, includeExpired),
      roadPaths: [],
    };
  });
  renderPointClusters();
}

function renderAddress(now) {
  const picked = byId("picked-address");
  const value = state.address;
  picked.hidden = !value;
  state.addressLayer?.clearLayers();
  if (!value) return;
  byId("picked-label").textContent = addressLabel(value);
  const save = byId("save-address");
  save.disabled = watch.isSaved(value);
  save.textContent = save.disabled ? "Сохранён" : watch.address ? "Заменить" : "Сохранить";
  save.setAttribute("aria-label", save.disabled ? "Адрес сохранён на этом устройстве" : watch.address
    ? "Заменить сохранённый адрес на этом устройстве" : "Сохранить адрес на этом устройстве");
  const matches = state.incidents.filter((event) => incidentStatus(event, now) !== "closed")
    .map((incident) => incidentInPeriod(incident, now, viewPeriod()))
    .filter((event) => event && addressHits(event, value).some((address) => unexpired(address.window, now)));
  const scope = viewPeriod() === null ? "актуальных объявлениях" : "выбранном периоде";
  byId("picked-match").textContent = matches.length
    ? `Точных совпадений в ${scope}: ${matches.length}`
    : `Точных совпадений в ${scope} пока нет.`;
  if (!state.map) return;
  globalThis.L.circleMarker([value.lat, value.lon], {
    radius: 10, color: "#19362d", weight: 3, fillColor: "#f4eea8", fillOpacity: 1,
  }).bindTooltip(make("span", "", addressLabel(value)), { direction: "top" })
    .addTo(state.addressLayer);
}

let watchRenderKey = "";
function renderSavedAddress(now) {
  const address = watch.address;
  watchPanel.hidden = !address;
  if (!address) {
    watchRenderKey = "";
    return;
  }
  const matches = watchedIncidents(address, state.incidents, now);
  const changes = watch.changes(matches, state.watchStamp);
  if (watchPanel.open) watch.observe(matches, state.watchStamp);
  const ordered = matches.sort((a, b) =>
    Number(changes.has(b.incident.id)) - Number(changes.has(a.incident.id))
    || (a.windows[0]?.start ?? Infinity) - (b.windows[0]?.start ?? Infinity));
  const rows = ordered.map(({ incident, nearby, signature, windows }) => ({
    incident, nearby, signature, change: changes.get(incident.id),
    times: windows.filter(({ end }) => end > now).map(addressWindowText),
  }));
  const key = JSON.stringify([address, state.loaded, state.loadFailed,
    rows.map(({ incident, signature, change, times }) =>
      [incident.id, incident.title, signature, change, times])]);
  if (watchRenderKey === key) return;
  watchRenderKey = key;
  byId("watched-address").textContent = `${addressLabel(address)} · ${address.municipality}`;
  const count = byId("watch-count");
  count.hidden = !changes.size;
  count.textContent = changes.size ? `Изменения · ${changes.size}` : "";
  byId("watch-status").textContent = state.loadFailed ? "Обновление недоступно."
    : !state.loaded ? "Загружаем объявления." : !rows.length ? "Актуальных объявлений у адреса нет."
    : changes.size ? "Изменения с последнего просмотра" : "Актуальные объявления";
  const items = byId("watch-items");
  items.replaceChildren(...rows.map(({ incident, nearby, change, times }) => {
    const row = make("li", "watch-item");
    row.dataset.kind = incident.kind;
    const button = make("button", "watch-item-link");
    button.type = "button";
    const type = make("span", "watch-type", `${kinds[incident.kind].label}${nearby ? " рядом" : ""}`);
    const icon = make("i", "", kinds[incident.kind].icon);
    icon.setAttribute("aria-hidden", "true");
    type.prepend(icon);
    button.append(type, make("strong", "", incident.title));
    if (change) button.append(make("span", "watch-update", change === "new" ? "Новое" : "Обновлено"));
    if (times.length) button.append(make("small", "", times.join(" · ")));
    button.addEventListener("click", () => openWatchedIncident(incident));
    row.append(button);
    return row;
  }));
}

function openWatchedIncident(incident) {
  state.digestIds = [];
  if (!incidentInPeriod(incident, viewClock(), viewPeriod())) {
    state.period = null;
    state.timelineStep = 0;
    for (const option of periodButtons) {
      option.setAttribute("aria-pressed", String(option.dataset.hours === ""));
    }
  }
  watchPanel.open = false;
  watchPanel.querySelector("summary").focus({ preventScroll: true });
  openEvent(incident);
  scheduleClock();
}

function render() {
  if (state.mode !== "incidents") return;
  const realNow = Date.now();
  renderTimeline(realNow);
  const now = viewClock(realNow);
  renderSavedAddress(realNow);
  renderAddress(now);
  renderList(now);
  renderPoints(now);
}

function focusIncident(item) {
  if (!state.map) return false;
  const now = viewClock();
  const incident = incidentInPeriod(item, now, viewPeriod());
  if (!incident) return false;
  state.map.closePopup();
  state.map.invalidateSize({ pan: false });
  const includeExpired = showsArchived(incident);
  const repairPoint = incident.repairSite && incident.id === state.selected && state.selectedRepairPoint
    ? incident.points.find(({ lat, lon }) => lat === state.selectedRepairPoint.lat
      && lon === state.selectedRepairPoint.lon) : null;
  const locations = repairPoint ? [[repairPoint.lat, repairPoint.lon]]
    : exactMapPoints(state.index, incident, now, includeExpired).map(({ lat, lon }) => [lat, lon]);
  for (const line of visibleMapLines(incident, now, includeExpired)) {
    for (const point of line.coordinates) locations.push(point);
  }
  for (const area of incident.areas) {
    if (unexpired(area.window, now, includeExpired)) locations.push(...area.rings[0]);
  }
  let padding = { padding: [30, 30] };
  if (mobile.matches) {
    const frame = mapFrame.getBoundingClientRect();
    const filters = byId("layer-filter").getBoundingClientRect();
    const top = Math.min(Math.max(24, filters.bottom - frame.top + 12), Math.max(24, frame.height - 54));
    padding = { paddingTopLeft: [24, top], paddingBottomRight: [25, 28] };
  }
  const animateFocus = animate && !mobile.matches;
  if (incident.schemeBounds) {
    state.map.fitBounds(incident.schemeBounds, { ...padding, maxZoom: 16, animate: animateFocus });
  } else if (locations.length) {
    state.map.fitBounds(locations, { ...padding, maxZoom: 17, animate: animateFocus });
  } else {
    const bounds = incident.kind === "water" ? streetBounds(state.index, incident) : null;
    if (bounds) {
      state.map.fitBounds([[bounds[0], bounds[1]], [bounds[2], bounds[3]]],
        { ...padding, maxZoom: 16, animate: animateFocus });
      state.focusNote = "Показана улица. Границы участка указаны в объявлении.";
      showMapNote();
      return true;
    }
    state.focusNote = incident.kind === "road" ? roadGeometryNote
      : incident.officialMap
      ? "Схема участка доступна по ссылке «Официальная карта»."
      : "Геометрия участка недоступна. Подробности в объявлении.";
    showMapNote();
    return false;
  }
  state.focusNote = repairPoint ? `Место ремонта — ${repairSiteLabel(repairPoint)}`
    : roadOrientation(incident)
    ? `Ориентир. ${roadGeometryNote}`
    : incident.lines.some((line) => line.scope === "sidewalk")
      ? "Линия показывает отрезок улицы с ограничением на тротуаре."
      : incident.lines.some((line) => line.scope === "traffic_change")
        ? "Линия показывает участок, на котором меняется движение."
        : "";
  showMapNote();
  return true;
}

function focusDigest() {
  const now = viewClock();
  const locations = visibleIncidents(now).flatMap((incident) => [
    ...exactMapPoints(state.index, incident, now, false).map(({ lat, lon }) => [lat, lon]),
    ...visibleMapLines(incident, now, false).flatMap((line) => line.coordinates),
    ...incident.areas.filter((area) => unexpired(area.window, now, false)).flatMap((area) => area.rings[0]),
  ]);
  if (locations.length && state.map) state.map.fitBounds(locations, { padding: [35, 65], maxZoom: 16 });
}

function openPendingEvent(incident) {
  if (initialRoute.timelineAt && inTimeline()
      && !incidentInPeriod(incident, viewClock(), viewPeriod())) {
    state.timelineStep = 0;
    state.layerView = "detail";
    applyLayerView();
  }
  const repairPoint = repairLaunchPoint(incident, initialRoute.repairKey);
  openEvent(incident, { repairPoint });
}

function openEvent(incident, { fromCard = false, repairPoint = null } = {}) {
  const now = viewClock();
  state.deepPending = "";
  state.selected = incident.id;
  state.selectedRepairPoint = repairPoint;
  if (fromCard && repairPoint) state.expandedRepairSites.add(incident.id);
  state.keepSelectedInView = true;
  state.previewArchive = incidentStatus(incident, now) === "closed" ? incident.id : "";
  state.refocusEvent = !state.index && (incident.addresses.length || incident.segments.length)
    ? incident.id : "";
  enabled.add(incident.kind);
  for (const button of layerButtons) {
    button.setAttribute("aria-pressed", String(enabled.has(button.dataset.kind)));
  }
  render();
  const includeExpired = showsArchived(incident);
  if (fromCard && mobile.matches && (visibleMapLines(incident, now, includeExpired).length
      || incident.areas.some((area) => unexpired(area.window, now, includeExpired))
      || exactMapPoints(state.index, incident, now, includeExpired).length
      || streetBounds(state.index, incident))) {
    showAnnouncements(false);
    announcementToggle.focus({ preventScroll: true });
  } else if (fromCard) {
    eventList.querySelector('[data-selected="true"] button')?.focus({ preventScroll: true });
  }
  focusIncident(incident);
}

function showAnnouncements(open, refocus = false) {
  announcementToggle.setAttribute("aria-expanded", String(open));
  announcementBody.hidden = !open;
  const selected = refocus && mobile.matches && !state.address
    ? state.incidents.find((incident) => incident.id === state.selected) : null;
  if (selected) {
    state.keepSelectedInView = true;
    focusIncident(selected);
  } else state.map?.invalidateSize({ pan: false });
}

let refreshTimer;
let clockTimer;
let deepAttempts = 0;
let lastEventCheck = 0;
function updateCountdowns(now) {
  const incidents = new Map(visibleIncidents(now).map((incident) => [incident.id, incident]));
  for (const card of eventList.children) {
    const incident = incidents.get(card.dataset.id);
    if (!incident) continue;
    const countdown = card.querySelector(".event-countdown");
    countdown.textContent = incidentCountdown(incident, now);
    countdown.hidden = !countdown.textContent;
  }
  const selected = incidents.get(state.selected);
  byId("selected-countdown").textContent = selected ? incidentCountdown(selected, now) : "";
}

function scheduleClock() {
  clearTimeout(clockTimer);
  if (state.mode !== "incidents" || document.hidden) return;
  const now = Date.now();
  const boundary = nextTransition(state.incidents, now, viewPeriod() ?? 0);
  const nextMinute = 60_000 - now % 60_000;
  clockTimer = setTimeout(() => {
    const current = Date.now();
    if (current >= boundary || inTimeline()) render();
    else updateCountdowns(current);
    scheduleClock();
  }, Math.min(nextMinute, boundary - now + 10));
}

async function loadEvents({ keepView = false } = {}) {
  if (state.loading) return;
  clearTimeout(refreshTimer);
  state.loading = true;
  lastEventCheck = Date.now();
  if (state.mode === "incidents") syncFeed(state);
  try {
    const { entries, generatedAt, timestamp, cached } = await loadSnapshot(
      "./incidents.json", (feed) => readIncidents(feed, Date.now()),
    );
    for (const key of ["selected", "previewArchive", "refocusEvent"]) {
      const canonical = entries.find((event) => incidentMatchesId(event, state[key]));
      if (canonical) state[key] = canonical.id;
    }
    state.incidents = entries;
    state.loaded = true;
    state.loadFailed = cached;
    state.stamp = updateStamp(generatedAt);
    state.watchStamp = cached ? null : timestamp;
    if (state.mode !== "incidents") {
      updateCityCount(Date.now());
      return;
    }
    const pending = state.incidents.find((event) => incidentMatchesId(event, state.deepPending));
    if (pending) openPendingEvent(pending);
    else {
      render();
      if (state.digestIds.length && !keepView) focusDigest();
      if (state.deepPending && !cached && deepAttempts < 2) {
        deepAttempts += 1;
        refreshTimer = setTimeout(loadEvents, deepAttempts === 1 ? 7000 : 18000);
      }
    }
    scheduleClock();
  } catch {
    state.loadFailed = true;
    state.watchStamp = null;
    if (state.mode === "incidents") {
      renderSavedAddress(Date.now());
      renderList(viewClock());
    }
  } finally {
    state.loading = false;
    if (state.mode === "incidents") syncFeed(state);
  }
}

let addressRequest;
async function readAddresses() {
  if (typeof DecompressionStream === "function") {
    try {
      const response = await fetch("./addresses.json.gz");
      if (response.ok && response.body) {
        const json = response.body.pipeThrough(new DecompressionStream("gzip"));
        return await new Response(json).json();
      }
    } catch {
      // Keep address search available if the host or WebView cannot stream gzip.
    }
  }
  return readJSON("./addresses.json");
}

function loadAddressIndex() {
  addressRequest ??= readAddresses().then((data) => {
    state.index = buildAddressIndex(data);
    renderPoints(viewClock());
    const event = state.incidents.find((incident) => incident.id === state.refocusEvent);
    state.refocusEvent = "";
    if (state.mode === "incidents" && event && !state.address) focusIncident(event);
    if (state.mode === "incidents" && state.digestIds.length && !state.address && !state.selected) {
      focusDigest();
    }
    return state.index;
  }).catch(() => {
    addressRequest = null;
    return null;
  });
  return addressRequest;
}

function hideSearch() {
  searchResults.hidden = true;
}

function searchMessage(message) {
  const status = make("p", "", message);
  status.setAttribute("role", "status");
  searchResults.replaceChildren(status);
  searchResults.hidden = false;
}

function chooseAddress(value, focusSearch = true) {
  state.address = value;
  state.refocusEvent = "";
  state.deepPending = "";
  state.focusNote = "";
  byId("save-address-note").hidden = true;
  input.value = addressLabel(value);
  hideSearch();
  render();
  showMapNote();
  state.map?.setView([value.lat, value.lon], 17, { animate });
  if (focusSearch && mobile.matches) {
    input.blur();
  } else if (focusSearch) {
    input.focus();
  }
}

let searchTimer;
let searchVersion = 0;
async function findAddress(submit) {
  const version = ++searchVersion;
  const query = input.value.trim();
  if (query.length < 3) {
    if (submit) searchMessage("Введите хотя бы три символа.");
    else hideSearch();
    return;
  }
  if (!state.index) searchMessage("Загружаем индекс адресов.");
  const index = state.index ?? await loadAddressIndex();
  if (version !== searchVersion || input.value.trim() !== query) return;
  if (!index) {
    searchMessage("Индекс адресов недоступен. Повторите поиск.");
    return;
  }
  const matches = searchAddresses(index, query, submit);
  if (!matches.length) {
    searchMessage("Адрес не найден. Проверьте улицу и номер дома.");
    return;
  }
  if (submit && matches.length === 1) {
    chooseAddress(matches[0]);
    return;
  }
  const attribution = make("p", "address-attribution");
  attribution.append(link("https://www.openstreetmap.org/copyright", "Адреса © OpenStreetMap"));
  searchResults.replaceChildren(...matches.map((match) => {
    const button = make("button", "", addressLabel(match));
    button.type = "button";
    if (match.municipality) button.append(make("small", "", match.municipality));
    button.addEventListener("click", () => {
      chooseAddress(match);
    });
    return button;
  }), attribution);
  searchResults.hidden = false;
  if (submit) searchResults.querySelector("button")?.focus();
}

byId("address-form").addEventListener("submit", (event) => {
  event.preventDefault();
  clearTimeout(searchTimer);
  void findAddress(true);
});
input.addEventListener("input", () => {
  searchVersion += 1;
  clearTimeout(searchTimer);
  searchTimer = setTimeout(() => void findAddress(false), 160);
});
document.addEventListener("keydown", (event) => {
  if (event.key !== "Escape" || searchResults.hidden) return;
  searchVersion += 1;
  clearTimeout(searchTimer);
  hideSearch();
  input.focus();
});
document.addEventListener("pointerdown", (event) => {
  if (!byId("address-form").contains(event.target)) {
    searchVersion += 1;
    clearTimeout(searchTimer);
    hideSearch();
  }
});
watchPanel.addEventListener("toggle", () => renderSavedAddress(Date.now()));
byId("save-address").addEventListener("click", () => {
  const note = byId("save-address-note");
  if (!watch.save(state.address)) {
    note.textContent = state.address?.municipality ? "Браузер не сохранил адрес."
      : "Для сохранения выберите адрес с районом.";
    note.hidden = false;
    return;
  }
  note.hidden = true;
  watchPanel.open = true;
  render();
  watchPanel.querySelector("summary").focus({ preventScroll: true });
});
byId("focus-saved-address").addEventListener("click", () => {
  if (watch.address) chooseAddress(watch.address, false);
});
byId("remove-saved-address").addEventListener("click", () => {
  if (!watch.remove()) {
    byId("watch-status").textContent = "Браузер не удалил адрес.";
    return;
  }
  watchPanel.open = false;
  render();
  (state.address ? byId("save-address") : input).focus({ preventScroll: true });
});
byId("clear-address").addEventListener("click", () => {
  state.address = null;
  input.value = "";
  render();
  input.focus();
});
for (const button of layerButtons) {
  button.addEventListener("click", () => {
    const kind = button.dataset.kind;
    if (enabled.delete(kind)) {
      if (state.incidents.find((event) => event.id === state.selected)?.kind === kind) {
        state.selected = "";
        state.refocusEvent = "";
        state.focusNote = "";
        showMapNote();
      }
    } else {
      enabled.add(kind);
    }
    button.setAttribute("aria-pressed", String(enabled.has(kind)));
    render();
  });
}
for (const button of periodButtons) {
  button.addEventListener("click", () => {
    const period = button.dataset.hours === "" ? null : Number(button.dataset.hours);
    if (period === state.period) return;
    state.period = period;
    for (const option of periodButtons) {
      option.setAttribute("aria-pressed", String(option === button));
    }
    const selected = clearInvisibleSelection();
    state.map?.closePopup();
    render();
    if (selected && !state.address) focusIncident(selected);
    scheduleClock();
  });
}
function clearInvisibleSelection() {
  const selected = visibleIncidents(viewClock()).find((incident) => incident.id === state.selected);
  if (!selected && state.selected) {
    state.selected = "";
    state.selectedRepairPoint = null;
    state.previewArchive = "";
    state.refocusEvent = "";
    state.keepSelectedInView = false;
    state.focusNote = "";
    showMapNote();
  }
  return selected;
}
function selectTimelineStep(step) {
  state.timelineStep = step;
  clearInvisibleSelection();
  state.map?.closePopup();
  render();
  scheduleClock();
}
timelineInput.addEventListener("input", () => selectTimelineStep(timelineInput.valueAsNumber));
byId("timeline-reset").addEventListener("click", () => {
  selectTimelineStep(0);
  timelineInput.focus({ preventScroll: true });
});
announcementToggle.addEventListener("click", () => showAnnouncements(announcementBody.hidden, true));
selectedPreview.addEventListener("click", () => {
  showAnnouncements(true, true);
  eventList.querySelector('[data-selected="true"] button')?.focus({ preventScroll: true });
});
mobile.addEventListener("change", () => {
  showAnnouncements(!mobile.matches);
  renderPointClusters();
});
showAnnouncements(!mobile.matches);
byId("refresh").addEventListener("click", () => {
  if (state.mode === "places") {
    places.refresh();
    return;
  }
  deepAttempts = 0;
  void loadEvents();
});

function syncFeed(feed) {
  byId("refresh").disabled = feed.loading;
  const failed = feed.failed || feed.loadFailed;
  byId("sync-stamp").textContent = failed ? feed.loaded ? "Сохранённые данные" : "Повторить загрузку"
    : feed.stamp ? `${feed.stamp} · Белград`
      : feed.loaded ? "Обновлено" : "Загрузка";
}

const views = new Map();
function showMode(mode, id = "") {
  if (mode === state.mode) return;
  if (state.map && state.mode) {
    views.set(state.mode, { center: state.map.getCenter(), zoom: state.map.getZoom() });
    state.map.closePopup();
  }
  state.mode = mode;
  const exploring = mode === "places";
  document.body.dataset.mode = mode;
  byId("show-incidents").setAttribute("aria-pressed", String(!exploring));
  byId("show-places").setAttribute("aria-pressed", String(exploring));
  byId("incident-controls").hidden = exploring;
  byId("places-controls").hidden = !exploring;
  byId("announcements").hidden = exploring;
  byId("places").hidden = !exploring;
  const skip = document.querySelector(".skip-link");
  skip.href = exploring ? "#places" : "#announcements";
  skip.textContent = exploring ? "К списку событий" : "К списку объявлений";
  byId("refresh").setAttribute("aria-label", exploring ? "Обновить события" : "Обновить объявления");
  state.focusNote = "";
  showMapNote();
  state.map?.invalidateSize({ pan: false });
  const view = views.get(mode);
  state.map?.setView(view?.center ?? center, view?.zoom ?? 12, { animate: false });
  if (exploring) {
    byId("layer-view").open = false;
    byId("heat-legend").hidden = true;
    clearTimeout(clockTimer);
    clearTimeout(refreshTimer);
    state.eventLayer?.clearLayers();
    state.pointLayer?.clearLayers();
    state.addressLayer?.clearLayers();
    places.enter(id);
  } else {
    places.leave();
    const pending = state.incidents.find((incident) => incidentMatchesId(incident, state.deepPending));
    if (pending) openPendingEvent(pending);
    else render();
    syncFeed(state);
    scheduleClock();
    if (!state.loaded || state.deepPending) void loadEvents();
    else if (snapshotRefreshDue(lastEventCheck)) void loadEvents({ keepView: true });
    void loadAddressIndex();
  }
}

installTheme();
const applyLayerView = installLayerView();
setupMap();
const places = setupPlaces({ map: state.map, mobile, animate, telegram, byId, make, link, loadSnapshot, onSync: syncFeed });
byId("show-incidents").addEventListener("click", () => {
  state.digestIds = [];
  if (state.mode === "incidents") render();
  else showMode("incidents");
});
byId("show-places").addEventListener("click", () => showMode("places"));
telegram?.ready?.();
showMode(initialRoute.mode, initialRoute.id);
if (initialRoute.mode === "places") void loadEvents();
else places.refresh();

function resumeMap() {
  places.resume();
  if (document.hidden) {
    clearTimeout(clockTimer);
    return;
  }
  if (state.mode !== "incidents") return;
  render();
  scheduleClock();
  if (snapshotRefreshDue(lastEventCheck)) void loadEvents({ keepView: true });
}

document.addEventListener("visibilitychange", resumeMap);
window.addEventListener("pageshow", resumeMap);
telegram?.onEvent?.("activated", resumeMap);
window.addEventListener("online", () => {
  void loadEvents();
  places.refresh();
});
try {
  navigator.serviceWorker?.register("./offline-worker.js").catch(() => {});
} catch { /* Some embedded browsers disable service workers. */ }
