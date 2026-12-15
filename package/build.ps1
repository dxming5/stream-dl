#Requires -Version 5.1
<#
.SYNOPSIS
    stream-dl 一键打包：onedir + 内置 Chromium 内核 + 可编辑配置。

.DESCRIPTION
    脚本放在 packaging\ 子目录，构建中间文件与最终产物都留在同目录：
        packaging\build\              PyInstaller 工作目录（构建成功后自动删除，-KeepWork 可保留）
        packaging\<AppName>\          最终产物（目录，解压/拷走即可用）

    产物结构（packaging\<AppName>\）：
        <AppName>.exe
        conf\config.ini           公共配置，用户可改
        conf\<平台>.ini            各平台专属配置，用户可改
        static\...
        playwright\driver\node.exe
        playwright\driver\package\.local-browsers\chromium-<rev>\...
        playwright\driver\package\.local-browsers\chromium_headless_shell-<rev>\...

    冻结环境下 Playwright 自动把 PLAYWRIGHT_BROWSERS_PATH 设为 "0"，
    只查包内 .local-browsers，因此双击 exe 即可用，无需 bat、无需改代码。

.PARAMETER AppName
    产物名（目录名与 exe 名），默认 stream-dl。
.PARAMETER Python
    解释器命令，默认 python。
.PARAMETER InstallDeps
    缺依赖时自动 pip 安装（requirements.txt + pyinstaller）。
.PARAMETER Fresh
    先删 <AppName> 与 build（会一并删除 .pw_profile 登录态），二者均在 packaging\ 下。
.PARAMETER NoBrowsers
    不内置内核，目标机需有 %LOCALAPPDATA%\ms-playwright 或改用 msedge 通道。
.PARAMETER KeepWork
    保留 packaging\build 中间目录（默认构建成功后自动删除，只留最终产物）。
.PARAMETER DownloadDir
    写入产物 conf\config.ini 的 download_dir，例如 "D:/视频/"。

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File .\packaging\build.ps1 -InstallDeps

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File .\packaging\build.ps1 -Fresh -DownloadDir "D:/视频/stream-dl"
#>
[CmdletBinding()]
param(
    [string]$AppName = 'stream-dl',
    [string]$Python = 'python',
    [switch]$InstallDeps,
    [switch]$Fresh,
    [switch]$NoBrowsers,
    [switch]$KeepWork,
    [string]$DownloadDir = ''
)

$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'

# 脚本在 <项目根>\packaging\ 下：源码与资源取父目录，构建输出留在脚本所在目录
$ScriptRoot = $PSScriptRoot
if (-not $ScriptRoot) { $ScriptRoot = (Get-Location).Path }
$ProjectRoot = Split-Path -Parent $ScriptRoot

$Entry     = Join-Path $ProjectRoot 'web_app.py'
$ConfDir   = Join-Path $ProjectRoot 'conf'
$StaticDir = Join-Path $ProjectRoot 'static'
$AppDir    = Join-Path $ScriptRoot $AppName
$ExePath   = Join-Path $AppDir "$AppName.exe"
$WorkDir   = Join-Path $ScriptRoot 'build'
$CacheDir  = Join-Path $env:LOCALAPPDATA 'ms-playwright'

function Write-Step([string]$Message)  { Write-Host "`n==> $Message" -ForegroundColor Cyan }
function Write-Ok([string]$Message)    { Write-Host "    [OK]  $Message" -ForegroundColor Green }
function Write-Note([string]$Message)  { Write-Host "    [!]   $Message" -ForegroundColor Yellow }

# ---------------------------------------------------------------- 1. 环境检查
Write-Step '检查运行环境'

if (-not (Test-Path -LiteralPath $Entry)) {
    throw "缺少入口文件：$Entry（build.ps1 需放在项目的 packaging 子目录下）"
}
foreach ($path in @((Join-Path $ConfDir 'config.ini'), (Join-Path $StaticDir 'index.html'))) {
    if (-not (Test-Path -LiteralPath $path)) { throw "缺少必要文件：$path" }
}

$pyVersion = (& $Python -c "import sys; print('%d.%d.%d' % sys.version_info[:3])").Trim()
if ($LASTEXITCODE -ne 0) { throw "无法运行 Python：$Python" }
& $Python -c "import sys; sys.exit(0 if sys.version_info >= (3, 8) else 1)"
if ($LASTEXITCODE -ne 0) { throw "需要 Python 3.8+，当前 $pyVersion" }
Write-Ok "Python $pyVersion"

$procName = [System.IO.Path]::GetFileNameWithoutExtension($ExePath)
$running = Get-Process -Name $procName -ErrorAction SilentlyContinue
if ($running) {
    $pids = ($running | ForEach-Object { $_.Id }) -join ', '
    throw "程序正在运行（PID: $pids），请先退出再打包"
}

# ---------------------------------------------------------------- 2. 依赖检查
Write-Step '检查依赖'

$probe = "import importlib.util as u; mods=['flask','playwright','PIL','pypinyin','pillow_heif','imageio_ffmpeg','PyInstaller']; print(','.join(m for m in mods if u.find_spec(m) is None))"
$missing = (& $Python -c $probe).Trim()
if ($LASTEXITCODE -ne 0) { throw '探测依赖失败，请确认 Python 环境可用' }

if ($missing) {
    if (-not $InstallDeps) {
        throw "缺少依赖：$missing。加 -InstallDeps 自动安装，或手动 pip install -r requirements.txt pyinstaller"
    }
    Write-Step '安装依赖'
    & $Python -m pip install -r (Join-Path $ProjectRoot 'requirements.txt')
    if ($LASTEXITCODE -ne 0) { throw 'pip install -r requirements.txt 失败' }
    & $Python -m pip install pyinstaller
    if ($LASTEXITCODE -ne 0) { throw 'pip install pyinstaller 失败' }
    $missing = (& $Python -c $probe).Trim()
    if ($missing) { throw "安装后仍缺少：$missing" }
}
Write-Ok '依赖齐备'

# ---------------------------------------------------------------- 3. 清理 / 备份
Write-Step '准备输出目录'

if ($Fresh) {
    foreach ($path in @($WorkDir, $AppDir)) {
        if (Test-Path -LiteralPath $path) { Remove-Item -LiteralPath $path -Recurse -Force }
    }
    Write-Ok '已清空 build 与上一个产物（.pw_profile 一并删除）'
} else {
    $distConfDir   = Join-Path $AppDir 'conf'
    $confBackupDir = Join-Path $WorkDir 'conf.dist.bak'
    if (Test-Path -LiteralPath $distConfDir) {
        New-Item -ItemType Directory -Force -Path $confBackupDir | Out-Null
        Copy-Item -Path (Join-Path $distConfDir '*') -Destination $confBackupDir -Recurse -Force
        Write-Ok '已备份上一次产物里的 conf 配置（公共 + 平台），构建后恢复'
    }
}

# ---------------------------------------------------------------- 4. PyInstaller
Write-Step 'PyInstaller 打包（onedir，内容目录 = exe 同级）'

$pyiArgs = @(
    '-m', 'PyInstaller'
    '--noconfirm', '--clean'
    '--onedir', '--console'
    '--name', $AppName
    '--contents-directory', '.'
    '--add-data', "$ConfDir;conf"
    '--add-data', "$StaticDir;static"
    '--collect-all', 'playwright'
    '--collect-all', 'pypinyin'
    '--collect-all', 'imageio_ffmpeg'
    '--hidden-import', '_pillow_heif'
    '--distpath', $ScriptRoot
    '--workpath', $WorkDir
    '--specpath', $WorkDir
    $Entry
)
& $Python @pyiArgs
if ($LASTEXITCODE -ne 0) { throw "PyInstaller 失败（退出码 $LASTEXITCODE）" }
if (-not (Test-Path -LiteralPath $ExePath)) { throw "未生成 $ExePath" }
Write-Ok "已生成 $ExePath"

# ---------------------------------------------------------------- 5. 定位驱动
Write-Step '定位包内 Playwright 驱动'

$nodeExe = $null
foreach ($candidate in @((Join-Path $AppDir 'playwright\driver\node.exe'),
                         (Join-Path $AppDir '_internal\playwright\driver\node.exe'))) {
    if (Test-Path -LiteralPath $candidate) { $nodeExe = $candidate; break }
}
if (-not $nodeExe) {
    $found = Get-ChildItem -LiteralPath $AppDir -Filter 'node.exe' -Recurse -File -ErrorAction SilentlyContinue |
             Where-Object { $_.DirectoryName -like '*playwright\driver' } |
             Select-Object -First 1
    if ($found) { $nodeExe = $found.FullName }
}
if (-not $nodeExe) { throw '产物中没有 playwright\driver\node.exe，--collect-all playwright 未生效' }

# node.exe 在 driver\ 下，browsers.json 与 .local-browsers 在 driver\package\ 下
$DriverDir = Split-Path -Parent $nodeExe
$DriverPkg = Join-Path $DriverDir 'package'
if (-not (Test-Path -LiteralPath $DriverPkg)) { throw "缺少驱动包目录：$DriverPkg" }
Write-Ok $DriverPkg

# ---------------------------------------------------------------- 6. 内置内核
if ($NoBrowsers) {
    Write-Note '已指定 -NoBrowsers：内核不随包分发，目标机需有 %LOCALAPPDATA%\ms-playwright 或使用 msedge 通道'
} else {
    Write-Step '同步 Chromium 内核到包内 .local-browsers'

    $manifestPath = Join-Path $DriverPkg 'browsers.json'
    if (-not (Test-Path -LiteralPath $manifestPath)) { throw "缺少 $manifestPath，无法确定内核版本" }
    $manifest = Get-Content -LiteralPath $manifestPath -Raw | ConvertFrom-Json
    $wanted = @($manifest.browsers | Where-Object {
        $_.installByDefault -and ($_.name -eq 'chromium' -or $_.name -eq 'chromium-headless-shell')
    })
    if ($wanted.Count -eq 0) { throw 'browsers.json 中没有 chromium 条目' }

    $localDir = Join-Path $DriverPkg '.local-browsers'
    New-Item -ItemType Directory -Force -Path $localDir | Out-Null

    foreach ($browser in $wanted) {
        # 目录名规则：chromium-headless-shell -> chromium_headless_shell
        $folder = ($browser.name -replace '-', '_') + '-' + $browser.revision
        $src    = Join-Path $CacheDir $folder
        $dst    = Join-Path $localDir $folder

        if (-not (Test-Path -LiteralPath $src)) {
            Write-Note "本机缓存缺少 $folder，尝试下载（约 150 MB）"
            & $Python -m playwright install chromium
            if ($LASTEXITCODE -ne 0 -or -not (Test-Path -LiteralPath $src)) {
                throw "获取内核 $folder 失败，请先执行：python -m playwright install chromium"
            }
        }

        if (Test-Path -LiteralPath (Join-Path $dst 'INSTALLATION_COMPLETE')) {
            Write-Ok "$folder 已在包内，跳过"
            continue
        }

        Write-Host "    复制 $folder ..."
        Copy-Item -LiteralPath $src -Destination $localDir -Recurse -Force

        if (-not (Test-Path -LiteralPath (Join-Path $dst 'INSTALLATION_COMPLETE'))) {
            throw "复制内核不完整：$dst"
        }
        if ($browser.name -eq 'chromium') {
            $chromeExe = Join-Path $dst 'chrome-win\chrome.exe'
            if (-not (Test-Path -LiteralPath $chromeExe)) { throw "内核缺少可执行文件：$chromeExe" }
        }
        Write-Ok "$folder -> .local-browsers"
    }
}

# ---------------------------------------------------------------- 7. 布局与运行库校验
Write-Step '校验产物布局'

$layoutOk = $true
foreach ($item in @(
    @{ Path = (Join-Path $AppDir 'conf\config.ini');   Label = 'conf\config.ini' },
    @{ Path = (Join-Path $AppDir 'static\index.html'); Label = 'static\index.html' }
)) {
    if (Test-Path -LiteralPath $item.Path) {
        Write-Ok $item.Label
    } else {
        $layoutOk = $false
        Write-Note "顶层缺少 $($item.Label)：程序会按 sys._MEIPASS 找资源，检查是否误改了 --contents-directory"
    }
}
if (-not $layoutOk) { throw '目录布局与代码假设不一致，请保持 --contents-directory .' }

$heifPyd = Get-ChildItem -LiteralPath $AppDir -Filter '_pillow_heif*.pyd' -Recurse -File -ErrorAction SilentlyContinue |
           Select-Object -First 1
if ($heifPyd) {
    Write-Ok '_pillow_heif 扩展已收录'
} else {
    Write-Note '未找到 _pillow_heif*.pyd，小红书 HEIC 图片将保留原文件不转 JPG'
}

$heifDll = Get-ChildItem -LiteralPath $AppDir -Filter 'libheif*.dll' -Recurse -File -ErrorAction SilentlyContinue |
           Select-Object -First 1
if (-not $heifDll) {
    Write-Note '未找到 libheif*.dll，尝试从 site-packages 补拷'
    $siteDir = (& $Python -c "import site; print(site.getsitepackages()[0])").Trim()
    $extra = @()
    $extra += @(Get-ChildItem -LiteralPath $siteDir -Filter 'libheif*.dll'  -File -ErrorAction SilentlyContinue)
    $extra += @(Get-ChildItem -LiteralPath $siteDir -Filter 'libde265*.dll' -File -ErrorAction SilentlyContinue)
    foreach ($dll in $extra) { Copy-Item -LiteralPath $dll.FullName -Destination $AppDir -Force }
    if ($extra.Count -gt 0) { Write-Ok "补拷 $($extra.Count) 个 HEIC 依赖 DLL" }
}

# ---------------------------------------------------------------- 8. 恢复配置
$distConf      = Join-Path $AppDir 'conf\config.ini'
$distConfDir   = Join-Path $AppDir 'conf'
$confBackupDir = Join-Path $WorkDir 'conf.dist.bak'
if (Test-Path -LiteralPath $confBackupDir) {
    Copy-Item -Path (Join-Path $confBackupDir '*') -Destination $distConfDir -Recurse -Force
    Write-Ok '已恢复上一次产物里的 conf 配置（公共 + 平台）'
}

if ($DownloadDir) {
    $content = Get-Content -LiteralPath $distConf -Raw -Encoding UTF8
    $content = [regex]::Replace($content, '(?m)^\s*download_dir\s*=.*$', "download_dir = $DownloadDir")
    # 必须写无 BOM 的 UTF-8，否则 configparser 会把 BOM 当成首行内容
    [System.IO.File]::WriteAllText($distConf, $content, (New-Object System.Text.UTF8Encoding($false)))
    Write-Ok "download_dir 已设为 $DownloadDir"
}

# ---------------------------------------------------------------- 9. 汇总
Write-Step '汇总'

$sizeBytes = (Get-ChildItem -LiteralPath $AppDir -Recurse -File -ErrorAction SilentlyContinue |
              Measure-Object -Property Length -Sum).Sum
if (-not $sizeBytes) { $sizeBytes = 0 }
Write-Host ("    产物目录：{0}" -f $AppDir)
Write-Host ("    产物体积：{0:N0} MB" -f ($sizeBytes / 1MB))

# ---------------------------------------------------------------- 10. 清理中间产物
if (-not $KeepWork) {
    Write-Step '清理中间产物'
    if (Test-Path -LiteralPath $WorkDir) {
        Remove-Item -LiteralPath $WorkDir -Recurse -Force -ErrorAction SilentlyContinue
    }
    if (Test-Path -LiteralPath $WorkDir) {
        Write-Note "未能删除 $WorkDir（可能被占用），可稍后手动删除或加 -KeepWork 跳过"
    } else {
        Write-Ok "已删除 $WorkDir，仅保留 $AppDir"
    }
}

Write-Host "`n下一步：" -ForegroundColor Cyan
Write-Host "  1) 运行 $ExePath"
Write-Host "  2) 首次扫码登录把 conf\config.ini 里 headless 改成 false"
Write-Host "  3) 交付前把 %LOCALAPPDATA%\ms-playwright 改名做一次离机验证"
Write-Host ''
