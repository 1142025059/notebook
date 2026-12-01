# 本地开发服务管理：.\dev.ps1 start | stop | status | restart
# 同时管理两个进程：
#   API  http://127.0.0.1:8000  （uvicorn app.main:app，--reload）
#   MCP  http://127.0.0.1:8765/mcp（python -m mcp_server，无热重载）
# 日志写入 data\uvicorn*.log / data\mcp*.log
param([string]$Action = "status")

$ApiPort = 8000
$McpPort = 8765
$Root = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $Root

function Get-ServerPid([int]$Port) {
    $conn = Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($conn) { return $conn.OwningProcess }
    return $null
}

function Clear-ProxyEnv {
    # 清掉进程里的代理环境变量再启动服务。
    # 本机把代理指向 127.0.0.1:7890 且软件常没运行；同名大小写变体
    # （HTTPS_PROXY / https_proxy）在 Windows 环境块里并存时，.NET 构建
    # 环境字典会抛「已添加了具有相同键的项」，Start-Process 因此起不来。
    # 服务内部所有外部请求都显式直连，不依赖这些变量。
    foreach ($name in @('HTTP_PROXY', 'HTTPS_PROXY', 'http_proxy', 'https_proxy',
                        'ALL_PROXY', 'all_proxy')) {
        for ($i = 0; $i -lt 4; $i++) {
            $cur = [System.Environment]::GetEnvironmentVariable($name, 'Process')
            if ([string]::IsNullOrEmpty($cur)) { break }
            [System.Environment]::SetEnvironmentVariable($name, $null, 'Process')
        }
    }
}

function Start-ManagedService {
    param(
        [string]$Name,
        [int]$Port,
        [string[]]$Arguments,
        [string]$Log,
        [string]$ErrLog
    )
    $existing = Get-ServerPid $Port
    if ($existing) {
        Write-Host "$Name 已在运行 (PID $existing)，无需重复启动"
        return
    }
    Clear-ProxyEnv
    Start-Process -FilePath "$Root\.venv\Scripts\python.exe" `
        -ArgumentList $Arguments `
        -WorkingDirectory $Root -WindowStyle Hidden `
        -RedirectStandardOutput "$Root\data\$Log" `
        -RedirectStandardError "$Root\data\$ErrLog"
    Start-Sleep -Seconds 1
    # 服务绑定端口需要一点时间，轮询确认
    $pid2 = $null
    foreach ($i in 1..12) {
        $pid2 = Get-ServerPid $Port
        if ($pid2) { break }
        Start-Sleep -Milliseconds 700
    }
    if ($pid2) { Write-Host "$Name 已启动 (PID $pid2)，日志: data\$Log" }
    else { Write-Host "$Name 启动失败，查看 data\$ErrLog" }
}

switch ($Action.ToLower()) {
    "start" {
        Start-ManagedService -Name "API" -Port $ApiPort -Log "uvicorn.log" -ErrLog "uvicorn.err.log" `
            -Arguments @('-m', 'uvicorn', 'app.main:app', '--host', '127.0.0.1', '--port', "$ApiPort",
                         '--reload', '--reload-dir', 'app', '--log-config', 'logging.json')
        Start-ManagedService -Name "MCP" -Port $McpPort -Log "mcp.log" -ErrLog "mcp.err.log" `
            -Arguments @('-m', 'mcp_server')
    }
    "stop" {
        # 端口占用者是进程树的叶子（worker），要向上找到树根再整树杀掉，
        # 否则根进程会残留成看不见的后台进程。这里同时匹配 API 和 MCP 的入口。
        $roots = @()
        foreach ($p in (Get-CimInstance Win32_Process -Filter "Name='python.exe'")) {
            $cmd = $p.CommandLine
            if (-not $cmd -or ($cmd -notlike '*-m uvicorn*' -and $cmd -notlike '*-m mcp_server*')) {
                continue
            }
            $parent = Get-CimInstance Win32_Process -Filter "ProcessId=$($p.ParentProcessId)" -ErrorAction SilentlyContinue
            $parentCmd = if ($parent) { $parent.CommandLine } else { '' }
            $parentManaged = $parentCmd -and ($parentCmd -like '*-m uvicorn*' -or $parentCmd -like '*-m mcp_server*')
            if (-not $parentManaged) { $roots += $p.ProcessId }
        }
        if (-not $roots) { Write-Host "未在运行"; exit }
        foreach ($r in $roots) { taskkill /F /T /PID $r | Out-Null }
        Write-Host "已停止（进程树根: $($roots -join ', ')）"
    }
    "status" {
        foreach ($svc in @(
            @{ Name = 'API'; Port = $ApiPort; Log = 'uvicorn.log' },
            @{ Name = 'MCP'; Port = $McpPort; Log = 'mcp.log' }
        )) {
            $p = Get-ServerPid $svc.Port
            if ($p) {
                $proc = Get-Process -Id $p
                Write-Host "$($svc.Name) 运行中: PID $($proc.Id)，端口 $($svc.Port)，内存 $([math]::Round($proc.WorkingSet64 / 1MB)) MB，日志 data\$($svc.Log)"
            } else {
                Write-Host "$($svc.Name) 未在运行（端口 $($svc.Port)）"
            }
        }
    }
    "restart" {
        & $PSCommandPath stop
        Start-Sleep -Seconds 1
        & $PSCommandPath start
    }
    default { Write-Host "用法: .\dev.ps1 start|stop|status|restart" }
}