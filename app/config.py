"""Runtime settings loaded from environment variables (or a local .env file)."""
from __future__ import annotations

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    massive_api_key: str = Field(default="", alias="MASSIVE_API_KEY")
    massive_base_url: str = Field(default="https://api.massive.com", alias="MASSIVE_BASE_URL")

    telegram_bot_token: str = Field(default="", alias="TELEGRAM_BOT_TOKEN")
    telegram_chat_id: str = Field(default="", alias="TELEGRAM_CHAT_ID")

    webhook_secret: str = Field(default="", alias="WEBHOOK_SECRET")   # Telegram webhook secret_token + default dashboard password
    dashboard_password: str = Field(default="", alias="DASHBOARD_PASSWORD")   # falls back to WEBHOOK_SECRET
    public_url: str = Field(default="", alias="PUBLIC_URL")                 # e.g. https://x.up.railway.app
    railway_public_domain: str = Field(default="", alias="RAILWAY_PUBLIC_DOMAIN")

    tracker_db_path: str = Field(default="data/picks.sqlite3", alias="TRACKER_DB_PATH")

    # Built-in scanner: runs the Khairan Zones Stack port on Massive bars.
    scan_enabled: bool = Field(default=True, alias="SCAN_ENABLED")
    watchlist: str = Field(default="SPY,QQQ,NVDA,AAPL,TSLA,AMD,MSFT,AMZN,META,GOOGL", alias="WATCHLIST")
    scan_timeframe_min: int = Field(default=15, alias="SCAN_TIMEFRAME_MIN")   # bar size in minutes
    scan_interval_sec: int = Field(default=60, alias="SCAN_INTERVAL_SEC")
    pivot_period: int = Field(default=5, alias="PIVOT_PERIOD")
    scan_rth_only: bool = Field(default=True, alias="SCAN_RTH_ONLY")          # regular session bars only
    scan_lookback_bars: int = Field(default=1500, alias="SCAN_LOOKBACK_BARS")  # bootstrap history per ticker
    scan_close_grace_sec: int = Field(default=10, alias="SCAN_CLOSE_GRACE_SEC") # let the just-closed bar settle

    # Options-flow engine (real-time large new buying + indicator confirmation + exit monitoring)
    flow_enabled: bool = Field(default=True, alias="FLOW_ENABLED")
    flow_min_premium: float = Field(default=500_000, alias="FLOW_MIN_PREMIUM")      # $ per cluster of trades
    flow_universe: str = Field(default="megacap", alias="FLOW_UNIVERSE")             # megacap | all | watchlist
    flow_min_mcap: float = Field(default=100e9, alias="FLOW_MIN_MCAP")                # $; "megacap" = Sharia-screened companies at/above this
    flow_universe_refresh_hours: float = Field(default=12.0, alias="FLOW_UNIVERSE_REFRESH_HOURS")
    flow_min_agree: int = Field(default=2, alias="FLOW_MIN_AGREE")                   # timeframes that must agree
    flow_timeframes: str = Field(default="15,30,60", alias="FLOW_TIMEFRAMES")        # underlying confirmation
    flow_entry_tfs: str = Field(default="5,15", alias="FLOW_ENTRY_TFS")               # contract bars for the entry zone
    flow_tp_tfs: str = Field(default="2,3", alias="FLOW_TP_TFS")                      # contract bars for the green target line
    flow_dte_min: int = Field(default=3, alias="FLOW_DTE_MIN")
    flow_dte_max: int = Field(default=90, alias="FLOW_DTE_MAX")
    flow_max_abs_delta: float = Field(default=0.85, alias="FLOW_MAX_ABS_DELTA")      # skip deep ITM (stock substitutes)
    flow_cluster_sec: float = Field(default=2.0, alias="FLOW_CLUSTER_SEC")           # merge sweeps within this window
    flow_exit_pct: float = Field(default=0.5, alias="FLOW_EXIT_PCT")                 # cumulative sells vs entry premium
    flow_exit_single_min: float = Field(default=250_000, alias="FLOW_EXIT_SINGLE_MIN")
    flow_monitor_min_trade: float = Field(default=50_000, alias="FLOW_MONITOR_MIN_TRADE")   # ignore retail-sized prints when netting
    flow_drop_pct: float = Field(default=0.3, alias="FLOW_DROP_PCT")
    flow_target_pct: float = Field(default=0.3, alias="FLOW_TARGET_PCT")
    flow_store_rejected: bool = Field(default=True, alias="FLOW_STORE_REJECTED")    # keep rejected clusters for review
    massive_ws_url: str = Field(default="wss://socket.massive.com/options", alias="MASSIVE_WS_URL")

    # Stock runner scanner (low-float momentum stocks: huge relative volume + big move + still near the high)
    runner_enabled: bool = Field(default=True, alias="RUNNER_ENABLED")
    runner_interval_sec: int = Field(default=60, alias="RUNNER_INTERVAL_SEC")
    runner_price_min: float = Field(default=0.7, alias="RUNNER_PRICE_MIN")
    runner_price_max: float = Field(default=30.0, alias="RUNNER_PRICE_MAX")
    runner_min_change_pct: float = Field(default=15.0, alias="RUNNER_MIN_CHANGE_PCT")     # vs previous close
    runner_min_rvol_prev: float = Field(default=5.0, alias="RUNNER_MIN_RVOL_PREV")         # day volume / yesterday's volume (cheap pre-filter)
    runner_min_rvol10: float = Field(default=5.0, alias="RUNNER_MIN_RVOL10")               # day volume / 10-day average (confirmation)
    runner_min_dollar_vol: float = Field(default=1_000_000, alias="RUNNER_MIN_DOLLAR_VOL")
    runner_near_high_pct: float = Field(default=0.85, alias="RUNNER_NEAR_HIGH_PCT")       # price >= 85% of the day high
    runner_max_float: float = Field(default=20_000_000, alias="RUNNER_MAX_FLOAT")          # shares; 0 disables
    runner_entry_tfs: str = Field(default="5,15", alias="RUNNER_ENTRY_TFS")
    runner_tp_tfs: str = Field(default="2,3", alias="RUNNER_TP_TFS")
    runner_max_alerts_per_day: int = Field(default=15, alias="RUNNER_MAX_ALERTS_PER_DAY")
    runner_include_otc: bool = Field(default=False, alias="RUNNER_INCLUDE_OTC")
    runner_extended_hours: bool = Field(default=True, alias="RUNNER_EXTENDED_HOURS")   # also scan pre-market / after-hours
    runner_sharia: str = Field(default="lenient", alias="RUNNER_SHARIA")   # off | lenient | strict
    flow_sharia: str = Field(default="lenient", alias="FLOW_SHARIA")       # off | lenient | strict (underlying activity)

    @staticmethod
    def _ints(raw: str, default: list[int]) -> list[int]:
        out = [int(p) for p in (x.strip() for x in raw.split(",")) if p.isdigit() and int(p) > 0]
        return out or default

    @property
    def flow_timeframes_list(self) -> list[int]:
        return self._ints(self.flow_timeframes, [15, 30, 60])

    @property
    def flow_entry_tfs_list(self) -> list[int]:
        return self._ints(self.flow_entry_tfs, [5, 15])

    @property
    def flow_tp_tfs_list(self) -> list[int]:
        return self._ints(self.flow_tp_tfs, [2, 3])

    @property
    def runner_entry_tfs_list(self) -> list[int]:
        return self._ints(self.runner_entry_tfs, [5, 15])

    @property
    def runner_tp_tfs_list(self) -> list[int]:
        return self._ints(self.runner_tp_tfs, [2, 3])
    tracker_poll_seconds: int = Field(default=300, alias="TRACKER_POLL_SECONDS")

    log_level: str = Field(default="INFO", alias="LOG_LEVEL")
    port: int = Field(default=8000, alias="PORT")

    @property
    def telegram_enabled(self) -> bool:
        return bool(self.telegram_bot_token and self.telegram_chat_id)

    @property
    def dashboard_token(self) -> str:
        return self.dashboard_password or self.webhook_secret

    @property
    def base_public_url(self) -> str:
        if self.public_url:
            return self.public_url.rstrip("/")
        if self.railway_public_domain:
            return f"https://{self.railway_public_domain}"
        return ""


def get_settings() -> Settings:
    return Settings()
