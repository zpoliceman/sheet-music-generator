# 弦页制谱

弦页制谱把你提供的录音和 TXT 歌词整理成吉他伴奏六线谱与人声简谱。你可以在网页按小节试听右手弹法，然后保存整曲，导出 PDF 或整套 JPG。

## 当前源码的吉他编配与试听

程序按乐段选择常用右手节奏，在连续乐句中保持主型稳定，并在合适的高潮段落使用扫弦。前奏、间奏和尾奏可以采用纯扫弦，也可以在旋律中加入击弦（H）、勾弦（P）和滑弦（S）。两条打印流程与试听使用同一份演奏动作。

## Windows 已发布版本 v1.0.5

1. 从[正式发布页](https://github.com/zpoliceman/sheet-music-generator/releases/tag/v1.0.5)下载 `sheet-music-generator-v1.0.5-win64.zip` 并完整解压。根目录有 `弦页制谱.exe` 和 `程序` 文件夹。
2. 根据[Windows 使用说明](程序/desktop/README.md)在 `程序` 文件夹内准备 Python、外部音频工具、模型及打印环境。本地模式使用 `-LocalOnly`。首次下载模型时请保持联网。
3. 双击 `弦页制谱.exe`，选择自己的音源和歌词，点击“一键生成曲谱”。成功后在手型网页选择小节、试听并保存整曲。已有工程可按使用说明直接打开。

## 服务器出谱与 Windows 接收

在已配置 Python、音频模型、Chromium、中文字体及 PDF 工具的 Linux 服务器上运行以下命令。Python 环境位于 `程序/.venv-gpu`，网页打印环境位于 `程序/HTML/.venv`。将示例中的文件名替换为你自己的输入文件。

```sh
程序/.venv-gpu/bin/python 服务器制谱.py "/path/to/audio.flac" "/path/to/lyrics.txt"
```

当前源码为每首歌导出吉他弹唱谱、人声简谱、吉他演奏 MIDI 和四条 MP3 音轨（吉他、原曲伴奏、原唱和单人声）。成品和索引位于服务器的 `主机回传`。在 Windows 项目根目录打开 PowerShell 7，使用已配置好密钥的 OpenSSH 主机别名和服务器实际目录，按需接收一次。

```powershell
pwsh -File .\接收乐谱.ps1 -Server my-score-host -RemoteDirectory "/path/to/project/主机回传"
```

接收后双击 `全部乐谱.html`。同一首的吉他谱和人声谱各有一个固定入口，内容相同的文件直接复用。右手网页点击「保存 PDF」或「全部保存」即可更新这首歌已登记的本机吉他谱。

[各版本的变化](CHANGELOG.md) · [网页使用说明](程序/HTML/README.md)
