from concurrent.futures import ThreadPoolExecutor
import datetime
import threading
import pandas as pd
from langgraph.graph import StateGraph, START, END
from app.agents.state import AgentState
from app.agents.quantitative import quant_agent
from app.agents.fundamental import fundamental_agent
from app.agents.sentiment import sentiment_agent
from app.agents.risk import risk_agent
from app.agents.meta import meta_agent
from app.data.market_data import MarketDataAdapter
from app.data.news_data import NewsDataAdapter
from app.risk.engine import RiskEngine
from app.quantitative.indicators import QuantitativeEngine
from app.sentiment.engine import SentimentEngine

# Lazy-loaded singleton sentiment engine (thread-safe; warmed on app startup)
_sentiment_engine = None
_sentiment_lock = threading.Lock()


def get_sentiment_engine():
    global _sentiment_engine
    if _sentiment_engine is None:
        with _sentiment_lock:
            if _sentiment_engine is None:
                _sentiment_engine = SentimentEngine()
    return _sentiment_engine


def _extract_three_month_history(df: pd.DataFrame) -> list:
    """Extract daily closing prices for the past 3 months (~90 calendar days)."""
    if df is None or df.empty or "Close" not in df:
        return []
    try:
        latest_ts = df.index.max()
        cutoff = latest_ts - pd.Timedelta(days=90)
        recent = df[df.index >= cutoff]
    except Exception:
        recent = df.tail(63)

    history = []
    for idx, row in recent.iterrows():
        close_val = row.get("Close")
        if pd.isna(close_val):
            continue
        date_str = idx.strftime("%Y-%m-%d") if hasattr(idx, "strftime") else str(idx)[:10]
        history.append({
            "date": date_str,
            "close": round(float(close_val), 2),
        })
    return history


def ingest_data_node(state: AgentState) -> dict:
    symbol = state.get("symbol")

    # 1. Fetch market history, fundamentals, and news concurrently
    with ThreadPoolExecutor(max_workers=3) as pool:
        hist_future = pool.submit(MarketDataAdapter.get_historical_data, symbol)
        fund_future = pool.submit(MarketDataAdapter.get_fundamentals, symbol)
        news_future = pool.submit(NewsDataAdapter.get_company_news, symbol)

        historical_df = hist_future.result()
        if historical_df is None or historical_df.empty:
            raise ValueError(f"No market data found for symbol: {symbol}")

        fundamentals = fund_future.result()
        news = news_future.result()

    # 2. Run quantitative, risk, and sentiment engines
    risk_metrics = RiskEngine.calculate_metrics(historical_df)

    quant_df = QuantitativeEngine.calculate_indicators(historical_df)
    quant_signals = QuantitativeEngine.generate_signals(quant_df)

    engine = get_sentiment_engine()
    news_sentiment = engine.analyze_news(news)
    aggregate_sentiment = engine.get_aggregate_sentiment(news_sentiment)

    price_history = _extract_three_month_history(historical_df)

    return {
        "market_data": None,  # Removed historical_df.to_dict() to prevent state bloat
        "price_history": price_history,
        "news_data": news,
        "fundamentals": fundamentals,
        "risk_metrics": risk_metrics,
        "quant_indicators": quant_signals,
        "sentiment_scores": aggregate_sentiment
    }


def build_graph():
    builder = StateGraph(AgentState)

    # Add nodes
    builder.add_node("ingest", ingest_data_node)
    builder.add_node("quant", quant_agent)
    builder.add_node("fundamental", fundamental_agent)
    builder.add_node("sentiment", sentiment_agent)
    builder.add_node("risk", risk_agent)
    builder.add_node("meta", meta_agent)

    # Fan-out specialist agents in parallel from ingest, then join at meta
    builder.add_edge(START, "ingest")
    builder.add_edge("ingest", "quant")
    builder.add_edge("ingest", "fundamental")
    builder.add_edge("ingest", "sentiment")
    builder.add_edge("ingest", "risk")
    builder.add_edge(["quant", "fundamental", "sentiment", "risk"], "meta")
    builder.add_edge("meta", END)

    # Compile graph
    return builder.compile()


# Global graph instance
workflow = build_graph()
