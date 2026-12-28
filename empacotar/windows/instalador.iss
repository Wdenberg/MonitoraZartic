; Inno Setup 6: iscc /DVersao=2.5.1 empacotar\windows\instalador.iss   (depois do PyInstaller)
#ifndef Versao
  #error Informe a versao: iscc /DVersao=x.y.z
#endif

[Setup]
AppId={{6B0F0C1E-8E0B-4C52-9C53-6A1D6B7E2F41}
AppName=Monitor de Rede
AppVersion={#Versao}
AppPublisher=Zartic
DefaultDirName={autopf}\MonitorRede
DisableProgramGroupPage=yes
DefaultGroupName=Monitor de Rede
PrivilegesRequired=admin
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
MinVersion=10.0
OutputDir=..\..\dist
OutputBaseFilename=MonitorRede-{#Versao}-instalador
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
UninstallDisplayIcon={app}\MonitorRede.exe

[Languages]
Name: "pt"; MessagesFile: "compiler:Languages\BrazilianPortuguese.isl"

[InstallDelete]
Type: filesandordirs; Name: "{app}\_internal"

[Files]
Source: "..\..\dist\MonitorRede\*"; DestDir: "{app}"; Flags: recursesubdirs ignoreversion

[INI]
; So o valor inicial: o programa regrava o arquivo com a porta configurada ao iniciar os servicos
Filename: "{app}\painel.url"; Section: "InternetShortcut"; Key: "URL"; String: "http://localhost:8081/"; Flags: createkeyifdoesntexist

[Icons]
Name: "{group}\Painel do Monitor de Rede"; Filename: "{app}\painel.url"
Name: "{group}\Reiniciar serviços"; Filename: "{app}\MonitorRede.exe"; Parameters: "reiniciar"

[Run]
; Pelo explorer.exe (64 bits) e nao abrindo a URL direto: o instalador e de 32 bits, e em
; PCs em que o Edge foi removido (Winhance, OpenWebSearch) o link http passa por um
; redirecionador em System32, que um programa de 32 bits nao enxerga ("ShellExecuteEx
; falhou; codigo 2").
Filename: "{win}\explorer.exe"; Parameters: """{app}\painel.url"""; Description: "Abrir o painel (usuário: admin)"; Flags: postinstall nowait skipifsilent; Check: InstalouBem

[UninstallRun]
Filename: "{app}\MonitorRede.exe"; Parameters: "desinstalar"; Flags: runhidden waituntilterminated; RunOnceId: "Servicos"

[UninstallDelete]
Type: files; Name: "{app}\painel.url"

[Code]
var
  PaginaSenha: TInputQueryWizardPage;
  Resultado: Integer;

function EnderecoPainel: String;
begin
  Result := GetIniString('InternetShortcut', 'URL', '', ExpandConstant('{app}\painel.url'));
end;

function PrimeiraVez: Boolean;
begin
  Result := not FileExists(ExpandConstant('{commonappdata}\MonitorRede\config\monitor-rede.env'));
end;

function InstalouBem: Boolean;
begin
  Result := Resultado = 0;
end;

procedure InitializeWizard;
begin
  PaginaSenha := CreateInputQueryPage(wpSelectDir, 'Senha do painel',
    'O painel web pede usuário e senha.',
    'O usuário é "admin". Escolha uma senha com pelo menos 8 caracteres. As outras configurações ficam no botão da engrenagem do painel.');
  PaginaSenha.Add('Senha:', True);
  PaginaSenha.Add('Repita a senha:', True);
end;

function ShouldSkipPage(PageID: Integer): Boolean;
begin
  Result := (PageID = PaginaSenha.ID) and not PrimeiraVez;
end;

function NextButtonClick(CurPageID: Integer): Boolean;
var
  Senha: String;
begin
  Result := True;
  if (CurPageID = PaginaSenha.ID) and not WizardSilent then
  begin
    Senha := PaginaSenha.Values[0];
    Result := False;
    if Senha <> PaginaSenha.Values[1] then
      MsgBox('As senhas não são iguais.', mbError, MB_OK)
    else if (Length(Senha) < 8) or (Senha <> Trim(Senha)) or (Senha[1] = '"') or (Senha[1] = '''') then
      MsgBox('Use pelo menos 8 caracteres, sem espaço nas pontas e sem começar com aspas.', mbError, MB_OK)
    else
      Result := True;
  end;
end;

function PrepareToInstall(var NeedsRestart: Boolean): String;
var
  Codigo: Integer;
begin
  Result := '';
  { Atualizacao: os arquivos do programa ficam presos enquanto os servicos rodam }
  if FileExists(ExpandConstant('{app}\MonitorRede.exe')) then
    if not Exec(ExpandConstant('{app}\MonitorRede.exe'), 'parar', '', SW_HIDE, ewWaitUntilTerminated, Codigo) or (Codigo <> 0) then
      Result := 'Não consegui parar os serviços do Monitor de Rede. Pare-os e tente de novo.';
end;

procedure CurStepChanged(CurStep: TSetupStep);
var
  Arquivo, Parametros, Endereco: String;
  Linhas: TArrayOfString;
begin
  if CurStep <> ssPostInstall then
    Exit;
  Endereco := EnderecoPainel;
  Parametros := 'instalar';
  Arquivo := ExpandConstant('{tmp}\senha.txt');
  if PaginaSenha.Values[0] <> '' then
  begin
    SetArrayLength(Linhas, 1);
    Linhas[0] := PaginaSenha.Values[0];
    SaveStringsToUTF8File(Arquivo, Linhas, False);
    Parametros := 'instalar "' + Arquivo + '"';
  end;
  if not Exec(ExpandConstant('{app}\MonitorRede.exe'), Parametros, '', SW_HIDE, ewWaitUntilTerminated, Resultado) then
    Resultado := 1;
  DeleteFile(Arquivo);
  if Resultado <> 0 then
    SuppressibleMsgBox('O programa foi copiado, mas os serviços não subiram.' + #13#10 +
      'Veja o motivo em ' + ExpandConstant('{commonappdata}\MonitorRede\dados\logs') + ' (comece por instalacao.log).', mbError, MB_OK, IDOK)
  else if EnderecoPainel <> Endereco then
    SuppressibleMsgBox('O endereço do painel neste computador é ' + EnderecoPainel + #13#10 +
      'A porta padrão (8081) pode estar em uso por outro programa. O atalho no menu Iniciar já abre o endereço certo.', mbInformation, MB_OK, IDOK);
end;
