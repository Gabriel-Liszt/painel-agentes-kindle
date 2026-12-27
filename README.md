# Painel de agentes no Kindle

Mostra as suas sessões do **Claude Code** e do **agy** (Antigravity CLI) numa tela só.

São duas partes:
- `kindle_claude.py` roda no PC. Recebe os eventos dos hooks das duas ferramentas e desenha o painel.
- `claudestatus.koplugin` é o plugin do KOReader. Busca o painel pelo Wi-Fi e mostra em tela cheia.

## 1. No PC

```bash
pip install pillow
python kindle_claude.py install   # registra os hooks do Claude Code e do agy (faz backup)
python kindle_claude.py serve     # deixe rodando; mostra o endereço para o Kindle
```

Onde os hooks são registrados:
- Claude Code: `~/.claude/settings.json`
- agy: como plugin, em `~/.gemini/config/plugins/kindle-panel/` (assim outros programas que reescrevem o `hooks.json` global, como o Orca, não apagam). O `install` tenta registrar sozinho com `agy plugin install`.

Depois do `install`, reinicie as sessões abertas das duas ferramentas.

Para instalar só uma das ferramentas: `python kindle_claude.py install claude` ou `install agy`.
Para remover: `python kindle_claude.py uninstall` (ou `uninstall agy`, `uninstall claude`).

**Importante:** guarde o `kindle_claude.py` numa pasta fixa. Os hooks apontam para esse caminho. Se mover o arquivo, rode o `install` de novo.

**Windows:** na primeira vez que o `serve` rodar, o firewall vai perguntar. Libere para **redes privadas**.

> **⚠️ Segurança:** o servidor não tem senha nem criptografia. Enquanto o `serve` estiver rodando, qualquer aparelho na mesma rede pode ver seus prompts, comandos e nomes de arquivos, inclusive os eventos crus em `/events.json`. Use só em redes de confiança, nunca em Wi-Fi público, e não exponha a porta 8765 na internet.

## Conferindo se está chegando

- `http://localhost:8765/` mostra a prévia do painel no navegador.
- `http://localhost:8765/events.json` mostra os últimos eventos crus de cada ferramenta.

Se o agy aparecer com nome ou ação estranhos, é porque o formato dos eventos dele mudou. Copie o conteúdo do `events.json` e mande para ajustar a função `normalize()`.

## 2. No Kindle

1. Copie a pasta `claudestatus.koplugin` para `koreader/plugins/` e reinicie o KOReader.
2. Abra: Ferramentas → **Painel de agentes**.
3. Digite o endereço que o `serve` mostrou (ex.: `192.168.0.10:8765`).
4. Navegação:
   - Toque numa sessão (ou num worker da orquestra) para abrir a tela estilo terminal.
   - Na tela do terminal, ◀ e ▶ passam para a sessão anterior ou a próxima, e **visão geral** volta para o painel.
   - Toque no cabeçalho (a faixa do topo) para abrir o menu: atualizar, endereço, intervalo, orientação e sair.

A prévia em `http://localhost:8765/` também é clicável, do mesmo jeito que no Kindle.

O Kindle e o PC precisam estar no mesmo Wi-Fi.

## Licença

[MIT](LICENSE)
