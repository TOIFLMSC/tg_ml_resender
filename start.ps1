param([switch]$Worker,[switch]$Once,[switch]$NoBrowser)
$ErrorActionPreference="Stop"
Set-Location $PSScriptRoot
$target=Get-Content .local/ssh.json -Raw | ConvertFrom-Json
$cfg=Get-Content .local/config.json -Raw | ConvertFrom-Json
$port=[int]$cfg.port
$base="http://127.0.0.1:$port"
$connection=Start-Process -FilePath ssh.exe -ArgumentList @('-NT','-o','IdentitiesOnly=yes','-o','BatchMode=yes','-o','StrictHostKeyChecking=yes','-o','ExitOnForwardFailure=yes','-o','ServerAliveInterval=25','-i',('"'+$target.identity+'"'),'-L',"127.0.0.1:${port}:127.0.0.1:$port",$target.host) -WindowStyle Hidden -PassThru
try {
  $ready=$false
  for($i=0;$i -lt 40;$i++){
    Start-Sleep -Milliseconds 250
    if($connection.HasExited){throw "SSH connection failed. Check the local port and SSH key."}
    if(Get-NetTCPConnection -LocalPort $port -State Listen -OwningProcess $connection.Id -ErrorAction SilentlyContinue){
      $ready=(Invoke-RestMethod "$base/healthz" -TimeoutSec 8).status -eq 'ok'
      if($ready){break}
    }
  }
  if(!$ready){throw 'Tunnel is unavailable'}
  if(!$NoBrowser){Start-Process "$base/#login=$($cfg.ui_key)"}
  if($Worker){
    $flags=@()
    if($Once){$flags+='--once'}
    & .\.venv\Scripts\python.exe -m app.worker @flags
    if($LASTEXITCODE){throw 'Worker failed'}
  } elseif(!$Once){
    Write-Host "Agent Hub  $base"
    Wait-Process -Id $connection.Id
  }
} finally {
  if(!$connection.HasExited){$connection.Kill()}
}
