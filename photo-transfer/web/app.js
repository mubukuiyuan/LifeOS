"use strict";

const form = document.querySelector("#transfer");
const code = document.querySelector("#code");
const deviceName = document.querySelector("#device-name");
const deviceHint = document.querySelector("#device-hint");
const pickers = [document.querySelector("#gallery"), document.querySelector("#files")];
const selection = document.querySelector("#selection");
const send = document.querySelector("#send");
const retry = document.querySelector("#retry");
const results = document.querySelector("#results");
const summary = document.querySelector("#summary");
const progress = document.querySelector("#progress");
const queueList = document.querySelector("#queue");

let queue = [];
let transferring = false;

function currentDevice() {
  try {
    const saved = localStorage.getItem("lifeos-device-id");
    if (/^[0-9a-f]{32}$/.test(saved || "")) return saved;
  } catch {
    // The current tab can still upload when browser storage is disabled.
  }
  const bytes = crypto.getRandomValues(new Uint8Array(16));
  const id = Array.from(bytes, (byte) => byte.toString(16).padStart(2, "0")).join("");
  try { localStorage.setItem("lifeos-device-id", id); } catch {}
  return id;
}

const device = currentDevice();
const defaultDeviceName = `设备 ${device.slice(-6).toUpperCase()}`;
deviceName.value = defaultDeviceName;
try { deviceName.value = localStorage.getItem("lifeos-device-name") || defaultDeviceName; } catch {}

fetch("/api/transfer-info", { cache: "no-store" }).then(async (response) => {
  const info = response.ok ? await response.json() : {};
  if (info.pinLength !== 4) {
    code.pattern = "[0-9a-fA-F]{8}";
    code.maxLength = 8;
    code.inputMode = "text";
    code.placeholder = "旧版 8 位接收码";
  }
  if (!info.deviceFolders) {
    deviceHint.textContent = "电脑端需要重开接收器，才能按设备保存。";
  }
}).catch(() => {});

function addPhotos(files) {
  if (!files.length) return;
  queue = [...files].map((file) => ({ file, state: "waiting", detail: "" }));
  selection.textContent = `已选 ${queue.length} 张。再次选图会替换这批。`;
  send.disabled = false;
  retry.hidden = true;
  results.hidden = false;
  summary.textContent = "等待发送。";
  queueList.replaceChildren();
  for (const photo of queue) {
    const row = document.createElement("li");
    const name = document.createElement("span");
    name.textContent = photo.file.name;
    photo.label = document.createElement("span");
    photo.label.className = "file-state";
    photo.note = document.createElement("span");
    photo.note.className = "file-detail";
    row.append(name, photo.label, photo.note);
    queueList.append(row);
    showState(photo, "waiting", "待发送");
  }
}

function showState(photo, state, label, detail = "") {
  photo.state = state;
  photo.label.dataset.state = state;
  photo.label.textContent = label;
  photo.note.textContent = detail;
  photo.note.hidden = !detail;
}

function upload(file, pin, label) {
  return new Promise((resolve, reject) => {
    const request = new XMLHttpRequest();
    request.upload.addEventListener("progress", (event) => {
      if (event.lengthComputable) progress.value = event.loaded / event.total * 100;
    });
    request.open("POST", "/upload");
    request.timeout = 300_000;
    request.responseType = "json";
    request.setRequestHeader("Content-Type", "application/octet-stream");
    request.setRequestHeader("X-LifeOS-Code", pin);
    request.setRequestHeader("X-Photo-Name", encodeURIComponent(file.name));
    request.setRequestHeader("X-LifeOS-Device", device);
    request.setRequestHeader("X-LifeOS-Device-Name", encodeURIComponent(label));
    request.addEventListener("load", () => {
      const result = request.response;
      if (request.status === 201 && result?.status === "saved" || request.status === 200 && result?.status === "duplicate") {
        resolve(result);
        return;
      }
      const error = new Error(result?.error ?? "电脑未确认接收，请重试。");
      error.status = request.status;
      reject(error);
    });
    request.addEventListener("error", () => reject(new Error("连接中断，请确认电脑接收窗口仍在运行。")));
    request.addEventListener("timeout", () => reject(new Error("传输超时，请重试。")));
    request.send(file);
  });
}

async function transfer(photos) {
  if (transferring || !photos.length || !form.reportValidity()) return;
  const pin = code.value;
  const label = deviceName.value.trim() || defaultDeviceName;
  deviceName.value = label;
  try { localStorage.setItem("lifeos-device-name", label); } catch {}
  transferring = true;
  code.disabled = true;
  deviceName.disabled = true;
  send.disabled = true;
  retry.hidden = true;
  progress.hidden = false;
  for (const picker of pickers) picker.disabled = true;

  let blocked = false;
  try {
    for (const [index, photo] of photos.entries()) {
      if (blocked) {
        showState(photo, "error", "未发送", "确认接收码后可以继续发送。");
        continue;
      }
      progress.value = 0;
      summary.textContent = `正在传输 ${index + 1} / ${photos.length}`;
      showState(photo, "uploading", "发送中");
      try {
        const result = await upload(photo.file, pin, label);
        if (result.status === "saved") {
          showState(photo, "saved", "已保存", result.name !== photo.file.name ? `保存为 ${result.name}` : "");
        } else {
          showState(photo, "duplicate", "内容已存在", result.name !== photo.file.name ? `已存为 ${result.name}` : "");
        }
      } catch (error) {
        showState(photo, "error", "未完成", error.message);
        blocked = error.status === 403 || error.status === 429;
      }
    }
  } finally {
    transferring = false;
    code.disabled = false;
    deviceName.disabled = false;
    for (const picker of pickers) picker.disabled = false;
    progress.hidden = true;
    const saved = queue.filter((photo) => photo.state === "saved").length;
    const duplicates = queue.filter((photo) => photo.state === "duplicate").length;
    const failed = queue.filter((photo) => photo.state === "error").length;
    summary.textContent = `已保存 ${saved} 张，重复 ${duplicates} 张，未完成 ${failed} 张。`;
    retry.hidden = failed === 0;
  }
}

for (const picker of pickers) {
  picker.addEventListener("change", () => {
    addPhotos(picker.files);
    picker.value = "";
  });
}
form.addEventListener("submit", (event) => {
  event.preventDefault();
  transfer(queue.filter((photo) => photo.state === "waiting"));
});
retry.addEventListener("click", () => transfer(queue.filter((photo) => photo.state === "error")));
