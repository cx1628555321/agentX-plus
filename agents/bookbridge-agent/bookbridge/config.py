import os
from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class Settings:
    data_dir: Path = field(default_factory=lambda: Path(os.getenv("BOOKBRIDGE_DATA_DIR", "runtime/data")))
    model_url: str = field(default_factory=lambda: os.getenv("BOOKBRIDGE_MODEL_URL", "http://127.0.0.1:18080/v1").rstrip("/"))
    model: str = field(default_factory=lambda: os.getenv("BOOKBRIDGE_MODEL", "gaac-qwen3-4b"))
    api_key: str = field(default_factory=lambda: os.getenv("BOOKBRIDGE_MODEL_API_KEY", ""))
    context_window: int = field(default_factory=lambda: int(os.getenv("BOOKBRIDGE_CONTEXT_WINDOW", "4096")))
    max_output_tokens: int = field(default_factory=lambda: int(os.getenv("BOOKBRIDGE_MAX_OUTPUT_TOKENS", "1536")))
    max_chars: int = 1_000_000
    max_upload_bytes: int = 8 * 1024 * 1024
    model_timeout: float = 180.0
    worker_poll: float = 0.3
    use_server_tokenizer: bool = True
    qwen_no_thinking: bool = True

    def __post_init__(self):
        if self.context_window < 2048 or not 256 <= self.max_output_tokens < self.context_window:
            raise ValueError("模型上下文和输出预算不合法")
