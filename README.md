# Codex Video Debugger

本地视频故障诊断 Skill。传统算法扫描全部帧，Codex 只按需理解视觉证据。

## 安装

需要 Python 3.10+、FFmpeg / FFprobe 5.1+（均在 PATH 中）。

```bash
git clone https://github.com/i-zrhe2016/codex-video-debugger.git
cd codex-video-debugger
python -m pip install -r requirements.txt
```

将整个仓库复制到项目的 `.agents/skills/video-debug/` 或用户目录 `~/.agents/skills/video-debug/`，确保该目录直接包含 SKILL.md 与 scripts/。使用运行 Codex 时可访问的同一个 Python 环境安装依赖。

在 Codex 中输入：

```text
$video-debug /absolute/path/bug.mp4
分析异常，定位根因并修复。
```

## CLI

```bash
python scripts/cli.py analyze bug.mp4
python scripts/cli.py overview VIDEO_ID
python scripts/cli.py events VIDEO_ID
python scripts/cli.py seek VIDEO_ID --time 12.5
python scripts/cli.py scan VIDEO_ID --start 12 --end 14 --fps 15
python scripts/cli.py clean VIDEO_ID
```

时间单位为秒，相对于首个展示帧。省略 scan 的 --fps 将返回区间内的全部原始帧（每次最多 240 张）。analyze 默认最多 24 张概览图片，可通过 --budget 修改（1–64）。

输出为 JSON；图片保存在本地并返回绝对路径。缓存默认位于 ~/.cache/video-debug，可通过 VIDEO_DEBUG_CACHE 或全局 --cache 参数指定。缓存依据文件内容哈希、版本和概览预算生成 ID。若源文件被移动，重新执行 analyze 即可关联新路径。

## 设计

- FFprobe 提取真实展示时间戳，兼容可变帧率。
- FFmpeg 流式解码，低分辨率灰度扫描；原始分辨率按需抽帧。
- 帧差、局部变化、黑屏、冻结和闪烁启发式检测；时间覆盖与异常候选共同决定关键帧。
- 原始视频无需上传到额外服务；模型接收的图片仍可能离开本机。

局限：静态画面不一定冻结；正常操作也可能触发事件。细微颜色变化、音频异常和未被录制的帧可能无法发现。当前采用全帧低分辨率扫描和顺序解码，长视频需要更多时间。每个缓存 ID 不建议并发写入。仅支持 V1，无 MCP、OCR、语音识别、数据库或 Web 服务。

## 测试

```bash
python -m unittest discover -s tests -v
```

集成测试使用 FFmpeg 生成恒定帧率和可变帧率的合成故障视频，并验证中文及空格路径、实际画面像素、时间戳映射和缓存，不依赖真实用户录屏。GitHub Actions 在 Linux、Windows 和 macOS 上运行测试。
