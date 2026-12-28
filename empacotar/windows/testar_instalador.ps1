# Testa o instalador num Windows DESCARTAVEL (GitHub Actions): instala, usa, atualiza, remove
# e apaga os dados. Nao rode num computador em uso.
$ErrorActionPreference = "Stop"
if (-not $env:CI) { throw "Este teste apaga C:\ProgramData\MonitorRede: so roda no CI." }
$instalador = (Get-ChildItem dist\*-instalador.exe | Select-Object -First 1).FullName
$programa = "$env:ProgramFiles\MonitorRede"
$pasta = "$env:ProgramData\MonitorRede"

function Instalar {
    $p = Start-Process $instalador "/VERYSILENT /SUPPRESSMSGBOXES /NORESTART /LOG=instalador.log" -Wait -PassThru
    if ($p.ExitCode) { Get-Content instalador.log -Tail 40; throw "instalador: codigo $($p.ExitCode)" }
}
function Conferir($texto, $condicao) {
    if (-not $condicao) {
        Get-Content "$pasta\dados\logs\*.log" -Tail 30 -ErrorAction SilentlyContinue
        throw "FALHOU: $texto"
    }
    Write-Host "ok: $texto"
}
function Pedir($caminho, $metodo = "GET", $corpo = $null) {
    $h = @{ Authorization = $script:auth; "X-Monitor" = "1" }
    Invoke-WebRequest "http://127.0.0.1:8081$caminho" -Headers $h -Method $metodo -Body $corpo `
        -ContentType "application/json" -UseBasicParsing -TimeoutSec 20
}

Instalar
foreach ($s in "MonitorRedeAgente", "MonitorRedePainel") {
    Conferir "$s no ar" ((Get-Service $s).Status -eq "Running")
}
$conta = (Get-CimInstance Win32_Service -Filter "Name='MonitorRedePainel'").StartName
Conferir "painel com conta limitada ($conta)" ($conta -eq "NT SERVICE\MonitorRedePainel")
$permissoes = (Get-Acl "$pasta\config\monitor-rede.env").Access.IdentityReference.Value
Write-Host ($permissoes -join "; ")
Conferir "configuracao fechada para usuarios comuns" (-not ($permissoes -match "Users|Everyone|Authenticated"))
$regra = Get-NetFirewallRule -DisplayName "Monitor de Rede"
Conferir "regra do firewall" (@($regra).Count -eq 1 -and $regra.Enabled -eq "True")

$linha = Select-String "$pasta\config\monitor-rede.env" -Pattern "^DASH_PASS=(.+)$"
$senha = $linha.Matches[0].Groups[1].Value
$auth = "Basic " + [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes("admin:$senha"))
Conferir "painel responde" ((Pedir "/").StatusCode -eq 200)
Conferir "metricas" ((Pedir "/api/metricas").Content -match '"total"')
# O servico do painel roda com conta limitada: precisa enxergar as placas e as unidades
$opcoes = ((Pedir "/api/configuracoes").Content | ConvertFrom-Json).opcoes
Write-Host ("redes: " + (@($opcoes.REDES.valor) -join ", ") + " | unidades: " + (@($opcoes.PARTICOES.valor) -join ", "))
Conferir "lista as redes do computador" (@($opcoes.REDES).Count -ge 1)
Conferir "lista as unidades do computador" (@($opcoes.PARTICOES.valor) -contains "$env:SystemDrive\")
Conferir "salva ajustes" ((Pedir "/api/configuracoes" "PUT" '{"valores":{"INTERVALO":"77"}}').StatusCode -eq 200)
Start-Sleep 8
Conferir "agente aplicou o ajuste" ((Get-Content "$pasta\dados\ajustes.json" -Raw) -match "77" -and
    (Get-Service MonitorRedeAgente).Status -eq "Running")

Instalar
Conferir "atualizacao manteve senha e ajustes" ((Pedir "/api/configuracoes").Content -match "77")
& "$programa\MonitorRede.exe" reiniciar
Conferir "reiniciar" ($LASTEXITCODE -eq 0)

Start-Process "$programa\unins000.exe" "/VERYSILENT /SUPPRESSMSGBOXES /NORESTART" -Wait
Start-Sleep 5
Conferir "servicos removidos" (-not (Get-Service MonitorRede* -ErrorAction SilentlyContinue))
Conferir "dados mantidos" (Test-Path "$pasta\dados\rede_monitor.db")
Remove-Item $pasta -Recurse -Force

# Porta padrao ocupada por outro programa: o painel sobe em outra e o atalho acompanha
$ocupante = [Net.Sockets.TcpListener]::new([Net.IPAddress]::Any, 8081)
$ocupante.Start()
Instalar
Conferir "painel no ar com a 8081 ocupada" ((Get-Service MonitorRedePainel).Status -eq "Running")
$porta = [int](Get-Content "$pasta\dados\ajustes.json" -Raw | ConvertFrom-Json).PORTA
Conferir "trocou de porta ($porta)" ($porta -gt 8081)
Conferir "atalho aponta para a porta nova" ((Get-Content "$programa\painel.url" -Raw) -match "localhost:$porta/")
$linha = Select-String "$pasta\config\monitor-rede.env" -Pattern "^DASH_PASS=(.+)$"
$auth = "Basic " + [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes("admin:" + $linha.Matches[0].Groups[1].Value))
$resposta = Invoke-WebRequest "http://127.0.0.1:$porta/" -Headers @{ Authorization = $auth } -UseBasicParsing -TimeoutSec 20
Conferir "painel responde na porta nova" ($resposta.StatusCode -eq 200)
$ocupante.Stop()
Start-Process "$programa\unins000.exe" "/VERYSILENT /SUPPRESSMSGBOXES /NORESTART" -Wait
Start-Sleep 5
Conferir "atalho removido" (-not (Test-Path "$programa\painel.url"))
Remove-Item $pasta -Recurse -Force
