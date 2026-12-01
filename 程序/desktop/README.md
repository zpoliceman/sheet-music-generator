# 弦页制谱 v1.0.5 使用说明


发布日期：2026-12-02。适用于64位Windows桌面程序。

弦页制谱在你的电脑上分析歌曲和TXT歌词，生成可试听、可编辑右手型的人声简谱与吉他伴奏六线谱，再导出PDF或整套JPG。程序输出的是**待校对自动草稿**，你仍需试听并检查音高、节奏、歌词和伴奏；本版不提供完整吉他指弹独奏或钢琴双手谱的桌面生成入口。

## 1. 下载哪些文件

打开 [v1.0.5 发布页](https://github.com/zpoliceman/sheet-music-generator/releases/tag/v1.0.5)，展开 Assets（附件）。

| 文件 | 用途 |
| --- | --- |
| `sheet-music-generator-v1.0.5-win64.zip` | 建议下载。包含已编译EXE、同版项目源码和说明；解压到你有写入权限的文件夹。 |
| `xianye-v1.0.5-win64.exe` | 单独的桌面入口。已经准备好v1.0.5项目及环境时使用，放到项目根目录，可重命名为`弦页制谱.exe`。 |
| `desktop-guide-v1.0.5-zh-CN.md` | 本说明的独立副本，可在GitHub或文本编辑器中阅读。 |
| `SHA256SUMS.txt` | 上述三个附件的SHA-256摘要，用于核对下载文件是否完整。 |
| GitHub提供的`Source code` | 纯源码存档，没有已编译EXE；需要另下载EXE或自行编译。 |

完整解压后，EXE 与“程序”文件夹放在同一层。组合包提供源码、桌面程序和说明。模型及运行环境另行安装。

从 v1.0.3 升级时，建议解压到新目录，保留可用的旧安装和自己的数据。v1.0.3 的 tools、desktop、HTML 位于根目录；从 v1.0.4 起将它们集中在“程序”文件夹。外部模型与第三方工具现在也按下表放在“程序”下。已有 Python 虚拟环境内嵌安装路径，在新位置应重新创建。备份的音源、歌词和工程保留在你选择的位置。

## 2. 首次准备环境

以下步骤适用于 64 位 Windows。安装 Python 3.11、Git、PowerShell 7.3 或更高版本、.NET Framework 4.8、默认路径的 Google Chrome 和微软雅黑字体。完整识别需要支持 CUDA 12.8 的 NVIDIA 显卡和驱动。首次运行需联网下载模型。只有 CPU、其他品牌显卡及全新 Linux 安装的完整流程尚未实测。

在完整解压后的目录打开 PowerShell，按顺序在同一窗口执行以下命令。若单独安装了便携版 Python 3.11，可事先将环境变量 `SCORE_PYTHON311` 设为其解释器的完整路径。

```powershell
$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $true
Set-Location -LiteralPath .\程序
$q = (Get-Location).Path
if ($env:SCORE_PYTHON311) {
    & $env:SCORE_PYTHON311 -m venv .venv-gpu
} else {
    py -3.11 -m venv .venv-gpu
}
$py = Join-Path $q '.venv-gpu/Scripts/python.exe'
& $py -m pip install torch==2.7.1 torchaudio==2.7.1 --index-url https://download.pytorch.org/whl/cu128
& $py -m pip install -r requirements.txt
& $py -B tools/initialize_workspace.py
& $py -m pip install --no-deps --target ./data/tools/basic_pitch_runtime basic-pitch==0.4.0
```

下面使用 `程序/downloads` 暂存四个上游压缩包。也可先用浏览器从下面的地址下载到该目录，按代码中的文件名保存。ROSVOT 的 Google Drive 大文件可能需要在浏览器确认下载。安装命令会校验其归档和每个模型文件。FFmpeg 的发布站会更新，命令要求解压后能够找到 ffmpeg.exe 和 ffprobe.exe。[ROSVOT 官方下载说明](https://github.com/RickyL-2000/ROSVOT) · [TIFA 官方模型](https://github.com/openvpi/TIFA/releases/tag/v1.0.0)

```powershell
$dl = Join-Path $q 'downloads'
New-Item -ItemType Directory -Force $dl | Out-Null
function Get-Archive($name, $url, $sha) {
    $path = Join-Path $dl $name
    if (-not (Test-Path -LiteralPath $path)) { Invoke-WebRequest $url -OutFile $path }
    if ($sha -and (Get-FileHash -LiteralPath $path).Hash -ne $sha) { throw "下载文件校验失败，请重新下载 $path" }
}
$model = Get-Content -Raw ./config/rosvot_weights.json | ConvertFrom-Json
Get-Archive 'rosvot.zip' 'https://drive.usercontent.google.com/download?id=1JNtNT37KiLq9uFQqHk7JFs-3trxd3bRh&export=download&confirm=t' $model.download.sha256
Get-Archive 'tifa.zip' 'https://github.com/openvpi/TIFA/releases/download/v1.0.0/TIFA-1.0-ST.zip' '6da6832cd2cb981aae1ccc2d9330f8f7c085ce7977d1eb13bff63531d038a88b'
Get-Archive 'ffmpeg.zip' 'https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip' ''
Get-Archive 'ncm.zip' 'https://github.com/taurusxin/ncmdump/releases/download/1.5.1/ncmdump-1.5.1-windows-amd64.zip' 'bb849221c06b8fdbff42aefb86baea9c07256568658d80f4be72a39a2a1632dc'
New-Item -ItemType Directory -Force ./third_party | Out-Null
git clone --quiet https://github.com/RickyL-2000/ROSVOT.git ./third_party/ROSVOT
git -C ./third_party/ROSVOT checkout --quiet 3c8332bf43adae35f6e4d64971862f2f6139b310
git clone --quiet https://github.com/openvpi/TIFA.git ./third_party/TIFA
git -C ./third_party/TIFA checkout --quiet 614a277d2580efe5e4b84faf4c34753dbc5a062c
Expand-Archive "$dl/rosvot.zip" ./third_party/ROSVOT
foreach ($f in $model.files) {
    if ((Get-FileHash -LiteralPath (Join-Path $q $f.path)).Hash -ne $f.sha256) { throw "旋律模型校验失败 $($f.path)" }
}
Expand-Archive "$dl/tifa.zip" ./.cache/tifa/model
Expand-Archive "$dl/ffmpeg.zip" ./.tools/ffmpeg
Expand-Archive "$dl/ncm.zip" ./.tools/ncmdump
foreach ($tool in 'ffmpeg.exe','ffprobe.exe','ncmdump.exe') {
    if (-not (Get-ChildItem ./.tools -Recurse -File -Filter $tool)) { throw "缺少音频工具 $tool" }
}
& './HTML/准备环境.ps1' -LocalOnly
```

看到 `printing_ready: true` 后，返回上一级目录，打开“弦页制谱.exe”。首次制谱时，程序按需下载人声分离、语音识别和节拍模型。节拍模型 `beat_this-final0.ckpt` 的 SHA-256 为 `8c328b45f59d8dd3dff219253ff6a8d6482be57d0133a29140e2febbf8eb8331`。电脑需对解压目录有写入权限。有公网分享需求时，可再次运行不带 `-LocalOnly` 的网页准备脚本。

## 3. 生成一首歌曲

1. 双击项目根目录的`弦页制谱.exe`，窗口标题应包含`v1.0.5`。
2. 选择音源，支持MP3、NCM、FLAC、WAV和M4A。准备音质清楚的完整歌曲；当前流程以五分钟以内的歌曲为范围。
3. 选择对应的TXT歌词文件，使用UTF-8编码的纯歌词文本。LRC是带时间戳的歌词格式，不能当作音源；你可以将歌词正文另存为TXT后选择。
4. 选择曲谱保存文件夹和格式：`PDF + 整套 JPG`、`PDF`或`整套 JPG`。要生成后直接保存成品，勾选“生成后自动导出”。
5. 点击“一键生成曲谱”。程序先识别和完整检查音频，再依次分离人声、识别旋律、对齐歌词、生成简谱与吉他伴奏。窗口显示当前步骤和日志；同一项目中的生成任务应依次执行。
6. 生成成功后，程序打开本机手型编辑网页。勾选自动导出时，程序还会将两种曲谱保存到所选位置下的新建子文件夹，不覆盖原文件。

FLAC、WAV等已经可读的音源保持原采样率和声道，不重复进行有损转码；NCM先还原音频，M4A准备为同长WAV。原音源和歌词保持不变。

本版保留节拍或原曲覆盖不确定的提示，并在草稿页面及每页PDF／JPG标记“待校对”。弦位、持续按弦、相对品位不超过12品和最短十六分音符等演奏检查仍会执行。检查通过也不等于音乐已经由人逐音认可。

## 4. 修改右手型并导出

网页提供55种4/4拍右手候选，包括分解、合拨和扫弦。先选择需要调整的起止小节，再选择手型与音符时值，预览谱面并试听；没有选择修改的范围沿用原谱。

修改完成后，**先在网页点击“保存并生成整曲”**。随后回到桌面窗口，点击“刷新版本”，选中刚保存的版本，再点击“一键导出曲谱”。只预览或试听而没有保存的改动，不会成为桌面可导出的版本。桌面导出会另建子文件夹；你可以通过窗口的打开文件夹按钮查看结果。

## 5. 取消、继续与重新打开

生成期间点击“取消当前任务”可停止本次运行。后台未及时处理取消请求时，桌面程序会结束本次任务启动的后台程序。关闭桌面窗口也会取消当前运行任务，因此不要把关窗口当作后台继续生成。

如果任务在旋律识别和歌词对齐完成后停止，你可以在“最近任务”选中它，点击“打开所选任务”，再点击“继续未完成任务”。程序先核对原音源、歌词和已保存步骤，符合条件时复用已完成的分析，把新生成内容另存到任务的`attempts/`子目录。原文件发生变化、早期分析未完成或校验未通过时，需要重新生成。

已经有完整曲谱的任务可以直接打开网页和导出，无需重新运行模型；此时“继续未完成任务”不可用是正常情况。任务出现不能继续的错误、后台无响应或单步超过上限时，窗口会显示具体原因并保留已有文件，不会把失败结果当作成功曲谱。

## 6. 文件保存在什么地方

| 位置 | 内容 |
| --- | --- |
| 你在窗口选择的保存位置 | PDF、JPG及相关导出文件；每次导出一个新子文件夹。 |
| `可编辑工程/曲目/任务编号/` | 每首歌的完整任务，包括输入快照、模型结果、曲谱、手型版本和日志。 |
| 任务目录中的`reports/`，以及续跑的`attempts/`目录 | 生成和继续任务的步骤日志，排查错误时保留。 |
| `test_outputs/desktop/` | 窗口设置、操作请求和桌面日志。 |
| `HTML/runtime/` | 本机网页运行文件及打印临时内容。 |

要以后继续修改某首歌，应保留它的完整任务目录。只有PDF／JPG能看谱，但不能代替可编辑工程。下载包不含私人歌曲、歌词、历史曲谱、访问码或本机模型。

## 7. 常见问题

**只下载EXE，双击后提示缺少程序或环境。** EXE只是桌面入口。请下载同版本组合压缩包，完整解压，再按第2节安装环境和模型；不要把旧版源码与新版EXE混用。

**窗口提示缺少`.venv-gpu`、`HTML/.venv`或`model.pt`。** 主Python环境、打印环境或模型还未准备好。根据提示的路径找到第2节对应步骤补齐；反复点击生成不会补装这些文件。

**Windows提示未知发布者。** 此EXE未附数字签名。先确认它来自本仓库v1.0.5页面，并用下方命令核对下载文件；不要通过关闭系统防护来解决来源不明文件的问题。

**网页没有打开，或旧网页地址失效。** 本机手型网页由任务启动的服务提供，地址中的端口可能变化。回到桌面程序，从最近任务重新打开，并使用窗口提供的编辑入口。

**PDF／JPG导出失败。** 先查看窗口中显示的具体错误，确认`HTML/准备环境.ps1`执行成功、Chrome安装在默认位置、微软雅黑字体可用。如果错误涉及某个小节或打印版面，请保留任务和日志供排查，不能把缺页的结果当作整套曲谱。

**朋友上传歌曲后没有自动生成。** 统一朋友网页目前支持素材上传、已有曲谱查看、下载与编辑；新上传歌曲的整首模型生成尚未接入该网页，需要在本机桌面程序中发起。朋友网页的分享操作见“程序/HTML”目录中的 README.md。

在下载目录打开PowerShell，可检查某个附件的SHA-256摘要，并与`SHA256SUMS.txt`同名行逐字核对：

```powershell
Get-FileHash -Algorithm SHA256 -LiteralPath .\sheet-music-generator-v1.0.5-win64.zip
```

## 8. 单独打开右手网页

从桌面窗口打开已有任务可以直接编辑该任务。工作区已有伴奏目录索引时，也可双击根目录的“启动右手选择.cmd”。只有工程文件时，可在解压目录中运行以下命令，将路径替换为该工作区内的实际伴奏工程路径。

```powershell
.\启动右手选择.cmd --project "D:\我的制谱工作区\可编辑工程\示例曲\任务\score\project.json"
```

选歌、填起止小节、选择右手型后，点“试听当前片段”。点“保存并生成整曲”会更新这首歌的当前选法。需要 PDF 时，在“下载吉他伴奏谱”选择“当前已保存版本”，再点“生成并下载”。独立入口打开的命令窗口关闭后服务就会停止。服务器回传及首页更新方法见组合包根目录 README。

## 9. 从源码编译

在解压目录运行 `pwsh -File .\程序\desktop\build.ps1`。脚本使用 Windows 的 .NET Framework 64 位编译器，生成根目录的“弦页制谱.exe”。本版变化见组合包根目录 CHANGELOG.md。
