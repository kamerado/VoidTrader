"""Market data: provider adapters, normalised events, bars, history and the ingest worker.

Live path:
    provider WS -> Feed -> MarketDataWorker -> Redis (snapshots + pub/sub) -> API stream -> UI
                                 '-> BarBuilder -> closed bars -> Postgres
History path:
    provider REST -> HistoryService (read-through cache + coverage) -> Postgres -> API
"""
