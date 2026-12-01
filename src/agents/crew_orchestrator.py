"""Orquestrador do Fluxo Multiagente (CrewAI) para Análise de Ações da B3.

Este módulo define as tarefas (Tasks), estabelece o pipeline sequencial
e conecta os agentes ao modelo de linguagem (Google Gemini).

PONTO PARA A BANCA:
A orquestração utiliza o padrão de 'Process.sequential' do CrewAI:
1. O Agente Técnico gera a base quantitativa;
2. O Agente de Sentimento gera a base qualitativa;
3. O Diretor de Investimentos recebe os dois contextos encadeados e resolve
   qualquer divergência antes de emitir a recomendação final.
"""

import asyncio
from concurrent.futures import ThreadPoolExecutor
import os
from typing import Dict, Any, Optional, Tuple

# Desativa telemetria, tracing efêmero e hooks de sinais do CrewAI ANTES do import.
# No Google Colab, o teardown do OpenTelemetry/tracing e prompts interativos ao final
# da execução podem travar ou derrubar o kernel logo após o encerramento da célula.
os.environ.setdefault("OTEL_SDK_DISABLED", "true")
os.environ.setdefault("CREWAI_DISABLE_TELEMETRY", "true")
os.environ.setdefault("CREWAI_DISABLE_TRACKING", "true")
os.environ.setdefault("CREWAI_TELEMETRY_OPT_OUT", "true")
os.environ.setdefault("CREWAI_TRACING_ENABLED", "false")
os.environ.setdefault("CREWAI_DISABLE_VERSION_CHECK", "true")

from crewai import Task, Crew, Process, LLM
from src.agents.finance_agents import criar_comite_investimento


MODELO_PADRAO = "gemini/gemini-3.5-flash-lite"


def _criar_thinking_config(nome_modelo: str) -> Optional[Any]:
    """Cria ThinkingConfig leve para evitar latência excessiva em modelos Gemini 2.5+."""
    if "gemini" not in nome_modelo.lower():
        return None
    try:
        from google.genai import types

        if "2.5-flash" in nome_modelo.lower():
            return types.ThinkingConfig(include_thoughts=False, thinking_budget=0)
        return types.ThinkingConfig(include_thoughts=False)
    except Exception:
        return None


def _finalizar_event_bus(timeout: float = 5.0) -> None:
    """Aguarda handlers pendentes do event bus do CrewAI antes de encerrar a célula."""
    try:
        from crewai.events.event_bus import crewai_event_bus

        crewai_event_bus.flush(timeout=timeout)
    except Exception:
        pass


def inicializar_modelo_llm(
    nome_modelo: str = MODELO_PADRAO,
    temperatura: float = 0.2,
    api_key: Optional[str] = None,
    max_output_tokens: int = 2048
) -> LLM:
    """Inicializa o modelo de linguagem no CrewAI.
    
    Por padrão utiliza o Google Gemini (gemini-3.5-flash-lite) que alia
    alta velocidade, grande janela de contexto e disponibilidade no Free Tier.
    """
    chave = api_key or os.getenv("GEMINI_API_KEY")
    if not chave:
        raise ValueError(
            "Chave de API do Gemini não encontrada! "
            "Configure a variável de ambiente GEMINI_API_KEY ou informe-a nos Secrets do Colab."
        )

    llm_kwargs: Dict[str, Any] = {
        "model": nome_modelo,
        "temperature": temperatura,
        "api_key": chave,
        "max_output_tokens": max_output_tokens,
    }
    thinking_config = _criar_thinking_config(nome_modelo)
    if thinking_config is not None:
        llm_kwargs["thinking_config"] = thinking_config

    return LLM(**llm_kwargs)


def criar_tarefas(agente_tecnico, agente_sentimento, agente_diretor, ticker: str):
    """Cria e encadeia as tarefas sequenciais do comitê."""
    
    tarefa_tecnica = Task(
        description=(
            f"1. Use a ferramenta de indicadores técnicos para coletar as métricas da ação {ticker}.\n"
            f"2. Analise os valores calculados: Último Preço, Média SMA 14, Média EMA 20 e RSI 14.\n"
            f"3. Produza um parecer técnico objetivo explicando se o ativo está em tendência de alta "
            f"ou baixa e se o RSI indica sobrevenda (desconto excessivo) ou sobrecompra (risco de correção)."
        ),
        expected_output=(
            f"Relatório Técnico Quantitativo para {ticker} contendo cotação atual, médias móveis, "
            f"valor exato do RSI (14) e o diagnóstico fundamentado de tendência."
        ),
        agent=agente_tecnico
    )
    
    tarefa_sentimento = Task(
        description=(
            f"1. Use a ferramenta de notícias para coletar as manchetes e fatos recentes sobre a empresa {ticker}.\n"
            f"2. Sintetize os principais tópicos noticiados na imprensa brasileira.\n"
            f"3. Identifique riscos regulatórios, balanços, decisões judiciais ou fatores macroeconômicos.\n"
            f"4. Classifique o sentimento geral de mercado como POSITIVO, NEUTRO ou NEGATIVO."
        ),
        expected_output=(
            f"Relatório de Sentimento e Notícias para {ticker} contendo resumo das manchetes, "
            f"classificação clara do sentimento e lista dos 3 principais fatores de risco ou catalisadores."
        ),
        agent=agente_sentimento
    )
    
    tarefa_deliberacao = Task(
        description=(
            f"1. Analise criticamente o Relatório Técnico e o Relatório de Sentimento gerados sobre {ticker}.\n"
            f"2. Resolva qualquer aparente conflito entre os dois lados. "
            f"(Exemplo: Se o técnico indicar compra pelo RSI sobrevendido, mas o noticiário indicar "
            f"uma crise de governança grave, pese o risco do negócio contra o desconto no preço).\n"
            f"3. Emita uma deliberação inequívoca: **COMPRAR**, **VENDER** ou **MANTER**.\n"
            f"4. Forneça uma justificativa executiva formal, sintetizando os números e os fatos."
        ),
        expected_output=(
            f"Relatório Executivo Final de Recomendação para {ticker} formatado em Markdown:\n"
            f"- **RECOMENDAÇÃO FINAL:** [COMPRAR | VENDER | MANTER]\n"
            f"- **Pilar Quantitativo:** Resumo dos dados técnicos e RSI.\n"
            f"- **Pilar Qualitativo:** Resumo do sentimento das notícias e riscos.\n"
            f"- **Conclusão e Justificativa:** Síntese decisória clara explicando por que a decisão foi tomada."
        ),
        agent=agente_diretor,
        context=[tarefa_tecnica, tarefa_sentimento]
    )
    
    return [tarefa_tecnica, tarefa_sentimento, tarefa_deliberacao]


def _log_progresso_tarefa(task_output: Any) -> None:
    """Callback leve no nível de módulo para reportar conclusão de cada agente sem Rich."""
    agente = getattr(task_output, "agent", None) or "Agente"
    print(f"✔ Parecer concluído: {agente}", flush=True)


def _montar_comite(
    ticker: str,
    api_key: Optional[str] = None,
    modelo: str = MODELO_PADRAO,
    verbose: bool = True
) -> Tuple[Crew, str]:
    """Instancia o LLM, agentes, tarefas e Crew para o ticker informado."""
    ticker_padronizado = ticker.strip().upper()
    llm = inicializar_modelo_llm(nome_modelo=modelo, api_key=api_key)

    # 1. Instanciar Agentes
    agente_tecnico, agente_sentimento, agente_diretor = criar_comite_investimento(
        llm, verbose=verbose
    )

    # 2. Criar Tarefas
    tarefas = criar_tarefas(agente_tecnico, agente_sentimento, agente_diretor, ticker_padronizado)

    # 3. Criar Equipe (Crew) com Processamento Sequencial
    crew_kwargs: Dict[str, Any] = {
        "agents": [agente_tecnico, agente_sentimento, agente_diretor],
        "tasks": tarefas,
        "process": Process.sequential,
        "verbose": verbose,
        "max_rpm": 10,
    }
    if "tracing" in getattr(Crew, "model_fields", {}):
        crew_kwargs["tracing"] = False

    if not verbose:
        crew_kwargs["task_callback"] = _log_progresso_tarefa

    equipe = Crew(**crew_kwargs)
    return equipe, ticker_padronizado


async def executar_comite_analise_async(
    ticker: str,
    api_key: Optional[str] = None,
    modelo: str = MODELO_PADRAO,
    verbose: bool = False
) -> str:
    """Executa o pipeline multiagente de forma assíncrona (ideal para Google Colab / Jupyter).
    
    Por padrão utiliza `verbose=False` com callbacks leves de progresso e async nativo
    (`akickoff` quando disponível), evitando concorrência de threads e escrita intensa
    de painéis Rich/ANSI no stream do Google Colab.
    
    Args:
        ticker: Código da ação (ex: 'PETR4', 'VALE3', 'ITUB4').
        api_key: Chave do Google Gemini (opcional se estiver no .env).
        modelo: Nome do modelo do Gemini no formato CrewAI/LiteLLM.
        verbose: Exibe painéis detalhados do CrewAI no console (padrão: False no Colab).
        
    Returns:
        Texto em Markdown contendo a deliberação final do comitê.
    """
    equipe, ticker_padronizado = _montar_comite(
        ticker=ticker, api_key=api_key, modelo=modelo, verbose=verbose
    )
    try:
        if hasattr(equipe, "akickoff"):
            resultado = await equipe.akickoff(inputs={"ticker": ticker_padronizado})
        else:
            resultado = await equipe.kickoff_async(inputs={"ticker": ticker_padronizado})
        return str(resultado)
    finally:
        _finalizar_event_bus()


def executar_comite_analise(
    ticker: str,
    api_key: Optional[str] = None,
    modelo: str = MODELO_PADRAO,
    verbose: bool = True
) -> str:
    """Executa o pipeline multiagente completo para o ticker informado.
    
    Compatível tanto com execução via terminal (CLI) quanto com ambientes
    que já possuem um event loop ativo (como Google Colab / Jupyter).
    
    Args:
        ticker: Código da ação (ex: 'PETR4', 'VALE3', 'ITUB4').
        api_key: Chave do Google Gemini (opcional se estiver no .env).
        modelo: Nome do modelo do Gemini no formato CrewAI (padrão: 'gemini/gemini-3.5-flash-lite').
        verbose: Exibe logs detalhados dos agentes no terminal (padrão: True).
        
    Returns:
        Texto em Markdown contendo a deliberação final do comitê.
    """
    equipe, ticker_padronizado = _montar_comite(
        ticker=ticker, api_key=api_key, modelo=modelo, verbose=verbose
    )

    # Detecta se há um event loop ativo (ex.: Google Colab / Jupyter)
    try:
        asyncio.get_running_loop()
        loop_ativo = True
    except RuntimeError:
        loop_ativo = False

    try:
        if loop_ativo:
            with ThreadPoolExecutor(max_workers=1) as executor:
                resultado = executor.submit(
                    equipe.kickoff,
                    inputs={"ticker": ticker_padronizado}
                ).result()
        else:
            resultado = equipe.kickoff(inputs={"ticker": ticker_padronizado})
        return str(resultado)
    finally:
        _finalizar_event_bus()
