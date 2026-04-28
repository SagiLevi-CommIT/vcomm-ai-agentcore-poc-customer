import logging
import sys


def setup_logger(name=None, level="INFO"):
    logging_level = getattr(logging, level)
    if name is None:
        name = __name__
    logger = logging.getLogger(name)
    if not logger.handlers:
        logger.setLevel(logging_level)
        formatter = logging.Formatter('[%(asctime)s][%(name)s][%(levelname)s]: %(message)s')
        # Use stdout explicitly (better for CloudWatch) instead of default stderr
        ch = logging.StreamHandler(sys.stdout)
        ch.setLevel(logging_level)
        ch.setFormatter(formatter)
        logger.addHandler(ch)
    return logger