from ..config import ModelConfig
from .base import Backend, Generation, ToolCall


def load_backend(cfg: ModelConfig) -> Backend:
    # Imported lazily: each backend pulls in heavy ML libraries the other doesn't need.
    if cfg.backend == "mlx":
        from .mlx_backend import MlxBackend
        return MlxBackend(cfg)
    if cfg.backend == "airllm":
        from .airllm_backend import AirLLMBackend
        return AirLLMBackend(cfg)
    raise ValueError(f"unknown model backend {cfg.backend!r}; use 'mlx' or 'airllm'")


__all__ = ["Backend", "Generation", "ToolCall", "load_backend"]
