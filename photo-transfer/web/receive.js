"use strict";

const state = document.querySelector("#connection-state");
const addresses = document.querySelector("#phone-addresses");
const receiverCode = document.querySelector("#receiver-code");
const copyCode = document.querySelector("#copy-code");
const folderPath = document.querySelector("#folder-path");
const openFolder = document.querySelector("#open-folder");
const actionMessage = document.querySelector("#action-message");
const photoCount = document.querySelector("#photo-count");
const emptyPhotos = document.querySelector("#empty-photos");
const recentPhotos = document.querySelector("#recent-photos");
const libraryLink = document.querySelector("#library-link");
const photoTime = new Intl.DateTimeFormat("zh-CN", { dateStyle: "short", timeStyle: "short" });
let lastStatus;

async function copy(text, description) {
  try {
    await navigator.clipboard.writeText(text);
    actionMessage.textContent = `已复制${description}。`;
  } catch {
    actionMessage.textContent = `无法自动复制，请手动选中${description}。`;
  }
}

function renderAddresses(urls) {
  addresses.replaceChildren();
  if (!urls.length) {
    const item = document.createElement("li");
    item.textContent = "未找到局域网地址。连接 Wi-Fi 后重启接收器。";
    addresses.append(item);
    return;
  }
  for (const url of urls) {
    const item = document.createElement("li");
    item.className = "value-row";
    const address = document.createElement("code");
    address.textContent = url;
    const button = document.createElement("button");
    button.className = "secondary compact";
    button.type = "button";
    button.textContent = "复制地址";
    button.addEventListener("click", () => copy(url, "地址"));
    item.append(address, button);
    addresses.append(item);
  }
}

function fileSize(size) {
  if (size >= 1024 * 1024) return `${(size / (1024 * 1024)).toFixed(1)} MB`;
  if (size >= 1024) return `${(size / 1024).toFixed(1)} KB`;
  return `${size} B`;
}

function renderPhotos(photos, total) {
  photoCount.textContent = `已接收 ${total} 张`;
  emptyPhotos.textContent = "还没有收到照片。用手机发送第一批后，照片会出现在这里。";
  emptyPhotos.hidden = photos.length > 0;
  recentPhotos.hidden = photos.length === 0;
  recentPhotos.replaceChildren();
  for (const photo of photos) {
    const item = document.createElement("li");
    const name = document.createElement("span");
    name.textContent = photo.name;
    const details = document.createElement("span");
    details.className = "photo-details";
    const fileDetails = photo.size === undefined
      ? "文件已不在保存位置"
      : `${fileSize(photo.size)} · ${photoTime.format(photo.modified * 1000)}`;
    details.textContent = [photo.device, fileDetails].filter(Boolean).join(" · ");
    item.append(name, details);
    recentPhotos.append(item);
  }
}

async function refreshStatus() {
  try {
    const response = await fetch("/api/receiver", { cache: "no-store", signal: AbortSignal.timeout(5000) });
    if (!response.ok) throw new Error("receiver unavailable");
    const status = await response.json();
    libraryLink.hidden = status.library !== true;
    if (!lastStatus || status.urls.join() !== lastStatus.urls.join()) renderAddresses(status.urls);
    if (!lastStatus || status.total !== lastStatus.total || JSON.stringify(status.photos) !== JSON.stringify(lastStatus.photos)) {
      renderPhotos(status.photos, status.total);
    }
    receiverCode.textContent = status.code;
    folderPath.textContent = status.folder;
    copyCode.disabled = false;
    openFolder.disabled = false;
    state.textContent = "接收中";
    state.dataset.connected = "true";
    lastStatus = status;
  } catch {
    copyCode.disabled = true;
    openFolder.disabled = true;
    state.textContent = "接收器暂不可用";
    state.dataset.connected = "false";
  } finally {
    setTimeout(refreshStatus, 2000);
  }
}

copyCode.addEventListener("click", () => copy(receiverCode.textContent, "接收码"));
openFolder.addEventListener("click", async () => {
  try {
    const response = await fetch("/api/open-folder", { method: "POST", headers: { "X-LifeOS-Action": "open-folder" } });
    if (!response.ok) throw new Error("folder unavailable");
    actionMessage.textContent = "已在资源管理器打开保存位置。";
  } catch {
    actionMessage.textContent = "无法打开文件夹。请将保存位置复制到资源管理器。";
  }
});

refreshStatus();
