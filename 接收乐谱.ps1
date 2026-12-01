[CmdletBinding()]
param(
    [string]$Workspace = $PSScriptRoot,
    [string]$Server,
    [string]$RemoteDirectory,
    [switch]$CompleteOnly
)
$ErrorActionPreference = 'Stop'
$root = (Resolve-Path -LiteralPath $Workspace).Path
$returned = Join-Path $root '成品乐谱/服务器回传'
$catalogue = Join-Path $root '全部乐谱.html'
$snapshotPath = Join-Path $returned '全部乐谱.download.json'
$sftp = Join-Path $env:SystemRoot 'System32/OpenSSH/sftp.exe'
$OutputEncoding = [Text.UTF8Encoding]::new($false)
if (!$CompleteOnly) {
    if ($Server -notmatch '^[a-zA-Z0-9_][a-zA-Z0-9@._-]*$') {throw '请用 -Server 指定 OpenSSH 主机别名或用户名@主机'}
    if (!$RemoteDirectory -or $RemoteDirectory -match '[\x00-\x1f"\\]') {throw '请用 -RemoteDirectory 指定远端主机回传目录'}
}
[void][IO.Directory]::CreateDirectory($returned)
function Receive-ReturnFile([string]$remote, [string]$local) {
    $command = 'get "' + $RemoteDirectory.TrimEnd('/') + '/' + $remote + '" "' + $local.Replace('\','/') + '"'
    $command | & $sftp -q -o BatchMode=yes -o ConnectTimeout=15 -b - $Server
    if ($LASTEXITCODE) {throw "回传失败：$remote"}
}
function Matches-File([string]$path,[string]$sha) {
    return (Test-Path -LiteralPath $path -PathType Leaf) -and (Get-FileHash -LiteralPath $path).Hash -eq $sha
}
$guard=[IO.File]::Open((Join-Path $returned '.接收.lock'),'OpenOrCreate','ReadWrite','None')
try {
    if (!$CompleteOnly) {
        Receive-ReturnFile '全部乐谱.json' "$snapshotPath.next"
        [IO.File]::Move("$snapshotPath.next",$snapshotPath,$true)
        Receive-ReturnFile '查阅.html' (Join-Path $returned '查阅.download')
    }
    $snapshot=Get-Content -LiteralPath $snapshotPath -Encoding utf8 -Raw | ConvertFrom-Json
    $href='href="([^"]+\.pdf)"'
    $links=[regex]::Matches($snapshot.html,$href)
    if ($snapshot.version -ne 1 -or $snapshot.songs -lt 1 -or $snapshot.files.Count -ne 2*$snapshot.songs -or $links.Count -ne $snapshot.files.Count) {throw '新版清单不完整'}
    $previous=@{}
    if(Test-Path -LiteralPath $catalogue){
        foreach($match in [regex]::Matches([IO.File]::ReadAllText($catalogue),$href)){
            $rel=[uri]::UnescapeDataString($match.Groups[1].Value)
            if($rel -match '^成品乐谱/服务器回传/乐谱/(?:\d{4}-\d\d-\d\d \d\d-\d\d-\d\d )?(?<song>[\w .（）()-]+?)(?: [a-f0-9]{20})?/(?<role>吉他伴奏谱|人声简谱)\.pdf$' -and $Matches.song.Trim(' .')){
                $previous[$Matches.song+'/'+$Matches.role]=Join-Path $root $rel
            }
        }
    }
    $pending=@()
    $expiredMarkers=@()
    $seen=@{}
    for($i=0;$i -lt $links.Count;$i++){
        $file=$snapshot.files[$i];$rel=$file.path
        if($rel -notmatch '^乐谱/(?<song>[\w .（）()-]+)/(?<role>吉他伴奏谱|人声简谱)\.pdf$' -or !($Matches.song.Trim(' .')) -or $file.sha256 -notmatch '^[a-f0-9]{64}$' -or [uri]::UnescapeDataString($links[$i].Groups[1].Value) -cne "成品乐谱/服务器回传/$rel" -or $seen.ContainsKey($rel)){throw "无效回传项：$rel"}
        # Capture song/role directly, independent of PowerShell's last regex match.
        $parts=$rel.Split('/');$key=$parts[1]+'/'+[IO.Path]::GetFileNameWithoutExtension($parts[2])
        $seen[$rel]=$true;$dest=Join-Path $returned $rel
        $marker=[IO.Path]::ChangeExtension($dest,'本机选法.json')
        if($parts[2] -eq '吉他伴奏谱.pdf' -and (Test-Path -LiteralPath $marker)){
            $selection=Get-Content -Raw -LiteralPath $marker -Encoding utf8 | ConvertFrom-Json
            if($selection.server -eq $file.sha256 -and $selection.local -match '^[a-f0-9]{64}$' -and (Matches-File $dest $selection.local)){continue}
            $expiredMarkers+=$marker
        }
        if(Matches-File $dest $file.sha256){continue}
        [void][IO.Directory]::CreateDirectory([IO.Path]::GetDirectoryName($dest))
        $stage="$dest.receive"
        if(!(Matches-File $stage $file.sha256)){
            $cached=$previous[$key]
            if($cached -and (Matches-File $cached $file.sha256)){
                if(Test-Path -LiteralPath $stage){[IO.File]::Delete($stage)}
                try{New-Item -ItemType HardLink -Path $stage -Target $cached -ErrorAction Stop | Out-Null}
                catch{[IO.File]::Copy($cached,$stage,$true)}
            } elseif($CompleteOnly){throw "PDF 尚未完整接收：$rel"}
            else{Receive-ReturnFile $rel $stage}
        }
        if(!(Matches-File $stage $file.sha256)){throw "PDF 与服务器最新清单不一致：$rel，请重新回传"}
        $pending+=@([pscustomobject]@{source=$stage;dest=$dest})
    }
    $next=Join-Path $root '.全部乐谱.next.html'
    [IO.File]::WriteAllText($next,$snapshot.html,[Text.UTF8Encoding]::new($false))
    $applied=@()
    try{
        foreach($p in $pending){
            $backup=$null
            if([IO.File]::Exists($p.dest)){$backup=$p.dest+'.'+[guid]::NewGuid().ToString('N')+'.old';[IO.File]::Replace($p.source,$p.dest,$backup)}
            else{[IO.File]::Move($p.source,$p.dest)}
            $applied+=@([pscustomobject]@{path=$p.dest;backup=$backup})
        }
        $history=Join-Path $returned '查阅.download'
        if([IO.File]::Exists($history)){[IO.File]::Move($history,(Join-Path $returned '查阅.html'),$true)}
        [IO.File]::Move($next,$catalogue,$true)
    }catch{
        [array]::Reverse($applied)
        foreach($marker in $expiredMarkers){[IO.File]::Delete($marker)}
    foreach($p in $applied){if($p.backup){[IO.File]::Move($p.backup,$p.path,$true)}else{[IO.File]::Delete($p.path)}}
        throw
    }
    foreach($marker in $expiredMarkers){[IO.File]::Delete($marker)}
    foreach($p in $applied){if($p.backup){[IO.File]::Delete($p.backup)}}
    Write-Output "已核对 $($snapshot.songs) 首、$($links.Count) 份 PDF，更新 $($pending.Count) 个文件。"
}finally{$guard.Dispose()}
