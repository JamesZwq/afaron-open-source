# Afaron：开源部分

[Afaron](https://afaron.com/zh/) 是 Holocore Pty Ltd 开发的 Mac 应用：把你 Mac 上的 Claude Code 和 Codex 会话，变成手机、平板或任何浏览器里的聊天应用。Afaron 本身不开源。这个仓库放的是它所带的开源部分，以及它所用组件的许可证要求提供的源代码。

[English](README.md)

## 这里有什么（Afaron 0.1.19）

| 路径 | 是什么 | 许可证 |
| --- | --- | --- |
| `tools/screen/screen.py`、`tools/screen/ocr.swift`、`tools/apps/profiles/seat.py` | 屏幕助手和它的文字识别。在应用里的位置是 `Contents/Resources/runtime/screen/screen.py`、`…/screen/screen-ocr`（由 `ocr.swift` 编译）和 `Contents/Resources/runtime/apps/profiles/seat.py`。 | GPL-3.0-or-later（[`tools/screen/COPYING`](tools/screen/COPYING)） |
| `scripts/build-screen-tools.mjs`、`runtime-build.json` | 屏幕助手的 Python 运行环境怎么构建，以及这次构建的全部输入。 | GPL-3.0-or-later |
| `scripts/build-voice-tools.mjs`、`voice-NOTICE.txt` | 应用里的 FFmpeg 怎么从源代码构建，以及它的声明。 | FFmpeg：LGPL-2.1-or-later |
| `web-push/` | web-push，原样随应用发布。 | MPL-2.0（[`web-push/LICENSE`](web-push/LICENSE)） |
| [`UPSTREAM.md`](UPSTREAM.md) | 这个版本用到的每个上游源码包，附来源和 SHA-256。 | 各自的许可证 |
| [`NOTICES/THIRD-PARTY-LICENSES-0.1.19.txt`](NOTICES/THIRD-PARTY-LICENSES-0.1.19.txt) | 应用完整的开源许可声明。 | |
| `manifest.json` | 源码包里每个文件的清单，附 SHA-256。 | |

## 完整的对应源代码

[v0.1.19 发布页](https://github.com/JamesZwq/afaron-open-source/releases/tag/v0.1.19)附有一个文件 `webssh-0.1.19-third-party-source.tar`（SHA-256 `ff2780304ffe261f4a608f42050518c9d13b36fb73f1ecd7735358acbc73667b`）：就是这里的文件，加上 `UPSTREAM.md` 列出的上游源码包。应用自己的许可声明指向的就是这个文件，https://relay.wenqian.dev/v1/source/webssh-0.1.19-third-party-source.tar 上也是同一个文件。

“webssh”是 Afaron 以前的名字；文件名里保留它，是为了已经装好的应用和已有的链接继续能用。

## 无隶属关系

Claude Code 是 Anthropic 的产品，Codex 是 OpenAI 的产品；Afaron 与两者均无隶属或背书关系。
