# ============================================================
# 虚拟键盘 — Nuitka onefile 一键打包脚本
# 用法: 在项目目录下直接执行  .\build.ps1
# 产物: .\虚拟键盘.exe
# ============================================================

$ErrorActionPreference = 'Stop'

# --- 路径配置 ---
$ProjectDir  = Split-Path -Parent $MyInvocation.MyCommand.Path
$SourcePy    = Join-Path $ProjectDir '虚拟键盘.py'
$IcoFile     = Join-Path $ProjectDir 'app_icon.ico'
$VenvPy      = Join-Path $ProjectDir '.venv\Scripts\python.exe'
$VenvSite    = Join-Path $ProjectDir '.venv\Lib\site-packages'
$BuildDir    = 'C:\nuitka_build'        # 必须英文路径！GCC 不接受中文

# --- 步骤 0: 准备 ---
Write-Host "`n[0/4] 准备..." -ForegroundColor Cyan

Stop-Process -Name python -Force -ErrorAction SilentlyContinue
Stop-Process -Name '虚拟键盘' -Force -ErrorAction SilentlyContinue
Start-Sleep -Seconds 1

# 清理旧构建残留（避免 PermissionError 锁目录）
if (Test-Path $BuildDir) {
    Get-ChildItem $BuildDir -Directory | Remove-Item -Recurse -Force -ErrorAction SilentlyContinue
} else {
    New-Item -ItemType Directory -Force $BuildDir | Out-Null
}

if (-not (Test-Path $SourcePy))  { throw "找不到 $SourcePy" }
if (-not (Test-Path $VenvPy))    { throw "找不到 $VenvPy（venv 没装？）" }

# --- 步骤 1: 复制源码 + 去 BOM ---
Write-Host "[1/4] 复制源码去 BOM → $BuildDir\虚拟键盘.py" -ForegroundColor Cyan

$DstPy = Join-Path $BuildDir '虚拟键盘.py'
& $VenvPy -c @"
with open(r'$SourcePy', 'rb') as f: data = f.read()
if data[:3] == b'\xef\xbb\xbf': data = data[3:]
with open(r'$DstPy', 'wb') as f: f.write(data)
print(f'  {len(data)} bytes, BOM stripped')
"@

if (Test-Path $IcoFile) {
    Copy-Item $IcoFile (Join-Path $BuildDir 'app_icon.ico') -Force
    Write-Host "  图标已复制"
}

# --- 步骤 2: Nuitka 编译 ---
Write-Host "[2/4] Nuitka 编译（首次或改代码会慢，ccache 命中会快很多）" -ForegroundColor Cyan
Write-Host "  预计 3~10 分钟，产物 ~10 MB`n" -ForegroundColor DarkGray

$env:PYTHONPATH = $VenvSite

& $VenvPy -m nuitka `
    --onefile `
    --lto=yes `
    --jobs=2 `
    --assume-yes-for-downloads `
    --windows-icon-from-ico=(Join-Path $BuildDir 'app_icon.ico') `
    --nofollow-import-to=tkinter,unittest,test,PIL,Pillow `
    --nofollow-import-to=lib2to3 `
    --nofollow-import-to=ssl,bz2,lzma `
    --output-dir=$BuildDir `
    --remove-output `
    (Join-Path $BuildDir '虚拟键盘.py')

if ($LASTEXITCODE -ne 0) { throw "Nuitka 编译失败 (exit=$LASTEXITCODE)" }

# --- 步骤 3: 复制产物回项目 ---
$BuiltExe = Join-Path $BuildDir '虚拟键盘.exe'
if (-not (Test-Path $BuiltExe)) { throw "编译完但没找到 $BuiltExe" }

Write-Host "[3/4] 复制产物回项目..." -ForegroundColor Cyan
Copy-Item $BuiltExe $ProjectDir -Force

$exe = Get-Item (Join-Path $ProjectDir '虚拟键盘.exe')
Write-Host "  $($exe.Name)  $([math]::Round($exe.Length/1MB,2)) MB  $($exe.LastWriteTime.ToString('HH:mm:ss'))"

# --- 步骤 4: 快速启动验证（可选）---
Write-Host "[4/4] 快速启动验证..." -ForegroundColor Cyan
& $exe
Start-Sleep -Seconds 15   # onefile 首次解压慢，等久一点

try {
    $r = Invoke-WebRequest -Uri 'http://127.0.0.1/debug?token=wxun888' `
        -UseBasicParsing -TimeoutSec 10
    $j = $r.Content | ConvertFrom-Json
    Write-Host "  HTTP $($r.StatusCode)  _IS_NUITKA_ONEFILE=$($j._IS_NUITKA_ONEFILE)  POS_FILE=$($j.POS_FILE)" -ForegroundColor Green
    $ok = $true
} catch {
    Write-Host "  验证失败: $_" -ForegroundColor Red
    $ok = $false
} finally {
    Stop-Process -Name '虚拟键盘' -Force -ErrorAction SilentlyContinue
}

# --- 完成 ---
Write-Host "`n========================================" -ForegroundColor $($ok ? 'Green' : 'Yellow')
if ($ok) {
    Write-Host "✓ 打包成功！双击 .\虚拟键盘.exe 即可运行" -ForegroundColor Green
} else {
    Write-Host "⚠ 产物已生成但自动验证失败，请手动启动 .\虚拟键盘.exe 测一下" -ForegroundColor Yellow
}
Write-Host "========================================" -ForegroundColor $($ok ? 'Green' : 'Yellow')
