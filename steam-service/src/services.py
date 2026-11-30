from dataclasses import dataclass

from src.chart import ChartKeeper
from src.collector import Collector
from src.config import Settings
from src.gateway import DAILY_KEY_BUDGET, Gateway
from src.limiter import KeyBudget
from src.outbox import Outbox
from src.store import Store


@dataclass
class Services:
    """Everything the API and the background jobs share, made once per process."""

    store: Store
    gateway: Gateway
    charts: ChartKeeper
    outbox: Outbox
    collector: Collector

    async def aclose(self) -> None:
        await self.gateway.aclose()
        await self.outbox.aclose()
        self.store.close()


def build_services(settings: Settings) -> Services:
    store = Store(settings.db_path)
    budget = KeyBudget(DAILY_KEY_BUDGET, load=store.load_key_calls, save=store.save_key_calls)
    gateway = Gateway(settings.steam_api_key, budget=budget)
    charts = ChartKeeper(gateway, store)
    outbox = Outbox(store, settings.games_service_url)
    collector = Collector(gateway, charts, outbox, enabled=settings.collector_enabled)
    return Services(store, gateway, charts, outbox, collector)
