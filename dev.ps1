# 本地开发服务管理：.\dev.ps1 start | stop | status | restart
# 服务以隐藏后台进程运行，日志写入 data\uvicorn.log / data\uvicorn.err.log
param([string]$Action = "status")

$Port = 8000
$Root = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $Root

function Get-ServerPid {
    $conn = Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($conn) { return $conn.OwningProcess }
    return $null
}

function Clear-ProxyEnv {
    # 清掉进程里的代理环境变量再启动服务。
    # 本机把代理指向 127.0.0.1:7890 且软件常没运行；同名大小写变体
    # （HTTPS_PROXY / https_proxy）在 Windows 环境块里并存时，.NET 构建
    # 环境字典会抛「已添加了具有相同键的项」，Start-Process 因此起不来。
    # 服务内部所有外部请求都用 ProxyHandler({}) 直连，不依赖这些变量。
    foreach ($name in @('HTTP_PROXY', 'HTTPS_PROXY', 'http_proxy', 'https_proxy',
                        'ALL_PROXY', 'all_proxy')) {
        for ($i = 0; $i -lt 4; $i++) {
            $cur = [System.Environment]::GetEnvironmentVariable($name, 'Process')
            if ([string]::IsNullOrEmpty($cur)) { break }
            [System.Environment]::SetEnvironmentVariable($name, $null, 'Process')
        }
    }
}

switch ($Action.ToLower()) {
    "start" {
        $existing = Get-ServerPid
        if ($existing) { Write-Host "已在运行 (PID $existing)，无需重复启动"; exit }
        Clear-ProxyEnv
        Start-Process -FilePath "$Root\.venv\Scripts\python.exe" `
            -ArgumentList '-m', 'uvicorn', 'app.main:app', '--host', '127.0.0.1', '--port', "$Port", '--reload', '--log-config', 'logging.json' `
            -WorkingDirectory $Root -WindowStyle Hidden `
            -RedirectStandardOutput "$Root\data\uvicorn.log" -RedirectStandardError "$Root\data\uvicorn.err.log"
        Start-Sleep -Seconds 1
        # 服务绑定端口需要一点时间，轮询确认
        $pid2 = $null
        foreach ($i in 1..10) {
            $pid2 = Get-ServerPid
            if ($pid2) { break }
            Start-Sleep -Milliseconds 700
        }
        if ($pid2) { Write-Host "已启动 (PID $pid2)，日志: data\uvicorn.log" }
        else { Write-Host "启动失败，查看 data\uvicorn.err.log" }
    }
    "stop" {
        # 端口占用者是进程树的叶子（worker），要向上找到树根（python -m uvicorn）再整树杀掉，
        # 否则根进程会残留成看不见的后台进程
        $roots = @()
        foreach ($p in (Get-CimInstance Win32_Process -Filter "Name='python.exe'")) {
            if ($p.CommandLine -and $p.CommandLine -like '*-m uvicorn*') {
                $parent = Get-CimInstance Win32_Process -Filter "ProcessId=$($p.ParentProcessId)" -ErrorAction SilentlyContinue
                if (-not ($parent -and $parent.CommandLine -and $parent.CommandLine -like '*-m uvicorn*')) {
                    $roots += $p.ProcessId
                }
            }
        }
        if (-not $roots) { Write-Host "未在运行"; exit }
        foreach ($r in $roots) { taskkill /F /T /PID $r | Out-Null }
        Write-Host "已停止（进程树根: $($roots -join ', ')）"
    }
    "status" {
        $p = Get-ServerPid
        if ($p) {
            $proc = Get-Process -Id $p
            Write-Host "运行中: PID $($proc.Id)，内存 $([math]::Round($proc.WorkingSet64 / 1MB)) MB"
            Write-Host "日志: data\uvicorn.log / data\uvicorn.err.log"
        } else { Write-Host "未在运行" }
    }
    "restart" {
        & $PSCommandPath stop
        Start-Sleep -Seconds 1
        & $PSCommandPath start
    }
    default { Write-Host "用法: .\dev.ps1 start|stop|status|restart" }
}
