[CmdletBinding()]
param(
    [string]$Workspace = $PSScriptRoot,
    [string]$Server,
    [string]$RemoteDirectory,
    [switch]$CompleteOnly,
    [string]$FromDirectory
)

$ErrorActionPreference = 'Stop'
if (!$CompleteOnly -and !$FromDirectory) {
    if ($Server -notmatch '^[a-zA-Z0-9_][a-zA-Z0-9@._-]*$') {throw '请用 -Server 指定 OpenSSH 主机别名或用户名@主机'}
    if (!$RemoteDirectory -or $RemoteDirectory -match '[\x00-\x1f"\\]') {throw '请用 -RemoteDirectory 指定远端主机回传目录'}
}
$root = (Resolve-Path -LiteralPath $Workspace).Path
$returned = Join-Path $root '成品乐谱/服务器回传'
$snapshotPath = Join-Path $returned '全部乐谱.download.json'
$pendingPath = "$snapshotPath.next"
$catalogue = Join-Path $root '全部乐谱.html'
$libraryPage = Join-Path $returned '全部乐谱.html'
$historyPage = Join-Path $returned '查阅.html'
$utf8 = [Text.UTF8Encoding]::new($false)
$OutputEncoding = $utf8
$sftp = Join-Path $env:SystemRoot 'System32/OpenSSH/sftp.exe'
$pagePrefix = '成品乐谱/服务器回传/'
$guitarRoles = @('guitar_pdf', 'guitar_midi', 'guitar_audio')
$pdfRoles = @('guitar_pdf', 'vocal_pdf')
$roleSuffix = @{
    guitar_pdf = '吉他弹唱谱.pdf'
    vocal_pdf = '人声简谱.pdf'
    guitar_midi = '吉他弹唱谱.mid'
    guitar_audio = '吉他弹唱谱.mp3'
    accompaniment_audio = '原曲伴奏.mp3'
    mix_audio = '原唱.mp3'
    vocals_audio = '单人声.mp3'
}
$audioAttribute = @{
    'data-guitar-audio' = 'guitar_audio'
    'data-acc-audio' = 'accompaniment_audio'
    'data-mix-audio' = 'mix_audio'
    'data-vocals-audio' = 'vocals_audio'
    'data-midi' = 'guitar_midi'
}
$linkPattern = '(?<![\w-])(?<attr>href|data-guitar-audio|data-acc-audio|data-mix-audio|data-vocals-audio|data-midi)="(?<url>[^"]+)"'

function Test-Sha256($sha) {
    return ($sha -is [string]) -and ($sha -match '\A[0-9a-f]{64}\z')
}

function Test-Segment([string]$name) {
    return $name -match '\A[\w .（）()-]+\z' -and
        $name -ceq $name.Trim(' .') -and
        $name -notmatch '\A(?:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\.|$)'
}

function Assert-RegularPath([string]$base, [string]$relative) {
    $path = $base
    foreach ($part in $relative.Split('/')) {
        $path = Join-Path $path $part
        $item = Get-Item -LiteralPath $path -Force -ErrorAction SilentlyContinue
        if ($item -and ($item.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
            throw "回传路径使用了重解析点：$path"
        }
    }
}

function Matches-File([string]$path, [string]$sha) {
    return [IO.File]::Exists($path) -and (Get-FileHash -LiteralPath $path -Algorithm SHA256).Hash -eq $sha
}

function Receive-ReturnFile([string]$remote, [string]$local) {
    if ($FromDirectory) {
        [IO.File]::Copy((Join-Path $FromDirectory $remote), $local, $true)
        return
    }
    $command = 'get "' + $RemoteDirectory.TrimEnd('/') + '/' + $remote + '" "' + $local.Replace('\','/') + '"'
    $command | & $sftp -q -o BatchMode=yes -o ConnectTimeout=15 -b - $Server | Out-Host
    if ($LASTEXITCODE) { throw "回传失败：$remote" }
}

function Get-LinkPath([string]$value) {
    return [uri]::UnescapeDataString([Net.WebUtility]::HtmlDecode($value))
}

function Assert-PageLinks([string]$html, [string]$prefix, $entries, [int]$version) {
    $expected = @{}
    foreach ($entry in $entries) { $expected[$entry.path] = $entry.role }
    $found = @{}
    foreach ($match in [regex]::Matches($html, $linkPattern)) {
        $attr = $match.Groups['attr'].Value
        $rel = Get-LinkPath $match.Groups['url'].Value
        if ($attr -eq 'href' -and $rel -notmatch '\.(pdf|mid)$') { continue }
        if (!$rel.StartsWith($prefix, [StringComparison]::Ordinal)) { throw "首页的乐谱链接位置无效：$rel" }
        $rel = $rel.Substring($prefix.Length)
        $role = $expected[$rel]
        if (!$role -or
            ($attr -eq 'href' -and $role -notin @('guitar_pdf', 'vocal_pdf', 'guitar_midi')) -or
            ($attr -ne 'href' -and $audioAttribute[$attr] -cne $role) -or
            $found.ContainsKey("$attr/$rel")) {
            throw "首页的乐谱链接与清单不一致：$rel"
        }
        $found["$attr/$rel"] = $true
    }
    foreach ($entry in $entries) {
        $role = $entry.role
        if (($role -in $pdfRoles -or $role -eq 'guitar_midi') -and !$found.ContainsKey("href/$($entry.path)")) {
            throw "首页缺少链接：$($entry.path)"
        }
        if ($version -eq 2 -and $role -notin $pdfRoles) {
            $attr = ($audioAttribute.GetEnumerator() | Where-Object Value -EQ $role).Key
            if (!$found.ContainsKey("$attr/$($entry.path)")) { throw "首页缺少试听入口：$($entry.path)" }
        }
    }
}

function ConvertTo-LibraryPage([string]$html) {
    return [regex]::Replace($html, $linkPattern, {
        param($match)
        $url = $match.Groups['url'].Value
        $path = Get-LinkPath $url
        if ($path.StartsWith($pagePrefix, [StringComparison]::Ordinal)) {
            $url = ($url -split '/', 3)[2]
        } elseif ($path.StartsWith('maintained/', [StringComparison]::Ordinal)) {
            $url = "../../$url"
        }
        return $match.Groups['attr'].Value + '="' + $url + '"'
    })
}

function Read-Snapshot([string]$path) {
    $snapshot = Get-Content -LiteralPath $path -Encoding utf8 -Raw | ConvertFrom-Json -AsHashtable
    if ($snapshot.version -isnot [long] -or $snapshot.version -notin @(1, 2) -or
        $snapshot.songs -isnot [long] -or $snapshot.songs -lt 1 -or $snapshot.html -isnot [string]) {
        throw '回传清单版本或曲目数无效'
    }
    $roles = if ($snapshot.version -eq 1) { $pdfRoles } else { @($roleSuffix.Keys) }
    if ($snapshot.files.Count -ne $roles.Count * $snapshot.songs) { throw '回传清单文件数不完整' }
    $bySong = @{}
    $folders = @{}
    $seen = @{}
    foreach ($entry in $snapshot.files) {
        if ($entry.path -isnot [string] -or !(Test-Sha256 $entry.sha256)) { throw '回传项缺少有效路径或 SHA-256' }
        $parts = $entry.path.Split('/')
        if ($parts.Count -ne 3 -or $parts[0] -cne '乐谱' -or
            !(Test-Segment $parts[1]) -or !(Test-Segment $parts[2]) -or
            $seen.ContainsKey($entry.path)) {
            throw "无效或重复的回传路径：$($entry.path)"
        }
        $folder = $parts[1]
        $name = $parts[2]
        $label = $folder
        if ($snapshot.version -eq 1 -or $entry.song -cne $folder) {
            $legacyVersion = [regex]::Match($folder, '\A\d{4}-\d\d-\d\d \d\d-\d\d-\d\d (?<song>.+) [a-f0-9]{20}\z')
            if ($legacyVersion.Success) { $label = $legacyVersion.Groups['song'].Value }
        }
        $role = $entry.role
        $song = $entry.song
        if ($snapshot.version -eq 1) {
            $song = $label
            $role = if ($name -cmatch '(?:\A|_)吉他(?:伴奏|弹唱)谱\.pdf\z') { 'guitar_pdf' } else { 'vocal_pdf' }
        }
        if ($role -cnotin $roles -or $song -isnot [string] -or $song -cne $label -or
            ($role -in $pdfRoles -and ($entry.pages -isnot [long] -or $entry.pages -lt 1))) {
            throw "无效回传项：$($entry.path)"
        }
        $suffix = $roleSuffix[$role]
        $allowedNames = @($label + '_' + $suffix)
        if ($role -in $pdfRoles) { $allowedNames += $suffix }
        if ($role -eq 'guitar_pdf') { $allowedNames += @($label + '_吉他伴奏谱.pdf'; '吉他伴奏谱.pdf') }
        $legacyPdfName = $role -in $pdfRoles -and
            ($name.EndsWith("_$suffix") -or ($role -eq 'guitar_pdf' -and $name.EndsWith('_吉他伴奏谱.pdf')))
        if ($name -cnotin $allowedNames -and !$legacyPdfName) { throw "回传项的名称与角色不一致：$($entry.path)" }

        Assert-RegularPath $returned $entry.path
        if (!$bySong.ContainsKey($song)) { $bySong[$song] = @{} }
        $group = $bySong[$song]
        $first = $group.Values | Select-Object -First 1
        if ($group.ContainsKey($role) -or ($folders.ContainsKey($folder) -and $folders[$folder] -cne $song) -or
            ($first -and $first.folder -cne $folder)) {
            throw "曲目目录或角色重复：$song / $role"
        }
        $folders[$folder] = $song
        $seen[$entry.path] = $true
        $entry.song = $song
        $entry.role = $role
        $entry.folder = $folder
        $entry.destination = Join-Path $returned $entry.path
        $group[$role] = $entry
    }
    if ($bySong.Count -ne $snapshot.songs -or @($bySong.Values | Where-Object Count -NE $roles.Count).Count) {
        throw '回传清单中有曲目缺少必要角色'
    }

    Assert-PageLinks $snapshot.html $pagePrefix $snapshot.files $snapshot.version
    $nested = $snapshot.library_html
    if (!$nested) { $nested = ConvertTo-LibraryPage $snapshot.html }
    Assert-PageLinks $nested '' $snapshot.files $snapshot.version
    return @{snapshot = $snapshot; bySong = $bySong; nested = $nested}
}

function Get-MarkerPath($entries) {
    return [IO.Path]::ChangeExtension($entries.guitar_pdf.destination, '本机选法.json')
}

function Read-Marker([string]$path) {
    if (![IO.File]::Exists($path)) { return $null }
    Assert-RegularPath ([IO.Path]::GetDirectoryName($path)) ([IO.Path]::GetFileName($path))
    try { return (Get-Content -Raw -LiteralPath $path -Encoding utf8 | ConvertFrom-Json -AsHashtable) }
    catch { return $null }
}

function Get-LocalOverride($incoming, $installed, $selection, [int]$version) {
    if (!$selection) { return $null }
    $expected = @{}
    if ($selection.version -eq 2) {
        if ($selection.server_sha256 -isnot [Collections.IDictionary] -or
            $selection.local_sha256 -isnot [Collections.IDictionary] -or
            $selection.server_sha256.Count -ne $guitarRoles.Count -or $selection.local_sha256.Count -ne $guitarRoles.Count) {
            return $null
        }
        $required = if ($version -eq 2) { $guitarRoles } else { @('guitar_pdf') }
        foreach ($role in $required) {
            $server = $selection.server_sha256[$role]
            $local = $selection.local_sha256[$role]
            if (!(Test-Sha256 $server) -or !(Test-Sha256 $local) -or $incoming[$role].sha256 -ne $server -or
                !$installed[$role] -or !(Matches-File $installed[$role].destination $local)) {
                return $null
            }
            $expected[$role] = $local
        }
    } elseif ($version -eq 1 -and $selection.server -eq $incoming.guitar_pdf.sha256 -and
        (Test-Sha256 $selection.local) -and (Matches-File $installed.guitar_pdf.destination $selection.local)) {
        $expected.guitar_pdf = $selection.local
    } else {
        # A legacy single-PDF override cannot establish the provenance of a v2 audio pair.
        return $null
    }
    return $expected
}

function Add-Update($updates, [string]$source, [string]$dest) {
    $updates.Add([pscustomobject]@{ source = $source; dest = $dest })
}

function Stage-Candidate($candidate, $installed, [string]$stageRoot) {
    $updates = [Collections.Generic.List[object]]::new()
    $expired = [Collections.Generic.HashSet[string]]::new([StringComparer]::OrdinalIgnoreCase)
    $current = [Collections.Generic.HashSet[string]]::new([StringComparer]::OrdinalIgnoreCase)
    foreach ($entry in $candidate.snapshot.files) { [void]$current.Add($entry.destination) }
    $scores = 0

    foreach ($song in $candidate.bySong.Keys) {
        $entries = $candidate.bySong[$song]
        $prior = if ($installed -and $installed.bySong.ContainsKey($song)) { $installed.bySong[$song] } else { $entries }
        $oldMarker = Get-MarkerPath $prior
        $newMarker = Get-MarkerPath $entries
        $local = Get-LocalOverride $entries $prior (Read-Marker $oldMarker) $candidate.snapshot.version
        if ($local -and $oldMarker -ne $newMarker) {
            $next = Join-Path $stageRoot ([guid]::NewGuid().ToString('N'))
            [IO.File]::Copy($oldMarker, $next)
            Add-Update $updates $next $newMarker
            [void]$expired.Add($oldMarker)
        } elseif (!$local) {
            [void]$expired.Add($oldMarker)
            [void]$expired.Add($newMarker)
        }

        foreach ($entry in $entries.Values) {
            $role = $entry.role
            $sha = if ($local -and $local.ContainsKey($role)) { $local[$role] } else { $entry.sha256 }
            if (!(Matches-File $entry.destination $sha)) {
                $next = Join-Path $stageRoot ([guid]::NewGuid().ToString('N'))
                if ($prior[$role] -and (Matches-File $prior[$role].destination $sha)) {
                    [IO.File]::Copy($prior[$role].destination, $next)
                } else {
                    Receive-ReturnFile $entry.path $next
                }
                if (!(Matches-File $next $sha)) { throw "下载的文件与待接收清单不一致：$($entry.path)" }
                Add-Update $updates $next $entry.destination
                $scores++
            }
        }

        # Retire superseded fixed-name PDFs through the same rollback journal.
        $folder = [IO.Path]::GetDirectoryName($entries.guitar_pdf.destination)
        foreach ($name in @('吉他伴奏谱.pdf', '吉他弹唱谱.pdf', '人声简谱.pdf', "$($entries.guitar_pdf.folder)_吉他伴奏谱.pdf")) {
            $legacy = Join-Path $folder $name
            if (!$current.Contains($legacy)) { [void]$expired.Add($legacy) }
        }
    }
    foreach ($path in $expired) {
        if ([IO.File]::Exists($path)) {
            Assert-RegularPath ([IO.Path]::GetDirectoryName($path)) ([IO.Path]::GetFileName($path))
            Add-Update $updates '' $path
        }
    }

    $history = Join-Path $stageRoot '查阅.html'
    if ($candidate.snapshot.history_html -is [string]) {
        [IO.File]::WriteAllText($history, $candidate.snapshot.history_html, $utf8)
    } else {
        Receive-ReturnFile '查阅.html' $history
    }
    if ($candidate.snapshot.Contains('history_sha256') -and
        (!(Test-Sha256 $candidate.snapshot.history_sha256) -or !(Matches-File $history $candidate.snapshot.history_sha256))) {
        throw '查阅页与待接收清单不一致'
    }

    # Re-read the manifest after staging to detect a publish during download.
    $confirm = Join-Path $stageRoot '确认.json'
    Receive-ReturnFile '全部乐谱.json' $confirm
    if (!(Matches-File $confirm (Get-FileHash -LiteralPath $pendingPath -Algorithm SHA256).Hash)) {
        throw '服务器已发布新版本'
    }
    $nested = Join-Path $stageRoot '回传目录.html'
    $homepage = Join-Path $stageRoot '根目录.html'
    [IO.File]::WriteAllText($nested, $candidate.nested, $utf8)
    [IO.File]::WriteAllText($homepage, $candidate.snapshot.html, $utf8)
    Add-Update $updates $history $historyPage
    Add-Update $updates $nested $libraryPage
    Add-Update $updates $homepage $catalogue
    Add-Update $updates $pendingPath $snapshotPath
    return @{updates = $updates; scores = $scores}
}

function Install-Candidate($updates, [string]$stageRoot) {
    $applied = [Collections.Generic.List[object]]::new()
    $created = [Collections.Generic.List[string]]::new()
    $backup = $null
    try {
        foreach ($update in $updates) {
            $dest = $update.dest
            $directory = [IO.Path]::GetDirectoryName($dest)
            if (![IO.Directory]::Exists($directory)) {
                for ($path = $directory; ![IO.Directory]::Exists($path); $path = [IO.Path]::GetDirectoryName($path)) {
                    $created.Add($path)
                }
                [void][IO.Directory]::CreateDirectory($directory)
            }
            if ([IO.File]::Exists($dest)) {
                $backup = Join-Path $stageRoot ([guid]::NewGuid().ToString('N') + '.old')
                if ($update.source) { [IO.File]::Replace($update.source, $dest, $backup) }
                else { [IO.File]::Move($dest, $backup) }
            } else {
                [IO.File]::Move($update.source, $dest)
            }
            $applied.Add([pscustomobject]@{ dest = $dest; backup = $backup })
            $backup = $null
        }
    } catch {
        $installError = $_
        $rollbackErrors = [Collections.Generic.List[string]]::new()
        if ($backup -and [IO.File]::Exists($backup)) {
            $applied.Add([pscustomobject]@{ dest = $dest; backup = $backup })
        }
        for ($i = $applied.Count - 1; $i -ge 0; $i--) {
            $item = $applied[$i]
            try {
                if ($item.backup) { [IO.File]::Move($item.backup, $item.dest, $true) }
                else { [IO.File]::Delete($item.dest) }
            } catch {
                $rollbackErrors.Add("$($item.dest)：$_")
            }
        }
        foreach ($directory in $created.ToArray() | Sort-Object Length -Descending) {
            try {
                if ([IO.Directory]::Exists($directory) -and ![IO.Directory]::GetFileSystemEntries($directory).Length) {
                    [IO.Directory]::Delete($directory)
                }
            } catch {
                $rollbackErrors.Add("$directory：$_")
            }
        }
        if ($rollbackErrors.Count) {
            $script:keepStage = $true
            throw "安装失败：$installError。部分备份需要从 $stageRoot 恢复：$($rollbackErrors -join '；')"
        }
        throw $installError
    }
}

function Confirm-Installed($installed) {
    foreach ($entries in $installed.bySong.Values) {
        $local = Get-LocalOverride $entries $entries (Read-Marker (Get-MarkerPath $entries)) $installed.snapshot.version
        foreach ($entry in $entries.Values) {
            $sha = if ($local -and $local.ContainsKey($entry.role)) { $local[$entry.role] } else { $entry.sha256 }
            if (!(Matches-File $entry.destination $sha)) { throw "已安装的文件缺失或摘要不符：$($entry.path)" }
        }
    }
}

function Remove-ReceiveStage([string]$stageRoot) {
    # Windows may defer file deletion briefly while a local scanner closes a handle.
    for ($attempt = 1; $attempt -le 12; $attempt++) {
        try {
            foreach ($item in [IO.Directory]::EnumerateFiles($stageRoot)) { [IO.File]::Delete($item) }
            [IO.Directory]::Delete($stageRoot)
            return
        } catch {
            if ($_.Exception.GetBaseException() -isnot [IO.IOException] -and
                $_.Exception.GetBaseException() -isnot [UnauthorizedAccessException]) { throw }
            if ($attempt -eq 12) {
                Write-Warning "无法清理接收暂存目录 $stageRoot。$_"
                return
            }
            Start-Sleep -Milliseconds 150
        }
    }
}

function Open-ReceiveLock {
    $path = Join-Path $returned '.接收.lock'
    Assert-RegularPath $returned '.接收.lock'
    for ($attempt = 1; $attempt -le 60; $attempt++) {
        try { return [IO.File]::Open($path, 'OpenOrCreate', 'ReadWrite', 'None') }
        catch [IO.IOException] {
            if ($attempt -eq 60 -or ($_.Exception.GetBaseException().HResult -band 0xffff) -notin @(32, 33)) { throw }
            Start-Sleep -Milliseconds 200
        }
    }
}

Assert-RegularPath $root '成品乐谱/服务器回传'
if (!$CompleteOnly) { [void][IO.Directory]::CreateDirectory($returned) }
$guard = Open-ReceiveLock
try {
    foreach ($path in @($snapshotPath, $pendingPath, $catalogue, $libraryPage, $historyPage)) {
        Assert-RegularPath ([IO.Path]::GetDirectoryName($path)) ([IO.Path]::GetFileName($path))
    }
    $installed = if ([IO.File]::Exists($snapshotPath)) { Read-Snapshot $snapshotPath } else { $null }
    if ($CompleteOnly) {
        if (!$installed) { throw '找不到已安装的回传清单' }
        Confirm-Installed $installed
        Write-Output "离线核对通过，$($installed.snapshot.songs) 首、$($installed.snapshot.files.Count) 件。"
        return
    }
    for ($attempt = 1; $attempt -le 3; $attempt++) {
        $keepStage = $false
        $stageRoot = Join-Path $returned ('.接收-' + [guid]::NewGuid().ToString('N'))
        [void][IO.Directory]::CreateDirectory($stageRoot)
        try {
            try {
                Receive-ReturnFile '全部乐谱.json' $pendingPath
                $candidate = Read-Snapshot $pendingPath
                $staged = Stage-Candidate $candidate $installed $stageRoot
            } catch {
                if ($attempt -eq 3) { throw }
                Write-Warning "第 $attempt 次接收未完成，重新读取服务器清单。$_"
                continue
            }
            Install-Candidate $staged.updates $stageRoot
            Write-Output "已核对 $($candidate.snapshot.songs) 首、$($candidate.snapshot.files.Count) 件，更新 $($staged.scores) 个正式文件。"
            break
        } finally {
            [IO.File]::Delete($pendingPath)
            if (!$keepStage) { Remove-ReceiveStage $stageRoot }
        }
    }
} finally {
    $guard.Dispose()
}
