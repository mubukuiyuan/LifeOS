# LifeOS 照片接收与归档

Windows 本地照片接收与归档 MVP。手机和电脑连同一 Wi-Fi，手机打开网页上传照片；电脑端把原图放进 `原始备份`，再按七个一级类目复制一份到 `分类相册`。

## 现在能做什么

- 手机网页上传，4 位接收码，不经过云端
- 原图按设备保存，SHA-256 去重和校验
- 七类归档：人物与生活 / 学习与工作 / 游戏与娱乐 / 自然 / 购物与凭证 / 家居与物品 / 待整理
- 本地 Qwen3VL-2B（llama.cpp Vulkan）+ CLIP 做分类，全程离线
- SQLite 索引，网页里可按类目、设备、处理建议筛选，手动改类目
- 批量重分类脚本 `reclassify.py`，模型或提示词升级后可以重跑

## 快速开始

要求 Windows 10/11、Python 3.11+，建议有 N 卡（Vulkan 可用即可；没有也能跑，只是慢）。

```powershell
cd photo-transfer
pip install numpy
python setup_classifier.py      # 下载 CLIP ONNX 和分类运行时
python local_archive_model.py   # 下载 Qwen3VL-2B GGUF、mmproj 和 llama.cpp
python receiver.py
```

启动后终端会打印两个地址和一个 4 位接收码：

- 手机：`http://<电脑局域网 IP>:8765/`
- 电脑：`http://127.0.0.1:8765/`

手机和电脑必须连同一个 Wi-Fi。接收码每次启动随机生成。

## 数据放在哪

```
received/
  原始备份/设备 <ID>/          原图，不修改
  分类相册/设备 <ID>/<类目>/   归档副本
  .lifeos/index.sqlite3        SQLite 索引
```

`received/`、`.archive-agent/`、`.classifier/` 都已经在 `.gitignore` 里，不会进仓库。模型和照片合计约 2 GB，只留在本机。

## 分类与重分类

- 一级类目由本地 2B 模型判断；CLIP 只用来纠正明显的人物、宠物、风景和截图。
- 二级相册不是每张都建。只有匹配到已有相册、人工指定，或同一批里有多张网络学习图时才会建，避免 OCR 噪声生成大量目录。
- 改了模型、提示词或类目规则后，把 `photo_library.py` 里的 `CLASSIFIER_VERSION` 加 1，停服务后执行：

```powershell
python reclassify.py            # dry run，只打印
python reclassify.py --apply    # 真正移动归档副本
```

`reclassify.py` 只改索引和 `分类相册` 的副本，不动 `原始备份`。

## 换归档模型

归档用的模型由 `local_archive_model.py` 启动，默认是 Qwen3VL-2B。换模型不用改代码，设置三个环境变量再启动即可：

```powershell
$env:LIFEOS_MODEL="E:\LifeOS\photo-transfer\.archive-agent\Qwen3VL-4B-Instruct-Q4_K_M.gguf"
$env:LIFEOS_MMPROJ="E:\LifeOS\photo-transfer\.archive-agent\mmproj-Qwen3VL-4B-Instruct-Q8_0.gguf"
$env:LIFEOS_CTX="8192"        # 8B 或显存紧张时改成 4096
$env:LIFEOS_GPU_LAYERS="99"   # 显存不够时改成 20，或 0 走 CPU
python receiver.py
```

4B 的文件可以从镜像下载（约 2.5 GB + 0.45 GB）：

```powershell
curl.exe -L "https://hf-mirror.com/Qwen/Qwen3-VL-4B-Instruct-GGUF/resolve/main/Qwen3VL-4B-Instruct-Q4_K_M.gguf?download=true" -o .archive-agent\Qwen3VL-4B-Instruct-Q4_K_M.gguf
curl.exe -L "https://hf-mirror.com/Qwen/Qwen3-VL-4B-Instruct-GGUF/resolve/main/mmproj-Qwen3VL-4B-Instruct-Q8_0.gguf?download=true" -o .archive-agent\mmproj-Qwen3VL-4B-Instruct-Q8_0.gguf
```

换模型后把 `photo_library.py` 里的 `CLASSIFIER_VERSION` 加 1，停服务，先跑 `python reclassify.py` 看前几张的新旧对比，确认没问题再 `--apply`。只比较模型本身时加 `--raw`，绕过截图/连拍偏好，否则截图会保留旧类目，看起来像模型没变。RTX 4060 Laptop 8G 建议先试 4B Q4；8B 的 Q4 加 mmproj 约 6 GB，Windows 桌面还要占显存，容易爆，必要时用 Q3_K_M 或降低 `LIFEOS_GPU_LAYERS`。

## 清理旧索引

在手机或资源管理器里删掉照片后，索引里可能留下原件和归档都不存在的旧记录。`cleanup.py` 只删这些记录，不会删除磁盘上的照片；有原件但归档副本丢失的，会按原分类补回副本。

```powershell
python cleanup.py            # dry run，只打印
python cleanup.py --apply    # 备份索引后清理
```

## 已知限制

- 2B 模型仍会把食物、部分截图判错；所有自动结果都标为“待复核”，需要人工确认。
- 目前只在 Windows 上验证过，依赖 PowerShell/Windows OCR 和 llama.cpp Vulkan 包。
- 局域网 HTTP + 4 位码，适合家里/宿舍，不适合暴露到公网。
- 还没有删除、撤销、隔离区 UI；删文件后需要运行 `cleanup.py` 清索引。
- 没有安装包和自动更新，当前按源码运行。

## 目录

```
receiver.py            HTTP 接收、上传、网页 API
photo_library.py       SQLite 索引、类目映射、相册规则
photo_analysis.py      CLIP 分类和元数据
archive_agent.py       模型调用、归档复制、后台 worker
local_archive_model.py Qwen3VL-2B / llama.cpp 安装与启动
setup_classifier.py    CLIP ONNX 与运行时安装
reclassify.py          旧库批量重分类
cleanup.py             清理无原件、无归档的旧索引记录
web/                   手机上传页和电脑相册页
```
