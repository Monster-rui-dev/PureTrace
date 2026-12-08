<div align="center">

<img src="src/static/logo.png" alt="净痕 Studio" width="88" />

# 净痕 Studio · PureTrace

**本地离线多模态痕迹净化与文件处理桌面工作站（Windows）**

[![Version](https://img.shields.io/badge/version-v4.0.0-2dd4bf.svg)](https://github.com/Monster-rui-dev/PureTrace/releases)
[![Python](https://img.shields.io/badge/python-3.11%2B-3776ab.svg)](https://www.python.org/)
[![Platform](https://img.shields.io/badge/platform-Windows%2010%2F11-0078d4.svg)](#)
[![License](https://img.shields.io/badge/license-MIT-34d399.svg)](LICENSE)

*100% 本地处理 · 默认零数据上传 · 永不覆盖原文件 · 单文件免安装*

[下载 Windows 独立版 (.exe)](https://github.com/Monster-rui-dev/PureTrace/releases) · [功能一览](#核心功能) · [界面预览](#界面预览) · [源码运行与打包](#源码运行与自行打包)

</div>

---

## 核心功能

| 工作台 | 主要能力 |
| :--- | :--- |
| **文本去痕迹 Pro** | 清除零宽不可见水印；按 4 种文体（学术 / 公文 / 自媒体 / 通用）执行模板词替换、标点修复、句长与段落起伏（burstiness）重构与 8 维度 AI 痕迹打分；支持接入本机 **Ollama / LM Studio** 或 DeepSeek / OpenAI 兼容接口进行 **AI 语义精修**，自动核对数字、年份与引用 `[1]` 保真度。 |
| **图片去痕迹 Pro** | **元数据深度透视（X-Ray）**：解码 EXIF 设备/时间、高危 GPS 定位、Stable Diffusion / ComfyUI 提示词与 C2PA / 平台指纹；**可见水印擦除与打码**：交互式画笔、矩形框选、一键四角角标框选，内置纯 NumPy 多尺度纹理修补（Patch）与平滑扩散、马赛克、高斯模糊；5 档多层隐写对抗与防查重；**左右卷帘对比 + ×20 差异热力图 + PSNR/SSIM**；支持 JPG / PNG / WebP / **AVIF / TIFF / BMP / GIF** 互转、长边缩放与目标 KB 二分压缩。 |
| **音视频去痕迹** | 自动发现或手动配置本机 **FFmpeg**，支持 MP4 / MOV / MKV / WebM / AVI / MP3 / WAV / FLAC / M4A / OGG；流与容器元数据体检（含 C2PA / AI 生成器检测），提供**秒级无损清元数据重封装**与**深度抗隐写重编码**（支持剥离音轨静音、音频微扰去隐写）。 |
| **文档去指纹 Pro** | **PDF 双引擎**：`pypdf` 结构级深度重建（清除压缩流、增量历史、XMP、批注作者与 PDF 内嵌 JPEG 元数据）+ 等长字节覆写兼容模式；**Office（.docx / .xlsx / .pptx）** 清除作者、公司、生成器、修订/批注作者、ZIP 时间戳与内嵌图片元数据。 |
| **代码与网页去痕迹** | 覆盖 100+ 扩展名与全主流编程语言词法扫描，清理 AI 横幅/模板/复读注释、网页 AI 平台指纹（generator / `data-*` / `utm_source`）、内嵌 Base64 图片元数据，支持 C 系/JS 局部变量安全缩名与网页实时预览。 |
| **批量工作台 Pro** | 支持多文件拖放与 **整文件夹递归扫描（按原目录结构镜像输出）**；内置「论文终稿交付 / 自媒体图文发布 / 代码项目交付」3 套一键预设、剪贴板一键净化与 HTML 净化报告导出。 |
| **解锁与强删 Pro + 自定义词表** | Windows 顽固文件诊断、Restart Manager 查占用进程、提权修复 ACL 与所有者、处理 OneDrive 云占位符、**3 遍随机覆写安全粉碎（防数据恢复）**；支持可视化编辑与热重载个人自定义正则词表。 |

---

## 界面预览

### 图片去痕迹 Pro（元数据透视 · 可见水印涂抹修补 · 卷帘与热力图）
![图片去痕迹 Pro](docs/screenshots/image-pro.png)

### 音视频去痕迹（FFmpeg 无损重封装 & 深度抗隐写）
![音视频去痕迹](docs/screenshots/av-studio.png)

### 批量工作台 Pro（文件夹递归镜像 · 一键场景预设 · 剪贴板净化）
![批量工作台 Pro](docs/screenshots/batch-pro.png)

---

## 快速开始

### 方式一：直接下载单文件独立版（推荐）
前往 [Releases 页面](https://github.com/Monster-rui-dev/PureTrace/releases) 下载最新 `净痕Studio_v4.0.0.exe`，双击即用，无需安装 Python。

- **音视频功能**：若本机已安装 `ffmpeg`（已加入环境变量 PATH，或在「设置 → FFmpeg 音视频引擎」手动指定 `ffmpeg.exe` 路径），即可直接使用。
- **AI 语义精修（可选）**：在右上角「设置 → AI 语义精修接口」选择本地 Ollama / LM Studio 或填写自己的 OpenAI 兼容 API Key 即可启用。

---

## 源码运行与自行打包

### 1. 环境准备（Windows 10 / 11，Python 3.11+）
```bash
git clone https://github.com/Monster-rui-dev/PureTrace.git
cd PureTrace
pip install -r requirements.txt
```

### 2. 直接源码运行
```bash
# 原生桌面窗口模式（WebView2）
python src/gui.py

# 仅启动本地 Web 服务（在浏览器打开）
python src/gui.py --browser

# 命令行模式示例
python src/deai.py --version
python src/deai.py score src/samples/ai_sample.txt
```

### 3. 打包为单文件 `.exe`
Windows 下直接运行根目录脚本：
```bat
build_exe.bat
```
构建产物将输出至 `release/净痕Studio_v4.0.0.exe`。

---

## 路线图（Roadmap）

- [x] **v4.0.0**：干净源码重构 + 图片 Pro（X-Ray 透视 / 涂抹去水印 / 卷帘与热力图 / AVIF）+ 音视频 FFmpeg + 深度 PDF（pypdf）+ 大模型双引擎 + 文件夹递归批量 + 3 遍覆写安全粉碎
- [ ] **v4.1**：可选外置 **LaMa ONNX** 复杂背景 AI 无痕去水印模型 + 苹果 **HEIC** 图片支持
- [ ] **v4.2**：系统托盘常驻 + 全局快捷键静默净化剪贴板 + Windows 右键菜单集成 + 热文件夹监控
- [ ] **v4.3**：GitHub Actions 自动构建与 Release 签名发布

---

## 免责声明与合规说明

本工具旨在用于**个人隐私元数据清理（如分享照片前擦除 GPS 定位与相机序列号）、合规文档归档脱敏、文本润色辅助与系统顽固文件维护**。请严格遵守所在地区法律法规、平台规范与学术诚信要求，切勿用于学术不端、侵犯他人知识产权或非法去除受版权保护作品的合法标识。因违规使用产生的任何后果由使用者自行承担。

## 开源许可

本项目基于 [MIT License](LICENSE) 开源。
