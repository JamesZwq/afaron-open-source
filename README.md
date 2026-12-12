# Afaron: open-source components

[Afaron](https://afaron.com) is a Mac app by Holocore Pty Ltd that turns the Claude Code and Codex sessions on your Mac into a chat app for your phone, tablet or any browser. Afaron itself is not open source. This repository holds the parts it ships that are open source, and the sources that the licences of its components ask to be offered.

[中文说明](README.zh-CN.md)

## What is here (Afaron 0.1.22)

| Path | What | Licence |
| --- | --- | --- |
| `tools/screen/screen.py`, `tools/screen/ocr.swift`, `tools/apps/profiles/seat.py` | The screen helper and its text recognition. In the app at `Contents/Resources/runtime/screen/screen.py`, `…/screen/screen-ocr` (built from `ocr.swift`) and `Contents/Resources/runtime/apps/profiles/seat.py`. | GPL-3.0-or-later ([`tools/screen/COPYING`](tools/screen/COPYING)) |
| `scripts/build-screen-tools.mjs`, `runtime-build.json` | How the screen helper's Python runtime is built, and the exact inputs of that build. | GPL-3.0-or-later |
| `scripts/build-voice-tools.mjs`, `voice-NOTICE.txt` | How the FFmpeg in the app is built from its source, and its notice. | FFmpeg: LGPL-2.1-or-later |
| `web-push/` | web-push, as shipped. | MPL-2.0 ([`web-push/LICENSE`](web-push/LICENSE)) |
| [`UPSTREAM.md`](UPSTREAM.md) | Every upstream source archive of this version, with its origin and SHA-256. | each its own |
| [`NOTICES/THIRD-PARTY-LICENSES-0.1.22.txt`](NOTICES/THIRD-PARTY-LICENSES-0.1.22.txt) | The app's complete open-source notices. | |
| `manifest.json` | The list of every file in the source bundle, with SHA-256. | |

## The complete corresponding source

The [v0.1.22 release](https://github.com/JamesZwq/afaron-open-source/releases/tag/v0.1.22) has one file, `webssh-0.1.22-third-party-source.tar` (SHA-256 `fdb9c335a20dbf272034aef1eece881e37c23608ec711b7e931a361e5d4dbccc`): these files together with the upstream archives listed in `UPSTREAM.md`. It is the file the app's own notices name, and the same file is also served at https://relay.wenqian.dev/v1/source/webssh-0.1.22-third-party-source.tar.

"webssh" is Afaron's earlier name; file names keep it so that existing installs and links go on working.

## Not affiliated

Claude Code is a product of Anthropic and Codex is a product of OpenAI. Afaron is not affiliated with or endorsed by either.
