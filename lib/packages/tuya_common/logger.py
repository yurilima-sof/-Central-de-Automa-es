import logging
import sys


def setup_logger(name: str, level: int = logging.INFO) -> logging.Logger:
    """Configures and returns a structured logger with standardized formatting."""
    logger = logging.getLogger(name)
    logger.setLevel(level)

    if not logger.handlers:
        handler = logging.StreamHandler(sys.stdout)
        handler.setLevel(level)
        formatter = logging.Formatter(
            fmt="%(asctime)s [%(levelname)s] [%(name)s] [corr_id=%(correlation_id)s] %(message)s",
            defaults={"correlation_id": "none"},
        )
        handler.setFormatter(formatter)
        logger.addHandler(handler)

    return logger
