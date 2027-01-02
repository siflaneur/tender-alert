# 注册 Windows 定时任务「TenderAlert」：默认每天 10:00、15:00、22:00 各运行一次（2026-11-04 用户确认）。
# 综合采购一次最多只能看最新 100 条，跑得勤一点就不容易漏（见 README「关于综合采购」）。
# 默认开启「睡眠唤醒运行」（-WakeToRun），若云端已托管主任务、本机仅补充少量来源（如 ccgp），可加 -NoWake 避免半夜唤醒电脑；
# 没唤醒成功或关机了的话，开机后会补跑一次（-StartWhenAvailable）。
# 用 pythonw.exe 直接运行，不会弹出终端窗口；运行情况看 logs\tender-alert.log。
#
# 全量注册：pwsh -File install-task.ps1
# 仅补 ccgp：pwsh -File install-task.ps1 -Sources ccgp -QuietEmpty -NoWake
# 查看：Get-ScheduledTask -TaskName TenderAlert,TenderAlertRetry
# 删除：Unregister-ScheduledTask -TaskName TenderAlert,TenderAlertRetry -Confirm:$false

param(
    [string]$Sources = '',
    [switch]$QuietEmpty,
    [switch]$NoWake,
    [string[]]$Times = @('10:00', '15:00', '22:00'),
    [string]$RetryTime = '11:00'
)

$pythonw = Join-Path $PSScriptRoot '.venv\Scripts\pythonw.exe'
if (-not (Test-Path $pythonw)) {
    Write-Error "找不到 $pythonw，请先按 README 创建 .venv"
    exit 1
}

$argParts = @('-m', 'tender_alert')
if ($Sources) {
    $argParts += @('--sources', $Sources)
}
if ($QuietEmpty) {
    $argParts += '--quiet-empty'
}
$argument = $argParts -join ' '

$action = New-ScheduledTaskAction -Execute $pythonw -Argument $argument -WorkingDirectory $PSScriptRoot
$triggers = $Times | ForEach-Object { New-ScheduledTaskTrigger -Daily -At $_ }
$settingsParams = @{
    StartWhenAvailable      = $true
    AllowStartIfOnBatteries = $true
    DontStopIfGoingOnBatteries = $true
    ExecutionTimeLimit      = (New-TimeSpan -Minutes 45)
}
if (-not $NoWake) {
    $settingsParams['WakeToRun'] = $true
}
$settings = New-ScheduledTaskSettingsSet @settingsParams

$desc = if ($Sources) { "上海保险招标提醒（仅 $Sources）" } else { '上海保险招标提醒' }
Register-ScheduledTask -TaskName 'TenderAlert' -Description $desc `
    -Action $action -Trigger $triggers -Settings $settings -Force | Out-Null
Write-Host "已注册定时任务 TenderAlert：每天 $($Times -join '、') 运行（参数：$argument；唤醒：$(if ($NoWake) { '关闭' } else { '开启' })）"

if ($RetryTime) {
    $retryArg = "$argument --retry-digest"
    $retryAction = New-ScheduledTaskAction -Execute $pythonw -Argument $retryArg -WorkingDirectory $PSScriptRoot
    $retryTrigger = New-ScheduledTaskTrigger -Daily -At $RetryTime
    Register-ScheduledTask -TaskName 'TenderAlertRetry' -Description "$desc（汇总失败补发）" `
        -Action $retryAction -Trigger $retryTrigger -Settings $settings -Force | Out-Null
    Write-Host "已注册补发任务 TenderAlertRetry：每天 $RetryTime 检查补发（参数：$retryArg）"
}
