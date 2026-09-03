"""Carga y validación de configuración.

- Los parámetros de estrategia vienen de `config.yaml`.
- Los secretos (API keys, tokens) vienen SIEMPRE del entorno / `.env`.
"""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
from typing import Literal, Optional

import yaml
from dotenv import load_dotenv
from pydantic import BaseModel, Field, PositiveFloat, PositiveInt, model_validator


# --------------------------------------------------------------------------- #
#  Modelos de configuración (validados con pydantic)
# --------------------------------------------------------------------------- #
class GridCfg(BaseModel):
    lower: PositiveFloat
    upper: PositiveFloat
    n_levels: PositiveInt = Field(ge=5)
    spacing: Literal["geometric", "arithmetic"] = "geometric"
    dead_band_pct: float = Field(ge=0.0, le=0.05)
    max_orders_per_side: PositiveInt = Field(ge=1, le=50)

    @model_validator(mode="after")
    def _check_bounds(self) -> "GridCfg":
        if self.upper <= self.lower:
            raise ValueError("grid.upper debe ser mayor que grid.lower")
        if self.upper / self.lower < 1.02:
            raise ValueError("El rango del grid es demasiado estrecho (<2%).")
        return self


class SizingCfg(BaseModel):
    order_value_quote: PositiveFloat
    max_base_alloc_pct: float = Field(gt=0.0, le=1.0)
    max_position_pct: float = Field(gt=0.0, le=1.0)


class CompoundingCfg(BaseModel):
    enabled: bool = True
    every_days: PositiveInt = 7
    max_step_pct: float = Field(gt=0.0, le=1.0)


class RiskCfg(BaseModel):
    min_equity_quote: PositiveFloat
    max_drawdown_pct: float = Field(gt=0.0, le=90.0)
    price_band_buffer_pct: float = Field(ge=0.0, le=0.5)
    flatten_on_downside_halt: bool = True


class TrendCfg(BaseModel):
    """Seguidor de tendencia con trailing stop (estrategia alternativa al grid)."""

    ema_fast: PositiveInt = 10
    ema_slow: PositiveInt = 50
    trail_pct: float = Field(gt=0.02, le=0.5, default=0.20)
    exit_on_cross: bool = True
    timeframe: Literal["1h", "4h", "1d"] = "1d"
    lookback_bars: PositiveInt = Field(ge=60, default=250)

    @model_validator(mode="after")
    def _check(self) -> "TrendCfg":
        if self.ema_slow <= self.ema_fast:
            raise ValueError("trend.ema_slow debe ser mayor que trend.ema_fast")
        if self.lookback_bars <= self.ema_slow:
            raise ValueError("trend.lookback_bars debe superar trend.ema_slow")
        return self


class FeesCfg(BaseModel):
    taker_fee: float = Field(gt=0.0, le=0.01)
    min_step_fee_multiple: float = Field(ge=1.0)


class RuntimeCfg(BaseModel):
    dry_run: bool = False
    heartbeat_hours: PositiveFloat = 24.0


class Secrets(BaseModel):
    binance_api_key: str
    binance_api_secret: str
    binance_testnet: bool = False
    # `Optional[...]` en lugar de `X | None` para que pydantic funcione también
    # con Python 3.9 (donde no puede evaluar la sintaxis nueva en anotaciones).
    telegram_bot_token: Optional[str] = None
    telegram_chat_id: Optional[str] = None
    state_dir: str = "./state"


class Config(BaseModel):
    symbol: str
    strategy: Literal["grid", "trend"] = "grid"
    grid: Optional[GridCfg] = None
    trend: Optional[TrendCfg] = None
    sizing: SizingCfg
    compounding: CompoundingCfg
    risk: RiskCfg
    fees: FeesCfg
    runtime: RuntimeCfg
    secrets: Secrets

    @model_validator(mode="after")
    def _check_strategy(self) -> "Config":
        if self.strategy == "grid" and self.grid is None:
            raise ValueError("strategy: grid requiere el bloque 'grid' en config.yaml")
        if self.strategy == "trend" and self.trend is None:
            raise ValueError("strategy: trend requiere el bloque 'trend' en config.yaml")
        return self

    # ----------------------------------------------------------------- #
    @property
    def grid_id(self) -> str:
        """Hash corto (6 hex) que identifica la configuración activa.

        Si cambias algo que afecta a la geometría (grid) o a las reglas
        (trend), el id cambia y el bot exige re-inicializar en lugar de
        operar sobre una configuración vieja. El campo de estado sigue
        llamándose `grid_id` por compatibilidad.
        """
        if self.strategy == "trend" and self.trend is not None:
            raw = "|".join(
                [
                    "trend",
                    self.symbol,
                    str(self.trend.ema_fast),
                    str(self.trend.ema_slow),
                    f"{self.trend.trail_pct:.4f}",
                    str(self.trend.exit_on_cross),
                    self.trend.timeframe,
                ]
            )
        else:
            g = self.grid
            assert g is not None  # garantizado por _check_strategy
            raw = "|".join(
                [
                    self.symbol,
                    f"{g.lower:.8f}",
                    f"{g.upper:.8f}",
                    str(g.n_levels),
                    g.spacing,
                ]
            )
        return hashlib.sha1(raw.encode()).hexdigest()[:6]


# --------------------------------------------------------------------------- #
#  Carga
# --------------------------------------------------------------------------- #
def _env_bool(name: str, default: bool = False) -> bool:
    val = os.getenv(name)
    if val is None:
        return default
    return val.strip().lower() in {"1", "true", "yes", "on"}


def load_config(
    config_path: str | os.PathLike[str] = "config.yaml",
    *,
    require_secrets: bool = True,
) -> Config:
    """Lee `config.yaml` + `.env` y devuelve un objeto `Config` validado.

    Con `require_secrets=False` (scripts que solo usan datos públicos, como
    `suggest_grid` o `backtest`) no exige las claves de Binance.

    Lanza `ValueError` con mensaje descriptivo si algo falta o es incoherente.
    """
    load_dotenv()

    path = Path(config_path)
    if not path.is_file():
        raise ValueError(f"No se encuentra el archivo de configuración: {path}")

    with path.open("r", encoding="utf-8") as fh:
        data = yaml.safe_load(fh) or {}

    api_key = os.getenv("BINANCE_API_KEY", "").strip()
    api_secret = os.getenv("BINANCE_API_SECRET", "").strip()
    if require_secrets and (not api_key or not api_secret):
        raise ValueError(
            "Faltan BINANCE_API_KEY / BINANCE_API_SECRET en el entorno o .env"
        )

    secrets = Secrets(
        binance_api_key=api_key,
        binance_api_secret=api_secret,
        binance_testnet=_env_bool("BINANCE_TESTNET", False),
        telegram_bot_token=os.getenv("TELEGRAM_BOT_TOKEN") or None,
        telegram_chat_id=os.getenv("TELEGRAM_CHAT_ID") or None,
        state_dir=os.getenv("STATE_DIR", "./state"),
    )

    try:
        cfg = Config(secrets=secrets, **data)
    except Exception as exc:  # pydantic ValidationError u otros
        raise ValueError(f"Configuración inválida: {exc}") from exc

    return cfg
