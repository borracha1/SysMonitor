Atualizado em 2026-12-14 (1.6.1 publicada)

# SysMonitor · entrada para agentes
Monitor local de rede, CPU, GPU e memória para usuários de Windows com HVCI ativo.
Há widget Tkinter integrado à barra e alternativa de três ícones na bandeja.
Stack: Python 3 (mínimo sintático 3.10), Tkinter, psutil, ctypes/Win32, NVML e LHM/PawnIO.
Versões verificadas em 2026-10-08: Python 3.14, LibreHardwareMonitor 0.9.6, PawnIO 2.2.0.0; não há manifesto com versões.

## Comandos (para tarefas futuras; não executados nesta documentação)
```text
python3 sys_monitor.py
python3 tray_monitor.py
python3 sensors.py
python3 create_shortcut.py
```
Testes automatizados (stdlib, na raiz): `py -3.12 -m unittest discover -s tests -v`. Build do exe e do instalador: `powershell -NoProfile -ExecutionPolicy Bypass -File build.ps1` (ver build-e-uso.md).

## Estado
Versão 1.1.0 (`version.py`) publicada em 2026-11-14: `main` = `versao-1.1`, tag `v1.1.0`, release oficial (Latest), aprovada pelo Mateus após teste real.
Inclui a 1.0.3 (avisos por família), o histórico (5/15 min/1 h/4 h, zoom, seleção com resumo, filtro), duas janelas abertas pelo clique no widget (Tráfego; Latência e perda, com uma linha por IP e faixas de perda; CSV de 11 colunas, lê 7 e 9) e o top 3 de programas por CPU e por memória em tooltip do widget e da bandeja. 480 testes OK. Pendências: assinatura de código; `pip-audit` limpo (2026-11-14). Detalhes em [estado.md](estado.md).

## Se a tarefa mexe em… leia…
| Se a tarefa mexe em… | Leia |
|---|---|
| como as telas estão hoje (capturas com legenda) | [telas.md](telas.md) |
| módulos, fluxo de dados, concorrência ou armazenamento | [arquitetura.md](arquitetura.md) |
| coleta, GPU, temperatura da CPU, falhas de sensores | [sensores-coleta.md](sensores-coleta.md) |
| widget, barra de tarefas, bandeja, renderização | [interface.md](interface.md) e [armadilhas.md](armadilhas.md) |
| execução, dependências, atalhos, configuração, testes, build do exe/instalador | [build-e-uso.md](build-e-uso.md) |
| sumiço, travamento, Explorer, ctypes ou regressão | [armadilhas.md](armadilhas.md) |
| histórico, limitações, pendências ou versão | [estado.md](estado.md) |
| discos: coluna do widget, janela Discos, E/S por processo | [interface.md](interface.md), [arquitetura.md](arquitetura.md), [sensores-coleta.md](sensores-coleta.md) e [telas.md](telas.md) |
| tooltip do top 3 de CPU/MEM (widget e bandeja) | [interface.md](interface.md), [arquitetura.md](arquitetura.md) e [armadilhas.md](armadilhas.md) |
| relatório de conexões/IPs, tráfego por IP (ETW), bandeiras, colunas e Firewall | [interface.md](interface.md) e [arquitetura.md](arquitetura.md) |

## Versão 1.6.1 (publicada)
- **Unidade `B/s` ↔ `bps` e seções redimensionáveis em `Conexões e IPs` (`ip_history.py`, `ip_report_ui.py`):** botões `Taxa: [B/s] [bps]` na barra de controles alternando velocidades ao vivo entre Bytes/s e bits/s (resumo, tabela, detalhes e HTML), divisórias arrastáveis vertical (tabela × detalhes) e horizontais (3 seções do painel de detalhes com `wraplength` dinâmico), redimensionamento livre de todas as colunas da tabela (tudo persistido em `[ip_report]` com opção `Restaurar comprimento das seções` em `Colunas ▾`) e correção de ordem no botão `Limpar`.
- **Correção do filtro `Estado: Todos`, bloqueados e período personalizado `Até` (`ip_history.py`, `ip_report_ui.py`):** `Agora` sincroniza explicitamente com `Ativas agora`, escolher `Todos`/`Só histórico`/`Bloqueados (Firewall)`/`Suspeitos / Reputação` saindo de `Agora` muda o período para `Tudo` (nunca mais esconde histórico/bloqueados), IPs bloqueados no Firewall entram na tabela mesmo com 0 bytes no período, resumo KPI é recalculado após os filtros de estado, e `Até: dd/mm/aaaa` sem hora expande para `23:59:59`.
- **Reputação e lista de IPs suspeitos (`ip_reputation.py`, `ip_report_ui.py`, `ip_history.py`, `sys_monitor.py`):** cruzamento 100% local (sem enviar IPs do usuário a serviços externos) com 7 feeds públicos em cache JSON (`data_dir()/ip-reputation-cache.json`, TTL 6 h: Spamhaus DROP v4/v6/ASN-DROP, abuse.ch Feodo C2, Emerging Threats, CINS Army e Tor Exit) + heurísticas offline (portas de alto risco, executáveis em `Temp`/`Downloads`/`Users\Public` e upload anômalo sem identificação), coluna `Risco`, filtro `Suspeitos / Reputação`, botão `Suspeitos (N)`, diálogo dedicado `SysMonitor · IPs Suspeitos e Reputação` e links sob demanda (AbuseIPDB, VirusTotal, Shodan). Publicada em 2026-12-14: `main` = `versao-1.6.1`, tag `v1.6.1`, release oficial (Latest). 683 testes OK. `version.py` = 1.6.1.

## Versão 1.6.0 (publicada)
- **MEM e Disco em 2 linhas + múltiplos discos em alerta (`disk_monitor.py`, `sys_monitor.py`):** layout vertical compacto na barra de tarefas (`MEM` em cima / `%` embaixo; `🖴 D:` em cima / `%` embaixo) e exibição simultânea de até 6 discos acima de `disk_low`, cada um com sua própria cor de nível.
- **Relatório de Conexões e IPs (`net_etw.py`, `disk_etw.py`, `ip_history.py`, `ip_enrichment.py`, `country_flags.py`, `firewall_manager.py`, `ip_report_ui.py`, `traffic_history_ui.py`):** janela `SysMonitor · Conexões e IPs` com conexões ao vivo e histórico SQLite WAL (IPv4/IPv6, TCP + UDP/QUIC via ETW `/net-ip`), tráfego e duração por períodos predefinidos ou personalizados, enriquecimento rDNS + GeoIP HTTPS + RDAP oficial com cache (IPs locais nunca saem do PC), bandeirinhas coloridas de país em Python puro (tabela, detalhes e HTML), filtro de colunas persistido em `[ip_report]` (`Colunas ▾` e clique direito no cabeçalho), e bloqueio/desabilitação/remoção no Firewall do Windows por IP ou executável `.exe` (via `POST 127.0.0.1:18573/firewall` autenticado por token ou fallback UAC único, com diálogo `SysMonitor · Regras de Firewall`). Publicada em 2026-12-10: `main` = `versao-1.6`, tag `v1.6.0`, release oficial (Latest). 672 testes OK. `version.py` = 1.6.0.

## Versão 1.5.1 (publicada)
- Margens dinâmicas no gráfico de Tráfego/Latência (sem corte em rótulos largos como `159.4 Mbps`), temperatura de SSD SATA (`/ssd/`) com tolerância a falhas transitórias do LHM, processos por disco em tempo real via ETW (`SysMonitor-DiskIO.exe` sem janela de console + tarefa elevada `SysMonitor DiskIO`, widget sem admin), letras no cabeçalho dos discos (`Disco 0 (J:) · SSD 1TB`) e barra de filtro/ordenação (`Disco`, `Letra`, `Nome`, `Espaço usado`, `% de uso`). Publicada em 2026-12-06: `main` = `versao-1.5.1`, tag `v1.5.1`, release oficial (Latest). 634 testes OK. `version.py` = 1.5.1.

## Versão 1.5.0 (publicada)
- **Tela `SysMonitor · Discos` evoluída (`disk_monitor.py`, `disk_ui.py`, `top_processes.py`):** programas usando disco agora (top 5 em E/S global aprox. com `↓ Leitura` e `↑ Escrita` separadas, botão `Monitor de Recursos`, coleta ativa só com a janela aberta), alertas e recomendações quando um volume atinge Warning/High (com `Limpeza de disco`, `Maiores pastas` sob demanda em thread própria e `Armazenamento` no `C:`), toast automático com histerese de 3% ao cruzar espaço crítico (`[disk] notify_low_space=true`), temperatura dos discos via LHM, percentual de espaço, resumo no topo e rolagem automática.
- **Tamanho de texto e ícones (`ui_scale.py`, `ui_scale_ui.py`, `sys_monitor.py`, `taskbar_session.py`, `disk_ui.py`, `traffic_history_ui.py`):** opção `Tamanho do texto e ícones…` no menu (todos os modos) com prévia ao vivo para texto na barra (`6–14 pt`), ícones na barra (`6–18 pt`, com vínculo opcional e encolhimento proporcional) e escala das janelas de detalhes (`80–160%`), persistidos atomicamente em `[window]`.
- Publicada em 2026-12-05: `main` = `versao-1.5`, tag `v1.5.0`, release oficial (Latest). 619 testes OK. `version.py` = 1.5.0.

## Versão 1.4.0 (publicada)
Hover nos gráficos de **Tráfego** e **Latência e perda**: ao passar o mouse sobre os gráficos, mostra linha vertical guia, marcadores sobre as curvas ativas e caixa de detalhes com horário (ou intervalo/pico em pixels agregados), velocidades ↓/↑ ou RTT por IP configurado e estado de perda, respeitando o filtro clicável da legenda, buracos de coleta, arraste de seleção, zoom e atualização automática. Publicada em 2026-12-04: `main` = `versao-1.4`, tag `v1.4.0`, release oficial (Latest). 599 testes OK. `version.py` = 1.4.0.

## Versão 1.3.1 (publicada)
Correção do modo compacto: aplica imediatamente os itens escolhidos no nível 1 (ocultando MEM/Discos e mantendo `v4/v6` separados por padrão quando couber), deixando o total `↑/↓` só para aperto extremo (nível 2). Publicada em 2026-12-03: `main` = `versao-1.3.1`, tag `v1.3.1`, release oficial (Latest). 585 testes OK. `version.py` = 1.3.1.

## Versão 1.3.0 (publicada)
Foco ao clicar nas janelas de detalhes, espaçamento de 5 px entre colunas, modo compacto configurável (`Modo compacto…`), tela Discos em cartões com barra de Uso e colunas fixas de leitura/escrita, e períodos de 12 h e 24 h em Tráfego e Latência. Publicada em 2026-12-01: `main` = `versao-1.3`, tag `v1.3.0`, release oficial (Latest). 583 testes OK. `version.py` = 1.3.0.

## Versão 1.2.0 (publicada)
Discos (coluna no widget, janela `SysMonitor · Discos`, top 3 por E/S) publicada em 2026-11-16: `main` = `versao-1.2`, tag `v1.2.0`, release oficial (Latest). Inclui a 1.1.1. `version.py` = 1.2.0.

## Regras invioláveis
- Não mudar branch, commitar, publicar, criar tag ou release sem autorização explícita.
- Preservar compatibilidade com HVCI e manter o aplicativo sem privilégio elevado.
- Não copiar segredos; registrar só localização. Não incluir logs, cache ou backup em commits.
- `config.ini` já está rastreado; não alterar configuração local fora do escopo.
- Atualizar cabeçalhos, estado e áreas tocadas ao fechar marcos.

## Histórico e referências
- [README existente](../../README.md); a divergência sobre `pythonw.exe` foi corrigida em 2026-10-08.
- [Estado e marcos Git](estado.md); `git log` é o histórico técnico disponível.
- Specs e planos em `docs/superpowers/` (exe e instalador 1.0.0: 2026-10-26).
