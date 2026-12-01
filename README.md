# 弦页制谱 v1.0.5

弦页制谱把你提供的录音和 TXT 歌词整理成吉他伴奏六线谱与人声简谱。你可以在网页按小节试听右手弹法，然后保存整曲，导出 PDF 或整套 JPG。

## Windows 开始使用

1. 从[正式发布页](https://github.com/zpoliceman/sheet-music-generator/releases/tag/v1.0.5)下载 `sheet-music-generator-v1.0.5-win64.zip` 并完整解压。根目录有 `弦页制谱.exe` 和 `程序` 文件夹。
2. 根据[Windows 使用说明](程序/desktop/README.md)在 `程序` 文件夹内准备 Python、外部音频工具、模型及打印环境。本地模式使用 `-LocalOnly`。首次下载模型时请保持联网。
3. 双击 `弦页制谱.exe`，选择自己的音源和歌词，点击“一键生成曲谱”。成功后在手型网页选择小节、试听并保存整曲。已有工程可按使用说明直接打开。

## 服务器出谱与 Windows 接收

在已配置 Python、音频模型、Chromium、中文字体及 PDF 工具的 Linux 服务器上运行以下命令。Python 环境位于 `程序/.venv-gpu`，网页打印环境位于 `程序/HTML/.venv`。将示例中的文件名替换为你自己的输入文件。

```sh
程序/.venv-gpu/bin/python 服务器制谱.py "/path/to/audio.flac" "/path/to/lyrics.txt"
```

成功产生的 PDF 和索引位于服务器的 `主机回传`。在 Windows 项目根目录打开 PowerShell 7，使用已配置好密钥的 OpenSSH 主机别名和服务器实际目录，按需接收一次。

```powershell
pwsh -File .\接收乐谱.ps1 -Server my-score-host -RemoteDirectory "/path/to/project/主机回传"
```

接收后双击 `全部乐谱.html`。同一首的吉他谱和人声谱各有一个固定入口，内容相同的文件直接复用。手型网页在下载区选择“当前已保存版本”后点“生成并下载”，可更新该曲已登记的本机吉他谱。

[各版本的变化](CHANGELOG.md) · [网页使用说明](程序/HTML/README.md)
