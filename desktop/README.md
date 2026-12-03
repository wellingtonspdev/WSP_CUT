# ViceCut Desktop (Windows)

Pipeline completo para empacotar e distribuir o ViceCut como aplicativo instalável no Windows (`ViceCut-Setup-1.0.0.exe`), com servidor Python embutido, bandeja do sistema (System Tray), inicialização automática com o Windows e assistente guiado de primeiro uso.

## Como gerar o instalador (`ViceCut-Setup-1.0.0.exe`)

Pré-requisitos na máquina de build:
- Python 3.10+ (`.venv` com `pystray` e `pyinstaller`)
- `ffmpeg.exe` e `ffprobe.exe` instalados (ex.: `winget install Gyan.FFmpeg`)
- Inno Setup 6 (`winget install -e --id JRSoftware.InnoSetup`)

Execute no PowerShell a partir da raiz do projeto:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File desktop\build.ps1
```

Saídas geradas (ignoradas pelo Git):
- `desktop\dist\ViceCut\ViceCut.exe`: pasta portátil pronta para execução (`onedir`, com `bin\ffmpeg.exe`, `bin\ffprobe.exe`, `bin\cloudflared.exe`, `web\` e fontes embutidas).
- `desktop\dist\ViceCut-Setup-1.0.0.exe`: instalador Windows completo (sem exigir privilégios de Administrador).

## Onde o aplicativo instala e guarda os dados

- **Programa instalado:** `%LOCALAPPDATA%\Programs\ViceCut`
- **Vídeos, clipes, banco local, modelo de voz e logs:** `%LOCALAPPDATA%\ViceCutData` (caminho curto para evitar limite de 260 caracteres do Windows no FFmpeg e no `sherpa-onnx`, preservado automaticamente em atualizações).
- **Inicialização automática:** chave `HKCU\Software\Microsoft\Windows\CurrentVersion\Run\ViceCut` executando `"...\ViceCut.exe" --minimized`.

## Opções de linha de comando (`ViceCut.exe`)

- `--minimized`: inicia o servidor silenciosamente na bandeja do sistema (usado ao ligar o Windows).
- `--port <N>`: define a porta local (padrão `8766`).
- `--browser`: abre o painel no navegador padrão em vez de janela dedicada `--app=`.
- `--no-tray`: executa o servidor em primeiro plano sem ícone de bandeja (útil para testes automatizados).

## Importar configurações de uma instalação local existente (sem alterar a build)

Se você já usa o servidor via Python (`d:\PeakCut\data` e `.env`) e quer migrar para o `ViceCut` instalado sem redigitar chaves de IA, contas ou perder vídeos/clipes, execute:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File desktop\import_local_config.ps1
```

Isso apenas configura `%LOCALAPPDATA%\ViceCutData\storage.json` apontando para a sua pasta `data` existente e copia o `.env` local — o instalador `ViceCut-Setup-1.0.0.exe` permanece 100% zerado para outros usuários. Use `-CopyInsteadOfLink` se preferir copiar todos os arquivos para `%LOCALAPPDATA%\ViceCutData`.
