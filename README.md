<div align="center">

<img src="docs/mascotes.png" alt="Os mascotes do painel: um polvo maestro e um disco voador, em pixel art" width="400">

# Painel de agentes no Kindle

**Transforme um Kindle parado num monitor para os seus agentes de código.**

Acompanhe as sessões do Claude Code e do agy (Antigravity CLI) numa tela e-ink ao lado do teclado.

![Python 3](https://img.shields.io/badge/Python-3-3776AB?logo=python&logoColor=white)
![KOReader](https://img.shields.io/badge/KOReader-plugin-444444)
[![Licença MIT](https://img.shields.io/badge/licen%C3%A7a-MIT-green)](LICENSE)

</div>

![Visão geral do painel: uma sessão trabalhando, com lista de tarefas e workers, e outra concluída](docs/visao-geral.png)

## Por que existe

Agentes de código passam minutos trabalhando sozinhos e, de repente, param para esperar uma resposta sua. Este painel mostra de relance quem está trabalhando, quem terminou e **quem precisa de você**, sem ficar alternando entre terminais.

## O que ele mostra

- **Status de cada sessão:** trabalhando, esperando você, concluída ou pronta.
- **Ação atual:** o arquivo sendo editado, o comando rodando, a busca em andamento.
- **Tarefas:** a lista e o progresso, quando o Claude Code usa a ferramenta `TodoWrite`.
- **Orquestra:** os subagentes do Claude e as sessões do agy abertas na mesma pasta aparecem como workers do coordenador.
- **Log estilo terminal:** toque numa sessão para ver o que ela fez, passo a passo.

A tela só é redesenhada quando a imagem muda, para o e-ink não ficar piscando.

<table>
  <tr>
    <th width="64%">Detalhe da sessão</th>
    <th width="36%">Esperando você (em pé)</th>
  </tr>
  <tr>
    <td><img src="docs/detalhe.png" alt="Tela de detalhe, com o log da sessão em estilo terminal"></td>
    <td><img src="docs/esperando.png" alt="Sessão em destaque pedindo uma permissão"></td>
  </tr>
</table>

<sub>Imagens geradas pelo próprio painel, com sessões fictícias.</sub>

### Os mascotes

- 🐙 **Polvo maestro:** é o Claude. Cada tentáculo levantado é um worker rodando.
- 🛸 **Disco voador:** é o agy. Abduz arquivos enquanto trabalha.

## Como funciona

```mermaid
flowchart LR
    A[Claude Code] -- hooks --> S
    B[agy] -- hooks --> S
    S["kindle_claude.py<br/>servidor no PC"] -- "imagem PNG via Wi-Fi" --> K["Kindle<br/>plugin do KOReader"]
    K -- toque --> S
```

1. Os **hooks** das duas ferramentas avisam o servidor a cada evento.
2. O **servidor** guarda o estado das sessões e desenha uma imagem em tons de cinza, no tamanho da tela.
3. O **plugin** busca essa imagem a cada 5 segundos (dá para ajustar) e a mostra em tela cheia.

## Requisitos

- Um PC com Python 3 e [Pillow](https://pypi.org/project/pillow/)
- Claude Code, agy ou os dois
- Um Kindle com [KOReader](https://github.com/koreader/koreader) instalado
- O PC e o Kindle no mesmo Wi-Fi

## Instalação

### 1. No PC

```bash
git clone https://github.com/Gabriel-Liszt/painel-agentes-kindle.git
cd painel-agentes-kindle
pip install pillow
python kindle_claude.py install   # registra os hooks (faz backup das configurações)
python kindle_claude.py serve     # deixe rodando; mostra o endereço para o Kindle
```

Depois do `install`, reinicie as sessões abertas do Claude Code e do agy.

> [!IMPORTANT]
> Guarde o projeto numa pasta fixa, porque os hooks apontam para ela. Se mover, rode o `install` de novo.

**No Windows:** na primeira vez que o `serve` rodar, o firewall vai perguntar. Libere só para **redes privadas**.

### 2. No Kindle

1. Copie a pasta `claudestatus.koplugin` para `koreader/plugins/` e reinicie o KOReader.
2. Abra **Ferramentas → Painel de agentes**.
3. Digite o endereço que o `serve` mostrou, por exemplo `192.168.0.10:8765`.

Sem o Kindle à mão? Abra `http://localhost:8765/` no navegador: a prévia é clicável e funciona do mesmo jeito.

## Uso

| Toque | O que faz |
| --- | --- |
| Numa sessão ou num worker do agy | Abre a tela de detalhe |
| **◀ anterior** / **próxima ▶** | Passa de uma sessão para outra |
| **visão geral** | Volta para o painel |
| No cabeçalho (faixa do topo) | Abre o menu: atualizar, endereço, intervalo, orientação e sair |

### Comandos

| Comando | O que faz |
| --- | --- |
| `python kindle_claude.py serve` | Sobe o servidor |
| `python kindle_claude.py install` | Registra os hooks das duas ferramentas |
| `python kindle_claude.py install claude` | Registra só os do Claude Code (ou `agy`) |
| `python kindle_claude.py uninstall` | Remove os hooks (também aceita `claude` ou `agy`) |

A porta padrão é a `8765`. Para trocar, defina a variável de ambiente `KINDLE_CLAUDE_PORT` tanto para o servidor quanto para as sessões dos agentes.

## Segurança

> [!WARNING]
> O servidor não tem senha nem criptografia. Enquanto o `serve` estiver rodando, qualquer aparelho na mesma rede pode ver seus prompts, comandos e nomes de arquivos, inclusive os eventos crus em `/events.json`. Use só em redes de confiança, nunca em Wi-Fi público, e não exponha a porta na internet.

## Solução de problemas

<details>
<summary><b>O Kindle mostra "Sem conexão com o PC"</b></summary>

Confira se o `serve` está rodando, se os dois aparelhos estão no mesmo Wi-Fi e se o firewall libera a porta. O IP do PC também pode ter mudado: compare com o endereço que o `serve` mostra.

</details>

<details>
<summary><b>O painel abre, mas nenhuma sessão aparece</b></summary>

Reinicie as sessões depois do `install` e mande um pedido. Em `http://localhost:8765/events.json` dá para ver se os eventos estão chegando. Sessões sem atividade há mais de 3 horas saem da tela.

</details>

<details>
<summary><b>O agy aparece com nome ou ação estranhos</b></summary>

O formato dos eventos dele provavelmente mudou. O ajuste é na função `normalize()`, comparando com o que chega em `/events.json`. Se for abrir uma issue com esse conteúdo, apague antes os dados pessoais: ele inclui seus prompts e comandos.

</details>

<details>
<summary><b>Onde os hooks ficam registrados?</b></summary>

- **Claude Code:** `~/.claude/settings.json`
- **agy:** como plugin, em `~/.gemini/config/plugins/kindle-panel/`. Assim, programas que reescrevem o `hooks.json` global, como o Orca, não apagam os hooks.

</details>

## Estrutura

```text
├── kindle_claude.py          # servidor, hooks e desenho do painel
├── claudestatus.koplugin/    # plugin do KOReader
└── docs/                     # imagens deste README
```

## Licença

[MIT](LICENSE)
