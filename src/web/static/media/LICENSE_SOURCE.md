# Mino 登录页海浪动态背景素材许可与转码说明

## 1. 原始素材与开源许可查证

- **文件标题**：`File:Ocean surface waves 02.ogv`
- **权威来源页面**：`https://commons.wikimedia.org/wiki/File:Ocean_surface_waves_02.ogv`
- **原始媒体直链**：`https://upload.wikimedia.org/wikipedia/commons/9/9b/Ocean_surface_waves_02.ogv`
- **查证许可类型**：**CC0 1.0 Universal (CC0 1.0) Public Domain Dedication**（公有领域奉献）
- **许可协议链接**：`https://creativecommons.org/publicdomain/zero/1.0/deed.en`（Wikimedia Commons API `extmetadata.LicenseShortName = "CC0"`）
- **开源再分发合规性**：**100% 兼容任意开源协议（含 MIT / Apache-2.0 等）及商用/非商用再分发，无强制署名负担，无水印，无第三方肖像或商标元素**。
- **原始规格**：`1920×1080`、Theora (`ogv`)、`25 fps`、`20.96s`、`61.6 MB`。

## 2. 转码产出与参数

使用本机 `ffmpeg 8.1.1` 截取原视频最平稳的海岸海浪片段（`7.0s .. 20.5s`），并执行 `1.5s` 交叉淡入淡出无缝循环（输出末帧与首帧数学重合），去除全部音轨，生成以下两份离线资产：

1. **`shore.mp4`**
   - 规格：`1280×720`、H.264 (`libx264`, High@L4.0)、`yuv420p`、`24 fps`、`12.00s`、`-an`（无音轨）、`-movflags +faststart`
   - 滤镜链：`scale=1280:720:flags=lanczos,hqdn3d=1.5:1.5:4:4,eq=brightness=0.035:contrast=1.06:saturation=1.08,fps=24` + `xfade=transition=fade:duration=1.5:offset=10.5`
   - 码控：`-preset slow -crf 26 -maxrate 2400k -bufsize 4800k -g 48 -keyint_min 24`
   - 文件大小：`3.5 MiB`（`3,708,215` 字节）
   - SHA-256：`a66a65f9c4f1f98ca8223ad850b03c8556a7fba15e89422d85f084600c0887b6`

2. **`shore-poster.jpg`**
   - 规格：`1280×720` JPEG（取自 `shore.mp4` 第 1 帧，确保封面到视频首帧零跳变，供首帧秒显、`prefers-reduced-motion` 及视频降级使用）
   - 文件大小：`62 KiB`
   - SHA-256：`59912073108ba6e67b05126548ff674ab298385f482b4da3501e114a1020a8db`
