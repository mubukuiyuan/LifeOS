"use strict";

const assetNames = {
  "": "未标记", review: "待复核", active: "活跃资产", potential: "潜在资产", permanent: "永久资产", dormant: "休眠资产", retire: "待淘汰资产",
};
const topicNames = { travel: "旅行候选", person: "人物", pet: "宠物", landscape: "风景", screenshot: "截图" };
const get = (selector) => document.querySelector(selector);
const allView = get("#all-view");
const candidateView = get("#candidate-view");
const search = get("#search");
const device = get("#device-filter");
const kind = get("#type-filter");
const trip = get("#trip-filter");
const tripLabel = get("#trip-label");
const asset = get("#asset-filter");
const archiveTopic = get("#archive-topic");
const openArchive = get("#open-archive");
const archiveStatus = get("#archive-status");
const analysisText = get("#analysis-status");
const itemCount = get("#album-status");
const scanButton = get("#scan");
const scanStatus = get("#scan-status");
const grid = get("#album-grid");
const empty = get("#album-empty");
const pagination = get(".pagination");
const previous = get("#previous");
const next = get("#next");
const dialog = get("#photo-dialog");
const title = get("#photo-title");
const content = get("#photo-content");
const message = get("#photo-message");
const preview = get("#photo-preview");
const previewEmpty = get("#photo-preview-empty");
const metadata = get("#photo-metadata");
const topics = get("#photo-topics");
const archivedPath = get("#archive-path");
const archiveReason = get("#archive-reason");
const editTopic = get("#edit-topic");
const editAlbum = get("#edit-album");
const saveCategory = get("#save-category");
const currentAsset = get("#asset-current");
const original = get("#photo-original");
const verify = get("#verify-photo");
const verification = get("#verification-result");
const state = get("#photo-state");
const save = get("#save-state");
const reasons = get("#photo-reasons");
const sources = get("#photo-sources");
const ocr = get("#photo-ocr");
const ocrText = get("#photo-text");

let view = "all";
let page = 1;
let requestNumber = 0;
let searchTimer;
let active;
let lastAnalysis;
let tripOptions = "";
let archiveOptions = "";
let deviceOptions = "";
const dateFormat = new Intl.DateTimeFormat("zh-CN", { dateStyle: "medium" });

for (const [value, label] of Object.entries(assetNames)) {
  state.add(new Option(value ? label : "由 Agent 判断", value));
}

async function request(url, options = {}) {
  const response = await fetch(url, { cache: "no-store", signal: AbortSignal.timeout(45000), ...options });
  const data = await response.json().catch(() => null);
  if (!response.ok || !data) {
    const error = new Error(data?.error || "暂时无法访问电脑相册。请确认接收器仍在运行。");
    error.status = response.status;
    throw error;
  }
  return data;
}

function photoUrl(id, action = "") {
  return `/api/photo/${id}${action ? `/${action}` : ""}`;
}

function photoAction(id, action, body) {
  return request(photoUrl(id, action), { method: "POST", headers: { "X-LifeOS-Action": action }, body });
}

function imageElement(photo) {
  const box = document.createElement("span");
  box.className = "album-thumb";
  const placeholder = document.createElement("span");
  placeholder.textContent = photo.size === undefined ? "备份文件已移出" : "无法预览";
  if (photo.size !== undefined) {
    const image = document.createElement("img");
    image.alt = "";
    image.loading = "lazy";
    placeholder.hidden = true;
    image.addEventListener("error", () => {
      image.hidden = true;
      placeholder.hidden = false;
    });
    image.src = photoUrl(photo.id, "thumbnail");
    box.append(image);
  }
  box.append(placeholder);
  return box;
}

function photoCard(photo) {
  const item = document.createElement("li");
  const control = document.createElement("button");
  control.type = "button";
  control.className = "photo-card";
  const text = document.createElement("span");
  text.className = "photo-card-text";
  const name = document.createElement("span");
  name.className = "photo-card-name";
  name.textContent = photo.name;
  const status = document.createElement("span");
  status.className = "photo-card-status";
  const category = photo.archive ? [photo.archive.topic, photo.archive.album].filter(Boolean).join(" / ") : photoTopics(photo).join("、");
  const assetStatus = photo.state ? assetNames[photo.state] : photo.archive?.asset === "review" ? "待复核" : photo.candidate ? "待复查" : "未标记";
  status.textContent = [photo.device?.label, category, assetStatus].filter(Boolean).join(" · ");
  if (view === "candidates" && photo.reasons.length) {
    const reason = document.createElement("span");
    reason.className = "photo-card-reason";
    reason.textContent = photo.reasons[0];
    text.append(name, status, reason);
  } else {
    text.append(name, status);
  }
  control.append(imageElement(photo), text);
  control.addEventListener("click", () => openPhoto(photo));
  item.append(control);
  return item;
}

function photoTopics(photo) {
  const assigned = photo.topics || (photo.screenshot ? ["screenshot"] : []);
  if (assigned.length) return assigned.map((topic) => topicNames[topic]);
  if (photo.analysisStatus === "classified") return ["其他图片"];
  if (["missing", "unreadable"].includes(photo.analysisStatus)) return ["无法识别"];
  return ["待自动分类"];
}

function tripDates(start, end) {
  const first = start.slice(0, 10);
  const last = end.slice(0, 10);
  return first === last ? first : `${first} 至 ${last}`;
}

function renderTrips(trips) {
  const options = JSON.stringify(trips);
  if (options === tripOptions) return;
  tripOptions = options;
  const selected = trip.value;
  trip.replaceChildren(new Option("所有旅行候选", ""), ...trips.map((item) =>
    new Option(`${tripDates(item.started, item.ended)} · ${item.count} 张`, item.id)));
  if (trips.some((item) => item.id === selected)) trip.value = selected;
  else if (selected) resetPage();
}

function renderArchiveTopics(choices) {
  const serialized = JSON.stringify(choices);
  if (serialized === archiveOptions) return;
  archiveOptions = serialized;
  const selected = archiveTopic.value;
  archiveTopic.replaceChildren(new Option("全部类目", ""), ...choices.map((item) => new Option(item, item)));
  editTopic.replaceChildren(new Option("请选择类目", ""), ...choices.map((item) => new Option(item, item)));
  if (choices.includes(selected)) archiveTopic.value = selected;
  else if (selected) resetPage();
}

function renderDevices(choices) {
  const serialized = JSON.stringify(choices);
  if (serialized === deviceOptions) return;
  deviceOptions = serialized;
  const selected = device.value;
  device.replaceChildren(new Option("所有设备", ""), ...choices.map((item) => {
    const repeated = choices.some((other) => other.id !== item.id && other.label === item.label);
    return new Option(`${repeated ? item.folder : item.label} · ${item.count} 张`, item.id);
  }));
  if (choices.some((item) => item.id === selected)) device.value = selected;
  else if (selected) resetPage();
}

async function loadAlbum() {
  const sequence = ++requestNumber;
  const params = new URLSearchParams({ page, q: search.value, state: asset.value, kind: kind.value, trip: trip.value,
    topic: archiveTopic.value, device: device.value, view });
  try {
    const result = await request(`/api/library?${params}`);
    if (sequence !== requestNumber) return;
    const pageCount = Math.max(1, Math.ceil(result.total / result.pageSize));
    if (page > pageCount) {
      page = pageCount;
      loadAlbum();
      return;
    }
    allView.textContent = `全部照片 ${result.stats.total}`;
    candidateView.textContent = `清理候选 ${result.stats.candidates}`;
    itemCount.textContent = `当前显示 ${result.total} 张${view === "candidates" ? "候选" : "备份照片"}。`;
    empty.hidden = result.photos.length > 0;
    empty.textContent = !search.value && kind.value === "travel" && !result.trips?.length
      ? "暂未找到旅行候选。需要两张或更多带拍摄时间和 GPS 的照片，才能按时间和地点分组。"
      : search.value || kind.value || archiveTopic.value || device.value || asset.value !== "all" ? "没有符合条件的照片。" : view === "candidates"
      ? "目前没有清理候选。可以扫描截图文字，或在照片详情里手动标为待淘汰。"
      : "还没有备份照片。先回到电脑接收台，从安卓手机发送一批图片。";
    renderTrips(result.trips || []);
    renderArchiveTopics(result.archiveTopics || []);
    renderDevices(result.devices || []);
    grid.replaceChildren(...result.photos.filter((photo) => photo.size !== undefined).map(photoCard));
    pagination.hidden = pageCount <= 1;
    previous.disabled = page <= 1;
    next.disabled = page >= pageCount;
    get("#page-number").textContent = `${page} / ${pageCount}`;
  } catch (error) {
    if (sequence === requestNumber) itemCount.textContent = error.message;
  }
}

function showView(selected) {
  view = selected;
  allView.setAttribute("aria-pressed", String(view === "all"));
  candidateView.setAttribute("aria-pressed", String(view === "candidates"));
  resetPage();
}

function resetPage() {
  page = 1;
  loadAlbum();
}

function renderDetail(photo) {
  const available = photo.size !== undefined;
  const bits = [available ? "找到电脑备份，清理前可校验文件内容。" : "电脑备份文件已不在保存位置。"];
  if (photo.device) bits.push(`来自 ${photo.device.label}`);
  if (photo.taken) bits.push(`拍摄时间 ${photo.taken.replace("T", " ")}`);
  if (available) bits.push(`导入日期 ${dateFormat.format(photo.stored * 1000)}`);
  if (photo.hasLocation) bits.push("文件带有拍摄定位");
  metadata.textContent = bits.join(" · ");
  const classification = photoTopics(photo);
  if (photo.trip) classification.push(tripDates(photo.trip.start, photo.trip.end));
  const decision = photo.archive;
  topics.textContent = decision ? [decision.topic, decision.album, decision.tags.join("、")].filter(Boolean).join(" · ") : classification.join(" · ");
  archivedPath.hidden = !decision;
  archivedPath.textContent = decision?.path ? decision.path.replaceAll("/", "\\") : "正在等待写入分类文件夹。";
  const reasonText = decision?.reason
    || (decision?.asset === "review" ? "自动分类，待你确认。" : "");
  archiveReason.hidden = !reasonText;
  archiveReason.textContent = reasonText;
  editTopic.value = decision?.topic || "";
  editAlbum.value = decision?.album || "";
  saveCategory.disabled = true;
  currentAsset.textContent = photo.manualState ? `${assetNames[photo.manualState]} · 你已更正`
    : decision ? `${assetNames[photo.state] || "待复核"} · Agent 判断` : "等待 Agent 判断。";
  title.textContent = photo.name;
  if (available) {
    preview.hidden = false;
    previewEmpty.hidden = true;
    preview.src = photoUrl(photo.id, "thumbnail");
    original.href = photoUrl(photo.id, "original");
  } else {
    preview.hidden = true;
    previewEmpty.hidden = false;
    preview.removeAttribute("src");
    original.removeAttribute("href");
  }
  original.hidden = !available;
  verify.disabled = !available;
  ocr.disabled = !available;
  save.disabled = true;
  state.disabled = false;
  state.value = photo.manualState || "";
  reasons.replaceChildren(...photo.reasons.map((reason) => {
    const item = document.createElement("li");
    item.textContent = reason;
    return item;
  }));
  reasons.hidden = !photo.reasons.length;
  sources.hidden = photo.sources.length < 2;
  sources.textContent = `收到过的文件名 ${photo.sources.join("、")}`;
  ocrText.hidden = photo.ocrStatus !== "done";
  ocrText.textContent = photo.ocrText || "这张图里没有识别到文字。";
  active = photo;
  content.hidden = false;
}

async function refreshAnalysis() {
  try {
    const status = await request("/api/analysis", { signal: AbortSignal.timeout(5000) });
    if (status.model === "loading") analysisText.textContent = "正在加载本地分类模型…";
    else if (status.error) analysisText.textContent = "这批照片的自动分类暂未完成，重启接收器可继续。";
    else if (status.working) analysisText.textContent = `正在${status.model === "ready" ? "自动分类" : "读取照片信息"} ${status.processed} / ${status.total}。`;
    else if (status.model === "unavailable") analysisText.textContent = "本地图像模型未就绪。可运行 setup_classifier.py 安装，再重启接收器。";
    else if (status.skipped) analysisText.textContent = `自动分类已开启，本批有 ${status.skipped} 张无法读取。`;
    else analysisText.textContent = "自动分类已开启，新收到的照片会自动识别。";
    const archive = status.archive;
    if (!archive) archiveStatus.textContent = "重启接收器后可启用 Agent 文件归档。";
    else if (archive.status === "working") archiveStatus.textContent = `Agent 正在归档 ${archive.completed} / ${archive.total}。`;
    else if (archive.status === "unavailable") archiveStatus.textContent = "Agent 模型尚未就绪。可运行 local_archive_model.py 安装模型。";
    else if (archive.status === "error") archiveStatus.textContent = "Agent 未能启动，详情见接收窗口。";
    else if (archive.failed) archiveStatus.textContent = `Agent 已就绪，本批有 ${archive.failed} 张未归档。重启后可以重试。`;
    else archiveStatus.textContent = archive.status === "ready" ? "Agent 自动归档已开启。" : "正在连接归档 Agent…";
    const update = JSON.stringify(status);
    if (lastAnalysis !== update) {
      if (lastAnalysis !== undefined) loadAlbum();
      lastAnalysis = update;
    }
  } catch (error) {
    analysisText.textContent = error.status === 404 ? "重启接收器后可使用自动分类。" : "暂时无法读取自动分类状态。";
    if (error.status === 404) return;
  }
  setTimeout(refreshAnalysis, 2500);
}

async function openPhoto(photo) {
  active = photo;
  content.hidden = true;
  verification.textContent = "";
  message.textContent = "正在读取照片…";
  title.textContent = photo.name;
  dialog.showModal();
  try {
    const details = await request(photoUrl(photo.id));
    if (active !== photo) return;
    renderDetail(details);
    message.textContent = "";
  } catch (error) {
    if (active === photo) message.textContent = error.message;
  }
}

async function editPhoto(action, body, busy, success) {
  const selected = active;
  if (!selected) return;
  message.textContent = busy;
  [verify, ocr, save, state, saveCategory].forEach((control) => { control.disabled = true; });
  try {
    const result = await photoAction(selected.id, action, body);
    if (active === selected) {
      renderDetail(action === "verify" ? selected : result);
      message.textContent = "";
      if (action === "verify") {
        verification.textContent = result.matches ? "校验通过，与导入时的文件内容一致。" : "校验未通过，电脑文件已发生变化。";
      } else {
        message.textContent = success;
      }
    }
    if (action !== "verify") loadAlbum();
  } catch (error) {
    if (active === selected) {
      message.textContent = error.message;
      verify.disabled = ocr.disabled = selected.size === undefined;
      state.disabled = false;
      save.disabled = state.value === (selected.manualState || "");
      updateCategoryButton();
    }
  }
}

function updateCategoryButton() {
  const previous = active?.archive;
  saveCategory.disabled = !active || !editTopic.value.trim()
    || (editTopic.value.trim() === previous?.topic && editAlbum.value.trim() === (previous?.album || ""));
}

async function scanScreenshots() {
  scanButton.disabled = true;
  scanStatus.textContent = "正在查找尚未识别的截图…";
  try {
    const batch = await request(`/api/scan-queue?${new URLSearchParams({ device: device.value })}`);
    if (!batch.ids.length) {
      scanStatus.textContent = "没有新截图可扫描。其他图片可以在详情里手动识别。";
      return;
    }
    let failed = 0;
    for (const [index, id] of batch.ids.entries()) {
      scanStatus.textContent = `正在识别截图 ${index + 1} / ${batch.ids.length}`;
      try {
        await photoAction(id, "ocr");
      } catch {
        failed += 1;
      }
    }
    const remaining = batch.remaining - batch.ids.length;
    scanStatus.textContent = `已识别 ${batch.ids.length - failed} 张${failed ? `，${failed} 张未完成` : ""}${remaining ? `，另有 ${remaining} 张未扫描` : ""}。`;
    await loadAlbum();
  } catch (error) {
    scanStatus.textContent = error.message;
  } finally {
    scanButton.disabled = false;
  }
}

preview.addEventListener("error", () => { preview.hidden = true; previewEmpty.hidden = false; });
search.addEventListener("input", () => {
  clearTimeout(searchTimer);
  searchTimer = setTimeout(resetPage, 230);
});
kind.addEventListener("change", () => {
  tripLabel.hidden = kind.value !== "travel";
  trip.value = "";
  resetPage();
});
trip.addEventListener("change", resetPage);
device.addEventListener("change", () => {
  trip.value = "";
  resetPage();
});
archiveTopic.addEventListener("change", resetPage);
asset.addEventListener("change", resetPage);
allView.addEventListener("click", () => showView("all"));
candidateView.addEventListener("click", () => showView("candidates"));
get("#refresh").addEventListener("click", loadAlbum);
window.addEventListener("focus", loadAlbum);
previous.addEventListener("click", () => { page -= 1; loadAlbum(); });
next.addEventListener("click", () => { page += 1; loadAlbum(); });
scanButton.addEventListener("click", scanScreenshots);
openArchive.addEventListener("click", async () => {
  try {
    await request(`/api/open-archive?${new URLSearchParams({ device: device.value })}`, {
      method: "POST", headers: { "X-LifeOS-Action": "open-archive" },
    });
    scanStatus.textContent = "已在资源管理器打开分类相册。";
  } catch (error) {
    scanStatus.textContent = error.message;
  }
});
get("#close-photo").addEventListener("click", () => dialog.close());
dialog.addEventListener("close", () => { active = null; });
state.addEventListener("change", () => { save.disabled = !active || state.value === (active.manualState || ""); });
save.addEventListener("click", () => editPhoto("state", state.value, "正在保存资产状态…", "已保存资产状态。"));
editTopic.addEventListener("input", updateCategoryButton);
editAlbum.addEventListener("input", updateCategoryButton);
saveCategory.addEventListener("click", () => editPhoto("category", JSON.stringify({ topic: editTopic.value, album: editAlbum.value }),
  "正在保存归档分类…", "已保存分类，文件会移到相应目录。"));
ocr.addEventListener("click", () => editPhoto("ocr", undefined, "正在电脑上识别文字…", "已完成文字识别。"));
verify.addEventListener("click", () => editPhoto("verify", undefined, "正在校验备份文件…"));

loadAlbum();
refreshAnalysis();
